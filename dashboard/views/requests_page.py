"""The Requests page (docs/admin-plan.md, 4.7 and 6.3): the servers asking for a
feature that is off for the whole bot, with Approve and Refuse.

The requests are core's store, classes.feature_requests. Approving first
switches the feature on for that server (settings_store.save_guild), then
closes the request. The two are not one step: when the second fails the request
stays listed, shown as already on, and closing it then changes no setting. So
pressing again is always safe.

A form carries what it was drawn with (who asked and when, whether the feature
was on, the server's own value). Anything that differs now is a conflict, and
nothing is decided.

Everything read from Redis is untrusted and reaches the template as plain text.
"""
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from redis.exceptions import RedisError, ResponseError

from classes import feature_requests

from dashboard import audit, redis_store, settings_store as store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views.servers import _known

log = logging.getLogger("dashboard.requests")

router = APIRouter()

_GUILD_RE = re.compile(r"[1-9][0-9]{16,19}")

UNREADABLE_LIST = "The requests cannot be read: the key in Redis holds something else."
CHANGED = ("This request changed since the page was drawn: it was already decided, or replaced by a newer "
           "one. Nothing was done. Check the list and try again.")
STATE_CHANGED = ("The feature was switched on or off for this server since the page was drawn. Nothing was "
                 "done. Check the list and try again.")
NOT_CLOSED = ("The feature is now on for this server, but the request could not be closed. It is still "
              "listed: close it there. Nothing will be switched twice.")
CLOSED_MEANWHILE = ("The feature is now on for this server, but someone else had already closed the request, "
                    "or a newer one replaced it. To undo, change it on the server's Settings tab.")
NOT_RECORDED = "The decision could not be saved. Try again."


async def open_requests() -> list:
    """Every open request the page can act on, oldest first. Raises ResponseError."""
    found = await feature_requests.open_requests(redis_store.redis(), redis_store.instance())
    return [item for item in found if _GUILD_RE.fullmatch(str(item.guild))]


@dataclass(frozen=True)
class _State:
    """A feature as core has it in one server."""
    on: bool
    installed: bool
    override: str | None     # the server's own value, None = uses global
    unreadable: bool


def _state(stored: store.Stored, chart: dict, guild_id: int, feature: feature_requests.Feature) -> _State:
    name = feature.switch
    installed = not store.registry.get(name).needs_chart or store.installed(stored, chart, name)
    on = installed and store.switch_on(name, store.resolved(stored, guild_id).get(name))
    return _State(on, installed, stored.guilds.get(guild_id, {}).get(name), guild_id in stored.unreadable)


def _when(at: float) -> str:
    try:
        return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (ValueError, OverflowError, OSError):
        return ""


async def _context() -> dict:
    try:
        found = await open_requests()
    except ResponseError:
        return {"rows": [], "unreadable": UNREADABLE_LIST, "locked": "", "days": feature_requests.REFUSAL_DAYS}
    stored = await store.read(guilds=True)
    chart = await store.chart_features()
    known = await _known()
    rows = []
    for item in found:
        guild_id = str(item.guild)
        feature = feature_requests.FEATURES[item.feature]
        state = _state(stored, chart, item.guild, feature)
        rows.append({
            "guild": guild_id, "server": known.get(guild_id, {}).get("name", guild_id),
            "gone": bool(known) and guild_id not in known,
            "feature": feature.key, "label": feature.label, "about": feature.about,
            "by": item.by, "by_name": item.by_name or item.by, "at": repr(item.at), "when": _when(item.at),
            "on": state.on, "installed": state.installed, "override": state.override,
            "unreadable": state.unreadable,
        })
    return {"rows": rows, "unreadable": "", "locked": store.locked_reason(stored),
            "days": feature_requests.REFUSAL_DAYS}


async def _answer(request: Request, error: str = "", message: str = ""):
    """The refreshed page body for HTMX. A plain form is sent back to the page,
    unless it failed."""
    htmx = bool(request.headers.get("hx-request"))
    if not htmx and not error:
        return RedirectResponse("/requests", status_code=303)
    return render(request, "partials/requests_body.html" if htmx else "requests.html",
                  status_code=409 if error else 200, title="Requests", error=error, message=message,
                  **await _context())


def _wanted(guild_id: str, feature: str) -> tuple:
    if not _GUILD_RE.fullmatch(guild_id) or feature not in feature_requests.FEATURES:
        raise HTTPException(404)
    return int(guild_id), feature_requests.FEATURES[feature]


async def _checked(request: Request, guild_id: int, feature: feature_requests.Feature) -> tuple:
    """(why nothing may be done or "", the form, the feature's state now)."""
    form = await request.form()
    try:
        current = await feature_requests.get(redis_store.redis(), redis_store.instance(), guild_id,
                                             feature.key)
    except ResponseError:
        return UNREADABLE_LIST, form, None
    if (current is None or current.state != feature_requests.OPEN
            or form.get("by") != current.by or form.get("at") != repr(current.at)):
        return CHANGED, form, None
    state = _state(await store.read(guild=guild_id), await store.chart_features(), guild_id, feature)
    if form.get("was_on") != ("1" if state.on else "0"):
        return STATE_CHANGED, form, state
    return "", form, state


async def _decide(guild_id: int, feature: str, approve: bool, user: User, form) -> str | None:
    """decide()'s answer, None when Redis would not take it."""
    try:
        return await feature_requests.decide(
            redis_store.redis(), redis_store.instance(), guild_id=guild_id, feature=feature,
            approve=approve, by=user.id, now=redis_store.now(),
            at=float(form["at"]))     # _checked has matched it against a stored time
    except (RedisError, RuntimeError):
        log.exception("could not decide the request of %s for %s", guild_id, feature)
        return None


@router.get("/requests")
async def requests_page(request: Request, user: User = Depends(require("requests.read"))):
    return render(request, "requests.html", title="Requests", **await _context())


@router.post("/requests/{guild_id}/{feature}/approve")
async def approve(guild_id: str, feature: str, request: Request,
                  user: User = Depends(require("requests.write", guild=True))):
    server, wanted = _wanted(guild_id, feature)
    error, form, state = await _checked(request, server, wanted)
    if error:
        return await _answer(request, error)
    entry = {"action": "requests.approve", "target": wanted.key, "guild": str(server), "new": "approved"}
    if not state.on:
        expected = (form.get("expected") or "") if form.get("had_value") == "1" else None
        saved = await store.save_guild(request, server, wanted.switch, "1", expected=expected,
                                       entry={**entry, "detail": "switched on for the server"})
        if not saved.ok:
            return await _answer(request, saved.error)
    outcome = await _decide(server, wanted.key, True, user, form)
    if outcome != feature_requests.APPROVED:
        if state.on:
            return await _answer(request, NOT_RECORDED if outcome is None else CHANGED)
        return await _answer(request, NOT_CLOSED if outcome is None else CLOSED_MEANWHILE)
    if state.on:
        await audit.record(request, **entry, detail="it was already on")
        return await _answer(request, message=f"Closed the request for {wanted.label} as approved.")
    return await _answer(request, message=f"Switched {wanted.label} on for the server.")


@router.post("/requests/{guild_id}/{feature}/refuse")
async def refuse(guild_id: str, feature: str, request: Request,
                 user: User = Depends(require("requests.write", guild=True))):
    server, wanted = _wanted(guild_id, feature)
    error, form, state = await _checked(request, server, wanted)
    # A feature that is on has no Refuse button: it is closed as approved.
    if not error and state.on:
        error = STATE_CHANGED
    if error:
        return await _answer(request, error)
    outcome = await _decide(server, wanted.key, False, user, form)
    if outcome != feature_requests.REFUSED:
        return await _answer(request, NOT_RECORDED if outcome is None else CHANGED)
    await audit.record(request, "requests.refuse", target=wanted.key, guild=str(server), new="refused")
    return await _answer(request, message=f"Refused the request for {wanted.label}.")
