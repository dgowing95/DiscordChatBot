"""A server's Workflows tab (docs/admin-plan.md, 6.3 and 11): the ones running
now, the recent ones, and Cancel.

Running ones are the `runs` list (published.py), with their title, steps and
cost from the record. Recent ones are the ids in
`dcb:workflows:v1:<guild>:recent` (classes/workflow_store.py), newest first;
an id whose record has expired is skipped. The record keys are not per
instance, so a record of another instance, or of another server, is left out.

**Cancel is the Running work page's press** (running._press): the same
command, audit entry and words. Only a run of this server can be pressed.

The list redraws every 5 seconds; each confirm box has `hx-preserve`.
"""
import logging
import math
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from classes import admin_protocol, workflow_store

from dashboard import auth, published, redis_store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views import running
from dashboard.views.servers import _guild_id, _server

router = APIRouter()
log = logging.getLogger("dashboard.workflows")

TEXT_MAX = 200


def _count(value) -> int:
    number = published.number(value)
    return number if number is not None and 0 <= number < 10 ** 12 else 0


def _cost(value) -> str:
    """Dollars as the provider reported them, "" when it reported none."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    if not (math.isfinite(value) and 0 < value < 10 ** 6):
        return ""
    return f"${value:.4f}"


def _steps(record: dict) -> str:
    """"2 of 3 steps run", or "" before there is a plan."""
    plan, done = record.get("plan"), record.get("steps")
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not steps:
        return ""
    ids = {str(step.get("id")) for step in steps if isinstance(step, dict)}
    ran = len(ids & set(done)) if isinstance(done, dict) else 0
    return f"{ran} of {len(steps)} step{'' if len(steps) == 1 else 's'} run"


def _title(record: dict, request: str = "") -> str:
    plan = record.get("plan")
    title = plan.get("title") if isinstance(plan, dict) else None
    if not isinstance(title, str) or not title.strip():
        title = record.get("request") if isinstance(record.get("request"), str) else request
    return " ".join(title[:TEXT_MAX].split()) or "Untitled"


async def _records(guild_id: int, ids: list) -> dict:
    """Workflow id -> its record, for those that are this server's and this
    instance's. One that is gone, or not readable, is left out."""
    if not ids:
        return {}
    texts = await redis_store.get_many([workflow_store.record_key(guild_id, run_id) for run_id in ids])
    found = {}
    for run_id, text in zip(ids, texts):
        record = admin_protocol.load(text)
        if (record is not None and record.get("instance") == redis_store.instance()
                and record.get("guild_id") == guild_id):
            found[run_id] = record
    return found


def _row(run_id: str, record: dict, run: dict | None) -> dict:
    """One workflow. `run` is what core publishes while it runs, which is
    newer than the record for its state, turns and tokens."""
    requester = record.get("requester_name")
    if not isinstance(requester, str) or not requester.strip():
        requester = str(record.get("requester_id") or (run or {}).get("user") or "unknown")
    created = record.get("created_at", (run or {}).get("started"))
    created = created if isinstance(created, (int, float)) and not isinstance(created, bool) else None
    tokens = _count(run["tokens"] if run else record.get("tokens"))
    turns = _count(run["turns"] if run else record.get("turns"))
    return {
        "id": run_id,
        "title": _title(record, run["request"] if run else ""),
        "who": requester[:published.NAME_MAX],
        "when": running._started(created) if created is not None else "",
        "steps": _steps(record),
        "turns": running._plural(turns, "turn"),
        "tokens": f"{tokens:,} token{'' if tokens == 1 else 's'}",
        "cost": _cost(record.get("cost")),
    }


async def _context(user: User, guild_id: str, handled: str = "") -> dict:
    """What the two lists show. `handled` is a run a press was just answered
    for: its row is drawn without the confirm box."""
    guild = int(guild_id)
    stale = await redis_store.get_json(redis_store.key(admin_protocol.CORE)) is None
    published_runs = await published.runs() if auth.can(user, "runs.read", guild_id) else []
    going = [run for run in published_runs or []
             if run["kind"] == "workflow" and run["guild"] == guild_id
             and run["state"] not in published.ENDED_STATES]
    newest = await redis_store.get_newest(workflow_store.recent_key(guild), workflow_store.RECENT_MAX)
    ids = [run_id for run_id in newest or [] if running._WORKFLOW_ID.fullmatch(run_id)]
    ids = ids[:workflow_store.RECENT_MAX]
    live_ids = {run["id"] for run in going}
    records = await _records(guild, list(dict.fromkeys([*[r["id"] for r in going[:running.ROWS_MAX]], *ids])))

    live = []
    for run in going[:running.ROWS_MAX]:
        label, colour = running.STATES[run["state"]]
        live.append({**_row(run["id"], records.get(run["id"], {}), run), "state": label, "colour": colour,
                     "cancel": not stale and run["id"] != handled
                     and auth.can(user, "runs.cancel", guild_id)})
    recent = []
    for run_id in ids:
        record = records.get(run_id)
        if record is None or run_id in live_ids:
            continue
        state = record.get("state")
        label, colour = (running.STATES.get(state) if isinstance(state, str) else None) or ("Unknown", "over")
        # A record still live but not listed: say what is known, not that it runs.
        if state not in published.ENDED_STATES:
            # Without the list of running work nothing says it is not running.
            unknown = stale or published_runs is None
            label = f"Last seen: {label.lower()}" if unknown else "Not running"
            colour = "over"
        recent.append({**_row(run_id, record, None), "state": label, "colour": colour})
    return {"live": live, "recent": recent, "stale": stale, "runs_unread": published_runs is None,
            "recent_unread": newest is None, "more": max(0, len(going) - running.ROWS_MAX)}


async def _page(request: Request, user: User, guild_id: str, **notice):
    return render(request, "server_workflows.html", title="Workflows", server=await _server(guild_id),
                  **notice, **await _context(user, guild_id))


@router.get("/servers/{guild_id}/workflows")
async def workflows(guild_id: str, request: Request, press: str = "",
                    user: User = Depends(require("workflows.read", guild=True))):
    _guild_id(guild_id)
    return await _page(request, user, guild_id, **await running._notice(press, "workflow", guild_id))


@router.get("/servers/{guild_id}/workflows/live")
async def workflows_live(guild_id: str, request: Request,
                         user: User = Depends(require("workflows.read", guild=True, poll=True))):
    _guild_id(guild_id)
    return render(request, "partials/server_workflows_live.html", server={"id": guild_id},
                  **await _context(user, guild_id))


@router.post("/servers/{guild_id}/workflows/{run_id}/cancel")
async def cancel(guild_id: str, run_id: str, request: Request,
                 user: User = Depends(require("runs.cancel", guild=True))):
    server = _guild_id(guild_id)
    if not running._WORKFLOW_ID.fullmatch(run_id):
        raise HTTPException(404)
    # Only this server's: as it is listed, else as its record says (a run
    # that is not listed may have ended, and core answers that).
    run = await published.run(run_id)
    if run is None:
        if run_id not in await _records(server, [run_id]):
            raise HTTPException(404)
    elif run["guild"] != guild_id:
        raise HTTPException(404)
    outcome, _ = await running._press(request, user, run_id, "workflow.cancel", server=guild_id)
    htmx = bool(request.headers.get("hx-request"))
    if not htmx:
        return RedirectResponse(f"/servers/{guild_id}/workflows?" + urlencode({"press": outcome}),
                                status_code=303)
    notice = await running._notice(outcome, "workflow", guild_id)
    # The press is made: from here a Redis that fails costs the list, not the
    # answer.
    try:
        context = await _context(user, guild_id, "" if outcome in running._TRY_AGAIN else run_id)
    except Exception:
        log.exception("could not read the workflows after cancelling %s", run_id)
        return render(request, "partials/running_notice.html", **notice)
    return render(request, "partials/server_workflows_result.html", server={"id": guild_id}, oob=True,
                  **notice, **context)
