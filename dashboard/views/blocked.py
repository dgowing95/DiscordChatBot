"""The Blocked users page (docs/admin-plan.md, 6.3): the block list with each
id's name and a note, adding and removing.

The list is one setting, BLOCKED_USER_IDS, so it is read and saved through
dashboard.settings_store like every other. Two things make it special:

- A bad stored value never unblocks anyone (plan 4.4). When the list cannot be
  read, nothing here changes it: any edit would have to guess what it held.
  The same while the stored settings are locked (settings_store.locked_reason).
- A change adds or removes one id, and only to the list the page showed. A
  form carries a digest of the stored text, not the text: one copy of the list
  per row made the page grow with the square of the list.

Each thing an operator does here writes one audit entry, `blocked.*`, in place
of the store's own.

Names are only for show. They are asked of core (`user.lookup`) when the
`users` hash has none, at most once a minute per id however many tabs ask. The
plan audits every command, but a lookup only reads a name for display, so it
is not audited.
"""
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from classes import admin_protocol, settings_registry

from dashboard import audit, commands, config, redis_store, settings_store
from dashboard.app import render
from dashboard.auth import User, require

router = APIRouter()

NAME = "BLOCKED_USER_IDS"
NOTE_MAX = 300
# A note is where "who and when" are kept, and an empty one is deleted.
NO_REASON = "No reason given"
AUTO_LOOKUPS = 25               # a long list must not flood the command stream
LOOKUP_EVERY_SECONDS = 60
NO_SUCH_USER = "No such user"   # core's answer

NOTHING_STORED_DIGEST = "none"  # no digest of a text can be this

# What the marker of a lookup holds, for the other tabs that ask meanwhile.
PENDING, UNKNOWN, UNAVAILABLE = "pending", "unknown", "unavailable"


# --- the list -------------------------------------------------------------------
def _one_id(text: str) -> str:
    """The id in `text`, checked as the registry does. Raises Invalid."""
    # parse_id_list alone takes nothing at all, and two ids, as a valid list.
    if len(text.replace(",", " ").split()) != 1:
        raise settings_registry.Invalid("Enter one Discord user id.")
    try:
        [user_id] = settings_registry.parse_id_list(text)
    except settings_registry.Invalid as exc:
        raise settings_registry.Invalid(f"{exc}. An id is 5 to 25 digits.") from None
    return str(user_id)


def _path_id(user_id: str) -> str:
    try:
        if _one_id(user_id) == user_id:
            return user_id
    except settings_registry.Invalid:
        pass
    raise HTTPException(404)


@dataclass(frozen=True)
class Outcome:
    done: bool = False          # this request made the change
    error: str = ""             # why it could not be made
    status: int = 200


UNREADABLE = Outcome(error="The stored list cannot be read, so it was not changed.", status=409)


CHANGED = Outcome(error="Someone else changed the list just now. Check it and try again.", status=409)


def _digest(text: str | None) -> str:
    """Stands for the stored text in a form. None = nothing stored."""
    return NOTHING_STORED_DIGEST if text is None else hashlib.sha256(text.encode()).hexdigest()


def _locked(reason: str) -> Outcome:
    return Outcome(error=reason, status=409)


async def _change(request: Request, user_id: str, *, add: bool, drawn: str | None,
                  entry: dict) -> Outcome:
    """Adds or removes one id. `drawn` is the digest the form carried. The new
    list is built from the very text the save is compared with, so a change
    made between the read and the write is a conflict too."""
    wanted = int(user_id)
    stored = await settings_store.read()
    if reason := settings_store.locked_reason(stored):
        return _locked(reason)
    current = settings_store.block_ids(settings_store.block_list_text(stored))
    if current is None:
        return UNREADABLE
    expected = stored.globals.get(NAME)
    if drawn != _digest(expected):
        return CHANGED
    if (wanted in current) == add:
        return Outcome()
    new = current | {wanted} if add else current - {wanted}
    saved = await settings_store.save(request, NAME, ",".join(str(i) for i in sorted(new)),
                                      expected=expected, entry=entry)
    if saved.ok:
        return Outcome(done=True)
    return CHANGED if saved.conflict else Outcome(error=saved.error, status=409)


# --- names ------------------------------------------------------------------------
def fresh_name(entry: str | None) -> str:
    """The name in a `users` hash entry, or "" when there is none or it is old."""
    data = admin_protocol.load(entry) or {}
    try:
        age = redis_store.now() - float(data["at"])
    except (KeyError, TypeError, ValueError):
        return ""
    return str(data.get("name") or "") if age < admin_protocol.USER_NAME_TTL_SECONDS else ""


async def _look_up(user_id: str, by: str) -> tuple[str, str]:
    """(state, name): state is "name", PENDING, UNKNOWN or UNAVAILABLE."""
    client = redis_store.redis()
    name = fresh_name(await client.hget(redis_store.key(admin_protocol.USERS), user_id))
    if name:
        return "name", name
    # A browser asks only a few things at once, so lookups that each wait out a
    # command (dashboard/commands.py) for a bot that is not there would hold up
    # the page's own buttons.
    if not await client.exists(redis_store.key(admin_protocol.CORE)):
        return UNAVAILABLE, ""
    marker = admin_protocol.rate_key(redis_store.instance(), "lookup", user_id)
    if not await client.set(marker, PENDING, nx=True, ex=LOOKUP_EVERY_SECONDS):
        state = await client.get(marker)
        return (state if state in (UNKNOWN, UNAVAILABLE) else PENDING), ""
    answer = await commands.send("user.lookup", {"user_id": user_id}, by)
    if answer["ok"] and answer["text"]:
        return "name", answer["text"]
    state = UNKNOWN if answer["text"] == NO_SUCH_USER else UNAVAILABLE
    await client.set(marker, state, xx=True, keepttl=True)
    return state, ""


# --- the page ----------------------------------------------------------------------
def _when(at) -> str:
    """A note's time, stored as unix seconds or ISO text, as "2027-01-15 08:00 UTC"."""
    if not at:
        return ""
    try:
        try:
            moment = datetime.fromtimestamp(float(at), timezone.utc)
        except ValueError:
            moment = datetime.fromisoformat(str(at)).astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    return moment.strftime("%Y-%m-%d %H:%M UTC")


async def _context(user: User, added: str = "") -> dict:
    stored = await settings_store.read()
    text = settings_store.block_list_text(stored)
    ids = settings_store.block_ids(text)
    context = {"locked": settings_store.locked_reason(stored), "invalid": ids is None, "raw": text, "from_chart": stored.globals.get(NAME) is None,
               "expected_hash": _digest(stored.globals.get(NAME)), "rows": [], "note_max": NOTE_MAX}
    if not ids:
        return context
    names = await redis_store.redis().hgetall(redis_store.key(admin_protocol.USERS))
    admins = config.current().admins
    looked_up = 0
    for user_id in (str(i) for i in sorted(ids)):
        name = fresh_name(names.get(user_id))
        note = stored.notes.get(f"blocked:{user_id}") or {}
        by = str(note.get("by") or "")
        if by == user.id:
            by_name = user.name
        else:
            by_name = str((admin_protocol.load(names.get(by)) or {}).get("name") or by)
        auto = False
        if not name:
            auto = user_id == added or looked_up < AUTO_LOOKUPS
            looked_up += 1
        note_text = str(note.get("text") or "")
        context["rows"].append({"id": user_id, "name": name, "auto": auto, "note": note_text,
                                "edit": "" if note_text == NO_REASON else note_text,
                                "by": by_name, "when": _when(note.get("at")),
                                "admin": user_id in admins})
    return context


async def _answer(request: Request, user: User, outcome: Outcome, message: str = "", added: str = "",
                  **form):
    """What a change answers with: the refreshed page body for HTMX. A plain
    form is sent back to the page, unless there is something to say: why it
    failed, or that nothing changed."""
    htmx = bool(request.headers.get("hx-request"))
    if not htmx and outcome.done:
        return RedirectResponse("/blocked", status_code=303)
    return render(request, "partials/blocked_body.html" if htmx else "blocked.html",
                  status_code=outcome.status, error=outcome.error, message=message,
                  **form, **await _context(user, added))


async def _fields(request: Request) -> dict:
    """The form's text fields."""
    form = await request.form()
    return {key: value for key, value in form.items() if isinstance(value, str)}


@router.get("/blocked")
async def blocked(request: Request, user: User = Depends(require("blocked.read"))):
    return render(request, "blocked.html", **await _context(user))


@router.post("/blocked")
async def add(request: Request, user: User = Depends(require("blocked.write"))):
    fields = await _fields(request)
    typed, note = fields.get("user_id", "").strip(), fields.get("note", "").strip()
    errors = {}
    try:
        user_id = _one_id(typed)
    except settings_registry.Invalid as exc:
        errors["id_error"] = str(exc)
    if len(note) > NOTE_MAX:
        errors["note_error"] = f"Keep the note to {NOTE_MAX} characters; this one has {len(note)}."
    if errors:
        return await _answer(request, user, Outcome(status=422), typed_id=typed, typed_note=note, **errors)
    outcome = await _change(request, user_id, add=True, drawn=fields.get("expected_hash"),
                            entry={"action": "blocked.add", "target": user_id, "detail": note})
    if outcome.error:
        return await _answer(request, user, outcome, typed_id=typed, typed_note=note)
    if not outcome.done:
        return await _answer(request, user, outcome, f"{user_id} is already blocked. Nothing changed.")
    await settings_store.set_note(request, f"blocked:{user_id}", note or NO_REASON, record=False)
    return await _answer(request, user, outcome, f"Blocked {user_id}.", added=user_id)


@router.post("/blocked/{user_id}/remove")
async def remove(request: Request, user_id: str, user: User = Depends(require("blocked.write"))):
    user_id = _path_id(user_id)
    drawn = (await _fields(request)).get("expected_hash")
    note = (await settings_store.read()).notes.get(f"blocked:{user_id}") or {}
    outcome = await _change(request, user_id, add=False, drawn=drawn,
                            entry={"action": "blocked.remove", "target": user_id,
                                   "detail": str(note.get("text") or "")})
    if outcome.error:
        return await _answer(request, user, outcome)
    if not outcome.done:
        return await _answer(request, user, outcome, f"{user_id} was not blocked. Nothing changed.")
    await settings_store.set_note(request, f"blocked:{user_id}", "", record=False)
    return await _answer(request, user, outcome, f"Removed {user_id}.")


@router.post("/blocked/{user_id}/note")
async def edit_note(request: Request, user_id: str, user: User = Depends(require("blocked.write"))):
    user_id = _path_id(user_id)
    fields = await _fields(request)
    note = fields.get("note", "").strip()
    if len(note) > NOTE_MAX:
        return await _answer(request, user, Outcome(
            error=f"Keep the note to {NOTE_MAX} characters; that one had {len(note)}.", status=422))
    stored = await settings_store.read()
    if reason := settings_store.locked_reason(stored):
        return await _answer(request, user, _locked(reason))
    ids = settings_store.block_ids(settings_store.block_list_text(stored))
    if ids is None:
        return await _answer(request, user, UNREADABLE)
    if int(user_id) not in ids:
        return await _answer(request, user, Outcome(error=f"{user_id} is no longer blocked.", status=409))
    old = str((stored.notes.get(f"blocked:{user_id}") or {}).get("text") or "")
    if (note or NO_REASON) == old:
        return await _answer(request, user, Outcome(done=True))
    await settings_store.set_note(request, f"blocked:{user_id}", note or NO_REASON, record=False)
    await audit.record(request, "blocked.note", target=user_id, old=old, new=note or NO_REASON,
                       detail=note)
    return await _answer(request, user, Outcome(done=True), f"Saved the note for {user_id}.")


@router.get("/blocked/{user_id}/name")
async def name(request: Request, user_id: str,
               user: User = Depends(require("blocked.read", poll=True))):
    user_id = _path_id(user_id)
    state, found = await _look_up(user_id, user.id)
    return render(request, "partials/blocked_name.html", user_id=user_id, state=state, name=found)
