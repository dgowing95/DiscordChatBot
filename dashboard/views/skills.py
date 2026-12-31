"""A server's Skills tab (docs/admin-plan.md, 6.3 and section 11): the list, one
skill with its history, delete, restore, revert and export. The reading and the
writing are dashboard/skills_store.py.

As on the chat tab, nothing is shown or changed for a server the bot has not
reported being in: the skill keys are not per instance, so they may be another
bot's.

A change is a plain post answered with a redirect (HX-Redirect for HTMX), so a
reload does not press again. The address carries only the outcome's code.
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from classes import admin_protocol

from dashboard import redis_store, skills_store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views.blocked import fresh_name
from dashboard.views.overview import _when
from dashboard.views.servers import _chat_closed, _guild_id, _server

router = APIRouter()

CLOSED = "The bot is not in this server, or has not reported it yet, so its skills are not shown."

# What a press came to -> (the notice, its level).
OUTCOMES = {
    "deleted": ("Deleted. It can be restored.", "info"),
    "restored": ("Restored. The daily tidy-up leaves it alone for a while.", "info"),
    "reverted": ("Reverted, as a new version. The daily tidy-up leaves it alone for a while.", "info"),
    "conflict": ("It was changed since the page was drawn, so nothing was done. Look again.", "warn"),
    "full": ("Not restored: the server is at its limit of skills. Delete one first.", "warn"),
    "busy": ("Skills are busy right now. Try again.", "warn"),
    "broken": ("Redis refused the change: what is stored for this server's skills is damaged.", "error"),
    "unsure": ("The connection to Redis may have dropped, so it may have been done. Look at the list.",
               "warn"),
    "gone": ("There is no such skill that can be changed.", "warn"),
    "unreadable": ("The server's stored settings cannot be read, so its limits are not known. "
                   "Nothing was done.", "error"),
}


def closed(server: dict) -> str:
    return CLOSED if _chat_closed(server) else ""


def redirect(request: Request, path: str) -> Response:
    if request.headers.get("hx-request"):
        return Response(status_code=204, headers={"HX-Redirect": path})
    return RedirectResponse(path, status_code=303)


async def names_of(ids) -> dict:
    """user id (text) -> name, for those the bot looked up lately."""
    users = await redis_store.get_hash(redis_store.key(admin_protocol.USERS)) or {}
    return {user_id: skills_store.clean(name, 100)
            for user_id in ids if (name := fresh_name(users.get(user_id)))}


def _number(text) -> int | None:
    text = str(text or "")
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 12 else None


def _name(name: str) -> str:
    if not skills_store.valid_name(name):
        raise HTTPException(404)
    return name


@router.get("/servers/{guild_id}/skills")
async def skills(guild_id: str, request: Request,
                 user: User = Depends(require("skills.read", guild=True))):
    guild = _guild_id(guild_id)
    server = await _server(guild_id)
    not_shown = closed(server)
    listing = None if not_shown else await skills_store.listing(guild)
    if listing is None and not not_shown:
        not_shown = "The list of skills in Redis cannot be read."
    rows, more, broken = listing or ([], 0, 0)
    rows = [{**row, "last_used": _when(row["last_used"])} for row in rows]
    return render(request, "server_skills.html", title="Skills", server=server, not_shown=not_shown,
                  skills=rows, more=more, broken=broken)


async def _download(request: Request, guild_id: str, name: str | None):
    guild = _guild_id(guild_id)
    server = await _server(guild_id)
    if closed(server):
        raise HTTPException(404)
    if name is not None and await skills_store.record(guild, name) is None:
        raise HTTPException(404)
    data = await skills_store.export(guild, name)
    if isinstance(data, str):
        return render(request, "server_skills.html", status_code=422, title="Skills", server=server,
                      not_shown=data, skills=[], more=0, broken=0)
    # The name passed NAME_RE and the id its own pattern: nothing to escape.
    filename = f"{name}.zip" if name else f"skills-{guild}.zip"
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/servers/{guild_id}/skills-export")
async def export_all(guild_id: str, request: Request,
                     user: User = Depends(require("skills.export", guild=True))):
    return await _download(request, guild_id, None)


@router.get("/servers/{guild_id}/skills/{name}/export")
async def export_one(guild_id: str, name: str, request: Request,
                     user: User = Depends(require("skills.export", guild=True))):
    return await _download(request, guild_id, _name(name))


@router.get("/servers/{guild_id}/skills/{name}")
async def skill(guild_id: str, name: str, request: Request, version: str = "", notice: str = "",
                user: User = Depends(require("skills.read", guild=True))):
    guild, name = _guild_id(guild_id), _name(name)
    server = await _server(guild_id)
    not_shown = closed(server)
    found = None
    if not not_shown:
        doc = await skills_store.record(guild, name)
        wanted = _number(version) if version else None
        if not (version and wanted is None):     # not a number: no such version
            found = doc and skills_store.shown_skill(doc, wanted)
        if not found:
            not_shown = "There is no such skill or version, or what is stored cannot be read."
    if found:
        authors = await names_of({str(row["author"]) for row in found["history"] if row["author"]})
        for row in found["history"]:
            row["who"] = authors.get(str(row["author"]), str(row["author"])) if row["author"] else ""
            row["at"] = _when(row["at"])
        found["last_used"] = _when(found["last_used"])
    return render(request, "server_skill.html", title=name, server=server, name=name, skill=found,
                  not_shown=not_shown, notice=OUTCOMES.get(notice))


async def _press(request: Request, guild_id: str, name: str, change, *fields: str):
    """One button: `fields` are the numbers its form carries."""
    guild, name = _guild_id(guild_id), _name(name)
    back = f"/servers/{guild_id}/skills/{name}"
    if closed(await _server(guild_id)):
        return redirect(request, back)
    form = await request.form()
    numbers = [_number(form.get(field)) for field in fields]
    if None in numbers:
        raise HTTPException(400)
    return redirect(request, f"{back}?notice={await change(request, guild, name, *numbers)}")


@router.post("/servers/{guild_id}/skills/{name}/delete")
async def delete(guild_id: str, name: str, request: Request,
                 user: User = Depends(require("skills.write", guild=True))):
    return await _press(request, guild_id, name, skills_store.delete, "version")


@router.post("/servers/{guild_id}/skills/{name}/restore")
async def restore(guild_id: str, name: str, request: Request,
                  user: User = Depends(require("skills.write", guild=True))):
    return await _press(request, guild_id, name, skills_store.restore, "version")


@router.post("/servers/{guild_id}/skills/{name}/revert")
async def revert(guild_id: str, name: str, request: Request,
                 user: User = Depends(require("skills.write", guild=True))):
    return await _press(request, guild_id, name, skills_store.revert, "version", "to")
