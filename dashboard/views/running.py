"""The Running work page (docs/admin-plan.md, 6.3): every brain call and
workflow running now, and the Cancel button.

**Nothing old is shown as live.** The `runs` hash has no expiry of its own, so
when core's state is gone the list is marked as out of date and offers no
Cancel.

**Cancel waits for the answer** in the request itself (dashboard/commands.py).
Waiting holds no thread, only this one browser request, and a cancel normally
answers in under a second. "Did not answer" means it will not happen later.
Every press is one audit entry, `brain.cancel` or `workflow.cancel`, with the
outcome in `new`. The request's text is not logged: it comes from a server's
conversation (the bot's own wording of what was asked, or the words given to
/task), not from the operator.

The list redraws every 5 seconds. Each row's confirm box has `hx-preserve`, so
one that is open stays open.
"""
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request

from classes import admin_protocol

from dashboard import audit, commands, published, redis_store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views.blocked import fresh_name

router = APIRouter()

# The id's shape says which command cancels it (admin_protocol).
_BRAIN_ID = re.compile(r"[0-9a-f]{32}")
_WORKFLOW_ID = re.compile(r"[0-9a-f]{10}")

KINDS = {"chat": "Chat", "automatic": "Automatic", "voice": "Voice call", "workflow": "Workflow"}

# state -> (plain words, the badge's colour)
STATES = {
    "waiting_slot": ("Waiting for a free slot", "active"),
    "loading_files": ("Reading files from the chat", "active"),
    "waiting_workspace": ("Waiting for the workspace", "active"),
    "running": ("Working", "working"),
    "asking": ("Waiting for an answer in Discord", "waiting"),
    "posting": ("Posting its files", "working"),
    "planning": ("Writing the plan", "working"),
    "awaiting_approval": ("Waiting for the plan to be approved", "waiting"),
    "verifying": ("Checking the work", "working"),
    "done": ("Finished", "done"),
    "partial": ("Partly finished", "headsup"),
    "failed": ("Failed", "failed"),
    "cancelled": ("Cancelled", "over"),
    "interrupted": ("Interrupted", "over"),
}

# What a press came to -> (the notice, its level). Those in
# admin_protocol.CANCEL_OUTCOMES are core's own words for it.
OUTCOMES = {
    "stopped": ("Stopped", "info"),
    "posting": ("It is already posting its files, so it was left to finish", "info"),
    "finished": ("It had already finished", "info"),
    "workflow": ("It had already handed the job to a workflow, which was not stopped. "
                 "The workflow has its own row here", "warn"),
    "no answer": (f"{commands.NO_ANSWER}. This press will not take effect later", "error"),
    "failed": ("The bot could not stop it", "error"),
    "not sent": ("The bot is not reporting, so nothing was sent", "warn"),
}
_FROM_CORE = admin_protocol.CANCEL_OUTCOMES
assert set(_FROM_CORE) <= set(OUTCOMES), "an outcome core can answer has no words here"

# Longer than any run could last: a start time this far off is not one.
_AGE_MAX = 10 ** 8


def duration(started: float) -> str:
    """How long since `started`, or "" for a time that cannot be right."""
    age = redis_store.now() - started
    if not -_AGE_MAX < age < _AGE_MAX:
        return ""
    seconds = max(0, int(age))
    if seconds < 60:
        return f"{seconds} s"
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def _plural(number: int, word: str) -> str:
    return f"{number} {word}{'' if number == 1 else 's'}"


def summary(runs: list) -> dict | None:
    """For the Overview, or None when nothing is running. `runs` is
    published.runs(), so the first one has run the longest."""
    going = [run for run in runs if run["state"] not in published.ENDED_STATES]
    if not going:
        return None
    workflows = sum(run["kind"] == "workflow" for run in going)
    parts = [_plural(count, word) for count, word in
             ((len(going) - workflows, "brain call"), (workflows, "workflow")) if count]
    return {"text": " and ".join(parts), "longest": duration(going[0]["started"])}


def _started(at: float) -> str:
    try:
        return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (ValueError, OverflowError, OSError):
        return ""


async def _context(handled: str = "") -> dict:
    """What the list shows. `handled` is a run a press was just answered for:
    its row is drawn without the confirm box, which closes it."""
    stale = await redis_store.get_json(redis_store.key(admin_protocol.CORE)) is None
    runs = await published.runs()
    servers = await published.servers()
    names = await redis_store.redis().hgetall(redis_store.key(admin_protocol.USERS))
    rows = []
    for run in runs:
        label, colour = STATES[run["state"]]
        rows.append({
            "id": run["id"],
            "server": servers.get(run["guild"], {}).get("name") or run["guild"] or "Unknown server",
            # Only the id is published: phase 5 brings channel names.
            "channel": run["channel"],
            "who": (fresh_name(names.get(run["user"])) or run["user"]) if run["user"] else "automatic",
            "kind": KINDS[run["kind"]],
            "request": run["request"],
            "age": duration(run["started"]),
            "started": _started(run["started"]),
            "state": label,
            "colour": colour,
            "status": run["status"],
            "turns": _plural(run["turns"], "turn"),
            "tokens": f"{run['tokens']:,} token{'' if run['tokens'] == 1 else 's'}",
            "cancel": not stale and run["state"] not in published.ENDED_STATES and run["id"] != handled,
        })
    return {"rows": rows, "stale": stale}


async def _press(request: Request, user: User, run_id: str, kind: str) -> tuple[str, dict | None]:
    """Sends the cancel if there is something to send it to, and records the
    press. (the outcome, the run as it was published)."""
    run = await published.run(run_id)
    if await redis_store.get_json(redis_store.key(admin_protocol.CORE)) is None:
        outcome = "not sent"
    elif run is None:
        outcome = "finished"
    else:
        answer = await commands.send(kind, {"run": run_id}, user.id)
        outcome = answer["data"].get("outcome")
        if not answer["ok"] and answer["text"] == commands.NO_ANSWER:
            outcome = "no answer"
        elif not answer["ok"] or outcome not in _FROM_CORE:
            outcome = "failed"
    detail = ""
    if run is not None:
        detail = f"{run['kind']}, channel {run['channel']}, user {run['user'] or 'none'}"
    await audit.record(request, kind, target=run_id, guild=run["guild"] if run else "",
                       new=outcome, detail=detail)
    return outcome, run


@router.get("/running")
async def running(request: Request, user: User = Depends(require("runs.read"))):
    return render(request, "running.html", **await _context())


@router.get("/running/live")
async def running_live(request: Request, user: User = Depends(require("runs.read", poll=True))):
    return render(request, "partials/running_live.html", **await _context())


@router.post("/running/{run_id}/cancel")
async def cancel(request: Request, run_id: str, user: User = Depends(require("runs.cancel"))):
    if _BRAIN_ID.fullmatch(run_id):
        kind = "brain.cancel"
    elif _WORKFLOW_ID.fullmatch(run_id):
        kind = "workflow.cancel"
    else:
        raise HTTPException(404)
    outcome, run = await _press(request, user, run_id, kind)
    text, level = OUTCOMES[outcome]
    text += "."
    if run is not None:
        servers = await published.servers()
        server = servers.get(run["guild"], {}).get("name") or run["guild"] or "an unknown server"
        text += f" That was the {'workflow' if run['kind'] == 'workflow' else 'brain call'} in {server}."
    htmx = bool(request.headers.get("hx-request"))
    return render(request, "partials/running_result.html" if htmx else "running.html",
                  notice=text, level=level, oob=htmx, **await _context(run_id))
