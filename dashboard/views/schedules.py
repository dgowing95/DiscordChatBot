"""The Schedules pages (docs/admin-plan.md, sections 6.3 and 10): the soonest
runs across every server, and a server's schedules, follow-ups and rules with
Pause, Resume and Delete.

**No editing.** An automatic run acts as the entry's last editor, so a text
changed here would run in that member's name. A change from here goes through
`AutomationStore.update(admin_edit=...)`, which keeps the editor and notes the
operator apart.

**This process has no settings of its own**, so a server's switch and limits
are resolved here (settings_store.resolved) and passed to the store. When they
cannot be read, nothing is resumed.

**A press carries the revision its row was drawn with**: an entry changed since
is left alone and shown as it is now.

An entry's text is what a member of the server wrote: it is shown cut, and
never put in the audit log. Everything read from Redis is untrusted: a record
of a wrong shape is counted as unreadable, never an error page.
"""
import dataclasses
import json
import logging
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from redis.exceptions import ResponseError

from classes import admin_protocol, automation_policy, automation_store, runtime_settings
from classes.automation_store import AutomationError, AutomationStore, StaleError

from dashboard import audit, auth, published, redis_store, settings_store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views import servers
from dashboard.views.blocked import fresh_name

router = APIRouter()
log = logging.getLogger("dashboard.schedules")

SOONEST = 100    # the Schedules page
PER_KIND = 100   # a server's tab: this many schedules, and this many rules
TEXT_MAX = 300
SHORT_MAX = 100

# A member of the `due` set, "<server id>:<entry id>".
_DUE_RE = re.compile(r"([1-9][0-9]{16,19}):([0-9a-f]{10})")
_IDENT_RE = re.compile(r"[0-9a-f]{10}")
_REVISION_RE = re.compile(r"[0-9]{1,12}")

# status -> (word, the badge's colour)
STATUSES = {
    "enabled": ("On", "done"),
    "paused": ("Paused", "over"),
    "suspended": ("Suspended", "headsup"),
    "completed": ("Finished", "over"),
    "failed": ("Failed", "failed"),
}

# verb -> (the status it sets, the notice)
VERBS = {
    "pause": ("paused", "Paused. A run that had already started may still finish."),
    "resume": ("enabled", "Resumed."),
    "delete": ("deleted", "Deleted. A run that had already started may still finish."),
}

CONFLICT = "Someone changed this entry meanwhile. Nothing was done; it is shown as it is now."
GONE = "That entry is no longer there. Nothing was done."
UNREADABLE = "This entry could not be read, so nothing was changed."
NO_LIMITS = "This server's limits cannot be read just now, so nothing was resumed."
UNKNOWN = "The change could not be confirmed. Look at the entry to see what it is now."
NOT_READ = "The settings could not be read, so it is not known whether this runs"

# Why the bot suspended an entry (automation_runner), and whether Resume helps.
# None for the advice: only a member can help (_take_over).
_NO_HELP = "Resuming from here will not help: it is suspended again at its next run."
_SUSPENDED = {
    automation_policy.EDITOR_GONE:
        ("The member who last changed it has left the server.", None),
    automation_policy.EDITOR_NO_ACCESS:
        ("The member who last changed it can no longer use this channel.", None),
    automation_policy.CANNOT_RUN:
        ("It cannot run as the member it belongs to.", None),
    # What a member who has left gives when the bot had to ask Discord for them.
    automation_policy.EDITOR_OR_CHANNEL_GONE:
        ("Its channel is gone, or the member who last changed it has left.", None),
    automation_policy.CHANNEL_HIDDEN:
        ("The bot can no longer see its channel.",
         "Resuming helps only once the bot can see the channel again."),
    automation_policy.BOT_CANNOT_SEND:
        ("The bot can no longer send in its channel.",
         "Resuming helps only once the bot may send there again."),
}


def _take_over(row: dict) -> str:
    """How a member makes a suspended entry theirs, which is what a resume or
    an edit in Discord does (automation_commands). A suspended one-off's time
    has passed, so it cannot simply be resumed, and a follow-up cannot be
    edited."""
    timing = row.get("timing")
    if row["kind"] == "schedule" and isinstance(timing, dict) and timing.get("type") == "once":
        if row.get("followup"):
            return "Its time has passed and a follow-up cannot be changed, so it can only be deleted."
        return ("A member of the server can take it over in Discord by giving it a new time with "
                "/schedule edit and then resuming it.")
    command = "/rule" if row["kind"] == "rule" else "/schedule"
    return (f"If its channel is still there, a member of the server can take it over with {command} "
            "resume in Discord, which makes them its editor. An edit there does too, but it still "
            "has to be resumed.")


def _cut(value, length: int = TEXT_MAX) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= length else text[:length] + "..."


def _number(value) -> float | None:
    return float(value) if type(value) in (int, float) and abs(value) < 10 ** 11 else None


def _at(timestamp, zone_name="UTC") -> str:
    """A time in a schedule's own timezone, in UTC for one that is not a zone."""
    try:
        zone = ZoneInfo(str(zone_name))
    except Exception:
        zone, zone_name = timezone.utc, "UTC"
    try:
        return f"{datetime.fromtimestamp(timestamp, zone):%a %d %b %Y %H:%M} {zone_name}"
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _stamp(text, zone_name) -> str:
    """A stored ISO time, "" when it is not one."""
    try:
        return _at(datetime.fromisoformat(text).timestamp(), zone_name)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def parse(raw) -> dict | None:
    """One stored record, or None for one that cannot be shown. JSON can spell
    half a surrogate pair, which a page cannot send: it becomes "?", so that
    the entry is still listed and can be deleted."""
    try:
        text = json.dumps(json.loads(raw), ensure_ascii=False).encode("utf-8", "replace").decode()
    except (TypeError, ValueError, RecursionError):
        return None
    row = admin_protocol.load(text)
    if (row is None or row.get("kind") not in ("schedule", "rule")
            or row.get("status") not in (*STATUSES, "deleted") or type(row.get("revision")) is not int):
        return None
    return row


def _kind(row: dict) -> str:
    if row["kind"] == "rule":
        return "Rule"
    return "Follow-up" if row.get("followup") else "Schedule"


def _timing(row: dict) -> str:
    if row["kind"] == "rule":
        mode = "anywhere in the text" if row.get("match_mode") == "substring" else "whole words"
        return f"When a message says \"{_cut(row.get('pattern'), 200)}\" ({mode})"
    timing = row.get("timing")
    if not isinstance(timing, dict):
        return ""
    return _cut(automation_policy.timing_text(timing, _cut(row.get("timezone"), 64)), 200)


# --- the server's settings -------------------------------------------------------
async def _stored(guild_ids, shared: settings_store.Stored | None = None) -> settings_store.Stored:
    """The global settings (`shared`, when the caller has read them) and these
    servers' own values, in one more round trip."""
    stored = shared or await settings_store.read()
    ids = sorted({int(guild_id) for guild_id in guild_ids})
    results = []
    if ids:
        async with redis_store.redis().pipeline(transaction=False) as pipe:
            for guild_id in ids:
                pipe.hgetall(runtime_settings.guild_key(redis_store.instance(), guild_id))
            results = await pipe.execute(raise_on_error=False)
    found = dict(zip(ids, results))
    return dataclasses.replace(
        stored, guilds={guild: values for guild, values in found.items() if isinstance(values, dict)},
        unreadable=frozenset(guild for guild, values in found.items() if not isinstance(values, dict)))


def _resolved(stored: settings_store.Stored, guild_id: int | None = None):
    """settings_store.resolved with this server's values only: it checks every
    server it is given, each time."""
    own = (stored.guilds or {}).get(guild_id)
    return settings_store.resolved(
        dataclasses.replace(stored, guilds={} if own is None else {guild_id: own}), guild_id)


def _on(env) -> bool:
    return settings_store.switch_on("AUTOMATIONS_ENABLED", env.get("AUTOMATIONS_ENABLED"))


def off_reasons(stored: settings_store.Stored, guild_ids) -> dict:
    """Server id -> why schedules and rules do not run there: empty while they
    do, NOT_READ when that cannot be told. The global switch is resolved once,
    and a server only when it has values of its own."""
    locked = bool(settings_store.locked_reason(stored))
    shared = _on(_resolved(stored))
    reasons = {}
    for guild_id in set(guild_ids):
        number = int(guild_id)
        if locked or number in stored.unreadable:
            reasons[guild_id] = NOT_READ
            continue
        on = _on(_resolved(stored, number)) if (stored.guilds or {}).get(number) else shared
        reasons[guild_id] = ("" if on else
                             "Schedules and rules are switched off for this server" if shared else
                             "Schedules and rules are switched off for the whole bot")
    return reasons


def limits(stored: settings_store.Stored, guild_id: int) -> dict | None:
    """What core would check a change in this server against, or None when
    that cannot be known."""
    if settings_store.locked_reason(stored) or guild_id in stored.unreadable:
        return None
    try:
        return automation_policy.settings(_resolved(stored, guild_id))
    except ValueError:
        return None


# --- the soonest runs -------------------------------------------------------------
async def soonest(count: int, *, waiting: bool = True, shared: settings_store.Stored | None = None,
                  names: dict | None = None) -> dict:
    """The next `count` runs across every server, from the `due` set: {"rows",
    "more", "unread", "hidden"}. Only enabled schedules are in it.
    `waiting=False` leaves out those of switched-off servers, looking at up to
    SOONEST entries for `count` others; `hidden` then says some were.
    `shared` (settings) and `names` (published.servers()) are for a caller
    that has read them already."""
    client = redis_store.redis()
    looked = count if waiting else max(count, SOONEST)
    due = automation_store._due()
    try:
        members = await client.zrange(due, 0, looked - 1, withscores=True)
        total = await client.zcard(due)
    except ResponseError:
        return {"rows": [], "more": 0, "unread": True, "hidden": False}
    wanted = [(match[1], match[2], score) for member, score in members
              if (match := _DUE_RE.fullmatch(member))]
    records = await client.mget(
        [automation_store._key(guild, ident) for guild, ident, _ in wanted]) if wanted else []
    found = [(guild, ident, score, row) for (guild, ident, score), raw in zip(wanted, records)
             if (row := parse(raw)) is not None and row["status"] == "enabled"]
    guilds = [guild for guild, *_ in found]
    off = off_reasons(await _stored(guilds, shared), guilds)
    if names is None:
        names = await published.servers()
    channels = await published.channel_names((guild, str(row.get("channel_id"))) for guild, _, _, row in found)
    now = redis_store.now()
    rows = []
    for guild, ident, score, row in found:
        channel = str(row.get("channel_id"))
        rows.append({
            "id": ident, "guild": guild, "kind": _kind(row),
            "server": names.get(guild, {}).get("name") or guild,
            "channel": channels.get((guild, channel)) or _cut(channel, 25),
            "when": _at(score, row.get("timezone")),
            "action": _cut(row.get("action"), SHORT_MAX),
            "due": score <= now,
            "waiting": "" if off[guild] == NOT_READ else off[guild],
            "unsure": off[guild] == NOT_READ,
        })
    shown = rows if waiting else [row for row in rows if not row["waiting"]]
    return {"rows": shown[:count], "more": max(0, total - len(members)), "unread": False,
            "hidden": len(shown) < len(rows)}


# --- one server's entries ----------------------------------------------------------
async def _entries(guild_id: str) -> dict:
    """{"rows": records, "unreadable": count, "more": count, "unread": bool}."""
    client = redis_store.redis()
    rows, unreadable, more = [], 0, 0
    for kind in ("schedule", "rule"):
        index = automation_store._index(guild_id, kind)
        try:
            ids = await client.zrange(index, 0, PER_KIND - 1)
            more += max(0, await client.zcard(index) - len(ids))
        except ResponseError:
            return {"rows": [], "unreadable": 0, "more": 0, "unread": True}
        ids = [ident for ident in ids if _IDENT_RE.fullmatch(ident)]
        records = await client.mget([automation_store._key(guild_id, i) for i in ids]) if ids else []
        for ident, raw in zip(ids, records):
            row = parse(raw)
            if row is None:
                unreadable += raw is not None
            elif row["status"] != "deleted":
                rows.append({**row, "id": ident})
    return {"rows": rows, "unreadable": unreadable, "more": more, "unread": False}


def _view(row: dict, guild_id: str, channels: dict, names: dict, waiting: str) -> dict:
    """One record as the page shows it."""
    word, colour = STATUSES[row["status"]]
    zone = _cut(row.get("timezone") or "UTC", 64)

    def person(user_id) -> str:
        user_id = _cut(user_id, 25)
        return fresh_name(names.get(user_id))[:published.NAME_MAX] or user_id

    last = row.get("last_result") if isinstance(row.get("last_result"), dict) else None
    detail = last.get("detail") if last else None
    admin = row.get("admin_edit") if isinstance(row.get("admin_edit"), dict) else None
    channel = str(row.get("channel_id"))
    scheduled = row["kind"] == "schedule" and row["status"] == "enabled"
    next_run = _number(row.get("next_run")) if scheduled else None
    why = None
    if row["status"] == "suspended":
        # Only the last result says why, and only when it is the suspension's.
        known = _SUSPENDED.get(detail) if isinstance(detail, str) else None
        if known is None:
            known = (_cut(detail) or "The bot did not record why.",
                     "Resuming helps only if this has been put right.")
        why = {"reason": known[0], "advice": known[1] or f"{_NO_HELP} {_take_over(row)}"}
    return {
        "id": row["id"], "kind": _kind(row), "status": word, "colour": colour,
        "revision": row["revision"],
        "action": _cut(row.get("action")),
        "timing": _timing(row),
        "channel": channels.get((guild_id, channel)) or _cut(channel, 25),
        "next": _at(next_run, zone) if next_run is not None else "",
        "due": next_run is not None and next_run <= redis_store.now(),
        "waiting": waiting if row["status"] == "enabled" else "",
        "last": None if last is None else {
            "status": _cut(last.get("status"), 30).replace("_", " "), "detail": _cut(detail),
            "at": _stamp(last.get("at"), zone)},
        "creator": person(row.get("creator_id")), "editor": person(row.get("editor_id")),
        "edited": _stamp(row.get("updated_at"), zone),
        "admin": None if admin is None else {
            "name": _cut(admin.get("name") or admin.get("by"), published.NAME_MAX),
            "at": _stamp(admin.get("at"), zone)},
        "why": why,
        "pause": row["status"] == "enabled",
        "resume": row["status"] in ("paused", "suspended"),
    }


async def _context(user: User, guild_id: str) -> dict:
    entries = await _entries(guild_id)
    stored = await _stored([guild_id])
    reason = off_reasons(stored, [guild_id])[guild_id]
    waiting = "" if reason == NOT_READ else reason
    names = await redis_store.get_hash(redis_store.key(admin_protocol.USERS)) or {}
    channels = await published.channel_names((guild_id, str(row.get("channel_id"))) for row in entries["rows"])
    views = [_view(row, guild_id, channels, names, waiting) for row in entries["rows"]]
    groups = [("Schedules", "schedules", [v for v in views if v["kind"] == "Schedule"]),
              ("Follow-ups", "follow-ups", [v for v in views if v["kind"] == "Follow-up"]),
              ("Rules", "rules", [v for v in views if v["kind"] == "Rule"])]
    return {"groups": groups, "off": waiting, "unsure": reason == NOT_READ, "unread": entries["unread"],
            "unreadable": entries["unreadable"], "more": entries["more"],
            "can_write": auth.can(user, "schedules.write", guild_id)}


async def _page(request: Request, user: User, guild_id: str, *, status_code: int = 200,
                notice: str = "", level: str = "info"):
    return render(request, "server_schedules.html", status_code=status_code, title="Schedules and rules",
                  server=await servers._server(guild_id), notice=notice, level=level,
                  **await _context(user, guild_id))


@router.get("/schedules")
async def schedules(request: Request, user: User = Depends(require("schedules.read"))):
    return render(request, "schedules.html", title="Schedules", **await soonest(SOONEST))


@router.get("/servers/{guild_id}/schedules")
async def server_schedules(guild_id: str, request: Request, done: str = "",
                           user: User = Depends(require("schedules.read", guild=True))):
    servers._guild_id(guild_id)
    return await _page(request, user, guild_id, notice=VERBS[done][1] if done in VERBS else "")


# --- pause, resume, delete ----------------------------------------------------------
def _refused(exc: Exception) -> str:
    """The store's refusal in the dashboard's words."""
    if str(exc) == "One-off time must be in the future":
        return ("Its time has passed, so it cannot be resumed. Delete it, or a member can change its time "
                "in Discord.")
    return f"{_cut(exc)}. Nothing was changed."


async def _press(request: Request, user: User, guild_id: str, ident: str, verb: str,
                 revision: str) -> tuple[int, str]:
    """(the answer's status, the notice)."""
    if not _REVISION_RE.fullmatch(revision):
        return 422, "Reload the page and try again."
    try:
        row = parse(await redis_store.redis().get(automation_store._key(guild_id, ident)))
    except ResponseError:
        row = None
    if row is None or row["status"] == "deleted":
        return 409, GONE
    if row["revision"] != int(revision):
        return 409, CONFLICT
    status = VERBS[verb][0]
    resolved = None
    if status == "enabled":
        resolved = limits(await _stored([guild_id]), int(guild_id))
        if resolved is None:
            return 422, NO_LIMITS
    new, answer = status, (200, VERBS[verb][1])
    try:
        await AutomationStore(redis_store.redis()).update(
            guild_id, ident, None, int(revision), status=status, limits=resolved,
            admin_edit={"by": user.id, "name": user.name})
    except StaleError:
        return 409, CONFLICT
    except json.JSONDecodeError:
        return 422, UNREADABLE
    except (AutomationError, ValueError) as exc:
        return 422, _refused(exc)
    except (KeyError, TypeError, AttributeError, ArithmeticError, RecursionError, ResponseError):
        log.warning("schedule %s in %s could not be read", ident, guild_id, exc_info=True)
        return 422, UNREADABLE
    except Exception:
        # It may have been written: the press is still recorded.
        log.exception("could not %s schedule %s in %s", verb, ident, guild_id)
        # 500, not 503: htmx swaps it (base.html), so the notice is seen.
        new, answer = "unknown", (500, UNKNOWN)
    try:
        await audit.record(request, f"schedule.{verb}", target=ident, guild=guild_id,
                           old=row["status"], new=new, detail=_kind(row).lower())
    except Exception:
        # record() writes its log line first, so the change is on record there.
        log.exception("could not add schedule.%s %s to the audit log", verb, ident)
    return answer


@router.post("/servers/{guild_id}/schedules/{ident}/{verb}")
async def change(guild_id: str, ident: str, verb: str, request: Request,
                 user: User = Depends(require("schedules.write", guild=True))):
    servers._guild_id(guild_id)
    if verb not in VERBS or not _IDENT_RE.fullmatch(ident):
        raise HTTPException(404)
    form = await request.form()
    revision = form.get("revision")
    status, notice = await _press(request, user, guild_id, ident, verb,
                                  revision if isinstance(revision, str) else "")
    level = "info" if status == 200 else "warn" if status == 409 else "error"
    if request.headers.get("hx-request"):
        return render(request, "partials/schedules_body.html", status_code=status, server={"id": guild_id},
                      notice=notice, level=level, **await _context(user, guild_id))
    if status == 200:
        return RedirectResponse(f"/servers/{guild_id}/schedules?done={verb}", status_code=303)
    return await _page(request, user, guild_id, status_code=status, notice=notice, level=level)
