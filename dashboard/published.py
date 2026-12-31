"""Reads what core publishes that more than one page shows: the servers' list
and the running work (docs/admin-plan.md, section 7).

Everything here is untrusted: a wrong shape is skipped, never an error page.
"""
import math

from classes import admin_protocol

from dashboard import redis_store

# A workflow stays listed for a moment in one of these; nothing is left to stop.
ENDED_STATES = ("done", "partial", "failed", "cancelled", "interrupted")
NAME_MAX = 100  # Discord's own limit on a server's name


def number(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return int(value) if math.isfinite(value) else None
    except OverflowError:  # a whole number of hundreds of digits
        return None


async def channel_names(pairs) -> dict:
    """(server id, channel id), both text -> the channel's name, for those core
    listed. A thread is not listed, so its id is shown instead."""
    wanted = sorted({(guild, channel) for guild, channel in pairs if guild and channel})
    if not wanted:
        return {}
    async with redis_store.redis().pipeline(transaction=False) as pipe:
        for guild, channel in wanted:
            pipe.hget(redis_store.key(admin_protocol.channels_part(guild)), channel)
        # A key of another type answers with its error, and names nothing.
        names = await pipe.execute(raise_on_error=False)
    return {pair: name[:NAME_MAX] for pair, name in zip(wanted, names) if isinstance(name, str) and name}


async def servers() -> dict:
    """Server id (text) -> {"name", "members"}."""
    stored = await redis_store.get_hash(redis_store.key(admin_protocol.GUILDS)) or {}
    found = {}
    for guild_id, text in stored.items():
        entry = admin_protocol.load(text)
        if entry is not None:
            found[guild_id] = {"name": str(entry.get("name") or guild_id)[:NAME_MAX],
                               "members": number(entry.get("members"))}
    return found


def _run(field: str, text) -> dict | None:
    entry = admin_protocol.parse_run(text)
    # A field is named after its run; one that is not was not written by core.
    return entry if entry is not None and entry["id"] == field else None


async def runs() -> list | None:
    """Every running brain call and workflow, longest running first. Out of
    date when core's state is gone: the caller says so. None when the key is
    of another type: what is running is then not known."""
    stored = await redis_store.get_hash(redis_store.key(admin_protocol.RUNS))
    if stored is None:
        return None
    found = [run for field, text in stored.items() if (run := _run(field, text))]
    return sorted(found, key=lambda run: (run["started"], run["id"]))


async def run(run_id: str) -> dict | None:
    return _run(run_id, await redis_store.get_field(redis_store.key(admin_protocol.RUNS), run_id))
