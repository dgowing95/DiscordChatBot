"""A server's Memories tab (docs/admin-plan.md, 6.3 and section 11): the people
with saved memories, and one person's on a page of their own. The reading and
the writing are dashboard/memory_store.py.

**Every look is recorded before anything is shown.** `memories.read`, with the
person's id and no text, is written to the audit log first; if that fails, the
memories are not shown. This page is the only one that carries a memory's text:
the buttons on it answer with a redirect (or HX-Redirect), never with a redrawn
page, so no other path shows one. A browser's prefetch is refused unread.

As on the chat tab, nothing is shown or deleted for a server the bot has not
reported being in: the memory keys are not per instance.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from redis.exceptions import RedisError

from dashboard import audit, memory_store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views.servers import _chat_closed, _guild_id, _server
from dashboard.views.skills import names_of, redirect

router = APIRouter()
log = logging.getLogger("dashboard.memories")

CLOSED = "The bot is not in this server, or has not reported it yet, so its memories are not shown."
NOT_RECORDED = ("The memories are not shown, because this look could not be written to the audit log. "
                "Try again.")

# What a press came to -> (the notice, its level).
OUTCOMES = {
    "deleted": ("One memory deleted.", "info"),
    "cleared": ("All their memories are deleted.", "info"),
    "gone": ("That memory was already gone or had changed, so nothing was deleted.", "warn"),
    "unsure": ("The connection to Redis may have dropped, so it may have been deleted. Look at the list.",
               "warn"),
    "busy": ("Memories are busy right now, so nothing was deleted. Try again.", "warn"),
    "conflict": ("Their memories changed since the page was drawn, so nothing was deleted. Look again.",
                 "warn"),
}
_PREFETCH = ("sec-purpose", "purpose", "x-purpose", "x-moz")


def _user_id(user_id: str) -> str:
    if not memory_store.valid_user(user_id):
        raise HTTPException(404)
    return user_id


@router.get("/servers/{guild_id}/memories")
async def memories(guild_id: str, request: Request, notice: str = "",
                   user: User = Depends(require("memories.read", guild=True))):
    guild = _guild_id(guild_id)
    server = await _server(guild_id)
    not_shown = CLOSED if _chat_closed(server) else ""
    found = ([], 0, False) if not_shown else await memory_store.people(guild)
    if found is None:
        not_shown = "The list of people with memories in Redis cannot be read."
    listed, more, cut = found or ([], 0, False)
    names = await names_of({user_id for user_id, _ in listed})
    people = [{"id": user_id, "name": names.get(user_id, ""), "count": count} for user_id, count in listed]
    return render(request, "server_memories.html", title="Memories", server=server, not_shown=not_shown,
                  people=people, more=more, cut=cut, notice=OUTCOMES.get(notice))


@router.get("/servers/{guild_id}/memories/{user_id}")
async def person(guild_id: str, user_id: str, request: Request, notice: str = "",
                 user: User = Depends(require("memories.read", guild=True))):
    guild, user_id = _guild_id(guild_id), _user_id(user_id)
    if any(word in request.headers.get(header, "").lower()
           for header in _PREFETCH for word in ("prefetch", "prerender", "preview")):
        return Response(status_code=503)
    server = await _server(guild_id)
    context = {"server": server, "person_id": user_id, "name": "", "not_shown": "", "rows": [],
               "more": 0, "drawn": "", "count": 0, "notice": OUTCOMES.get(notice)}
    status = 200
    if _chat_closed(server):
        context["not_shown"] = CLOSED
    else:
        try:
            await audit.record(request, "memories.read", target=user_id, guild=guild)
        except RedisError:
            log.warning("memories not shown: the look could not be recorded")
            context["not_shown"], status = NOT_RECORDED, 503
        else:
            found = await memory_store.read(guild, user_id)
            context["name"] = (await names_of({user_id})).get(user_id, "")
            if not found.readable:
                context["not_shown"] = ("What is stored for this person cannot be read or is too large, "
                                        "so it is not shown or changed here.")
            else:
                context["rows"], context["more"] = memory_store.rows(found)
                context["count"] = len(found.memories)
                context["drawn"] = memory_store.drawn(found)
    return render(request, "server_memory_person.html", status_code=status, title="Memories", **context)


async def _pressed(request: Request, guild_id: str, user_id: str, field: str):
    """(server id, user id, the form's `field`), or None when the server is
    closed."""
    guild, user_id = _guild_id(guild_id), _user_id(user_id)
    if _chat_closed(await _server(guild_id)):
        return None
    value = (await request.form()).get(field)
    if not isinstance(value, str) or not value:
        raise HTTPException(400)
    return guild, user_id, value


@router.post("/servers/{guild_id}/memories/{user_id}/delete")
async def delete_one(guild_id: str, user_id: str, request: Request,
                     user: User = Depends(require("memories.write", guild=True))):
    pressed = await _pressed(request, guild_id, user_id, "memory")
    if pressed is None:
        return redirect(request, f"/servers/{guild_id}/memories")
    outcome = await memory_store.delete_one(request, *pressed)
    return redirect(request, f"/servers/{guild_id}/memories/{user_id}?notice={outcome}")


@router.post("/servers/{guild_id}/memories/{user_id}/delete-all")
async def delete_all(guild_id: str, user_id: str, request: Request,
                     user: User = Depends(require("memories.write", guild=True))):
    pressed = await _pressed(request, guild_id, user_id, "drawn")
    if pressed is None:
        return redirect(request, f"/servers/{guild_id}/memories")
    outcome = await memory_store.delete_all(request, *pressed)
    # Nothing is left to look at, so back to the list: no look to record.
    back = "" if outcome == "cleared" else f"/{user_id}"
    return redirect(request, f"/servers/{guild_id}/memories{back}?notice={outcome}")
