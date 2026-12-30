"""The one place the dashboard reads and writes settings
(docs/admin-plan.md, sections 4.2 to 4.5). The keys are the ones core loads
(classes.runtime_settings), and every value is checked with the registry core
checks with, so a saved value is one core accepts.

**A save is one step.** A Lua script compares the stored text with the text the
form was drawn with, writes the value and its origin, raises `rev` and
publishes `changed`. Two operators editing at once cannot overwrite each other,
and a dropped connection cannot leave a value core is never told about.

**Nothing is ever written into an empty `global` hash.** Core ignores a hash
that lost all its values (a flush, or a Redis restarted without its data) and
keeps what it loaded. The first field written back ends that guard: core loads
the hash as it is and drops everything else, blocked users included, to the
chart's values. From here such a hash cannot be told apart from one core never
filled, so both are refused. Core fills it at every start with the chart's
values, so a restart is the way out in both cases. The same rule refuses
removing the last stored value, which core would read as the values being gone.

Only global values are written. Servers' overrides are read for the Overview.
"""
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Request

from classes import admin_protocol, runtime_settings, settings_registry as registry

from dashboard import audit, redis_store

EXPORT_VERSION = 1
NOTE_MAX = 500

CONFLICT = "Someone else changed this since the page was drawn. Check the value now and try again."
NOTHING_STORED = ("Nothing is stored yet. Start the bot with the dashboard on; it copies the chart's "
                  "values in.")
LOST = ("The stored settings are gone from Redis, so nothing was saved: saving one value now would make "
        "the bot drop all the others. Restart the bot; it copies the chart's values in again.")
LAST_VALUE = ("This is the only value stored, and the bot ignores an empty store. Save the value you "
              "want instead.")

# The compare and the write in one step (see the module docstring).
# KEYS: global, origin, rev. ARGV: name, "1" if the form saw a value, that
# value, "1" to remove the field, the new value, its origin, the channel.
_WRITE_SCRIPT = """
if redis.call('HLEN', KEYS[1]) == 0 then
    return {'lost', ''}
end
local current = redis.call('HGET', KEYS[1], ARGV[1])
if (ARGV[2] == '1') ~= (current ~= false) or (current ~= false and current ~= ARGV[3]) then
    return {'conflict', current or ''}
end
if ARGV[4] == '1' then
    if current ~= false and redis.call('HLEN', KEYS[1]) == 1 then
        return {'last', current}
    end
    redis.call('HDEL', KEYS[1], ARGV[1])
    redis.call('HDEL', KEYS[2], ARGV[1])
else
    redis.call('HSET', KEYS[1], ARGV[1], ARGV[5])
    redis.call('HSET', KEYS[2], ARGV[1], ARGV[6])
end
redis.call('INCR', KEYS[3])
redis.call('PUBLISH', ARGV[7], 'x')
return {'ok', ''}
"""


@dataclass(frozen=True)
class Stored:
    """One read of the settings keys."""
    globals: dict          # name -> text, the global hash
    origin: dict           # name -> {"source", "by", "at", "chart"}; missing = set by hand
    chart: dict            # name -> text, what core's environment has now
    notes: dict            # "<NAME>" or "blocked:<id>" -> {"text", "by", "at"}
    rev: int
    guilds: dict           # server id -> {name: text}


@dataclass(frozen=True)
class Row:
    """One managed setting, for a page."""
    setting: registry.Setting
    stored: str | None
    chart: str | None
    value: str             # what is in force globally ("" when only the code knows the default)
    source: str            # "stored" | "chart" | "default"
    origin: dict | None
    differs_from_chart: bool
    chart_changed: bool
    invalid: str           # why the stored value is refused, "" when fine
    note: dict | None


@dataclass(frozen=True)
class Saved:
    ok: bool
    error: str = ""        # a plain sentence for the page
    conflict: bool = False
    value: str = ""        # what is stored now


@dataclass(frozen=True)
class ImportPlan:
    changes: tuple         # (name, stored text or None, new text)
    refused: tuple         # (name, why)
    unchanged: int


@dataclass(frozen=True)
class ImportReport:
    applied: tuple         # names
    failed: tuple          # (name, why)
    refused: tuple         # (name, why)


class BadImport(ValueError):
    """The file is not an export of settings at all."""


def _key(part: str) -> str:
    return runtime_settings.key(redis_store.instance(), part)


# --- reading -----------------------------------------------------------------
def _objects(hash_values: dict) -> dict:
    loaded = {name: admin_protocol.load(text) for name, text in hash_values.items()}
    return {name: value for name, value in loaded.items() if value is not None}


async def read() -> Stored:
    client = redis_store.redis()
    rev = await client.get(_key(runtime_settings.REV))
    try:
        rev = int(rev or 0)
    except ValueError:
        rev = 0
    guilds = {}
    pattern = runtime_settings.guild_key_pattern(redis_store.instance())
    async for redis_key in client.scan_iter(match=pattern, count=1000):
        guild_id = runtime_settings.guild_of_key(redis_key)
        if guild_id is not None:
            guilds[guild_id] = await client.hgetall(redis_key)
    return Stored(
        globals=await client.hgetall(_key(runtime_settings.GLOBAL)),
        origin=_objects(await client.hgetall(_key(runtime_settings.ORIGIN))),
        chart=await client.hgetall(_key(runtime_settings.CHART)),
        notes=_objects(await client.hgetall(_key(runtime_settings.NOTES))),
        rev=rev,
        guilds=guilds,
    )


def locked_reason(stored: Stored) -> str:
    """Why nothing can be saved, "" when saving works."""
    if stored.globals:
        return ""
    return LOST if stored.origin or stored.chart else NOTHING_STORED


def _refusal(name: str, text: str) -> str:
    try:
        registry.canonical(name, text)
    except registry.Invalid as exc:
        return str(exc)
    return ""


def _row(setting: registry.Setting, stored: Stored) -> Row:
    name = setting.name
    value = stored.globals.get(name)
    chart = stored.chart.get(name)
    origin = stored.origin.get(name)
    invalid = "" if value is None else _refusal(name, value)
    if value is not None and not invalid:
        in_force, source = value, "stored"
    elif chart is not None and not _refusal(name, chart):
        in_force, source = chart, "chart"
    else:
        in_force, source = setting.default, "default"
    recorded = None if origin is None else str(origin.get("chart") or "")
    return Row(
        setting=setting,
        stored=value,
        chart=chart,
        value=in_force,
        source=source,
        origin=origin,
        differs_from_chart=value is not None and (chart is None or not registry.equal(name, value, chart)),
        chart_changed=(value is not None and recorded is not None
                       and not registry.equal(name, recorded, chart or "")),
        invalid=invalid,
        note=stored.notes.get(name),
    )


def rows(stored: Stored) -> list:
    """Every managed setting, in the registry's order."""
    return [_row(setting, stored) for setting in registry.SETTINGS]


# runtime_settings keeps what is loaded in the module. Loading, taking the view
# and forgetting again happen under one lock, so a caller never sees another
# one's half; the view is a snapshot and stays good afterwards.
_resolve_lock = threading.Lock()


def resolved(stored: Stored, guild_id: int | None = None) -> Mapping:
    """What core runs with, the chart hash standing in for the env step (plan
    4.4). A read-only mapping that looks like os.environ."""
    values = dict(stored.globals)
    # Core keeps its previous block list over an invalid one; with no previous
    # list here, load() would refuse the whole read. Show the chart's instead.
    for name in list(values):
        setting = registry.get(name)
        if setting is not None and setting.keep_on_invalid and _refusal(name, values[name]):
            del values[name]
    guilds = {}
    for server, overrides in stored.guilds.items():
        guilds[server] = {name: text for name, text in overrides.items()
                          if not (registry.get(name) is not None and registry.get(name).keep_on_invalid)}
    with _resolve_lock:
        runtime_settings.reset()
        try:
            runtime_settings.load(values, guilds, base=dict(stored.chart), rev=stored.rev,
                                  freeze_restart=False)
            return runtime_settings.env(guild_id)
        finally:
            runtime_settings.reset()


# --- writing -----------------------------------------------------------------
def _user_id(request: Request) -> str:
    session = getattr(request.state, "session", None)
    return session.user.id if session else ""


def _now() -> str:
    return datetime.fromtimestamp(redis_store.now(), timezone.utc).isoformat()


async def _write(name: str, value: str | None, expected: str | None, origin: dict | None) -> Saved:
    """The compare and the write. value None removes the field."""
    status, current = await redis_store.redis().eval(
        _WRITE_SCRIPT, 3,
        _key(runtime_settings.GLOBAL), _key(runtime_settings.ORIGIN), _key(runtime_settings.REV),
        name, "0" if expected is None else "1", expected or "", "1" if value is None else "0",
        value or "", "" if origin is None else json.dumps(origin), _key(runtime_settings.CHANGED))
    if status == "ok":
        return Saved(True, value=value or "")
    if status == "conflict":
        return Saved(False, CONFLICT, conflict=True, value=current)
    return Saved(False, LOST if status == "lost" else LAST_VALUE, value=current)


async def _set(request: Request, name: str, text: str, *, expected: str | None, action: str) -> Saved:
    try:
        value = registry.canonical(name, text)
    except registry.Invalid as exc:
        return Saved(False, str(exc))
    stored = await read()
    # Pressing Save without changing anything must not turn "from the chart"
    # into "set here by".
    if expected == value and stored.globals.get(name) == value:
        return Saved(True, value=value)
    origin = {"source": "admin", "by": _user_id(request), "at": _now(), "chart": stored.chart.get(name, "")}
    saved = await _write(name, value, expected, origin)
    if saved.ok:
        await audit.record(request, action, target=name, old=expected or "", new=value)
    return saved


async def save(request: Request, name: str, text: str, *, expected: str | None) -> Saved:
    """A global value an operator typed. `expected` is the stored text the form
    was drawn with, None when there was none."""
    return await _set(request, name, text, expected=expected, action="settings.save")


async def _take_chart(request: Request, name: str, *, expected: str | None, action: str) -> Saved:
    if registry.get(name) is None:
        return Saved(False, f"{name} is not a managed setting")
    stored = await read()
    chart = stored.chart.get(name)
    value = None
    if chart is not None:
        try:
            value = registry.canonical(name, chart)
        except registry.Invalid as exc:
            # Empty is how the chart says "not set" for many settings.
            if chart:
                return Saved(False, f"The chart's value is not accepted: {exc}",
                             value=stored.globals.get(name, ""))
    if value is None:
        # The chart sets nothing: remove ours, and the bot's default applies.
        if expected is None and name not in stored.globals:
            return Saved(True)
        saved = await _write(name, None, expected, None)
    else:
        origin = {"source": "chart", "by": _user_id(request), "at": _now(), "chart": chart}
        saved = await _write(name, value, expected, origin)
    if saved.ok:
        await audit.record(request, action, target=name, old=expected or "",
                           new=value if value is not None else "",
                           detail="" if value is not None else "removed: the chart does not set it")
    return saved


async def use_chart_value(request: Request, name: str, *, expected: str | None) -> Saved:
    return await _take_chart(request, name, expected=expected, action="settings.use_chart")


async def _changed_by_chart(names, expected: dict | None):
    """(name, the text to compare with) of each of `names` whose chart value
    changed, and the read it came from."""
    stored = await read()
    changed = {row.setting.name for row in rows(stored) if row.chart_changed}
    picked = []
    for name in dict.fromkeys(names):
        if name in changed:
            seen = stored.globals.get(name)
            picked.append((name, seen if expected is None else expected.get(name, seen)))
    return picked, stored


async def apply_chart(request: Request, names, expected: dict | None = None) -> list:
    """"Apply" on the chart changes panel: [(name, Saved)]. A name whose chart
    value has not changed is left out. `expected` (name -> stored text) is what
    the panel was drawn with."""
    picked, _ = await _changed_by_chart(names, expected)
    return [(name, await _take_chart(request, name, expected=seen, action="settings.apply_chart"))
            for name, seen in picked]


async def keep_mine(request: Request, names, expected: dict | None = None) -> list:
    """"Keep mine": the value stays, and origin records the chart's new one, so
    it is no longer reported as changed."""
    picked, stored = await _changed_by_chart(names, expected)
    results = []
    for name, seen in picked:
        chart = stored.chart.get(name, "")
        origin = {**stored.origin[name], "chart": chart}
        saved = await _write(name, stored.globals[name], seen, origin)
        if saved.ok:
            await audit.record(request, "settings.keep_mine", target=name,
                               old=str(stored.origin[name].get("chart") or ""), new=chart,
                               detail=f"kept {saved.value}")
        results.append((name, saved))
    return results


async def set_note(request: Request, field: str, text: str) -> None:
    """An operator's note on a setting or a blocked user; "" deletes it. Core
    never reads notes, so `rev` stays."""
    client, key = redis_store.redis(), _key(runtime_settings.NOTES)
    old = (admin_protocol.load(await client.hget(key, field)) or {}).get("text", "")
    text = text.strip()[:NOTE_MAX]
    if text == old:
        return
    if text:
        await client.hset(key, field, json.dumps({"text": text, "by": _user_id(request), "at": _now()}))
    else:
        await client.hdel(key, field)
    await audit.record(request, "settings.note", target=field, old=str(old), new=text)


# --- export and import -------------------------------------------------------
def export(stored: Stored) -> dict:
    """The stored global values. One the registry refuses is left out, so what
    is exported can always be imported."""
    values = {}
    for setting in registry.SETTINGS:
        text = stored.globals.get(setting.name)
        if text is not None and not _refusal(setting.name, text):
            values[setting.name] = registry.canonical(setting.name, text)
    return {"version": EXPORT_VERSION, "instance": redis_store.instance(), "exported_at": _now(),
            "global": values}


def plan_import(stored: Stored, data) -> ImportPlan:
    """What importing `data` would change. Raises BadImport."""
    if (not isinstance(data, dict) or data.get("version") != EXPORT_VERSION
            or not isinstance(data.get("global"), dict)):
        raise BadImport(f'This is not a settings export: it needs "version": {EXPORT_VERSION} and a '
                        '"global" object of setting names and values.')
    changes, refused, unchanged = [], [], 0
    for name, text in data["global"].items():
        try:
            value = registry.canonical(name, text)
        except registry.Invalid as exc:
            refused.append((name[:100], str(exc)[:300]))
            continue
        old = stored.globals.get(name)
        if old is not None and registry.equal(name, old, value):
            unchanged += 1
        else:
            changes.append((name, old, value))
    return ImportPlan(tuple(changes), tuple(refused), unchanged)


async def import_(request: Request, data, expected: dict | None = None) -> ImportReport:
    """Applies an export through the same save path, one audit entry for each
    changed setting. `expected` (name -> stored text or None) is what the
    preview showed. Raises BadImport."""
    plan = plan_import(await read(), data)
    applied, failed = [], []
    for name, old, value in plan.changes:
        seen = old if expected is None else expected.get(name, old)
        saved = await _set(request, name, value, expected=seen, action="settings.import")
        if saved.ok:
            applied.append(name)
        else:
            failed.append((name, saved.error))
    return ImportReport(tuple(applied), tuple(failed), plan.refused)
