"""The Audit log page (docs/admin-plan.md, section 12): who did what, when and
from where, newest first, and apart from it the refused sign-ins. It only reads:
no page edits or clears the log.

**Never all of it at once.** The stream is read backwards a batch at a time from
the last entry the page before looked at (`before`), and one request looks at
no more than SCAN_MAX entries. A filter that matches little then gives a page
with "Look further back", which carries the position on.

Entry ids are Redis's clock and `at` is the dashboard's, so the date filter is
on `at`; the ids are only used to skip ahead, with a day to spare.

Everything read from Redis is untrusted: cut to a length, shown as plain text,
and a wrong shape or a key of the wrong type is said, never an error page. The
filters come from the address and are checked; one that makes no sense is left
out and said so.
"""
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request

from classes import admin_protocol

from dashboard import auth, published, redis_store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views import overview

router = APIRouter()

SHOWN = 50
BATCH = 200
SCAN_MAX = 1000
REFUSED_SHOWN = 50
TEXT_SHOWN = 500
WHO_MAX = 100
_MARGIN = timedelta(days=1)

_CURSOR_RE = re.compile(r"([0-9]{1,20})-([0-9]{1,20})")
_ID_PART_MAX = 2 ** 64 - 1
_ACTION_RE = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_GUILD_RE = re.compile(r"[1-9][0-9]{16,19}")
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# Suggestions for the Action box, which takes any action: a part before a dot
# ("settings") matches all of its actions.
ACTIONS = ("sign-in", "sign-out", "settings", "chat.save", "blocked", "requests",
           "brain.cancel", "workflow.cancel", "schedule", "workspace.reset", "skills", "memories")


def _day(text: str) -> date | None:
    if not _DATE_RE.fullmatch(text):
        return None
    try:
        found = date.fromisoformat(text)
    except ValueError:
        return None
    return found if 2000 <= found.year <= 2999 else None


class _Filters:
    def __init__(self, params):
        self.problems = []
        self.who = params.get("who", "").strip()[:WHO_MAX]
        self.action = self._checked(params, "action", _ACTION_RE, "action")
        self.server = self._checked(params, "server", _GUILD_RE, "server")
        self.since = self._date(params, "from", "first day")
        self.until = self._date(params, "to", "last day")
        if self.since and self.until and self.since > self.until:
            self.problems.append("The first day is after the last day, so no entry can match.")

    def _checked(self, params, name: str, pattern, word: str) -> str:
        value = params.get(name, "").strip()
        if value and not pattern.fullmatch(value):
            self.problems.append(f"That {word} was not understood, so it is not filtered on.")
            return ""
        return value

    def _date(self, params, name: str, word: str) -> date | None:
        value = params.get(name, "").strip()
        found = _day(value)
        if value and found is None:
            self.problems.append(f"The {word} is not a date, so it is not filtered on.")
        return found

    def query(self) -> dict:
        values = {"who": self.who, "action": self.action, "server": self.server,
                  "from": self.since.isoformat() if self.since else "",
                  "to": self.until.isoformat() if self.until else ""}
        return {name: value for name, value in values.items() if value}

    def matches(self, entry: dict) -> bool:
        if self.who and self.who != entry.get("by") \
                and self.who.casefold() not in str(entry.get("name", "")).casefold():
            return False
        action = str(entry.get("action", ""))
        if self.action and action != self.action and not action.startswith(self.action + "."):
            return False
        if self.server and entry.get("guild") != self.server:
            return False
        if self.since or self.until:
            try:
                day = datetime.fromtimestamp(float(entry.get("at")), timezone.utc).date()
            except (TypeError, ValueError, OverflowError, OSError):
                return False
            if (self.since and day < self.since) or (self.until and day > self.until):
                return False
        return True


def _is_position(text: str) -> bool:
    """Whether Redis takes `text` as an entry to read on from: two 64-bit
    numbers, and not 0-0, before which there is nothing to ask for."""
    match = _CURSOR_RE.fullmatch(text)
    if match is None:
        return False
    parts = [int(part) for part in match.groups()]
    return any(parts) and max(parts) <= _ID_PART_MAX


def _may_see(user: User, entry: dict) -> bool:
    """An entry about one server asks `can` about that server."""
    guild = entry.get("guild")
    return not guild or auth.can(user, "audit.read", guild)


def _ms(day: date) -> int:
    return max(0, int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000))


async def _scan(user: User, filters: _Filters, before: str) -> dict | None:
    """{"entries", "next" (the cursor to go on from, or ""), "gave_up"}, or
    None when the log cannot be read (another type of key, or not text)."""
    key = redis_store.key(admin_protocol.AUDIT)
    newest, oldest = "+", "-"
    if filters.since:
        oldest = str(_ms(filters.since - _MARGIN))
    if filters.until:
        newest = str(_ms(filters.until + _MARGIN + timedelta(days=1)))
    if before:
        newest = f"({before}"
    found, scanned, last, ended = [], 0, "", False
    while len(found) < SHOWN and scanned < SCAN_MAX and not ended:
        count = min(BATCH, SCAN_MAX - scanned)
        batch = await redis_store.get_entries(key, newest, oldest, count)
        if batch is None:
            return None
        ended = len(batch) < count
        for index, (entry_id, entry) in enumerate(batch):
            scanned += 1
            last = entry_id
            if filters.matches(entry) and _may_see(user, entry):
                found.append(entry)
                if len(found) == SHOWN:
                    ended = ended and index == len(batch) - 1
                    break
        newest = f"({last}"
    if not ended and last:
        rest = await redis_store.get_entries(key, f"({last}", oldest, 1)
        ended = rest is not None and not rest
    return {"entries": found, "next": "" if ended else last,
            "gave_up": not ended and len(found) < SHOWN}


def _cut(value) -> str:
    text = str(value)
    return text if len(text) <= TEXT_SHOWN else text[:TEXT_SHOWN] + "..."


def _row(entry: dict, servers: dict) -> dict:
    try:
        what = overview._what(entry)
    except Exception:  # a hand-made entry must not break the page
        what = _cut(f"{entry.get('action', '')} {entry.get('target', '')}".strip())
    guild = str(entry.get("guild", ""))
    return {
        **overview._when(entry.get("at")),
        "who": _cut(entry.get("name") or entry.get("by") or "Unknown"),
        "by": _cut(entry.get("by", "")),
        "what": what,
        "server": _cut(servers.get(guild, {}).get("name", guild)) if guild else "",
        "ip": _cut(entry.get("ip", "")),
        "details": [(label, _cut(entry[field])) for field, label in
                    (("action", "Action"), ("target", "Target"), ("old", "Old value"),
                     ("new", "New value"), ("detail", "Note")) if entry.get(field)],
    }


async def _refused() -> dict:
    stored = await redis_store.get_list(redis_store.key(admin_protocol.REFUSED),
                                        admin_protocol.REFUSED_MAX)
    if stored is None:
        return {"rows": [], "more": 0, "unread": True}
    rows = []
    for text in stored:
        entry = admin_protocol.load(text)
        if entry is not None:
            rows.append({**overview._when(entry.get("at")), "name": _cut(entry.get("name", "")),
                         "id": _cut(entry.get("id", "")), "ip": _cut(entry.get("ip", ""))})
    return {"rows": rows[:REFUSED_SHOWN], "more": max(0, len(rows) - REFUSED_SHOWN), "unread": False}


@router.get("/audit")
async def audit_log(request: Request, user: User = Depends(require("audit.read"))):
    params = request.query_params
    filters = _Filters(params)
    if filters.server and not auth.can(user, "audit.read", filters.server):
        raise HTTPException(403)
    before = params.get("before", "")
    if before and not _is_position(before):
        filters.problems.append("That position in the log was not understood, so this is the newest.")
        before = ""
    servers = await published.servers()
    scan = await _scan(user, filters, before)
    rows = [_row(entry, servers) for entry in scan["entries"]] if scan else []
    options = sorted(((guild_id, server["name"]) for guild_id, server in servers.items()
                      if _GUILD_RE.fullmatch(guild_id)), key=lambda item: item[1].casefold())
    if filters.server and filters.server not in servers:
        options.append((filters.server, filters.server))
    query = filters.query()
    return render(
        request, "audit.html", title="Audit log", rows=rows, unread=scan is None,
        filtered=bool(query), filters=query, problems=filters.problems, actions=ACTIONS,
        servers=options, before=before, gave_up=bool(scan and scan["gave_up"]), scanned=SCAN_MAX,
        older=("/audit?" + urlencode({**query, "before": scan["next"]})) if scan and scan["next"] else "",
        newest="/audit" + ("?" + urlencode(query) if query else ""),
        refused=None if before else await _refused())
