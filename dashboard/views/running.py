"""The Running work page (docs/admin-plan.md, 6.3): every brain call and
workflow running now, and the Cancel button.

**Nothing old is shown as live.** The `runs` hash has no expiry of its own, so
when core's state is gone the list is marked as out of date and offers no
Cancel.

**Only the longest running are drawn**, ROWS_MAX of them, and the page says
how many more there are.

**Cancel waits for the answer** in the request itself (dashboard/commands.py).
Waiting holds no thread, only this one browser request, and a cancel normally
answers in under a second. "Did not answer" means it will not happen later.
Every press is one audit entry, `brain.cancel` or `workflow.cancel`, with the
outcome in `new`: also when the answer could not be read ("unknown"), since
the bot may have carried the command out. The request's text is not logged: it comes from a server's
conversation (the bot's own wording of what was asked, or the words given to
/task), not from the operator.

A plain form post is answered with a redirect, so that a reload does not press
again. The address carries only the outcome's code, the kind of work and the
server's id; the words are looked up when the page is drawn.

The list redraws every 5 seconds. Each row's confirm box has `hx-preserve`, so
one that is open stays open.
"""
import logging
import re
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from classes import admin_protocol

from dashboard import audit, auth, commands, published, redis_store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views.blocked import fresh_name

router = APIRouter()
log = logging.getLogger("dashboard.running")

ROWS_MAX = 200

# The id's shape says which command cancels it (admin_protocol).
_BRAIN_ID = re.compile(r"[0-9a-f]{32}")
_WORKFLOW_ID = re.compile(r"[0-9a-f]{10}")
_SERVER_ID = re.compile(r"[1-9][0-9]{4,24}")

# The kind of work a press was about -> what the notice calls it.
_WORK = {"brain": "brain call", "workflow": "workflow"}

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
    "unknown": ("The answer could not be read, so it may have been stopped. "
                "Look at the list to see", "warn"),
}
_FROM_CORE = admin_protocol.CANCEL_OUTCOMES
# After these the run goes on as it was, so its row keeps the confirm box.
_TRY_AGAIN = ("failed", "no answer")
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


def _going(runs: list) -> list:
    """Those not ended yet: a workflow stays listed for a moment after."""
    return [run for run in runs if run["state"] not in published.ENDED_STATES]


def per_server(runs: list) -> Counter:
    """Server id (text) -> how much is running there, for the Servers list."""
    return Counter(run["guild"] for run in _going(runs))


def summary(runs: list) -> dict | None:
    """For the Overview, or None when nothing is running. `runs` is
    published.runs(), so the first one has run the longest."""
    going = _going(runs)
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
    if runs is None:
        return {"unread": True}
    servers = await published.servers()
    names = await redis_store.get_hash(redis_store.key(admin_protocol.USERS)) or {}
    channels = await published.channel_names((run["guild"], run["channel"]) for run in runs[:ROWS_MAX])
    rows = []
    for run in runs[:ROWS_MAX]:
        label, colour = STATES[run["state"]]
        rows.append({
            "id": run["id"],
            "server": servers.get(run["guild"], {}).get("name") or run["guild"] or "Unknown server",
            "channel": channels.get((run["guild"], run["channel"])) or run["channel"],
            "who": ((fresh_name(names.get(run["user"]))[:published.NAME_MAX] or run["user"])
                    if run["user"] else "automatic"),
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
    return {"rows": rows, "stale": stale, "more": max(0, len(runs) - ROWS_MAX)}


async def _press(request: Request, user: User, run_id: str, kind: str,
                 server: str = "") -> tuple[str, dict | None]:
    """Sends the cancel, unless the bot is not reporting, and records the
    press. A run that is not listed is sent too: core's list is written again
    after a Redis outage, so only core can say it has finished. (the outcome,
    the run as it was published). `server` is the id a route checked, for a
    page about one server: it is checked against and recorded when the run is
    not listed."""
    if server and not _SERVER_ID.fullmatch(server):
        raise HTTPException(404)
    run = await published.run(run_id)
    # The server comes from Redis: anything but an id counts as no server.
    guild = run["guild"] if run and _SERVER_ID.fullmatch(run["guild"]) else None
    if not auth.can(user, "runs.cancel", guild or server or None):
        raise HTTPException(403)
    if await redis_store.get_json(redis_store.key(admin_protocol.CORE)) is None:
        outcome = "not sent"
    else:
        try:
            answer = await commands.send(kind, {"run": run_id}, user.id)
        except Exception:
            # The bot may have the command already: the press is still recorded.
            log.exception("could not read the answer to %s %s", kind, run_id)
            outcome = "unknown"
        else:
            outcome = answer["data"].get("outcome")
            if not answer["ok"] and answer["text"] == commands.NO_ANSWER:
                outcome = "no answer"
            elif not answer["ok"] or outcome not in _FROM_CORE:
                outcome = "failed"
    detail = ""
    if run is not None:
        detail = f"{run['kind']}, channel {run['channel']}, user {run['user'] or 'none'}"
    try:
        await audit.record(request, kind, target=run_id, guild=run["guild"] if run else server,
                           new=outcome, detail=detail)
    except Exception:
        # record() writes its log line first, so the press is on record there.
        log.exception("could not add %s %s to the audit log", kind, run_id)
    return outcome, run


async def _notice(outcome: str, work: str, guild: str) -> dict:
    """What the page says about a press; {} for an outcome that is not one.
    `work` is a key of _WORK, or "" when the run was not listed."""
    if outcome not in OUTCOMES:
        return {}
    text, level = OUTCOMES[outcome]
    text += "."
    if work in _WORK:
        try:
            server = (await published.servers()).get(guild, {}).get("name")
        except Exception:
            server = None
        if not server:
            server = guild if _SERVER_ID.fullmatch(guild) else "an unknown server"
        text += f" That was the {_WORK[work]} in {server}."
    return {"notice": text, "level": level}


@router.get("/running")
async def running(request: Request, press: str = "", work: str = "", server: str = "",
                  user: User = Depends(require("runs.read"))):
    return render(request, "running.html", **await _notice(press, work, server), **await _context())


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
    work = "" if run is None else "workflow" if run["kind"] == "workflow" else "brain"
    guild = run["guild"] if run and _SERVER_ID.fullmatch(run["guild"]) else ""
    htmx = bool(request.headers.get("hx-request"))
    # The press is made: from here a Redis that fails costs the list, not the
    # answer.
    try:
        context = await _context("" if outcome in _TRY_AGAIN else run_id)
    except Exception:
        log.exception("could not read the running work after %s %s", kind, run_id)
        context = None
    if htmx:
        template = "partials/running_result.html" if context else "partials/running_notice.html"
        return render(request, template, oob=True, **await _notice(outcome, work, guild), **context or {})
    if context is None:
        return render(request, "running.html", unread=True, **await _notice(outcome, work, guild))
    query = {"press": outcome, "work": work, "server": guild}
    return RedirectResponse("/running?" + urlencode({k: v for k, v in query.items() if v}),
                            status_code=303)
