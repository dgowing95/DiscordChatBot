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
HOOK_COMMANDS = "commands"

_TRUE, _FALSE = ("1", "true"), ("0", "false")
# At most 18 digits: int() itself refuses a number of thousands of digits with
# a plain ValueError, and no setting needs more.
_INT_RE = re.compile(r"^-?\d{1,18}$")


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
            raise Invalid(f"{_shown(part)} is not a Discord user id")
        ids.add(int(part))
    return frozenset(ids)


def _parse_timezone(text: str) -> str:
    # The exact IANA name only. ZoneInfo() alone also loads other capitals on
    # Windows and a few files that automation_policy.resolve_timezone refuses.
    from zoneinfo import available_timezones
    if text not in available_timezones():
        raise Invalid(f"{_shown(text)} is not an IANA timezone")
    return text


# No stored number is larger than this, whatever the setting: a typo of many
# digits must never reach arithmetic that overflows (a date, a timedelta) or a
# loop that runs that many times. Settings that count hours or days have a
# smaller maximum of their own.
MAX_NUMBER = 1_000_000_000


def _shown(text: str) -> str:
    """A refused value for a log line or a page, cut so it stays one line."""
    return repr(text if len(text) <= 60 else text[:60] + "...")


def _number(value) -> str:
    """A whole number in full ("1e+09 is above 1e+09" says nothing), anything
    else, and a huge one, the short way."""
    return str(int(value)) if abs(value) < 1e19 and value == int(value) else f"{value:g}"


def _in_bounds(setting: Setting, value):
    highest = MAX_NUMBER if setting.max is None else setting.max
    if setting.min is not None and value < setting.min:
        raise Invalid(f"{setting.name}: {_number(value)} is below {_number(setting.min)}")
    if value > highest:
        raise Invalid(f"{setting.name}: {_number(value)} is above {_number(highest)}")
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
        raise Invalid(f"{name}: {_shown(text)} is not 1/true or 0/false")
    if setting.kind == INT:
        if not _INT_RE.match(text):
            raise Invalid(f"{name}: {_shown(text)} is not a whole number")
        return _in_bounds(setting, int(text))
    if setting.kind == FLOAT:
        try:
            value = float(text)
        except ValueError:
            raise Invalid(f"{name}: {_shown(text)} is not a number") from None
        if not math.isfinite(value):
            raise Invalid(f"{name}: {_shown(text)} is not a number")
        return _in_bounds(setting, value)
    if setting.kind == CHOICE:
        low = text.lower()
        if low not in setting.choices:
            raise Invalid(f"{name}: {_shown(text)} is not one of {', '.join(setting.choices)}")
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
            help="Discord user ids the bot ignores completely, in every server.", keep_on_invalid=True,
            hook=HOOK_BLOCKLIST),
    # Safety
    Setting("CONTENT_GUARD_ENABLED", BOOL, GLOBAL, LIVE, "Safety", "Content guard on", "contentGuard.enabled",
            help="Checks web searches, links and picture requests; without a key it lets everything through."),
    # Chat
    Setting("MSG_HISTORY_LIMIT", INT, SERVER, LIVE, "Chat", "Messages in a prompt", "history.limit",
            help="How many channel messages the bot reads for a reply, the new one included.", min=1),
    Setting("MSG_HISTORY_MODE", CHOICE, SERVER, LIVE, "Chat", "History mode", "history.mode",
            help="Anchored keeps the start of the history fixed so the LLM server can reuse its cache.",
            choices=("sliding", "anchored")),
    Setting("MSG_HISTORY_REFRESH_MESSAGES", INT, SERVER, LIVE, "Chat", "Messages before the window moves",
            "history.refreshMessages",
            help="In anchored mode, how many new messages move the start of the history.", min=1),
    Setting("MSG_HISTORY_RESERVE_TOKENS", INT, GLOBAL, LIVE, "Chat", "Context kept free",
            "history.reserveTokens",
            help="Tokens kept for the system prompt, tools and answer; older history is dropped past it.",
            min=1),
    Setting("SHOW_THINKING", BOOL, SERVER, LIVE, "Chat", "Show the model's thinking", "showThinking",
            help="Sends the model's reasoning as spoiler-hidden follow-up messages."),
    Setting("DOUBLE_REPLY_CHANCE", FLOAT, SERVER, LIVE, "Chat", "Chance of a double reply",
            "doubleReply.chance", help="From 0 (never) to 1 (every time the bot is allowed to).", min=0,
            max=1),
    Setting("DOUBLE_REPLY_COOLDOWN_REPLIES", INT, GLOBAL, LIVE, "Chat", "Replies between double replies",
            "doubleReply.cooldownReplies", min=0),
    Setting("WHATS_NEW_ENABLED", BOOL, SERVER, LIVE, "Chat", "Post What's New", "whatsNew.enabled",
            help="Posts the new features once after an update; /whats_new works either way."),
    Setting("PERSONA_MAX_TURNS", INT, GLOBAL, LIVE, "Chat", "Model turns per reply", "persona.maxTurns",
            help="A reply that runs out of turns is still answered.", min=1),
    # The brain
    Setting("BRAIN_MAX_TURNS", INT, SERVER, NEW_WORK, "The brain", "Model turns per call", "brain.maxTurns",
            min=1),
    Setting("BRAIN_TIMEOUT", INT, SERVER, NEW_WORK, "The brain", "Seconds per call", "brain.timeout", min=1),
    Setting("BRAIN_REPEAT_LIMIT", INT, SERVER, NEW_WORK, "The brain", "Repeats before the loop guard",
            "brain.repeatLimit",
            help="The same step this many times warns the brain; a second time stops it.", min=2),
    Setting("BRAIN_ASK_TIMEOUT", INT, SERVER, LIVE, "The brain", "Seconds a question waits",
            "brain.askTimeout", help="How long the brain waits for the requester to answer it.", min=1),
    Setting("BRAIN_TRIM_KEEP_RECENT", INT, GLOBAL, NEW_WORK, "The brain", "Tool outputs kept whole",
            "brain.trimKeepRecent", help="In a long call, older tool outputs are shortened.", min=1),
    Setting("BRAIN_MAX_CONCURRENT", INT, GLOBAL, LIVE, "The brain", "Brain calls at once",
            "brain.maxConcurrent", min=1),
    Setting("BRAIN_QUEUE_WAIT", INT, GLOBAL, LIVE, "The brain", "Seconds a call waits for a slot",
            "brain.queueWait", help="After this the requester is told the bot is busy.", min=1),
    # Workflows and their helpers
    Setting("WORKFLOW_ENABLED", BOOL, SERVER, LIVE, "Workflows and their helpers", "Workflows on",
            "workflows.enabled",
            help="Big jobs that run in their own thread, started by the bot or with /task.",
            hook=HOOK_COMMANDS),
    Setting("WORKFLOW_ASK_TIMEOUT", INT, SERVER, NEW_WORK, "Workflows and their helpers",
            "Seconds a question waits", "workflows.askTimeout",
            help="How long a question in a workflow's thread waits for the requester.", min=1),
    Setting("WORKFLOW_PLAN_APPROVAL_SECONDS", INT, SERVER, NEW_WORK, "Workflows and their helpers",
            "Seconds a plan waits", "workflows.planApprovalSeconds",
            help="A plan not approved in this time is cancelled.", min=1),
    Setting("WORKFLOW_PLAN_REVISIONS", INT, SERVER, NEW_WORK, "Workflows and their helpers",
            "Changes a plan may get", "workflows.planRevisions", min=1),
    Setting("WORKFLOW_MAX_STEPS", INT, SERVER, NEW_WORK, "Workflows and their helpers", "Steps in a plan",
            "workflows.maxSteps", min=1),
    Setting("WORKFLOW_TIMEOUT", INT, SERVER, NEW_WORK, "Workflows and their helpers", "Seconds per workflow",
            "workflows.timeout", min=1),
    Setting("WORKFLOW_MAX_TURNS", INT, SERVER, NEW_WORK, "Workflows and their helpers",
            "Model turns per workflow", "workflows.maxTurns",
            help="Counts every agent of the workflow together.", min=1),
    Setting("WORKFLOW_MAX_TOKENS", INT, SERVER, NEW_WORK, "Workflows and their helpers",
            "Tokens per workflow", "workflows.maxTokens",
            help="Tokens in and out, every agent together; 0 is no limit.", min=0),
    Setting("WORKFLOW_MAX_COST", FLOAT, SERVER, NEW_WORK, "Workflows and their helpers", "Cost per workflow",
            "workflows.maxCost", help="Dollars as the provider reports them; 0 is no limit.", min=0),
    Setting("WORKFLOW_MAX_PER_GUILD", INT, SERVER, LIVE, "Workflows and their helpers",
            "Workflows at once per server", "workflows.maxPerGuild", min=1),
    Setting("SUBAGENT_MAX_TURNS", INT, SERVER, NEW_WORK, "Workflows and their helpers",
            "Model turns per helper", "subagents.maxTurns", min=1),
    Setting("SUBAGENT_MAX_OUTPUT_TOKENS", INT, SERVER, NEW_WORK, "Workflows and their helpers",
            "Output tokens per helper call", "subagents.maxOutputTokens",
            help="Thinking included; 0 is no limit.", min=0),
    Setting("SUBAGENT_MAX_CONCURRENT", INT, GLOBAL, NEW_WORK, "Workflows and their helpers",
            "Researchers at once", "subagents.maxConcurrent", min=1),
    # Schedules, rules and events
    Setting("AUTOMATIONS_ENABLED", BOOL, SERVER, LIVE, "Schedules, rules and events",
            "Schedules and rules on", "automations.enabled",
            help="Saved entries are kept while this is off.", hook=HOOK_COMMANDS),
    Setting("AUTOMATIONS_TIMEZONE", TIMEZONE, SERVER, LIVE, "Schedules, rules and events", "Timezone",
            "automations.timezone",
            help="An IANA name such as Europe/London, used for schedules, events and the time the bot is told."),
    Setting("SCHEDULE_MIN_INTERVAL_HOURS", INT, SERVER, LIVE, "Schedules, rules and events",
            "Hours between runs", "schedules.minIntervalHours",
            help="The shortest gap a repeating schedule may have.", min=1, max=8760),
    Setting("SCHEDULE_MAX_PER_GUILD", INT, SERVER, LIVE, "Schedules, rules and events",
            "Schedules per server", "schedules.maxPerGuild", help="0 blocks new ones.", min=0),
    Setting("RULE_MAX_PER_GUILD", INT, SERVER, LIVE, "Schedules, rules and events", "Rules per server",
            "rules.maxPerGuild", help="0 blocks new ones.", min=0),
    Setting("RULE_COOLDOWN_SECONDS", INT, SERVER, LIVE, "Schedules, rules and events",
            "Seconds before a rule fires again", "rules.cooldownSeconds", min=0),
    Setting("FOLLOWUP_MAX_PER_GUILD", INT, SERVER, LIVE, "Schedules, rules and events",
            "Follow-ups per server", "followups.maxPerGuild",
            help="Follow-ups waiting at once; 0 turns them off.", min=0),
    Setting("EVENTS_ENABLED", BOOL, SERVER, LIVE, "Schedules, rules and events", "Server events on",
            "events.enabled", help="Lets the bot create and change Discord events."),
    # Skills
    Setting("SKILLS_ENABLED", BOOL, SERVER, LIVE, "Skills", "Skills on", "skills.enabled",
            help="Saved notes on how a recurring job was done; they are kept while this is off.",
            hook=HOOK_COMMANDS),
    Setting("SKILLS_MAX_PER_GUILD", INT, SERVER, LIVE, "Skills", "Skills per server", "skills.maxPerGuild",
            min=0),
    Setting("SKILLS_INDEX_MAX", INT, SERVER, NEW_WORK, "Skills", "Skills named in a task", "skills.indexMax",
            help="The rest are found by searching.", min=1),
    Setting("SKILLS_MAX_VERSIONS", INT, GLOBAL, LIVE, "Skills", "Versions kept", "skills.maxVersions",
            help="Versions kept of each skill.", min=2),
    Setting("SKILLS_MAX_BYTES", INT, GLOBAL, LIVE, "Skills", "Size of one skill", "skills.maxBytes",
            help="Bytes, all its text together.", min=1024),
    Setting("SKILLS_MAX_BODY_CHARS", INT, GLOBAL, LIVE, "Skills", "Length of the steps",
            "skills.maxBodyChars", help="Characters.", min=200),
    Setting("SKILLS_MAX_FILES", INT, GLOBAL, LIVE, "Skills", "Files per skill", "skills.maxFiles", min=0),
    Setting("SKILLS_REFLECTION_ENABLED", BOOL, SERVER, LIVE, "Skills", "Review after a long job",
            "skills.reflection.enabled", help="After a long job the bot decides whether to save a skill."),
    Setting("SKILLS_REFLECTION_MIN_TOOL_CALLS", INT, GLOBAL, LIVE, "Skills", "Tool calls that earn a review",
            "skills.reflection.minToolCalls", min=1),
    Setting("SKILLS_CURATOR_ENABLED", BOOL, SERVER, LIVE, "Skills", "Daily tidy-up", "skills.curator.enabled",
            help="Merges, retires and describes saved skills."),
    Setting("SKILLS_CURATOR_INTERVAL_HOURS", INT, GLOBAL, LIVE, "Skills", "Hours between tidy-ups",
            "skills.curator.intervalHours", min=1, max=8760),
    Setting("SKILLS_CURATOR_MIN_SKILLS", INT, GLOBAL, LIVE, "Skills", "Skills needed for a tidy-up",
            "skills.curator.minSkills", min=2),
    Setting("SKILLS_RETIRE_DAYS", INT, GLOBAL, LIVE, "Skills", "Days unused before retiring",
            "skills.curator.retireDays", min=1, max=3650),
    # Pictures
    Setting("IMAGE_GEN_ENABLED", BOOL, SERVER, LIVE, "Pictures", "Pictures on", "diffusion.enabled",
            help="Lets the bot draw pictures, when the chart installed the image service.", needs_chart=True,
            default="1", hook=HOOK_COMMANDS),
    Setting("IMAGE_PROMPT_REWRITE_ENABLED", BOOL, GLOBAL, LIVE, "Pictures", "Rewrite the prompt",
            "diffusion.promptRewrite.enabled", help="Turns a request into a picture prompt before drawing."),
    Setting("IMAGE_REVIEW_ENABLED", BOOL, GLOBAL, LIVE, "Pictures", "Check each picture",
            "diffusion.review.enabled", help="A vision model looks at each picture before it is posted."),
    Setting("IMAGE_REVIEW_RETRIES", INT, GLOBAL, LIVE, "Pictures", "Extra attempts",
            "diffusion.review.retries",
            help="Tries again when something asked for is missing; 0 only checks.", min=0, max=2),
    # Voice
    Setting("VOICE_ENABLED", BOOL, SERVER, NEXT_CALL, "Voice", "Voice calls on", "voice.enabled",
            help="Who may start a call, when the chart installed voice.", needs_chart=True, default="0",
            hook=HOOK_COMMANDS),
    Setting("VOICE_IDLE_LEAVE_SECONDS", INT, GLOBAL, NEXT_CALL, "Voice", "Seconds alone before leaving",
            "voice.idleLeaveSeconds", min=1),
    Setting("VOICE_FOLLOWUP_SECONDS", FLOAT, GLOBAL, NEXT_CALL, "Voice", "Seconds after the wake phrase",
            "voice.followupSeconds",
            help="After the wake phrase alone, how long the next words count as the request.", min=0),
    Setting("VOICE_THINKING", BOOL, GLOBAL, NEXT_CALL, "Voice", "Think before speaking", "voice.thinking"),
    Setting("VOICE_HISTORY_LIMIT", INT, GLOBAL, NEXT_CALL, "Voice", "Clips in a call's prompt",
            "voice.historyLimit", min=1),
    Setting("VOICE_HISTORY_REFRESH", INT, GLOBAL, NEXT_CALL, "Voice", "Clips before the window moves",
            "voice.historyRefresh", min=1),
    Setting("VOICE_PREFILL_MIN_SECONDS", FLOAT, GLOBAL, NEXT_CALL, "Voice", "Seconds between prefills",
            "voice.prefillMinSeconds",
            help="The least time between two warm-ups of the model's cache during a call.", min=0),
    # Web search and links
    Setting("RESEARCH_BRIEF_ENABLED", BOOL, GLOBAL, LIVE, "Web search and links",
            "Write a brief for a search", "research.enabled", help="Off returns the plain search results."),
    Setting("RESEARCH_PAGES", INT, GLOBAL, LIVE, "Web search and links", "Results read in full",
            "research.pages", min=1, max=5),
    Setting("RESEARCH_PAGE_CHARS", INT, GLOBAL, LIVE, "Web search and links", "Characters of each result",
            "research.pageChars", help="Given to the brief.", min=1),
    Setting("RESEARCH_FETCH_TIMEOUT", FLOAT, GLOBAL, LIVE, "Web search and links", "Seconds for the pages",
            "research.fetchTimeout", min=1),
    Setting("WEB_FETCH_PART_CHARS", INT, GLOBAL, LIVE, "Web search and links",
            "Characters per part of a page", "webFetch.partChars", min=1),
    Setting("WEB_FETCH_MAX_CHARS", INT, GLOBAL, LIVE, "Web search and links", "Characters kept per page",
            "webFetch.maxChars", min=1),
    Setting("WEB_FETCH_MAX_BYTES", INT, GLOBAL, LIVE, "Web search and links", "Bytes downloaded per page",
            "webFetch.maxBytes", min=1),
    Setting("WEB_FETCH_TIMEOUT", FLOAT, GLOBAL, LIVE, "Web search and links", "Seconds per page",
            "webFetch.timeout", min=1),
    Setting("WEB_CACHE_TTL_SECONDS", INT, GLOBAL, LIVE, "Web search and links", "Seconds a page stays cached",
            "webFetch.cacheTtlSeconds", min=1),
    Setting("WEB_CACHE_VIDEO_TTL_SECONDS", INT, GLOBAL, LIVE, "Web search and links",
            "Seconds a transcript stays cached", "webFetch.videoCacheTtlSeconds", min=1),
    Setting("WEB_CACHE_FAILURE_TTL_SECONDS", INT, GLOBAL, LIVE, "Web search and links",
            "Seconds a failure stays cached", "webFetch.failureCacheTtlSeconds", min=1),
    Setting("BROWSER_MIN_CHARS", INT, GLOBAL, LIVE, "Web search and links",
            "Text below which the browser is used", "webFetch.browserMinChars",
            help="A page with fewer characters is loaded again in the browser.", min=1),
    # Capacity
    Setting("QUEUE_WORKERS", INT, GLOBAL, LIVE, "Capacity", "Queue workers", "queue.workers",
            help="Messages answered at the same time.", min=1, max=100, hook=HOOK_QUEUE_WORKERS),
    Setting("QUEUE_MAX_SIZE", INT, GLOBAL, RESTART, "Capacity", "Messages waiting", "queue.maxSize",
            help="When the queue is full, a mention gets a short busy reply.", min=1),
    Setting("LLM_CHAT_RESERVED", INT, GLOBAL, LIVE, "Capacity", "LLM slots kept for chat", "llm.chatReserved",
            help="Slots on a self-hosted LLM server that only chat replies may use.", min=0, hook=HOOK_LANES),
    Setting("WORKSPACE_IDLE_SECONDS", INT, GLOBAL, RESTART, "Capacity",
            "Seconds idle before a workspace stops", "brain.workspace.idleSeconds", min=1),
    Setting("WORKSPACE_SNAPSHOT_INTERVAL_SECONDS", INT, GLOBAL, RESTART, "Capacity",
            "Seconds between workspace saves", "brain.workspace.snapshotIntervalSeconds",
            help="0 saves only when a workspace stops.", min=0),
    Setting("WORKSPACE_MAX_WARM", INT, GLOBAL, RESTART, "Capacity", "Workspaces running at once",
            "brain.workspace.maxWarm", min=1),
    Setting("WORKSPACE_JOB_RETENTION_HOURS", INT, GLOBAL, LIVE, "Capacity", "Hours a job folder is kept",
            "brain.workspace.jobRetentionHours", min=1, max=87600),
    Setting("WORKSPACE_PREWARM", BOOL, GLOBAL, LIVE, "Capacity", "Start a workspace early",
            "brain.workspace.prewarm",
            help="Starts a server's workspace as soon as the bot is about to answer there."),
    Setting("WORKSPACE_INPUT_MAX_BYTES", INT, GLOBAL, LIVE, "Capacity", "Bytes of chat files per task",
            "brain.workspace.inputMaxBytes", min=1),
)

MANAGED: dict[str, Setting] = {s.name: s for s in SETTINGS}

# Everything else core reads, and why the dashboard does not manage it
# (docs/admin-settings.md, "Kept in the chart").
_SECRET = "a secret: it belongs in a Secret, and a dashboard that holds no keys cannot leak them"
_CONNECTION = "a connection: a change usually needs matching pods, keys and a restart"
_MODEL = "a model or host: a change usually needs matching pods, keys and a restart"
_CALLS = "how a model is called: it belongs with the model it tunes"
_HOST = "protects the host: a stolen dashboard session must not lift it"
_GUARD = "tunes the content guard's endpoint; only the on/off switch is managed"
_PODS = "also read by another container at its start, and both must agree"
_KUBERNETES = "describes the deployment, not the bot's behaviour"
_PLATFORM = "set by the platform"
_DEV = "for development and debugging only"

CHART_ONLY: dict[str, str] = {
    # Credentials
    "DISCORD_TOKEN": _SECRET,
    "LLM_API_KEY": _SECRET,
    "PERSONA_LLM_API_KEY": _SECRET,
    "BRAIN_LLM_API_KEY": _SECRET,
    "SUBAGENT_LLM_API_KEY": _SECRET,
    "RESEARCH_LLM_API_KEY": _SECRET,
    "IMAGE_PROMPT_LLM_API_KEY": _SECRET,
    "IMAGE_REVIEW_LLM_API_KEY": _SECRET,
    "CONTENT_GUARD_API_KEY": _SECRET,
    # Connections and models
    "REDIS_HOST": _CONNECTION,
    "REDIS_PASSWORD": "a secret needed to reach Redis at all, so it cannot be stored there",
    "LLM_MODEL": _MODEL,
    "LLM_HOST": _MODEL,
    "LLM_SLOTS": _CONNECTION,
    "PERSONA_MODEL": _MODEL,
    "PERSONA_LLM_HOST": _MODEL,
    "BRAIN_MODEL": _MODEL,
    "BRAIN_LLM_HOST": _MODEL,
    "SUBAGENT_MODEL": _MODEL,
    "SUBAGENT_LLM_HOST": _MODEL,
    "RESEARCH_MODEL": _MODEL,
    "RESEARCH_LLM_HOST": _MODEL,
    "IMAGE_PROMPT_MODEL": _MODEL,
    "IMAGE_PROMPT_LLM_HOST": _MODEL,
    "IMAGE_REVIEW_MODEL": _MODEL,
    "IMAGE_REVIEW_LLM_HOST": _MODEL,
    "DIFFUSION_URL": _CONNECTION,
    "BROWSER_URL": _CONNECTION,
    "SPEECH_URL": _CONNECTION,
    "VOICE_BRIDGE_URL": _CONNECTION,
    # How the models are called
    "PERSONA_REASONING_EFFORT": _CALLS,
    "PERSONA_CALL_TIMEOUT_SECONDS": _CALLS,
    "BRAIN_REASONING_EFFORT": _CALLS,
    "BRAIN_CALL_TIMEOUT_SECONDS": _CALLS,
    "SUBAGENT_REASONING_EFFORT": _CALLS,
    "SUBAGENT_RESEARCHER_REASONING_EFFORT": _CALLS,
    "SUBAGENT_CALL_TIMEOUT_SECONDS": _CALLS,
    "RESEARCH_TIMEOUT": _CALLS,
    "IMAGE_PROMPT_TIMEOUT": _CALLS,
    "IMAGE_REVIEW_TIMEOUT": _CALLS,
    # Protection of the host
    "WORKSPACE_IMAGE": _HOST,
    "WORKSPACE_MEMORY_LIMIT": _HOST,
    "WORKSPACE_CPU_LIMIT": _HOST,
    "WORKSPACE_PIDS_LIMIT": _HOST,
    "WORKSPACE_SNAPSHOT_MAX_BYTES": _HOST,
    "WORKSPACE_SNAPSHOT_TTL_SECONDS": _HOST,
    # Tied to the pod
    "WORKSPACE_SNAPSHOT_TIMEOUT_SECONDS": "the chart derives the pod's shutdown grace period from it",
    # The content guard's connection
    "CONTENT_GUARD_BASE_URL": _CONNECTION,
    "CONTENT_GUARD_MODEL": _GUARD,
    "CONTENT_GUARD_MAX_RETRIES": _GUARD,
    "CONTENT_GUARD_RETRY_BACKOFF": _GUARD,
    "CONTENT_GUARD_CACHE_TTL_SECONDS": _GUARD,
    "CONTENT_GUARD_DEBUG": _GUARD,
    # Other pods
    "VOICE_DEFAULT_VOICE": _PODS,
    "BROWSER_TIMEOUT": _PODS,
    "BROWSER_SETTLE_SECONDS": _PODS,
    # Kubernetes
    "METRICS_PORT": _KUBERNETES,
    "DASHBOARD_ENABLED": "the switch for all of this; the dashboard cannot turn itself on",
    # No chart key
    "LOG_LEVEL": _PLATFORM,
    "LLM_EXTRA_HEADERS": _PLATFORM,
    "IMAGE_GEN_TIMEOUT": _PLATFORM,
    "APP_VERSION": _PLATFORM,
    "WORKSPACE_INSTANCE": _PLATFORM,
    "VOICE_BRIDGE_TOKEN": "a secret for local compose only; the chart leaves it unset",
    "VOICE_DEBUG": _DEV,
    "VOICE_DEV_INJECT": _DEV,
    "WORKFLOW_DEV_INJECT": _DEV,
}
