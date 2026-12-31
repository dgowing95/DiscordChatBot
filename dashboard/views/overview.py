"""The Overview page (docs/admin-plan.md, 6.3): the bot's state, what needs
attention, the running work, the next schedules and what changed lately. It
changes nothing.

**Nothing old is shown as live.** Core's state expires 30 seconds after core
stops writing it, so the numbers, and the servers' list that outlives it, are
only drawn while that key is there.

Everything read from Redis is untrusted: a wrong shape is skipped, never an
error page, and all of it reaches the template as plain text.
"""
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from redis.exceptions import ResponseError

from classes import admin_protocol, config_manager, feature_requests, settings_registry as registry

from dashboard import auth, chat_store, config, published, redis_store, settings_store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.published import number as _number
from dashboard.views import running, schedules
from dashboard.views.requests_page import open_requests

router = APIRouter()

SERVERS_SHOWN = 10
CHANGES_SHOWN = 10
UPCOMING_SHOWN = 5
VALUE_SHOWN = 60
REASON_SHOWN = 200


# --- small helpers -----------------------------------------------------------------
def _cut(value, length: int = VALUE_SHOWN) -> str:
    text = str(value)
    return text if len(text) <= length else text[:length] + "..."


def _count(number: int, word: str) -> str:
    return f"{number} {word}{'' if number == 1 else 's'}"


def _ago(seconds: float) -> str:
    if seconds < 60:
        return "just now"
    for size, word in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            return f"{_count(int(seconds // size), word)} ago"


def _when(at) -> dict:
    """{"ago", "full"} for a stored unix time, both "" when it is not one."""
    try:
        at = float(at)
        full = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        return {"ago": _ago(redis_store.now() - at), "full": full}
    except (TypeError, ValueError, OverflowError, OSError):
        return {"ago": "", "full": ""}


def _label(name: str) -> str:
    setting = registry.get(name)
    return setting.label if setting else str(name)


# --- what core published -----------------------------------------------------------
def _tiles(core: dict) -> list:
    """(value, label) for each number core reports in a shape we know."""
    tiles = []

    def add(value, label, of=None):
        if _number(value) is None:
            return
        text = str(_number(value))
        if _number(of) is not None:
            text += f" of {_number(of)}"
        # `used` and `of` draw the bar under a "2 of 10"; no bar without a capacity.
        tiles.append({"value": text, "label": label, "used": _number(value), "of": _number(of) or 0})

    queue = core.get("queue") if isinstance(core.get("queue"), dict) else {}
    brain = core.get("brain") if isinstance(core.get("brain"), dict) else {}
    add(core.get("guild_count"), "Servers")
    add(queue.get("waiting"), "Messages waiting", queue.get("size"))
    add(queue.get("workers"), "Queue workers")
    add(brain.get("in_use"), "Brain calls running", brain.get("limit"))
    lanes = core.get("lanes") if isinstance(core.get("lanes"), list) else []
    for lane in lanes:
        if not isinstance(lane, dict):
            continue
        label = f"LLM slots in use on {_cut(lane.get('host', ''), 100)}"
        reserved = _number(lane.get("chat_reserved"))
        if reserved is not None:
            label += f" ({reserved} kept for chat)"
        add(lane.get("in_use"), label, lane.get("slots"))
    return tiles


# --- warnings ----------------------------------------------------------------------
def _warning(key: str, text: str, *, level: str = "warn", items=(), href: str = "", link: str = "") -> dict:
    return {"key": key, "text": text, "level": level, "items": list(items), "href": href, "link": link}


def _server_href(guild: str, name: str) -> str:
    """The server's row for a value of its own, "" when there is none."""
    setting = registry.get(name)
    if setting is None or setting.scope != registry.SERVER or not re.fullmatch(r"[1-9][0-9]{16,19}", guild):
        return ""
    return f"/servers/{guild}#{name}"


def _invalid_values(core: dict | None, rows: list, servers: dict) -> list:
    """What core refused, and what the registry refuses now. The same value is
    in both once core has loaded it, so each (server, name) is listed once."""
    found = {}
    reported = core.get("invalid") if core else None
    for entry in reported if isinstance(reported, list) else []:
        if isinstance(entry, dict):
            guild = None if entry.get("guild") is None else str(entry["guild"])
            found[(guild, str(entry.get("name", "")))] = str(entry.get("reason", ""))
    for row in rows:
        if row.invalid:
            found.setdefault((None, row.setting.name), row.invalid)
    items = []
    for (guild, name), reason in found.items():
        label = _label(name)
        if guild is not None:
            server = servers.get(guild, {}).get("name", guild)
            label += f" in {server}"
        text = f"{label}: {_cut(reason.removeprefix(f'{name}: '), REASON_SHOWN)}"
        href = _server_href(guild, name) if guild is not None else "/blocked" if name == "BLOCKED_USER_IDS" else f"/settings#{name}" if registry.get(name) else "/settings"
        items.append({"text": text, "href": href})
    return items


def _warnings(core: dict | None, stored, rows: list, servers: dict) -> list:
    warnings = []
    # Also what a new install is told: nothing is stored until the bot starts.
    locked = settings_store.locked_reason(stored)
    if locked:
        warnings.append(_warning("locked", locked, level="error"))

    pending = core.get("restart_pending") if core else None
    if isinstance(pending, dict) and pending:
        one = len(pending) == 1
        warnings.append(_warning(
            "restart",
            f"{_count(len(pending), 'setting')} {'is' if one else 'are'} saved but "
            f"{'needs' if one else 'need'} a restart to apply.",
            items=[{"text": _label(name), "href": ""} for name in pending],
            href="/settings?filter=restart", link="Show what is waiting"))

    changed = [row.setting.label for row in rows if row.chart_changed]
    if changed:
        warnings.append(_warning(
            "chart",
            f"The chart's value changed for {_count(len(changed), 'setting')} since "
            f"{'it was' if len(changed) == 1 else 'they were'} set here.",
            items=[{"text": label, "href": ""} for label in changed],
            href="/settings?filter=chart", link="Compare the values"))

    invalid = _invalid_values(core, rows, servers)
    if invalid:
        warnings.append(_warning(
            "invalid",
            f"{_count(len(invalid), 'saved value')} {'is' if len(invalid) == 1 else 'are'} refused, "
            "so the bot does not use what is stored.",
            level="error", items=invalid))

    if settings_store.guard_off(stored):
        warnings.append(_warning(
            "guard", "The content guard is off: web searches, links and picture requests are not checked.",
            href="/settings#CONTENT_GUARD_ENABLED", link="Change it in Global settings"))

    if not config.current().redis_has_password:
        warnings.append(_warning(
            "password", "Redis has no password. Anyone who can reach it can change settings. "
                        "Set redis.password in the chart."))
    return warnings


async def _request_warning() -> list:
    try:
        waiting = len(await open_requests())
    except ResponseError:
        return [_warning("requests", "The feature requests cannot be read.", href="/requests",
                         link="Look at Requests")]
    if not waiting:
        return []
    return [_warning("requests", f"{_count(waiting, 'feature request')} "
                                 f"{'is' if waiting == 1 else 'are'} waiting for an answer.",
                     level="info", href="/requests", link="Answer on Requests")]


# --- recent changes ----------------------------------------------------------------
def _value(name: str, text: str) -> str:
    setting = registry.get(name)
    if setting is not None and setting.kind == registry.BOOL:
        text = {"1": "on", "0": "off"}.get(text, text)
    return _cut(text) if text else "(empty)"


def _block_list(old: str, new: str) -> str:
    """Who joined or left the block list: two long lists cut short read the
    same. No ids when they cannot be told: with no old value the list started
    from the chart's, and a value cut to fit the log may end in half an id."""
    if not old or max(len(old), len(new)) >= admin_protocol.AUDIT_VALUE_MAX:
        return ""
    try:
        before, after = registry.parse_id_list(old), registry.parse_id_list(new)
    except registry.Invalid:
        return ""
    parts = [f"{word} {_cut(', '.join(map(str, sorted(ids))))}"
             for word, ids in (("added", after - before), ("removed", before - after)) if ids]
    return "; ".join(parts)


# A press of Cancel on Running work, by what it came to (views/running.py).
_CANCEL_WORDS = {
    "stopped": "stopped {}",
    "posting": "tried to stop {}, which was already posting its files",
    "finished": "tried to stop {} that had already finished",
    "workflow": "tried to stop {} that had already handed its job to a workflow",
    "no answer": "tried to stop {}; the bot did not answer",
    "failed": "tried to stop {}; the bot could not",
    "not sent": "tried to stop {} while the bot was not reporting",
    "unknown": "pressed Cancel on {}; the answer could not be read, so it may have been stopped",
}


_SCHEDULE_WORDS = {"schedule.pause": "paused", "schedule.resume": "resumed", "schedule.delete": "deleted"}
_SKILL_WORDS = {"skills.delete": "deleted", "skills.restore": "restored", "skills.revert": "reverted"}
# A press of Reset on a server's Workspace tab (views/workspace_page.py).
_RESET_WORDS = {
    "now": "reset the workspace",
    "later": "reset the workspace, which waits until it is free",
    "started": "started a reset of the workspace",
    "unknown server": "tried to reset the workspace; the bot is not in that server",
    "starting": "tried to reset the workspace while the bot was still starting",
    "no answer": "tried to reset the workspace; the bot did not answer, so it may have been reset",
    "failed": "tried to reset the workspace; the bot could not",
    "not sent": "tried to reset the workspace while the bot was not reporting",
    "unknown": "pressed Reset on the workspace; the answer could not be read, so it may have been reset",
}


def _what(entry: dict) -> str:
    """One audit entry in plain words. Unknown actions keep their own name."""
    action, target = str(entry.get("action", "")), str(entry.get("target", ""))
    old, new = str(entry.get("old", "")), str(entry.get("new", ""))
    label = _cut(_label(target))
    change = f"from {_value(target, old)} to {_value(target, new)}" if old else f"to {_value(target, new)}"
    user = _cut(target.removeprefix("blocked:"))
    if action == "sign-in":
        return "signed in"
    if action == "sign-out":
        return "signed out"
    if action in _SCHEDULE_WORDS:
        kind = entry.get("detail")
        work = f"a {kind if kind in ('schedule', 'follow-up', 'rule') else 'schedule'} ({_cut(target)})"
        if new == "unknown":
            return f"tried to {action.removeprefix('schedule.')} {work}; it could not be confirmed"
        return f"{_SCHEDULE_WORDS[action]} {work}"
    if action in ("brain.cancel", "workflow.cancel"):
        work = "a brain call" if action == "brain.cancel" else "a workflow"
        return _CANCEL_WORDS.get(new, "tried to stop {}").format(work)
    if action == "workspace.reset":
        return _RESET_WORDS.get(new, "tried to reset the workspace")
    if target == "BLOCKED_USER_IDS" and action in ("settings.save", "settings.use_chart",
                                                   "settings.apply_chart", "settings.import"):
        difference = _block_list(old, new)
        return f"changed the block list: {difference}" if difference else "changed the block list"
    if action == "settings.save":
        return f"changed {label} {change}"
    if action in ("settings.use_chart", "settings.apply_chart"):
        how = ("put back the chart's value of" if action == "settings.use_chart"
               else "applied the chart's new value of")
        # No new value: the chart does not set it, so the stored one was removed.
        return f"{how} {label}: {change}" if new else f"removed the stored value of {label}"
    if action == "settings.keep_mine":
        return f"kept the saved value of {label}, though the chart changed"
    if action == "settings.import":
        return f"imported {label}: {change}"
    if action == "settings.note":
        return f"{'changed' if new else 'removed'} the note on {label}"
    if action in _SKILL_WORDS:
        how = f" ({_cut(entry['detail'])})" if entry.get("detail") else ""
        unsure = "; it is not known whether it was done" if new == "unknown" else ""
        return f"{_SKILL_WORDS[action]} skill {_cut(target)}{how}{unsure}"
    if action == "memories.read":
        return f"looked at the memories of user {user}"
    if action in ("memories.delete", "memories.delete_all"):
        what = "one memory" if action == "memories.delete" else "all memories"
        unsure = "; it is not known whether it was done" if new == "unknown" else ""
        count = f" ({_cut(entry['detail'])})" if action == "memories.delete_all" and entry.get("detail") else ""
        return f"deleted {what} of user {user}{count}{unsure}"
    if action == "settings.override":
        return f"gave a server its own {label}: {change}"
    if action == "settings.use_global":
        return f"put {label} back to the global value"
    if action == "chat.save":
        field = chat_store.BY_NAME.get(target)
        what = field.label.lower() if field else _cut(target)
        if new and field and field.kind == "switch":     # stored as "True" or "False"
            new = "on" if config_manager.switch_is_on(new) else "off"
        return f"changed the {what}: " + (f"to {_cut(new)}" if new else "back to the default")
    if action in ("requests.approve", "requests.refuse"):
        feature = feature_requests.FEATURES.get(target)
        verb = "approved" if action == "requests.approve" else "refused"
        return f"{verb} the request for {feature.label if feature else _cut(target)}"
    note = f" ({_cut(entry['detail'])})" if entry.get("detail") else ""
    if action == "blocked.add":
        return f"blocked user {user}{note}"
    if action == "blocked.remove":
        return f"unblocked user {user}"
    if action == "blocked.note":
        return f"changed the note on blocked user {user}"
    return f"{_cut(action)} {_cut(target)}".strip()


async def _changes(servers: dict) -> list | None:
    """The newest changes in plain words, or None when the record cannot be read."""
    entries = await redis_store.get_entries(redis_store.key(admin_protocol.AUDIT), "+", "-",
                                            CHANGES_SHOWN)
    if entries is None:
        return None
    changes = []
    for _, entry in entries:
        what = _what(entry)
        guild = entry.get("guild", "")
        if guild:
            what += f" in {_cut(servers.get(guild, {}).get('name', guild))}"
        changes.append({**_when(entry.get("at")), "who": _cut(entry.get("name") or entry.get("by") or "Unknown"),
                        "what": what})
    return changes


# --- the page ----------------------------------------------------------------------
async def _overview(request: Request, user: User) -> dict:
    core = await redis_store.get_json(redis_store.key(admin_protocol.CORE))
    stored = await settings_store.read()
    servers = await published.servers()
    never = core is None and not stored.globals and not stored.chart
    listed = sorted(servers.values(), key=lambda server: server["name"].casefold())
    live = None
    if core is not None:
        started = _when(core.get("started"))
        heard = _number(core.get("at"))
        see_runs = auth.can(user, "runs.read")
        runs = await published.runs() if see_runs else []
        live = {
            "version": _cut(core.get("version") or "dev"),
            "started": started,
            "heard": None if heard is None else max(0, int(redis_store.now() - heard)),
            "tiles": _tiles(core),
            "see_runs": see_runs,
            "running": running.summary(runs or []),
            "runs_unread": runs is None,
            "servers": listed[:SERVERS_SHOWN],
            "more": max(0, len(listed) - SERVERS_SHOWN),
        }
    # The top bar's words for a silent bot, so the two never differ.
    bot = getattr(request.state, "bot", None) or {}
    upcoming = None
    if auth.can(user, "schedules.read"):
        upcoming = await schedules.soonest(UPCOMING_SHOWN, waiting=False, shared=stored, names=servers)
    return {
        "live": live,
        "upcoming": upcoming,
        "never": never,
        "silent": bot.get("text") or "The bot has not reported in. Changes are saved and apply when it is back.",
        "warnings": _warnings(core, stored, settings_store.rows(stored), servers) + await _request_warning(),
        "changes": await _changes(servers),
    }


@router.get("/")
async def overview(request: Request, user: User = Depends(require("overview.read"))):
    return render(request, "overview.html", title="Overview", **await _overview(request, user))


@router.get("/overview/live")
async def overview_live(request: Request, user: User = Depends(require("overview.read", poll=True))):
    return render(request, "partials/overview_live.html", **await _overview(request, user))
