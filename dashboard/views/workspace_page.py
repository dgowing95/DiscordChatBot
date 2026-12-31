"""A server's Workspace tab (docs/admin-plan.md, 6.3 and 11): running or
stopped, the calls using it, its last save, the saved size against the limit,
and Reset.

Whether it runs comes from core's `workspaces` status, which says nothing
once the bot stops reporting. The last save comes from the workspace's record
and the size from the snapshot's length: the snapshot itself is never read.
Neither key is per instance, so a record naming another instance is not shown.
Nothing else is taken from a record.

**Reset asks for the server's name** (its id when no name is known), compared
here with the name the page showed and the one known now. It posts nothing in
Discord. Every press that passes that check is one audit entry,
`workspace.reset`, with the outcome in `new`.

The top of the page redraws every 5 seconds; the reset box is outside it.
"""
import logging
import math
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from classes import admin_protocol, workspace_lifecycle

from dashboard import audit, auth, commands, redis_store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views import running
from dashboard.views.servers import _guild_id, _server

router = APIRouter()
log = logging.getLogger("dashboard.workspace")

# What a press came to -> (the notice, its level).
OUTCOMES = {
    "now": ("The workspace was reset. Its files are gone and the next task starts empty.", "info"),
    "later": ("The workspace is in use, so it resets as soon as it is free.", "info"),
    "started": ("The reset has started and is still running. It finishes by itself.", "info"),
    "unknown server": ("The bot is not in this server, so nothing was reset.", "warn"),
    "starting": ("The bot is still starting, so nothing was reset. Try again in a moment.", "warn"),
    # The reset runs in a task of its own, so no answer does not mean no reset.
    "no answer": (f"{commands.NO_ANSWER}, so it may have been reset. Look at the page to see.",
                  "error"),
    "failed": ("The bot could not reset it.", "error"),
    "not sent": ("The bot is not reporting, so nothing was sent.", "warn"),
    "unknown": ("The answer could not be read, so it may have been reset. Look at the page to see.",
                "warn"),
    "wrong name": ("That is not what was asked for, so nothing was reset.", "error"),
    "renamed": ("The server's name changed since the page was drawn, so nothing was reset. "
                "Check the name and try again.", "warn"),
}
_FROM_CORE = admin_protocol.RESET_OUTCOMES
assert set(_FROM_CORE) <= set(OUTCOMES), "an outcome core can answer has no words here"
_SENT = ("now", "later", "started")


def _notice(outcome: str) -> dict:
    if outcome not in OUTCOMES:
        return {}
    text, level = OUTCOMES[outcome]
    return {"notice": text, "level": level}


def _size(bytes_: int) -> str:
    """In 1024s, as /workspace status gives the same numbers in Discord."""
    value = float(bytes_)
    for unit in ("bytes", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _spaced(text: str) -> str:
    """Runs of any white space (a non-breaking one too) as one space, so a name
    that has them can be typed."""
    return " ".join(text.split())


def _confirm_word(server: dict) -> dict:
    """What the operator types: the server's name, or its id when none is
    known."""
    name = _spaced(server["name"])
    return {"word": name or server["id"], "named": bool(name) and name != server["id"]}


async def _context(guild_id: str) -> dict:
    core = await redis_store.get_json(redis_store.key(admin_protocol.CORE))
    state = None
    if core is not None:
        unread = object()
        text = await redis_store.get_field(redis_store.key(admin_protocol.WORKSPACES), guild_id,
                                           unread=unread)
        if text is not unread:
            entry = admin_protocol.parse_workspace(text)
            state = entry or {"running": False, "calls": 0, "reset_waiting": False}
    record = await redis_store.get_json(workspace_lifecycle.record_key(guild_id))
    foreign = record is not None and record.get("instance") != redis_store.instance()
    record = {} if record is None or foreign else record
    stored = 0 if foreign else await redis_store.get_length(workspace_lifecycle.snapshot_key(guild_id))
    saved_at = record.get("last_snapshot_at")
    if isinstance(saved_at, bool) or not isinstance(saved_at, (int, float)) or not math.isfinite(saved_at):
        saved_at = None
    limit = (core or {}).get("snapshot_max_bytes")
    if type(limit) is not int or not 0 < limit < 10 ** 15:
        limit = None
    return {
        "stale": core is None,
        "state": state,
        "saved_at": running._started(saved_at) if saved_at else "",
        "saved_ago": running.duration(saved_at) if saved_at else "",
        "size": _size(stored) if stored else "",
        "size_unread": stored is None,
        "used": stored or 0,
        "limit": limit,
        "limit_text": _size(limit) if limit else "",
        "too_large": record.get("snapshot_too_large") is True,
        # Left by an earlier run of the bot, or kept because it could not be saved.
        "kept": bool(record.get("container_id")) and state is not None and not state["running"]
        and not state["calls"],
    }


async def _page(request: Request, user: User, guild_id: str, **notice):
    server = await _server(guild_id)
    context = {} if server["gone"] else await _context(guild_id)
    return render(request, "server_workspace.html", title="Workspace", server=server,
                  may_reset=auth.can(user, "workspace.reset", guild_id), **_confirm_word(server),
                  **notice, **context)


@router.get("/servers/{guild_id}/workspace")
async def workspace(guild_id: str, request: Request, press: str = "",
                    user: User = Depends(require("workspace.read", guild=True))):
    _guild_id(guild_id)
    return await _page(request, user, guild_id, **_notice(press))


@router.get("/servers/{guild_id}/workspace/live")
async def workspace_live(guild_id: str, request: Request,
                         user: User = Depends(require("workspace.read", guild=True, poll=True))):
    _guild_id(guild_id)
    server = await _server(guild_id)
    context = {} if server["gone"] else await _context(guild_id)
    return render(request, "partials/server_workspace_live.html", server=server, **context)


async def _press(request: Request, user: User, guild_id: str) -> str:
    """Sends the reset, unless the bot is not reporting, and records the
    press. The outcome."""
    if await redis_store.get_json(redis_store.key(admin_protocol.CORE)) is None:
        outcome = "not sent"
    else:
        try:
            answer = await commands.send("workspace.reset", {"guild": guild_id}, user.id)
        except Exception:
            # The bot may have the command already: the press is still recorded.
            log.exception("could not read the answer to the reset of %s", guild_id)
            outcome = "unknown"
        else:
            outcome = answer["data"].get("outcome")
            if not answer["ok"] and answer["text"] == commands.NO_ANSWER:
                outcome = "no answer"
            elif outcome not in _FROM_CORE:
                outcome = "failed"
    try:
        await audit.record(request, "workspace.reset", target=guild_id, guild=guild_id, new=outcome)
    except Exception:
        # record() writes its log line first, so the press is on record there.
        log.exception("could not add the reset of %s to the audit log", guild_id)
    return outcome


@router.post("/servers/{guild_id}/workspace/reset")
async def reset(guild_id: str, request: Request,
                user: User = Depends(require("workspace.reset", guild=True))):
    _guild_id(guild_id)
    server = await _server(guild_id)
    confirm = _confirm_word(server)
    form = await request.form()
    typed, shown = form.get("name"), form.get("shown")
    if not isinstance(shown, str) or _spaced(shown) != confirm["word"]:
        outcome = "renamed"
    elif not isinstance(typed, str) or _spaced(typed) != confirm["word"]:
        outcome = "wrong name"
    else:
        outcome = await _press(request, user, guild_id)
    if not request.headers.get("hx-request"):
        return RedirectResponse(f"/servers/{guild_id}/workspace?" + urlencode({"press": outcome}),
                                status_code=303)
    # The box is drawn anew, empty and closed, once the press went through or
    # the name moved; a mistyped name keeps it as it is.
    if outcome in _SENT or outcome == "renamed":
        return render(request, "partials/server_workspace_result.html", server=server, oob=True,
                      may_reset=True, **confirm, **_notice(outcome))
    return render(request, "partials/running_notice.html", **_notice(outcome))
