"""The one place the dashboard reads and writes settings
(docs/admin-plan.md, sections 4.2 to 4.5). The keys are the ones core loads
(classes.runtime_settings), and every value is checked with the registry core
checks with, so a saved value is one core accepts.

**A confirmation applies what was shown, nothing else.** An import, "Apply"
and "Keep mine" are planned again when confirmed, so each takes what the page
was drawn with: the stored text of every name, and for the chart's side the
chart's value. A name the caller does not carry is a conflict, never "whatever
is stored now", which would compare a value with itself and always pass.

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

**A server's override** is written the same way by a script of its own
(`save_guild`, `use_global`), only for settings whose scope is `server`. It has
no origin, and removing the last one is fine: core's guard against an emptied
store is about `global`. It is still refused while `global` is empty.

Every server's overrides are read only when asked for (`read(guilds=True)`):
finding them scans Redis, and pages poll. One server's need no scan
(`read(guild=id)`).

**A row says what core runs with**, not what the registry would like it to.
Core checks a stored value with the registry, but hands the chart's text to
each setting's own reader unchecked, and those readers do not agree on what a
switch's text means (`switch_on`).
"""
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Request
from redis.exceptions import ResponseError

from classes import admin_protocol, runtime_settings, settings_registry as registry

from dashboard import audit, redis_store

EXPORT_VERSION = 1
NOTE_MAX = 500
BLOCKLIST = "BLOCKED_USER_IDS"

CONFLICT = "Someone else changed this since the page was drawn. Check the value now and try again."
NOTHING_STORED = ("Nothing is stored yet. Start the bot with the dashboard on; it copies the chart's "
                  "values in.")
LOST = ("The stored settings are gone from Redis, so nothing was saved: saving one value now would make "
        "the bot drop all the others. Restart the bot; it copies the chart's values in again.")
LAST_VALUE = ("This is the only value stored, and the bot ignores an empty store. Save the value you "
              "want instead.")

NOT_PER_SERVER = "This setting is not one a server can have its own value of."
NOT_INSTALLED = "The chart did not install this, so it cannot be changed for a server."
UNREADABLE = ("This server's stored values cannot be read: the key in Redis holds something else. "
              "Nothing was saved.")

CHART_MOVED = "The chart's value changed since the page was drawn. Check it and try again."
SETTLED = "Already settled: someone applied or kept it, or the chart's value changed back."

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

# The same for one server's override.
# KEYS: global, the server's hash, rev. ARGV: name, "1" if the form saw a value,
# that value, "1" to remove the field, the new value, the channel.
_GUILD_SCRIPT = """
if redis.call('HLEN', KEYS[1]) == 0 then
    return {'lost', ''}
end
local current = redis.call('HGET', KEYS[2], ARGV[1])
if (ARGV[2] == '1') ~= (current ~= false) or (current ~= false and current ~= ARGV[3]) then
    return {'conflict', current or ''}
end
if ARGV[4] == '1' then
    redis.call('HDEL', KEYS[2], ARGV[1])
else
    redis.call('HSET', KEYS[2], ARGV[1], ARGV[5])
end
redis.call('INCR', KEYS[3])
redis.call('PUBLISH', ARGV[6], 'x')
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
    guilds: dict | None    # server id -> {name: text}; None = not read
    unreadable: frozenset = frozenset()    # server ids whose key is not a hash


@dataclass(frozen=True)
class Row:
    """One managed setting, for a page."""
    setting: registry.Setting
    stored: str | None
    chart: str | None
    value: str             # what core runs with globally: "1"/"0" for a switch, else the
                           # text its reader gets ("" when only the code knows the default)
    source: str            # "stored" | "chart" | "default"
    origin: dict | None
    differs_from_chart: bool
    chart_changed: bool
    invalid: str           # why the stored value is refused, "" when fine
    note: dict | None
    chart_refused: str     # why the chart's value, in force, could not be stored; "" when fine


@dataclass(frozen=True)
class GuildRow:
    """One setting with scope `server`, for one server's page."""
    setting: registry.Setting
    stored: str | None     # the server's own value, as stored; None = uses global
    value: str             # what core runs with in this server, as Row.value
    shared: Row            # the global row
    invalid: str           # why the server's value is refused, "" when fine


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


# --- switches ----------------------------------------------------------------
# What each switch's reader in core makes of a text. They differ on an empty
# value and on words the registry would not store, and the chart may hold
# either. The tests compare every rule here with core's own reader.
_ON_WORDS = ("1", "true", "yes", "on")
_OFF_WORDS = ("0", "false", "no", "off")


def _unless_off(text: str) -> bool:
    return text.strip().lower() not in _OFF_WORDS


def _unless_off_or_blank(text: str) -> bool:
    return bool(text.strip()) and _unless_off(text)


def _only_on(text: str) -> bool:
    return text.strip().lower() in _ON_WORDS


def _blank_is(default: bool, rule):
    return lambda text: rule(text) if text.strip() else default


def _automation_rule(text: str) -> bool:
    return text.lower() not in ("0", "false", "off")    # no strip, and "no" is on


# name -> (on when unset, rule for a text)
_SWITCHES = {
    "CONTENT_GUARD_ENABLED": (True, _unless_off),
    "AUTOMATIONS_ENABLED": (True, _automation_rule),
    "EVENTS_ENABLED": (True, _automation_rule),
    "IMAGE_GEN_ENABLED": (True, _unless_off_or_blank),
    "IMAGE_PROMPT_REWRITE_ENABLED": (True, _unless_off_or_blank),
    "IMAGE_REVIEW_ENABLED": (True, _unless_off_or_blank),
    "RESEARCH_BRIEF_ENABLED": (True, _unless_off_or_blank),
    "WHATS_NEW_ENABLED": (True, _unless_off_or_blank),
    "SKILLS_ENABLED": (True, _blank_is(True, _unless_off)),
    "SKILLS_REFLECTION_ENABLED": (True, _blank_is(True, _unless_off)),
    "SKILLS_CURATOR_ENABLED": (True, _blank_is(True, _unless_off)),
    "WORKFLOW_ENABLED": (True, _blank_is(True, _unless_off)),
    "VOICE_ENABLED": (False, _blank_is(False, _unless_off)),
    "VOICE_THINKING": (False, _blank_is(False, _unless_off)),
    "SHOW_THINKING": (False, _only_on),
    "WORKSPACE_PREWARM": (True, _blank_is(True, _only_on)),
}


def switch_on(name: str, text: str | None) -> bool:
    """Whether core has the switch `name` on when it reads `text` (None =
    unset)."""
    unset, rule = _SWITCHES[name]
    return unset if text is None else rule(text)


def guard_off(stored: "Stored") -> bool:
    """Whether the content guard is off now."""
    name = "CONTENT_GUARD_ENABLED"
    return not switch_on(name, resolved(stored).get(name))


def _key(part: str) -> str:
    return runtime_settings.key(redis_store.instance(), part)


# --- reading -----------------------------------------------------------------
def _objects(hash_values: dict) -> dict:
    loaded = {name: admin_protocol.load(text) for name, text in hash_values.items()}
    return {name: value for name, value in loaded.items() if value is not None}


async def _overrides(redis_key: str) -> dict | None:
    """One server's hash, None for a key of another type."""
    try:
        return await redis_store.redis().hgetall(redis_key)
    except ResponseError:
        return None


async def read(*, guilds: bool = False, guild: int | None = None) -> Stored:
    """`guilds` also reads every server's overrides, which takes a SCAN;
    `guild` reads just that server's."""
    client = redis_store.redis()
    rev = await client.get(_key(runtime_settings.REV))
    try:
        rev = int(rev or 0)
    except ValueError:
        rev = 0
    overrides, unreadable, wanted = None, set(), {}
    if guilds:
        pattern = runtime_settings.guild_key_pattern(redis_store.instance())
        async for redis_key in client.scan_iter(match=pattern, count=1000):
            guild_id = runtime_settings.guild_of_key(redis_key)
            if guild_id is not None:
                wanted[guild_id] = redis_key
    if guild is not None:
        wanted[guild] = runtime_settings.guild_key(redis_store.instance(), guild)
    if guilds or guild is not None:
        overrides = {}
        for guild_id, redis_key in wanted.items():
            values = await _overrides(redis_key)
            if values is None:
                unreadable.add(guild_id)
            else:
                overrides[guild_id] = values
    return Stored(
        globals=await client.hgetall(_key(runtime_settings.GLOBAL)),
        origin=_objects(await client.hgetall(_key(runtime_settings.ORIGIN))),
        chart=await client.hgetall(_key(runtime_settings.CHART)),
        notes=_objects(await client.hgetall(_key(runtime_settings.NOTES))),
        rev=rev,
        guilds=overrides,
        unreadable=frozenset(unreadable),
    )


def locked_reason(stored: Stored) -> str:
    """Why nothing can be saved, "" when saving works. Part of the store's
    public interface: every page that reads settings says this up front."""
    if stored.globals:
        return ""
    return LOST if stored.origin or stored.chart else NOTHING_STORED


def _refusal(name: str, text: str) -> str:
    try:
        registry.canonical(name, text)
    except registry.Invalid as exc:
        return str(exc)
    return ""


def _row(setting: registry.Setting, stored: Stored, env: Mapping) -> Row:
    name = setting.name
    value = stored.globals.get(name)
    chart = stored.chart.get(name)
    origin = stored.origin.get(name)
    invalid = "" if value is None else _refusal(name, value)
    if value is not None and not invalid:
        source = "stored"
    else:
        source = "default" if chart is None else "chart"
    switch = setting.kind == registry.BOOL
    in_force = ("1" if switch_on(name, env.get(name)) else "0") if switch else env.get(name, setting.default)
    if value is None:
        differs = False
    elif chart is None:
        differs = True
    elif switch and not invalid:
        differs = switch_on(name, value) != switch_on(name, chart)
    else:
        differs = not registry.equal(name, value, chart)
    recorded = None if origin is None else str(origin.get("chart") or "")
    return Row(
        setting=setting,
        stored=value,
        chart=chart,
        value=in_force,
        source=source,
        origin=origin,
        differs_from_chart=differs,
        chart_changed=(value is not None and recorded is not None
                       and not registry.equal(name, recorded, chart or "")),
        invalid=invalid,
        note=stored.notes.get(name),
        # An empty value is how the chart says "not set", not a mistake.
        chart_refused=_refusal(name, chart) if source == "chart" and chart else "",
    )


def rows(stored: Stored) -> list:
    """Every managed setting, in the registry's order."""
    env = resolved(stored)
    return [_row(setting, stored, env) for setting in registry.SETTINGS]


def guild_rows(stored: Stored, guild_id: int) -> list:
    """Every setting a server may override, for that server. Needs
    `read(guild=guild_id)` or `read(guilds=True)`."""
    env = resolved(stored, guild_id)
    overrides = stored.guilds.get(guild_id, {})
    shared_env = resolved(stored)
    rows_ = []
    for setting in registry.SETTINGS:
        if setting.scope != registry.SERVER:
            continue
        name = setting.name
        text = overrides.get(name)
        if setting.kind == registry.BOOL:
            value = "1" if switch_on(name, env.get(name)) else "0"
        else:
            value = env.get(name, setting.default)
        rows_.append(GuildRow(setting=setting, stored=text, value=value,
                              shared=_row(setting, stored, shared_env),
                              invalid="" if text is None else _refusal(name, text)))
    return rows_


def installed(stored: Stored, features: Mapping, name: str) -> bool:
    """Whether the chart installed a `needs_chart` feature: what core reported
    (`features`, the status's chart_features). Before it ever did, the chart's
    value: the same rule runtime_settings applies to it."""
    if name in features:
        return bool(features[name])
    raw = stored.chart.get(name)
    if raw is None:
        # A chart with nothing at all means the bot never started here.
        return not stored.chart or registry.get(name).default == "1"
    return raw.strip().lower() not in ("", "0", "false", "no", "off")


async def chart_features() -> dict:
    core = await redis_store.get_json(redis_store.key(admin_protocol.CORE)) or {}
    features = core.get("chart_features")
    return features if isinstance(features, dict) else {}


# runtime_settings keeps what is loaded in the module. Loading, taking the view
# and forgetting again happen under one lock, so a caller never sees another
# one's half; the view is a snapshot and stays good afterwards.
_resolve_lock = threading.Lock()


def resolved(stored: Stored, guild_id: int | None = None) -> Mapping:
    """What core runs with, the chart hash standing in for the env step (plan
    4.4). A read-only mapping that looks like os.environ. A server's values
    need `read(guilds=True)`."""
    if guild_id is not None and stored.guilds is None:
        raise ValueError("the servers' overrides were not read: read(guilds=True)")
    values = dict(stored.globals)
    # Core keeps its previous block list over an invalid one; with no previous
    # list here, load() would refuse the whole read. Show the chart's instead.
    for name in list(values):
        setting = registry.get(name)
        if setting is not None and setting.keep_on_invalid and _refusal(name, values[name]):
            del values[name]
    guilds = {}
    for server, overrides in (stored.guilds or {}).items():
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


# --- the block list ----------------------------------------------------------
def block_list_text(stored: Stored) -> str:
    """The list in force, as text. An absent value is not an empty one: the
    chart's list is in force until something is saved."""
    text = stored.globals.get(BLOCKLIST)
    return stored.chart.get(BLOCKLIST, "") if text is None else text


def block_ids(text: str) -> frozenset | None:
    """None for a list that cannot be read."""
    try:
        return registry.parse_id_list(text)
    except registry.Invalid:
        return None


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


async def _set(request: Request, name: str, text: str, *, expected: str | None, action: str,
               entry: dict | None = None) -> Saved:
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
        await audit.record(request, **(entry or {"action": action, "target": name,
                                                 "old": expected or "", "new": value}))
    return saved


async def save(request: Request, name: str, text: str, *, expected: str | None,
               entry: dict | None = None) -> Saved:
    """A global value an operator typed. `expected` is the stored text the form
    was drawn with, None when there was none. `entry` (audit.record's
    arguments) replaces the "settings.save" audit entry, for a page that names
    what the operator did better; a save is never unaudited."""
    return await _set(request, name, text, expected=expected, action="settings.save", entry=entry)


def _same_chart(now: str | None, shown: str | None) -> bool:
    """A browser sends a line break as CRLF."""
    if now is None or shown is None:
        return now is shown
    return now.replace("\r\n", "\n") == shown.replace("\r\n", "\n")


async def _take_chart(request: Request, name: str, *, expected: str | None, shown: str | None,
                      action: str) -> Saved:
    """`shown` is the chart's value on the page the operator clicked, None when
    the chart did not set it: core may have restarted with another since."""
    if registry.get(name) is None:
        return Saved(False, f"{name} is not a managed setting")
    stored = await read()
    chart = stored.chart.get(name)
    if not _same_chart(chart, shown):
        return Saved(False, CHART_MOVED, conflict=True, value=stored.globals.get(name, ""))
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


async def use_chart_value(request: Request, name: str, *, expected: str | None,
                          chart: str | None) -> Saved:
    return await _take_chart(request, name, expected=expected, shown=chart,
                             action="settings.use_chart")


async def _changed_by_chart():
    """The names whose chart value is still changed, and the read they came
    from."""
    stored = await read()
    return {row.setting.name for row in rows(stored) if row.chart_changed}, stored


async def apply_chart(request: Request, names, *, expected: dict, charts: dict) -> list:
    """"Apply" on the chart changes panel: [(name, Saved)], one for every name.
    A name whose chart value no longer counts as changed is not written, and
    says so: left out, it would look done. `expected` (name -> stored text) and
    `charts` (name -> chart text) are what the panel showed; a name missing
    from either is a conflict."""
    changed, _ = await _changed_by_chart()
    results = []
    for name in dict.fromkeys(names):
        if name not in changed:
            saved = Saved(False, SETTLED, conflict=True)
        elif name in expected and name in charts:
            saved = await _take_chart(request, name, expected=expected[name], shown=charts[name],
                                      action="settings.apply_chart")
        else:
            saved = Saved(False, CONFLICT, conflict=True)
        results.append((name, saved))
    return results


async def keep_mine(request: Request, names, *, expected: dict, charts: dict) -> list:
    """"Keep mine": the value stays, and origin records the chart's new one, so
    it is no longer reported as changed. Takes what apply_chart takes."""
    changed, stored = await _changed_by_chart()
    results = []
    for name in dict.fromkeys(names):
        chart = stored.chart.get(name)
        if name not in changed:
            saved = Saved(False, SETTLED, conflict=True)
        elif name not in expected or name not in charts or expected[name] is None:
            saved = Saved(False, CONFLICT, conflict=True)
        elif not _same_chart(chart, charts[name]):
            saved = Saved(False, CHART_MOVED, conflict=True)
        else:
            origin = {**stored.origin[name], "chart": chart or ""}
            saved = await _write(name, expected[name], expected[name], origin)
        if saved.ok:
            await audit.record(request, "settings.keep_mine", target=name,
                               old=str(stored.origin[name].get("chart") or ""), new=chart or "",
                               detail=f"kept {saved.value}")
        results.append((name, saved))
    return results


async def set_note(request: Request, field: str, text: str, *, record: bool = True) -> None:
    """An operator's note on a setting or a blocked user; "" deletes it. Core
    never reads notes, so `rev` stays. The note carries whoever wrote it last,
    the same text included. `record=False` only for a caller whose own audit
    entry covers the note."""
    client, key = redis_store.redis(), _key(runtime_settings.NOTES)
    old = (admin_protocol.load(await client.hget(key, field)) or {}).get("text", "")
    text = text.strip()[:NOTE_MAX]
    if not text and not old:
        return
    if text:
        await client.hset(key, field, json.dumps({"text": text, "by": _user_id(request), "at": _now()}))
    else:
        await client.hdel(key, field)
    if record:
        await audit.record(request, "settings.note", target=field, old=str(old), new=text)


# --- one server's overrides --------------------------------------------------
async def _write_guild(guild_id: int, name: str, value: str | None, expected: str | None) -> Saved:
    """The compare and the write. value None removes the field."""
    try:
        status, current = await redis_store.redis().eval(
            _GUILD_SCRIPT, 3,
            _key(runtime_settings.GLOBAL), runtime_settings.guild_key(redis_store.instance(), guild_id),
            _key(runtime_settings.REV),
            name, "0" if expected is None else "1", expected or "", "1" if value is None else "0",
            value or "", _key(runtime_settings.CHANGED))
    except ResponseError:
        if guild_id not in (await read(guild=guild_id)).unreadable:
            raise
        return Saved(False, UNREADABLE)
    if status == "ok":
        return Saved(True, value=value or "")
    if status == "conflict":
        return Saved(False, CONFLICT, conflict=True, value=current)
    return Saved(False, LOST, value=current)


def _per_server(name: str) -> bool:
    setting = registry.get(name)
    return setting is not None and setting.scope == registry.SERVER


async def save_guild(request: Request, guild_id: int, name: str, text: str, *,
                     expected: str | None, entry: dict | None = None) -> Saved:
    """A server's own value, typed by an operator. `expected` is the override
    the form was drawn with, None when the server used the global value.
    `entry` (audit.record's arguments) replaces the "settings.override" audit
    entry, as in `save`."""
    if not _per_server(name):
        return Saved(False, NOT_PER_SERVER)
    try:
        value = registry.canonical(name, text)
    except registry.Invalid as exc:
        return Saved(False, str(exc))
    stored = await read(guild=guild_id)
    if registry.get(name).needs_chart and not installed(stored, await chart_features(), name):
        return Saved(False, NOT_INSTALLED)
    if expected == value and stored.guilds.get(guild_id, {}).get(name) == value:
        return Saved(True, value=value)
    saved = await _write_guild(guild_id, name, value, expected)
    if saved.ok:
        await audit.record(request, **(entry or {"action": "settings.override", "target": name,
                                                 "old": expected or "", "new": value,
                                                 "guild": str(guild_id)}))
    return saved


async def use_global(request: Request, guild_id: int, name: str, *, expected: str | None) -> Saved:
    """"Use global": deletes the server's field (plan, 4.3)."""
    if not _per_server(name):
        return Saved(False, NOT_PER_SERVER)
    if expected is None:
        stored = await read(guild=guild_id)
        if guild_id in stored.unreadable:
            return Saved(False, UNREADABLE)
        if stored.guilds.get(guild_id, {}).get(name) is None:
            return Saved(True)
    saved = await _write_guild(guild_id, name, None, expected)
    if saved.ok:
        await audit.record(request, "settings.use_global", target=name, old=expected or "",
                           guild=str(guild_id))
    return saved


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


async def import_(request: Request, data, expected: dict) -> ImportReport:
    """Applies an export through the same save path, one audit entry for each
    changed setting. `expected` (name -> stored text or None) is what the
    preview showed: a change it does not name is not applied, and is reported
    as a conflict. Raises BadImport."""
    plan = plan_import(await read(), data)
    applied, failed = [], []
    for name, _, value in plan.changes:
        if name in expected:
            saved = await _set(request, name, value, expected=expected[name], action="settings.import")
        else:
            saved = Saved(False, CONFLICT, conflict=True)
        if saved.ok:
            applied.append(name)
        else:
            failed.append((name, saved.error))
    return ImportReport(tuple(applied), tuple(failed), plan.refused)
