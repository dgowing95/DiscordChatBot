"""What core and the dashboard say to each other through Redis
(docs/admin-plan.md, sections 7, 8 and 12). Pure: both sides import it, so a
key or a field name is written once.

The dashboard never talks to core directly. Core publishes what only it
knows (its state, the servers' and users' names), the dashboard adds a
command to a stream for what only core can do, and core answers with a
result key. Everything is under `dcb:admin:v1:<instance>:`, where
`<instance>` is WORKSPACE_INSTANCE, as for the settings: two bots on one
Redis never read each other's.

Core writes none of this, and reads no command, while the dashboard is off.
"""
import json
import math
import re
import time
import uuid

# --- keys ---------------------------------------------------------------------
CORE = "core"            # string, JSON: core's state. Expires, so a dead core shows.
GUILDS = "guilds"        # hash: server id -> JSON {name, icon, members}
USERS = "users"          # hash: user id -> JSON {name, at}
RUNS = "runs"            # hash: run id -> JSON, one running brain call or workflow (run_entry)
WORKSPACES = "workspaces"  # hash: server id -> JSON, its workspace now (workspace_entry)
COMMANDS = "commands"    # stream: what the dashboard asks core to do
AUDIT = "audit"          # stream: who did what (the dashboard writes it)
REFUSED = "refused"      # list: refused sign-ins, apart from the audit log
REQUESTS = "requests"    # hash: "<server id>:<feature>" -> a feature request (feature_requests.py)



def channels_part(guild_id) -> str:
    """The key part of one server's hash: channel id -> name."""
    return f"guild:{guild_id}:channels"


CORE_INTERVAL_SECONDS = 10    # core writes its state this often
CORE_TTL_SECONDS = 30         # and it expires after this: three missed writes
COMMAND_MAX_AGE_SECONDS = 15  # an older command is dropped, never carried out late
# How long core gives one command. The dashboard waits for the two together, so
# that "did not answer" means the command can no longer run.
HANDLER_TIMEOUT_SECONDS = 10
RESULT_TTL_SECONDS = 300
COMMANDS_MAXLEN = 1000
AUDIT_MAXLEN = 10000
REFUSED_MAX = 200
USER_NAME_TTL_SECONDS = 86400  # a name older than this is asked for again


def key(instance: str, part: str) -> str:
    return f"dcb:admin:v1:{instance}:{part}"


def result_key(instance: str, command_id: str) -> str:
    return key(instance, f"result:{command_id}")


def session_key(instance: str, digest: str) -> str:
    """`digest` is the SHA-256 of the cookie's value: reading Redis gives
    nobody a session they can use."""
    return key(instance, f"session:{digest}")


def state_key(instance: str, state: str) -> str:
    return key(instance, f"state:{state}")


def rate_key(instance: str, kind: str, who: str) -> str:
    return key(instance, f"rate:{kind}:{who}")


# --- commands -------------------------------------------------------------------
# [0-9] and fullmatch: \d takes other scripts' digits, and $ a trailing newline.
_ID_RE = re.compile(r"[1-9][0-9]{4,24}")
_COMMAND_ID_RE = re.compile(r"[0-9a-f]{32}")


def is_command_id(text) -> bool:
    """Whether `text` can name a result key: it goes into a Redis key, so it
    is never taken from a stream entry unchecked."""
    return isinstance(text, str) and bool(_COMMAND_ID_RE.fullmatch(text))


# A brain call's id is classes/brain_runs.py's (32 hex), a workflow's is
# classes/workflows.start_workflow's (10).
_WORKFLOW_ID_RE = re.compile(r"[0-9a-f]{10}")


def _run_arg(args: dict, pattern, what: str) -> dict:
    run = args.get("run")
    if not isinstance(run, str) or not pattern.fullmatch(run):
        raise ValueError(f"run is not a {what} id")
    return {"run": run}


def _brain_cancel(args: dict) -> dict:
    return _run_arg(args, _COMMAND_ID_RE, "brain call")


def _workflow_cancel(args: dict) -> dict:
    return _run_arg(args, _WORKFLOW_ID_RE, "workflow")


def _workspace_reset(args: dict) -> dict:
    guild = args.get("guild")
    if not isinstance(guild, str) or not _ID_RE.fullmatch(guild):
        raise ValueError("guild is not a server id")
    return {"guild": guild}


def _user_lookup(args: dict) -> dict:
    user_id = str(args.get("user_id", ""))
    if not _ID_RE.fullmatch(user_id):
        raise ValueError("user_id is not a Discord user id")
    return {"user_id": user_id}


# What brain.cancel and workflow.cancel answer with, as data["outcome"]:
#   stopped   it was running or waiting and is being stopped
#   posting   the call is posting its files, so it was left to finish
#   finished  there is no such run
#   workflow  the brain call had handed its job to a workflow, which runs on
#             and has its own row; nothing was stopped (brain.cancel only)
CANCEL_OUTCOMES = ("stopped", "posting", "finished", "workflow")


# What workspace.reset answers with, as data["outcome"]:
#   now      the workspace was reset
#   later    calls are using it, so it resets when the last one ends
#   started  the reset is running and was taking longer than a command may
#   unknown server   the bot is not in that server; nothing was reset
#   starting the bot does not know its servers yet; nothing was reset
RESET_OUTCOMES = ("now", "later", "started", "unknown server", "starting")


# The fixed list. Core refuses any other type, and arguments that do not pass
# the type's check. A later phase adds its commands here.
COMMANDS_ALLOWED = {
    "user.lookup": _user_lookup,
    "brain.cancel": _brain_cancel,
    "workflow.cancel": _workflow_cancel,
    "workspace.reset": _workspace_reset,
}


def validate(kind: str, args) -> dict:
    """The checked arguments of a command. Raises ValueError for an unknown
    type or bad arguments; both sides call it, core because the dashboard is
    not trusted with more than the list."""
    check = COMMANDS_ALLOWED.get(kind)
    if check is None:
        raise ValueError(f"unknown command {kind!r}"[:80])
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    return check(args)


def _asker(by) -> str:
    """Who asked: a Discord user id, or "" for nobody. Core logs it, so it is
    never text of any length."""
    by = str(by)
    if by and not _ID_RE.fullmatch(by):
        raise ValueError("by is not a Discord user id")
    return by


def command_fields(kind: str, args: dict, by: str, *, now: float | None = None) -> dict:
    """The stream entry for a command. Its `id` names the result key."""
    return {
        "id": uuid.uuid4().hex,
        "type": kind,
        "args": json.dumps(validate(kind, args)),
        "by": _asker(by),
        "at": repr(time.time() if now is None else now),
    }


def parse_command(fields: dict, *, now: float | None = None) -> tuple[str, str, dict, str] | None:
    """(id, type, checked args, by) of a stream entry, or None for one too old
    to carry out: a cancel sent while core was down must not hit something
    else after it is back. Raises ValueError for one that does not validate."""
    command_id = fields.get("id", "")
    if not is_command_id(command_id):
        raise ValueError("no command id")
    try:
        at = float(fields.get("at", ""))
    except (TypeError, ValueError):
        raise ValueError("no time") from None
    age = (time.time() if now is None else now) - at
    # A time that is not a number, or well in the future, would never grow
    # old: it is refused, not waited on. (A few seconds ahead is clock drift.)
    if not math.isfinite(at) or age < -COMMAND_MAX_AGE_SECONDS:
        raise ValueError("no time")
    if age > COMMAND_MAX_AGE_SECONDS:
        return None
    try:
        args = json.loads(fields.get("args") or "{}")
    except (ValueError, RecursionError):
        raise ValueError("arguments are not JSON") from None
    kind = str(fields.get("type", ""))
    return command_id, kind, validate(kind, args), _asker(fields.get("by", ""))


def result(ok: bool, text: str, data: dict | None = None) -> str:
    return json.dumps({"ok": bool(ok), "text": text, "data": data or {}})


# --- what core publishes -----------------------------------------------------------
def guild_entry(name: str, icon: str | None, members: int | None) -> str:
    return json.dumps({"name": name, "icon": icon or "", "members": members or 0})


def user_entry(name: str, *, now: float | None = None) -> str:
    return json.dumps({"name": name, "at": time.time() if now is None else now})


# --- running work ------------------------------------------------------------------
RUN_KINDS = ("chat", "automatic", "voice", "workflow")
# Plain words; a brain call's are brain_runs', a workflow's workflow_policy's,
# and "asking" is both's.
RUN_STATES = ("waiting_slot", "loading_files", "waiting_workspace", "running", "asking", "posting",
              "planning", "awaiting_approval", "verifying", "done", "partial", "failed", "cancelled",
              "interrupted")
RUN_TEXT_MAX = {"request": 200, "status": 200}


def _text_id(value) -> str:
    return "" if value is None else str(value)


def run_entry(*, id: str, kind: str, guild, channel, user, request: str, started: float, state: str,
              status: str = "", turns: int = 0, tokens: int = 0) -> str:
    """One field of the `runs` hash. Ids are text ("" for none), as
    everywhere between the two processes. `request` is not always a person's
    words: a brain call's is written by the model (the persona's `request` to
    ask_brain), a workflow's is the brain's text or what was typed to /task.
    `status` can be model or search text."""
    return json.dumps({
        "id": id, "kind": kind, "guild": _text_id(guild), "channel": _text_id(channel),
        "user": _text_id(user), "request": str(request)[:RUN_TEXT_MAX["request"]],
        "started": started, "state": state, "status": str(status)[:RUN_TEXT_MAX["status"]],
        "turns": turns, "tokens": tokens,
    })


def parse_run(text) -> dict | None:
    """A `runs` field for the dashboard, or None for anything of the wrong
    shape, a kind that does not fit its id's shape included: the id decides
    which command cancels it. Long text is cut."""
    entry = load(text)
    if entry is None:
        return None
    run_id = entry.get("id")
    if not isinstance(run_id, str):
        return None
    workflow = bool(_WORKFLOW_ID_RE.fullmatch(run_id))
    if not (workflow or _COMMAND_ID_RE.fullmatch(run_id)):
        return None
    if entry.get("kind") not in RUN_KINDS or entry.get("state") not in RUN_STATES:
        return None
    if (entry["kind"] == "workflow") != workflow:
        return None
    out = {"id": run_id, "kind": entry["kind"], "state": entry["state"]}
    for name in ("guild", "channel", "user"):
        value = entry.get(name)
        if not isinstance(value, str) or (value and not (value.isascii() and value.isdigit()
                                                         and len(value) <= 25)):
            return None
        out[name] = value
    for name, limit in RUN_TEXT_MAX.items():
        value = entry.get(name)
        if not isinstance(value, str):
            return None
        out[name] = value[:limit]
    started = entry.get("started")
    if not isinstance(started, (int, float)) or isinstance(started, bool) or not math.isfinite(started):
        return None
    out["started"] = started
    for name in ("turns", "tokens"):
        value = entry.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None
        out[name] = value
    return out


def _whole_number(text: str) -> int:
    # Nothing either side stores is this long, and one of hundreds of digits
    # raises OverflowError wherever it is treated as a float.
    if len(text) > 20:
        raise ValueError("a number too long to be real")
    return int(text)


def load(text, default=None):
    """One stored JSON object, or `default` when it is missing or not JSON:
    what is in Redis is never trusted to parse, or to be text a page can send
    (JSON can spell half a surrogate pair, which UTF-8 cannot)."""
    if not text:
        return default
    try:
        value = json.loads(text, parse_int=_whole_number)
        json.dumps(value, ensure_ascii=False).encode()
    except (ValueError, RecursionError):  # the second: nested thousands deep
        return default
    return value if isinstance(value, dict) else default


# --- workspaces ----------------------------------------------------------------------
def workspace_entry(running: bool, calls: int, reset_waiting: bool) -> str:
    """One field of the `workspaces` hash. A server with none of the three has
    no field."""
    return json.dumps({"running": bool(running), "calls": calls, "reset_waiting": bool(reset_waiting)})


def parse_workspace(text) -> dict | None:
    """A `workspaces` field for the dashboard, or None for the wrong shape."""
    entry = load(text)
    if entry is None:
        return None
    calls = entry.get("calls")
    if not isinstance(calls, int) or isinstance(calls, bool) or calls < 0:
        return None
    if not all(isinstance(entry.get(name), bool) for name in ("running", "reset_waiting")):
        return None
    return {"running": entry["running"], "calls": calls, "reset_waiting": entry["reset_waiting"]}


# --- the audit log -------------------------------------------------------------------
AUDIT_FIELDS = ("at", "by", "name", "ip", "action", "guild", "target", "old", "new", "detail")
AUDIT_VALUE_MAX = 2000   # one field of one entry; a long block list is cut, not dropped


def audit_fields(*, by: str, name: str, ip: str, action: str, guild: str = "", target: str = "",
                 old: str = "", new: str = "", detail: str = "", now: float | None = None) -> dict:
    entry = {"at": repr(time.time() if now is None else now), "by": by, "name": name, "ip": ip,
             "action": action, "guild": guild, "target": target, "old": old, "new": new, "detail": detail}
    return {field: str(value)[:AUDIT_VALUE_MAX] for field, value in entry.items()}
