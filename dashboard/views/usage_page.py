"""The Usage page (docs/admin-plan.md, 6.3 and 12): what core counted per server
and per day (classes/usage_counters.py), for the last 7, 30 or 90 days. It only
reads, and nothing on it is shown in Discord.

**A bounded read.** The all-servers totals come from their own daily hashes, so
they need one key a day. The servers are shown a page at a time, sized so that
a request reads at most about KEYS_MAX keys of them.

Everything read from Redis is untrusted: a number that is not a sensible one is
not added, a key of the wrong type is said, and names are plain text.
"""
import math
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request

from classes import usage_counters as usage

from dashboard import auth, published, redis_store
from dashboard.app import render
from dashboard.auth import User, require

router = APIRouter()

RANGES = (7, 30, 90)
KEYS_MAX = 600
SERVERS_MAX = 50
_GUILD_RE = re.compile(r"[1-9][0-9]{16,19}")
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_NUMBER_MAX = 1e15

# (field, column) in the order the tables show them.
COLUMNS = (("messages", "Messages"), ("replies", "Replies"), ("brain_calls", "Brain calls"),
           ("workflows", "Workflows"), ("images", "Images"), ("tokens_in", "Tokens in"),
           ("tokens_out", "Tokens out"), ("cost", "Reported cost"))


def _range(request: Request) -> int:
    try:
        days = int(request.query_params.get("days", ""))
    except ValueError:
        return RANGES[0]
    return days if days in RANGES else RANGES[0]


def _dates(days: int) -> list:
    """The last `days` UTC dates, newest first."""
    today = datetime.fromtimestamp(redis_store.now(), timezone.utc).date()
    return [(today - timedelta(days=back)).isoformat() for back in range(days)]


def _numbers(stored: dict) -> dict:
    found = {}
    for field in usage.FIELDS:
        try:
            value = float(stored[field])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(value) and 0 <= value <= _NUMBER_MAX:
            found[field] = value
    return found


def _sum(days: list) -> dict:
    total: dict = {}
    for numbers in days:
        for field, value in numbers.items():
            total[field] = total.get(field, 0) + value
    return total


def _cells(numbers: dict) -> list:
    cells = []
    for field, _ in COLUMNS:
        if field == "cost":
            # A field nothing added to is absent: no provider said.
            cells.append(f"${numbers[field]:,.4f}" if field in numbers else "not reported")
        else:
            cells.append(f"{int(numbers.get(field, 0)):,}")
    return cells


async def _read(servers: list, dates: list) -> tuple:
    """(server -> one dict of numbers per date, keys that could not be read)."""
    keys = [usage.day_key(server, day) for server in servers for day in dates]
    try:
        async with redis_store.redis().pipeline(transaction=False) as pipe:
            for name in keys:
                pipe.hgetall(name)
            replies = await pipe.execute(raise_on_error=False)
    except UnicodeDecodeError:
        # One value that is not text fails them all: read them one by one.
        replies = [await redis_store.get_hash(name) for name in keys]
    unread = sum(1 for reply in replies if not isinstance(reply, dict))
    size = len(dates)
    return ({server: [_numbers(reply) if isinstance(reply, dict) else {}
                      for reply in replies[at * size:(at + 1) * size]]
             for at, server in enumerate(servers)}, unread)


async def _active(first: str) -> list | None:
    """The ids with something counted on or after `first`, the latest first;
    None when the list cannot be read."""
    stored = await redis_store.get_hash(usage.SERVERS_KEY)
    if stored is None:
        return None
    found = [(day, server) for server, day in stored.items()
             if (server == usage.NO_SERVER or _GUILD_RE.fullmatch(server))
             and _DATE_RE.fullmatch(day) and day >= first]
    found.sort(key=lambda item: item[1])
    found.sort(key=lambda item: item[0], reverse=True)
    return [server for _, server in found]


def _name(server: str, names: dict) -> str:
    if server == usage.NO_SERVER:
        return "No server"
    return names.get(server, {}).get("name", server)


def _day_rows(dates: list, days: list) -> list:
    return [{"date": day, "cells": _cells(numbers)} for day, numbers in zip(dates, days)]


@router.get("/usage")
async def usage_overview(request: Request, user: User = Depends(require("usage.read"))):
    days = _range(request)
    dates = _dates(days)
    totals, unread = await _read([usage.ALL], dates)
    active = await _active(dates[-1])
    listed = [s for s in active or []
              if s == usage.NO_SERVER or auth.can(user, "usage.read", s)]
    per_page = max(1, min(SERVERS_MAX, (KEYS_MAX - days) // days))
    pages = max(1, math.ceil(len(listed) / per_page))
    try:
        page = int(request.query_params.get("page", "1"))
    except ValueError:
        page = 1
    page = min(max(page, 1), pages)
    shown = listed[(page - 1) * per_page:page * per_page]
    read, missed = await _read(shown, dates) if shown else ({}, 0)
    names = await published.servers()
    rows = [{"id": server, "name": _name(server, names), "cells": _cells(_sum(read[server]))}
            for server in shown]
    return render(request, "usage.html", title="Usage", days=days, ranges=RANGES,
                  columns=[label for _, label in COLUMNS],
                  total=_cells(_sum(totals[usage.ALL])),
                  day_rows=_day_rows(dates, totals[usage.ALL]),
                  rows=rows, page=page, pages=pages, hidden=len(listed) - len(shown),
                  unread=unread + missed, list_unread=active is None)


def _one(request: Request, server: str, dates: list, read: dict, unread: int, name: str):
    days = len(dates)
    return render(request, "usage_server.html", title=f"Usage: {name}", name=name, id=server,
                  days=days, ranges=RANGES, columns=[label for _, label in COLUMNS],
                  total=_cells(_sum(read[server])), day_rows=_day_rows(dates, read[server]),
                  unread=unread)


async def _server_page(request: Request, server: str):
    dates = _dates(_range(request))
    read, unread = await _read([server], dates)
    return _one(request, server, dates, read, unread, _name(server, await published.servers()))


# Before the route below, which only takes a real server's id.
@router.get("/usage/none")
async def usage_no_server(request: Request, user: User = Depends(require("usage.read"))):
    return await _server_page(request, usage.NO_SERVER)


@router.get("/usage/{guild_id}")
async def usage_server(request: Request, guild_id: str,
                       user: User = Depends(require("usage.read", guild=True))):
    return await _server_page(request, guild_id)
