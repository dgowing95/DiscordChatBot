"""The Servers pages (docs/admin-plan.md, 6.3): the list, a server's Settings
tab and its "Personality and chat" tab. Settings are read and written through
settings_store, the chat values through chat_store.

Each row of the list says how much is running there, while the bot reports:
the Running work page's own list and its rule for what is out of date.

A row saves on its own, with HTMX when the browser has it and as a plain form
post when not, and carries what it was drawn with, as on Global settings.

A server's switch may be set on while the global one is off, and off while it
is on. A feature the chart did not install has no control.

Everything read from Redis is untrusted: a wrong shape is skipped or said,
never an error page, and all of it reaches the template as plain text. The
server's id comes from the path and is checked before it names a key.
"""
import logging
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from redis.exceptions import ResponseError

from classes import admin_protocol, config_manager, settings_registry as registry

from dashboard import chat_store, published, redis_store, settings_store as store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views import running
from dashboard.views.global_settings import _expected, _names, _origin_text, _shown, applies_text

router = APIRouter()
log = logging.getLogger("dashboard.servers")

_GUILD_RE = re.compile(r"[1-9][0-9]{16,19}")
_CHAT_KEY_RE = re.compile(
    r"dcb:([1-9][0-9]{16,19}):(?:" + "|".join(sorted(
        [*chat_store.BY_NAME, config_manager.OLD_WORKSPACE_PROGRESS])) + ")")
_ICON_PREFIX = "https://cdn.discordapp.com/"


def _guild_id(guild_id: str) -> int:
    if not _GUILD_RE.fullmatch(guild_id):
        raise HTTPException(404)
    return int(guild_id)


# --- the servers core reported ------------------------------------------------------
async def _known() -> dict:
    """Server id (text) -> {"name", "icon", "members"}."""
    try:
        stored = await redis_store.redis().hgetall(redis_store.key(admin_protocol.GUILDS))
    except ResponseError:
        return {}
    servers = {}
    for guild_id, text in stored.items():
        entry = admin_protocol.load(text)
        if entry is None or not _GUILD_RE.fullmatch(guild_id):
            continue
        icon, members = str(entry.get("icon") or ""), entry.get("members")
        servers[guild_id] = {
            "name": str(entry.get("name") or guild_id)[:200],
            "icon": icon if icon.startswith(_ICON_PREFIX) else "",
            "members": members if type(members) is int and members >= 0 else None,
        }
    return servers


def _in_force(overrides: dict) -> int:
    """How many of a server's stored fields core takes."""
    count = 0
    for name, text in overrides.items():
        setting = registry.get(name)
        if setting is None or setting.scope != registry.SERVER:
            continue
        try:
            registry.canonical(name, text)
        except registry.Invalid:
            continue
        count += 1
    return count


async def _running() -> dict:
    """Server id -> how much is running there; {} when the bot is not
    reporting, since what is listed is then out of date."""
    try:
        if await redis_store.get_json(redis_store.key(admin_protocol.CORE)) is None:
            return {}
        return running.per_server(await published.runs())
    except ResponseError:
        log.exception("could not read the running work for the servers list")
        return {}


@router.get("/servers")
async def servers(request: Request, user: User = Depends(require("servers.read"))):
    known = await _known()
    stored = await store.read(guilds=True)
    overrides = {str(guild_id): values for guild_id, values in stored.guilds.items()}
    ids = set(known) | {guild_id for guild_id in overrides if _GUILD_RE.fullmatch(guild_id)}
    ids |= {str(guild_id) for guild_id in stored.unreadable if _GUILD_RE.fullmatch(str(guild_id))}
    async for key in redis_store.redis().scan_iter(match="dcb:[1-9]*", count=1000):
        if found := _CHAT_KEY_RE.fullmatch(key):
            ids.add(found[1])
    active = await _running()
    listed = []
    for guild_id in ids:
        entry = known.get(guild_id, {})
        listed.append({
            "id": guild_id, "name": entry.get("name", guild_id), "icon": entry.get("icon", ""),
            "members": entry.get("members"), "overrides": _in_force(overrides.get(guild_id, {})),
            "running": active.get(guild_id, 0),
            # With no list at all, the bot has not reported, so nothing is "left".
            "left": bool(known) and guild_id not in known,
        })
    listed.sort(key=lambda server: (server["name"].casefold(), server["id"]))
    return render(request, "servers.html", title="Servers", servers=listed, reported=bool(known))


async def _server(guild_id: str) -> dict:
    """What the two tabs' headers show."""
    known = await _known()
    entry = known.get(guild_id, {})
    # `chat` fails closed: the chat keys are not per instance, so without the
    # bot's word that it is in this server (nothing reported yet, or the list
    # unreadable) they may be another bot's.
    return {"id": guild_id, "name": entry.get("name", guild_id), "icon": entry.get("icon", ""),
            "gone": bool(known) and guild_id not in known, "chat": guild_id in known,
            "reported": bool(known)}


# --- the Settings tab ------------------------------------------------------------------
class _Settings:
    """One read of everything the rows need."""

    def __init__(self, stored: store.Stored, guild_id: int, features: dict, names: dict):
        self.stored = stored
        self.rows = {row.setting.name: row for row in store.guild_rows(stored, guild_id)}
        self.features = features
        self.names = names
        self.locked = store.locked_reason(stored)
        self.unreadable = guild_id in stored.unreadable

    def item(self, name: str, error: str = "", typed: str | None = None) -> dict:
        row = self.rows[name]
        setting, shared = row.setting, row.shared
        switch = setting.kind == registry.BOOL
        if typed is not None:
            value = typed
        elif switch:
            value = row.value
        elif row.stored is not None:
            value = row.stored
        else:
            # A box cannot hold a chart text the registry refuses.
            value = "" if shared.chart_refused else row.value
        if switch and value:
            try:
                value = "1" if registry.parse(name, value) else "0"
            except registry.Invalid:
                pass
        return {
            "name": name, "setting": setting, "applies": applies_text(setting),
            "stored": row.stored, "value": value, "invalid": row.invalid,
            "overridden": row.stored is not None,
            "in_force": _shown(setting, row.value) if row.value else "Default",
            "shared": _shown(setting, shared.value) if shared.value else "Default",
            "shared_origin": _origin_text(shared, self.names),
            "installed": not setting.needs_chart or store.installed(self.stored, self.features, name),
            "error": error, "locked": bool(self.locked) or self.unreadable,
        }


async def _load(user: User, guild_id: int) -> _Settings:
    stored = await store.read(guild=guild_id)
    ids = {str(origin.get("by")) for origin in stored.origin.values() if origin.get("by")}
    return _Settings(stored, guild_id, await store.chart_features(), await _names(user, ids))


async def _settings_page(request: Request, page: _Settings, guild_id: str, *, errors: dict | None = None,
                         typed: dict | None = None, status_code: int = 200):
    errors, typed = errors or {}, typed or {}
    groups = {}
    for name, row in page.rows.items():
        groups.setdefault(row.setting.group, []).append(
            page.item(name, errors.get(name, ""), typed.get(name)))
    return render(request, "server_settings.html", status_code=status_code, title="Server settings",
                  server=await _server(guild_id), groups=groups, locked=page.locked,
                  unreadable=store.UNREADABLE if page.unreadable else "")


@router.get("/servers/{guild_id}")
async def server_settings(guild_id: str, request: Request,
                          user: User = Depends(require("settings.read", guild=True))):
    return await _settings_page(request, await _load(user, _guild_id(guild_id)), guild_id)


def _per_server(name: str) -> None:
    setting = registry.get(name)
    if setting is None or setting.scope != registry.SERVER:
        raise HTTPException(404)


async def _answer(request: Request, user: User, guild_id: str, name: str, saved: store.Saved,
                  typed: str | None = None):
    """The row redrawn for HTMX; for a plain form post a redirect, or the page
    with the error in its row."""
    status = 200 if saved.ok else 409 if saved.conflict else 422
    htmx = bool(request.headers.get("hx-request"))
    if saved.ok and not htmx:
        return RedirectResponse(f"/servers/{guild_id}#{name}", status_code=303)
    page = await _load(user, int(guild_id))
    errors = {} if saved.ok else {name: saved.error}
    # After a conflict the row shows what is stored now, not what was typed.
    typed_values = {} if saved.ok or saved.conflict or typed is None else {name: typed}
    if not htmx:
        return await _settings_page(request, page, guild_id, errors=errors, typed=typed_values,
                                    status_code=status)
    return render(request, "partials/server_setting_row.html", status_code=status,
                  server={"id": guild_id}, item=page.item(name, errors.get(name, ""), typed_values.get(name)))


@router.post("/servers/{guild_id}/settings/{name}")
async def save_server_setting(guild_id: str, name: str, request: Request,
                              user: User = Depends(require("settings.write", guild=True))):
    server = _guild_id(guild_id)
    _per_server(name)
    form = await request.form()
    value = form.get("value")
    expected = _expected(form.get("had_value"), form.get("expected"))
    if not isinstance(value, str):
        message = "Choose on or off." if registry.get(name).kind == registry.BOOL else "Enter a value."
        return await _answer(request, user, guild_id, name, store.Saved(False, message))
    saved = await store.save_guild(request, server, name, value, expected=expected)
    return await _answer(request, user, guild_id, name, saved, typed=value)


@router.post("/servers/{guild_id}/settings/{name}/global")
async def use_global(guild_id: str, name: str, request: Request,
                     user: User = Depends(require("settings.write", guild=True))):
    server = _guild_id(guild_id)
    _per_server(name)
    form = await request.form()
    expected = _expected(form.get("had_value"), form.get("expected"))
    saved = await store.use_global(request, server, name, expected=expected)
    return await _answer(request, user, guild_id, name, saved)


# --- Personality and chat ---------------------------------------------------------------
CHAT_NOT_SHOWN = "The bot is not in this server, so its chat settings are not shown."
CHAT_NOT_REPORTED = ("The bot has not reported its servers yet, so chat settings are not shown. "
                     "They appear once it is running.")


def _chat_closed(server: dict) -> str:
    """Why this server's chat values are not shown or saved; "" when they are."""
    if server["chat"]:
        return ""
    return CHAT_NOT_SHOWN if server["reported"] else CHAT_NOT_REPORTED


async def _chat_item(guild_id: int, name: str, error: str = "", typed: str | None = None) -> dict:
    value = await chat_store.read(guild_id, name)
    field = value.field
    if typed is not None:
        shown = typed
    elif field.kind == "switch":
        shown = "1" if config_manager.switch_is_on(
            value.legacy if value.stored is None else value.stored) else "0"
    else:
        shown = value.stored or ""
    return {"name": name, "field": field, "value": shown, "drawn": chat_store.digest(value.stored),
            "stored": value.stored, "in_force": chat_store.in_force(value),
            "unreadable": chat_store.UNREADABLE if value.unreadable else "", "error": error}


async def _chat_page(request: Request, guild_id: str, *, errors: dict | None = None,
                     typed: dict | None = None, status_code: int = 200):
    errors, typed = errors or {}, typed or {}
    server = await _server(guild_id)
    # The chat keys are not per instance: for a server this bot is not in they
    # may be another bot's, so they are not even read.
    closed = _chat_closed(server)
    items = [] if closed else [
        await _chat_item(int(guild_id), field.name, errors.get(field.name, ""), typed.get(field.name))
        for field in chat_store.FIELDS]
    return render(request, "server_chat.html", status_code=status_code, title="Personality and chat",
                  server=server, items=items, not_shown=closed)


@router.get("/servers/{guild_id}/chat")
async def server_chat(guild_id: str, request: Request,
                      user: User = Depends(require("chat.read", guild=True))):
    _guild_id(guild_id)
    return await _chat_page(request, guild_id)


@router.post("/servers/{guild_id}/chat/{name}")
async def save_chat(guild_id: str, name: str, request: Request,
                    user: User = Depends(require("chat.write", guild=True))):
    server = _guild_id(guild_id)
    if name not in chat_store.BY_NAME:
        raise HTTPException(404)
    closed = _chat_closed(await _server(guild_id))
    if closed:
        if not request.headers.get("hx-request"):
            return await _chat_page(request, guild_id, status_code=409)
        return render(request, "partials/chat_gone.html", status_code=409, name=name, not_shown=closed)
    form = await request.form()
    value = form.get("value")
    if not isinstance(value, str):
        saved = chat_store.Saved(False, "Choose on or off." if chat_store.BY_NAME[name].kind == "switch"
                                 else "Enter a value.")
        value = None
    else:
        saved = await chat_store.save(request, server, name, value, drawn=form.get("drawn"))
    status = 200 if saved.ok else 409 if saved.conflict else 422
    htmx = bool(request.headers.get("hx-request"))
    if saved.ok and not htmx:
        return RedirectResponse(f"/servers/{guild_id}/chat#chat-{name}", status_code=303)
    error = "" if saved.ok else saved.error
    typed = None if saved.ok or saved.conflict else value
    if not htmx:
        return await _chat_page(request, guild_id, errors={name: error},
                                typed={} if typed is None else {name: typed}, status_code=status)
    return render(request, "partials/chat_row.html", status_code=status, server={"id": guild_id},
                  item=await _chat_item(server, name, error, typed))
