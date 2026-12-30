"""The settings core runs with, and which one wins (docs/admin-plan.md, 4.3-4.4).

Every reader of a setting asks `env()` for a mapping that looks like
os.environ and reads its name from that:

    def brain_max_turns(env=None):
        env = runtime_settings.env() if env is None else env
        return _env_int("BRAIN_MAX_TURNS", DEFAULT_MAX_TURNS, env)

**With the dashboard off (nothing loaded) `env()` IS os.environ**, the same
object, so the bot behaves exactly as it did before this module existed and a
test's monkeypatch.setenv is seen at once.

With it on, settings_sync.py loads the Redis hashes into here (`load`) and
`env()` resolves each managed setting to the first of these that has a valid
value:

1. the server's override (only a setting with scope `server`),
2. the global value in Redis,
3. the env var (the chart's value),
4. nothing: the reader's own default.

**Stored beats empty.** A setting that is present wins, even when it is empty,
0 or false; only an absent one falls through. A stored value the registry
does not accept falls through too, and is listed in `invalid()`; the block
list is the exception (`keep_on_invalid`): it keeps the previous list, so a
typo never unblocks anyone, and at the first load, with no previous list,
`load` raises `Unsafe`. A setting that is not managed always comes from the
env var.

**Which server.** Readers are synchronous and many have no server id to hand
(the block list runs on the first line of on_message), so the server is
carried like the lane is (llm_lanes.current_lane): `current_guild` is set
where work for a server starts (`use_guild`), and `env()` with no argument
resolves for it, or globally when none is set. `env(guild_id)` is for code
that handles several servers at once (the schedule poll); `env(None)` is the
global values.

**When a change is seen.** A view is a snapshot: `load` replaces the loaded
values and never changes a view already handed out.
- `live`: the next `env()` has it.
- `new work`: a job that must keep the limits it started with calls
  `pin_new_work()` once, in its own context (a workflow's task does). Every
  `env()` in that context then gives those settings as they were.
- `restart`: fixed at the first load of the process. A later load leaves the
  running value in every view and lists the stored one in `restart_pending()`.

A feature with its own pods (`needs_chart`: voice, pictures) is on only when
the chart installed it AND the stored switch is on: the base value is read
on every lookup, so no stored value can switch on what is not there.

The dashboard process uses this module too, with the `chart` hash core
wrote as its `base` in place of an environment it does not have.

Pure: stdlib only.
"""
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from classes import settings_registry as registry

# Where the values live in Redis (plan, section 4.2). `instance` is the
# WORKSPACE_INSTANCE label, so two bots on one Redis keep separate settings.
GLOBAL, ORIGIN, CHART, NOTES, REV, CHANGED = "global", "origin", "chart", "notes", "rev", "changed"


def key(instance: str, part: str) -> str:
    """dcb:settings:v1:<instance>:<part>; part is one of the names above."""
    return f"dcb:settings:v1:{instance}:{part}"


def guild_key(instance: str, guild_id) -> str:
    return key(instance, f"guild:{int(guild_id)}")


def guild_key_pattern(instance: str) -> str:
    """For SCAN: every server's override hash."""
    return key(instance, "guild:*")


def guild_of_key(redis_key: str) -> int | None:
    tail = redis_key.rsplit(":", 1)[-1]
    # isascii: isdigit() is also true for digits int() refuses ("²"), and one
    # such key must not fail every read of the settings.
    return int(tail) if tail.isascii() and tail.isdigit() else None


def dashboard_enabled() -> bool:
    """DASHBOARD_ENABLED: whether core loads settings from Redis at all. Read
    from the real environment only; it is not a managed setting."""
    return os.environ.get("DASHBOARD_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


class Unsafe(RuntimeError):
    """A keep_on_invalid setting (the block list) is stored invalid and there
    is no previous value to keep. Core must not start on it."""


# The server the current work is for; None = no server (global values).
current_guild: ContextVar[int | None] = ContextVar("settings_guild", default=None)
# The `new work` settings fixed for this context by pin_new_work().
_pinned: ContextVar[dict | None] = ContextVar("settings_pinned", default=None)

_UNSET = object()    # env(): no guild argument given
_ABSENT = object()   # a pinned or frozen setting that had no stored value
_OFF_WORDS = ("", "0", "false", "no", "off")


@dataclass
class Report:
    """What one load found."""
    changed: set = field(default_factory=set)       # names whose value changed, for any server
    invalid: dict = field(default_factory=dict)     # (guild id or None, name) -> why
    unknown: set = field(default_factory=set)       # stored names this release does not manage


class _State:
    def __init__(self):
        self.active = False
        self.base = None       # None = os.environ, looked up at read time
        self.globals = {}      # name -> canonical text; restart settings as running
        self.stored = {}       # the same, restart settings as stored
        self.guilds = {}       # guild id -> {name: canonical text}
        self.frozen = None     # restart name -> text or _ABSENT, from the first load
        self.invalid = {}
        self.rev = 0


_state = _State()


def _base() -> Mapping:
    return os.environ if _state.base is None else _state.base


def _chart_on(setting: registry.Setting, base: Mapping) -> bool:
    """Whether the chart installed a needs_chart feature: the base value as
    its parser reads it (unset = the default; blank or an off word = off)."""
    raw = base.get(setting.name)
    if raw is None:
        return setting.default == "1"
    return str(raw).strip().lower() not in _OFF_WORDS


class _View(Mapping):
    """Read-only, and a snapshot: the layers are never changed after a load."""
    __slots__ = ("_layers", "_base")

    def __init__(self, layers: tuple, base: Mapping):
        self._layers = layers
        self._base = base

    def __getitem__(self, name):
        for layer in self._layers:
            value = layer.get(name, _UNSET)
            if value is _UNSET:
                continue
            if value is _ABSENT:
                break
            setting = registry.MANAGED.get(name)
            if setting is not None and setting.needs_chart and not _chart_on(setting, self._base):
                return "0"
            return value
        return self._base[name]

    def __iter__(self) -> Iterator[str]:
        seen = set()
        for name in self._base:
            seen.add(name)
            yield name
        for layer in self._layers:
            for name, value in layer.items():
                if name not in seen and value is not _ABSENT:
                    seen.add(name)
                    yield name

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __repr__(self) -> str:
        return f"<runtime settings, {len(self._layers)} layer(s) over the environment>"


def active() -> bool:
    """Whether stored settings are loaded (the dashboard is on and the first
    load has run)."""
    return _state.active


def env(guild_id=_UNSET) -> Mapping:
    """The settings as a read-only mapping that looks like os.environ.

    No argument: for the current server (`current_guild`), with this
    context's pinned `new work` settings. `env(guild_id)`: for that server.
    `env(None)`: the global values. With nothing loaded: os.environ itself."""
    if not _state.active:
        return os.environ
    layers = []
    if guild_id is _UNSET:
        guild_id = current_guild.get()
        pinned = _pinned.get()
        if pinned:
            layers.append(pinned)
    if guild_id is not None:
        overrides = _state.guilds.get(int(guild_id))
        if overrides:
            layers.append(overrides)
    layers.append(_state.globals)
    return _View(tuple(layers), _base())


@contextmanager
def use_guild(guild_id):
    """Work for one server starts here: `with runtime_settings.use_guild(id):`.
    Set it where the work starts (a queue worker taking an item, a voice
    turn, a workflow's task, an interaction), not in each reader."""
    token = current_guild.set(int(guild_id) if guild_id is not None else None)
    try:
        yield
    finally:
        current_guild.reset(token)


def scope_interactions(parsers: dict) -> None:
    """Wraps discord.py's INTERACTION_CREATE parser so each slash command,
    autocomplete, button and modal runs for its server. discord.py creates
    their tasks inside that synchronous parser call, and a task copies the
    context of whoever creates it (settings_startup_tests.py pins this
    against the installed discord.py)."""
    original = parsers["INTERACTION_CREATE"]
    if getattr(original, "_guild_scope", False):
        return

    def scoped(data):
        with use_guild(data.get("guild_id")):
            return original(data)

    scoped._guild_scope = True
    parsers["INTERACTION_CREATE"] = scoped


def pin_new_work(guild_id=_UNSET) -> None:
    """Fixes every `new work` setting for the current context at its value
    now, so a job keeps the limits it started with. Call it once, in the
    job's own context (a task started with its own Context), after
    current_guild is set. Nothing to do with the dashboard off."""
    if not _state.active:
        return
    token = _pinned.set(None)
    try:
        view = env(guild_id)
    finally:
        _pinned.reset(token)
    _pinned.set({name: view.get(name, _ABSENT) for name in registry.names(applies=registry.NEW_WORK)})


def _checked(values: Mapping, guild_id, report: Report, previous: Mapping, first: bool) -> dict:
    """The entries of one hash the registry accepts, as canonical text."""
    out = {}
    for name, text in values.items():
        setting = registry.MANAGED.get(name)
        if setting is None:
            report.unknown.add(name)
            continue
        if guild_id is not None and setting.scope != registry.SERVER:
            report.invalid[(guild_id, name)] = f"{name} is not a per-server setting"
            continue
        try:
            out[name] = registry.canonical(name, text)
        except Exception as exc:
            # registry.Invalid, or anything else a hostile value could raise:
            # one bad value must never stop the rest from loading.
            report.invalid[(guild_id, name)] = str(exc)
            if setting.keep_on_invalid:
                if first:
                    raise Unsafe(f"{exc} (stored in Redis; fix or delete it there)") from None
                if name in previous:
                    out[name] = previous[name]
    return out


def load(global_values: Mapping, guild_values: Mapping | None = None, *,
         base: Mapping | None = None, rev: int = 0, freeze_restart: bool = True) -> Report:
    """Takes the stored hashes as they are in Redis (text to text) and makes
    them what `env()` resolves from. Safe to call again with new contents.

    `base` stands in for the environment (the dashboard passes the `chart`
    hash). `freeze_restart=False` is for a process that only shows settings
    (the dashboard), which has no running value to keep.
    Raises Unsafe, at the first load only (see the module docstring)."""
    report = Report()
    first = not _state.active
    stored = _checked(global_values, None, report, _state.stored, first)
    guilds = {}
    for guild_id, values in (guild_values or {}).items():
        guild_id = int(guild_id)
        checked = _checked(values, guild_id, report, _state.guilds.get(guild_id, {}), first)
        if checked:
            guilds[guild_id] = checked

    running = dict(stored)
    frozen = _state.frozen
    if freeze_restart:
        if frozen is None:
            frozen = {name: stored.get(name, _ABSENT) for name in registry.names(applies=registry.RESTART)}
        for name, value in frozen.items():
            if value is _ABSENT:
                running.pop(name, None)
            else:
                running[name] = value

    if not first:
        for name in set(running) | set(_state.globals):
            if running.get(name) != _state.globals.get(name):
                report.changed.add(name)
        for guild_id in set(guilds) | set(_state.guilds):
            new, old = guilds.get(guild_id, {}), _state.guilds.get(guild_id, {})
            report.changed.update(name for name in set(new) | set(old) if new.get(name) != old.get(name))

    _state.base = base
    _state.globals, _state.stored, _state.guilds = running, stored, guilds
    _state.frozen = frozen if freeze_restart else None
    _state.invalid = dict(report.invalid)
    _state.rev = rev
    _state.active = True
    return report


def reset() -> None:
    """Back to nothing loaded: `env()` is os.environ again. For tests, and
    for a process that turns the dashboard off."""
    global _state
    _state = _State()


def on_anywhere(reader, guild_ids=None) -> bool:
    """Whether `reader(env)` is true globally or for any server with stored
    overrides: a feature's commands and loops exist while it is on anywhere.
    With nothing loaded this is reader(os.environ).

    `guild_ids`, when given, are the servers to count: overrides left behind
    by a server the bot is no longer in then switch nothing on."""
    return bool(reader(env(None))) or any(
        reader(env(guild_id)) for guild_id in list(_state.guilds)
        if guild_ids is None or guild_id in guild_ids)


def installed(name: str) -> bool:
    """Whether the chart installed what `name` switches: always true for a
    setting without `needs_chart`. Tells "stored off" from "not there"."""
    setting = registry.MANAGED[name]
    return not setting.needs_chart or _chart_on(setting, _base())


def rev() -> int:
    """The `rev` counter of the last load."""
    return _state.rev


def invalid() -> dict:
    """(guild id or None, name) -> why, for every stored value the last load
    refused. The dashboard shows these as warnings."""
    return dict(_state.invalid)


def restart_pending() -> dict:
    """name -> (running, stored) for every `restart` setting whose stored
    value is not the one this process started with. None = not stored."""
    if not _state.frozen:
        return {}
    pending = {}
    for name, running in _state.frozen.items():
        running = None if running is _ABSENT else running
        stored = _state.stored.get(name)
        if stored != running:
            pending[name] = (running, stored)
    return pending
