"""The settings the admin dashboard manages (docs/admin-plan.md, section 4.1).

One entry per setting, under its env var name, which stays the one name a
setting has: in AGENTS.md, .env.example, the chart and the dashboard. This
is the only place that knows what is managed. Core checks a stored value with
it when loading (runtime_settings.py), the dashboard when saving.

A value is stored as text, in the same form as the env var, so the parser in
each policy module needs no change. What the registry adds is the check
before a stored value reaches that parser: `parse` raises `Invalid` for text
the setting's kind, bounds or choices do not accept, and a bound here is never
looser than the parser's own, so a value the registry passed always parses.
Defaults are NOT kept here: an absent setting falls through to the env var
and then to the default in its parser, which stays that default's one home.

Everything core reads that is not managed is in CHART_ONLY with the reason
(settings_registry_tests.py fails for a setting that is in neither), and
docs/admin-settings.md mirrors the entries (the same tests).

Pure: stdlib only. It must not import a policy module: they import
runtime_settings, which imports this.
"""
import math
import re
from dataclasses import dataclass

# kinds
INT, FLOAT, BOOL, CHOICE, TIMEZONE, ID_LIST = "int", "float", "bool", "choice", "timezone", "id_list"
# scopes: one value for the bot, or a global value one server may override
GLOBAL, SERVER = "global", "server"
# when a change takes effect (plan, section 4.6)
LIVE, NEW_WORK, NEXT_CALL, RESTART = "live", "new work", "next call", "restart"

# On-change hooks core runs after a reload (plan, section 4.8). The registry
# only names them; settings_sync.on_change registers what each one does.
HOOK_BLOCKLIST = "blocklist"
HOOK_LANES = "lanes"
HOOK_QUEUE_WORKERS = "queue_workers"

_TRUE, _FALSE = ("1", "true"), ("0", "false")
_INT_RE = re.compile(r"^-?\d+$")


class Invalid(ValueError):
    """A value the setting does not accept (or a name that is not managed)."""


@dataclass(frozen=True)
class Setting:
    name: str                 # the env var
    kind: str                 # INT, FLOAT, BOOL, CHOICE, TIMEZONE or ID_LIST
    scope: str                # GLOBAL or SERVER
    applies: str              # LIVE, NEW_WORK, NEXT_CALL or RESTART
    group: str                # the heading it sits under on the page
    label: str                # what the page calls it, in plain words
    values_key: str           # the chart key it came from
    help: str = ""
    min: float | None = None
    max: float | None = None
    choices: tuple[str, ...] = ()
    # A feature with its own pods: the switch can only turn off, or back on,
    # what the chart installed. `default` is what its parser assumes when the
    # env var is unset ("1" or "0"); only these settings need it here.
    needs_chart: bool = False
    default: str = ""
    # An invalid stored value keeps the previous one, never the fall-through
    # (the block list: a typo must not unblock anyone).
    keep_on_invalid: bool = False
    hook: str = ""            # one of the HOOK_* names, or none


def parse_id_list(raw: str | None) -> frozenset[int]:
    """Comma- or whitespace-separated Discord user ids. A typo raises, never
    skips: a skipped entry would leave someone meant to be blocked unblocked.
    The one home of this check; blocklist.parse uses it."""
    ids = set()
    for part in (raw or "").replace(",", " ").split():
        # The shape the voice sidecar accepts (5-25 digits), with no leading
        # zero, which int() would drop and leave too short for it.
        if not (part.isascii() and part.isdigit() and 5 <= len(part) <= 25 and part[0] != "0"):
            raise Invalid(f"{part!r} is not a Discord user id")
        ids.add(int(part))
    return frozenset(ids)


def _parse_timezone(text: str) -> str:
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(text)
    except Exception:  # ZoneInfoNotFoundError, ValueError (a path), OSError
        raise Invalid(f"{text!r} is not an IANA timezone") from None
    return text


def _in_bounds(setting: Setting, value):
    if setting.min is not None and value < setting.min:
        raise Invalid(f"{setting.name}: {value} is below {setting.min:g}")
    if setting.max is not None and value > setting.max:
        raise Invalid(f"{setting.name}: {value} is above {setting.max:g}")
    return value


def get(name: str) -> Setting | None:
    return MANAGED.get(name)


def parse(name: str, text) -> object:
    """The value `text` stands for: an int, float, bool, str (choice,
    timezone) or frozenset of ints (id list). Raises Invalid."""
    setting = MANAGED.get(name)
    if setting is None:
        raise Invalid(f"{name} is not a managed setting")
    if not isinstance(text, str):
        raise Invalid(f"{name}: a value is text")
    text = text.strip()
    if setting.kind == ID_LIST:
        try:
            return parse_id_list(text)
        except Invalid as exc:
            raise Invalid(f"{name}: {exc}") from None
    if setting.kind == BOOL:
        low = text.lower()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
        raise Invalid(f"{name}: {text!r} is not 1/true or 0/false")
    if setting.kind == INT:
        if not _INT_RE.match(text):
            raise Invalid(f"{name}: {text!r} is not a whole number")
        return _in_bounds(setting, int(text))
    if setting.kind == FLOAT:
        try:
            value = float(text)
        except ValueError:
            raise Invalid(f"{name}: {text!r} is not a number") from None
        if not math.isfinite(value):
            raise Invalid(f"{name}: {text!r} is not a number")
        return _in_bounds(setting, value)
    if setting.kind == CHOICE:
        low = text.lower()
        if low not in setting.choices:
            raise Invalid(f"{name}: {text!r} is not one of {', '.join(setting.choices)}")
        return low
    if setting.kind == TIMEZONE:
        try:
            return _parse_timezone(text)
        except Invalid as exc:
            raise Invalid(f"{name}: {exc}") from None
    raise Invalid(f"{name}: unknown kind {setting.kind!r}")


def canonical(name: str, text) -> str:
    """`text` checked and written the one way every parser reads the same:
    "1"/"0" for a switch (the parsers disagree on yes/no/on/off), a plain
    number, a sorted comma-separated id list. Raises Invalid."""
    value = parse(name, text)
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, frozenset):
        return ",".join(str(i) for i in sorted(value))
    if isinstance(value, float):
        return repr(value)
    return str(value)


def equal(name: str, a, b) -> bool:
    """Whether two texts are the same value. Compared after parsing, never
    as text: 0.50 equals 0.5, true equals 1, a block list is a set. Two
    texts that do not parse are equal only when they are the same text."""
    try:
        return parse(name, a) == parse(name, b)
    except Invalid:
        return a == b


def names(*, applies: str | None = None, scope: str | None = None) -> tuple[str, ...]:
    return tuple(s.name for s in SETTINGS
                 if (applies is None or s.applies == applies) and (scope is None or s.scope == scope))


# --- the managed settings ---------------------------------------------------
# In the order, groups and words of docs/admin-settings.md.

SETTINGS: tuple[Setting, ...] = (
    # Access
    Setting("BLOCKED_USER_IDS", ID_LIST, GLOBAL, LIVE, "Access", "Blocked users", "blockedUserIds",
            help="Discord user ids the bot ignores completely, in every server.",
            keep_on_invalid=True, hook=HOOK_BLOCKLIST),
    # Chat
    Setting("MSG_HISTORY_MODE", CHOICE, SERVER, LIVE, "Chat", "History mode", "history.mode",
            choices=("sliding", "anchored")),
    Setting("SHOW_THINKING", BOOL, SERVER, LIVE, "Chat", "Show the model's thinking", "showThinking"),
    # The brain
    Setting("BRAIN_MAX_TURNS", INT, SERVER, NEW_WORK, "The brain", "Model turns per call", "brain.maxTurns",
            min=1),
    # Workflows and their helpers
    Setting("WORKFLOW_MAX_COST", FLOAT, SERVER, NEW_WORK, "Workflows and their helpers",
            "Cost per workflow", "workflows.maxCost", min=0),
    # Schedules, rules and events
    Setting("AUTOMATIONS_TIMEZONE", TIMEZONE, SERVER, LIVE, "Schedules, rules and events", "Timezone",
            "automations.timezone"),
    # Voice
    Setting("VOICE_ENABLED", BOOL, SERVER, NEXT_CALL, "Voice", "Voice calls on", "voice.enabled",
            needs_chart=True, default="0"),
    # Capacity
    Setting("QUEUE_WORKERS", INT, GLOBAL, LIVE, "Capacity", "Queue workers", "queue.workers",
            min=1, hook=HOOK_QUEUE_WORKERS),
    Setting("QUEUE_MAX_SIZE", INT, GLOBAL, RESTART, "Capacity", "Messages waiting", "queue.maxSize", min=1),
    Setting("LLM_CHAT_RESERVED", INT, GLOBAL, LIVE, "Capacity", "LLM slots kept for chat", "llm.chatReserved",
            min=0, hook=HOOK_LANES),
)

MANAGED: dict[str, Setting] = {s.name: s for s in SETTINGS}

# Everything else core reads, and why the dashboard does not manage it
# (docs/admin-settings.md, "Kept in the chart").
CHART_ONLY: dict[str, str] = {
    "DASHBOARD_ENABLED": "the switch for all of this; the dashboard cannot turn itself on",
}
