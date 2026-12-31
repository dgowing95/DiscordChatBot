"""What core tells the dashboard it knows (docs/admin-plan.md, section 7).

The dashboard cannot ask Discord or this process, so core writes to Redis:
its state (`core`, every few seconds, expiring so a dead core shows), the
servers' names (`guilds`) and their channels' (`guild:<id>:channels`), a user's
name when it was asked for (`users`), the brain calls and workflows running now
(`runs`, RunPublisher) and the servers' workspaces (`workspaces`,
WorkspacePublisher).
Only used with the dashboard on.

This module knows no discord and no agents SDK: main.py hands in what needs
them (the queue, the brain's slots, the servers) as callables.

Nothing here may hurt the bot. A Redis error is logged once per outage and
tried again; the servers' list is then written again too, since what was
missed, or lost with a restarted Redis, is not sent twice by Discord.
"""
import asyncio
import json
import logging
import os
import time

from classes import (admin_protocol as protocol, brain_runs, llm_lanes, runtime_settings,
                     settings_registry as registry, workspace_snapshot_store)

logger = logging.getLogger(__name__)

_OFF_WORDS = ("", "0", "false", "no", "off")

CHANNEL_NAME_MAX = 100       # Discord's own limit
CHANNELS_PER_WRITE = 50      # servers per round trip when all are written

RUN_INTERVAL_SECONDS = 5.0   # a running call is written at most this often
RUN_TICK_SECONDS = 1.0       # and the list is looked at this often (workflows have no hook)
CLEAR_TIMEOUT_SECONDS = 2.0  # at shutdown: an unreachable Redis must not hold up the rest


def chart_features(environ) -> dict:
    """For each feature with its own pods, whether the chart installed it. The
    rule of runtime_settings for `needs_chart` settings: unset is the default,
    blank or an off word is off."""
    out = {}
    for setting in registry.SETTINGS:
        if setting.needs_chart:
            raw = environ.get(setting.name)
            out[setting.name] = (setting.default == "1" if raw is None
                                 else str(raw).strip().lower() not in _OFF_WORDS)
    return out


def lane_states() -> list:
    """One entry per self-hosted LLM server; empty when nothing is laned."""
    return [{"host": host, "slots": lanes.slots, "chat_reserved": lanes.chat_reserved,
             "in_use": sum(counts["in_use"] for counts in lanes.snapshot().values())}
            for host, lanes in sorted(llm_lanes.all_lanes().items())]


def core_status(*, version: str, started: float, at: float, queue: dict, brain: dict, lanes: list,
                guild_count: int, rev: int, restart_pending: dict, invalid: dict, features: dict,
                snapshot_max_bytes: int | None = None) -> dict:
    """The `core` JSON. `restart_pending` and `invalid` are as
    runtime_settings gives them; a None there means "not stored". Server ids
    are text, as everywhere between the two processes."""
    refused = sorted(invalid.items(), key=lambda item: (item[0][0] or 0, item[0][1]))
    return {
        "version": version,
        "started": started,
        "at": at,
        "queue": queue,
        "brain": brain,
        "lanes": lanes,
        "guild_count": guild_count,
        "rev": rev,
        "restart_pending": {name: {"running": running, "saved": saved}
                            for name, (running, saved) in sorted(restart_pending.items())},
        "invalid": [{"guild": None if guild_id is None else str(guild_id), "name": name, "reason": reason}
                    for (guild_id, name), reason in refused],
        "chart_features": features,
        # The chart's alone, so the dashboard cannot work it out itself.
        "snapshot_max_bytes": snapshot_max_bytes,
    }


def _unavailable(guild) -> bool:
    """In a Discord outage a server has its id and nothing else, so what was
    written before is better than what it says now."""
    return getattr(guild, "unavailable", False)


def _guild(guild) -> str:
    icon = getattr(guild, "icon", None)
    return protocol.guild_entry(guild.name, icon.url if icon else None, guild.member_count)


def _channels(guild) -> dict | None:
    """Channel id -> name, without the categories; None for a server that does
    not say its channels. Threads are left out: the dashboard shows their id."""
    channels = getattr(guild, "channels", None)
    if channels is None:
        return None
    return {str(channel.id): str(channel.name)[:CHANNEL_NAME_MAX] for channel in channels
            if str(getattr(channel, "type", "")) != "category"}


class AdminStatus:
    def __init__(self, redis, instance: str, *, queue, brain, guild_count, environ=None, now=time.time):
        """`queue`, `brain` and `guild_count` are callables giving the current
        values."""
        self.redis = redis
        self.instance = instance
        self.environ = os.environ if environ is None else environ
        self._queue, self._brain, self._guild_count = queue, brain, guild_count
        self._now = now
        self.started = now()
        # One writer of the servers' hash at a time, so a server joined while
        # the whole list is written is not taken off again as stale.
        self._guild_lock = asyncio.Lock()
        self._guild_source = None     # what the last publish_guilds was given
        self._guilds_dirty = False    # a write was missed: publish it all again
        self._failing = False

    def _key(self, part: str) -> str:
        return protocol.key(self.instance, part)

    def _failed(self, what: str, exc: Exception) -> None:
        log = logger.debug if self._failing else logger.warning
        log(f"Could not tell the dashboard {what}: {exc!r}")
        self._failing = True

    async def publish_core(self) -> None:
        """Raises on a Redis error (run_forever handles it)."""
        state = core_status(
            version=str(self.environ.get("APP_VERSION", "")).strip() or "dev",
            started=self.started,
            at=self._now(),
            queue=self._queue(),
            brain=self._brain(),
            lanes=lane_states(),
            guild_count=self._guild_count(),
            rev=runtime_settings.rev(),
            restart_pending=runtime_settings.restart_pending(),
            invalid=runtime_settings.invalid(),
            features=chart_features(self.environ),
            snapshot_max_bytes=workspace_snapshot_store.snapshot_max_bytes(self.environ),
        )
        await self.redis.set(self._key(protocol.CORE), json.dumps(state), ex=protocol.CORE_TTL_SECONDS)

    async def publish_guilds(self, guilds) -> None:
        """Makes the hash the servers `guilds()` gives now. Written first and
        pruned after, so the dashboard never reads it half empty. An unavailable
        server keeps the entry it has."""
        self._guild_source = guilds
        key = self._key(protocol.GUILDS)
        async with self._guild_lock:
            try:
                servers = list(guilds())
                entries = {str(guild.id): _guild(guild) for guild in servers if not _unavailable(guild)}
                if entries:
                    await self.redis.hset(key, mapping=entries)
                joined = {str(guild.id) for guild in servers}
                stale = [field for field in await self.redis.hkeys(key) if field not in joined]
                # Before the names are pruned: a failure here leaves the server
                # listed, so the next try still knows whose channels to remove.
                await self._write_channels(servers, gone=stale)
                if stale:
                    await self.redis.hdel(key, *stale)
                self._guilds_dirty = False
            except Exception as exc:
                self._guilds_dirty = True
                self._failed("the servers' names", exc)

    async def set_guild(self, guild) -> None:
        if _unavailable(guild):
            return
        async with self._guild_lock:
            try:
                await self.redis.hset(self._key(protocol.GUILDS), str(guild.id), _guild(guild))
                await self._write_channels([guild])
            except Exception as exc:
                self._guilds_dirty = True
                self._failed("a server's name", exc)

    async def _write_channels(self, guilds, gone=()) -> None:
        """Replaces each server's channel hash and removes those of the servers
        `gone`. Each batch is one transaction, so a hash is never read half
        written. An unavailable server keeps what it has. Under _guild_lock."""
        entries = [(guild.id, channels) for guild in guilds
                   if not _unavailable(guild) and (channels := _channels(guild)) is not None]
        entries += [(guild_id, {}) for guild_id in gone]
        for start in range(0, len(entries), CHANNELS_PER_WRITE):
            async with self.redis.pipeline(transaction=True) as pipe:
                for guild_id, channels in entries[start:start + CHANNELS_PER_WRITE]:
                    key = self._key(protocol.channels_part(guild_id))
                    pipe.delete(key)
                    if channels:
                        pipe.hset(key, mapping=channels)
                await pipe.execute()

    async def set_channels(self, guild) -> None:
        """A server's channels again, after one was made, renamed or deleted."""
        async with self._guild_lock:
            try:
                await self._write_channels([guild])
            except Exception as exc:
                self._guilds_dirty = True
                self._failed("a server's channels", exc)

    async def remove_guild(self, guild_id) -> None:
        async with self._guild_lock:
            try:
                await self._write_channels([], gone=[guild_id])
                await self.redis.hdel(self._key(protocol.GUILDS), str(guild_id))
            except Exception as exc:
                self._guilds_dirty = True
                self._failed("that a server was left", exc)

    async def set_user(self, user_id, name: str) -> None:
        """Raises on a Redis error: the command that asked is answered."""
        await self.redis.hset(self._key(protocol.USERS), str(user_id), protocol.user_entry(name, now=self._now()))

    async def tick(self) -> None:
        """One round of run_forever. Never raises an ordinary error."""
        try:
            await self.publish_core()
        except Exception as exc:
            self._failed("the bot's state", exc)
            return
        if self._failing:
            logger.info("Telling the dashboard the bot's state again")
            self._failing = False
            self._guilds_dirty = True
        if self._guilds_dirty and self._guild_source is not None:
            await self.publish_guilds(self._guild_source)

    async def run_forever(self, *, interval: float = protocol.CORE_INTERVAL_SECONDS) -> None:
        while True:
            await self.tick()
            await asyncio.sleep(interval)


def brain_entry(run: brain_runs.Run) -> str:
    """`request` is what the persona asked the brain for, in the model's words,
    and `status` can be model or search text: neither is what a user typed."""
    status, turns, tokens = run.details()
    return protocol.run_entry(id=run.id, kind=run.kind, guild=run.guild, channel=run.channel,
                              user=run.user, request=run.request, started=run.started,
                              state=run.state, status=status, turns=turns, tokens=tokens)


def workflow_entry(wf) -> str:
    """A classes/workflows.Workflow as a `runs` field. Its `request` is the
    brain's text, or the user's own words from /task."""
    asking = wf.question is not None and not wf.question.done()
    record = wf.record
    return protocol.run_entry(
        id=wf.id, kind="workflow", guild=wf.guild_id,
        channel=record.get("origin_channel_id") or record.get("thread_id"), user=record.get("requester_id"),
        request=" ".join(str(record.get("request", "")).split()), started=record.get("created_at", 0),
        state="asking" if asking else wf.state, turns=wf.turns, tokens=wf.tokens)


class RunPublisher:
    """Keeps the `runs` hash: one writer, so however often a call changes it
    is written when it starts, when it ends and then every
    RUN_INTERVAL_SECONDS. The hash is emptied first (what the last process
    left), again after an outage (Redis may be back from an older copy), and
    by clear() at a clean stop."""

    def __init__(self, redis, instance: str, *, workflows=lambda: (), clock=time.monotonic,
                 interval: float = RUN_INTERVAL_SECONDS):
        """`workflows()` gives the workflows running now."""
        self.redis = redis
        self.key = protocol.key(instance, protocol.RUNS)
        self.interval = interval
        self._workflows = workflows
        self._clock = clock
        self._written: dict[str, float] = {}   # id -> when it was last written
        self._emptied = False
        self._failing = False
        self._wake = asyncio.Event()

    def changed(self, run_id: str) -> None:
        """brain_runs' listener: a start or an end is written at once."""
        self._wake.set()

    def _failed(self, exc: Exception) -> None:
        log = logger.debug if self._failing else logger.warning
        log(f"Could not tell the dashboard what is running: {exc!r}")
        self._failing = True
        self._emptied = False

    async def tick(self) -> None:
        """One round. Never raises an ordinary error; what failed is tried
        again on the next."""
        try:
            if not self._emptied:
                await self.redis.delete(self.key)
                self._emptied = True
                self._written.clear()
            current = {run.id: (brain_entry, run) for run in brain_runs.all_runs()}
            current.update({wf.id: (workflow_entry, wf) for wf in self._workflows()})
            ended = [run_id for run_id in self._written if run_id not in current]
            if ended:
                await self.redis.hdel(self.key, *ended)
                for run_id in ended:
                    del self._written[run_id]
            now = self._clock()
            due = {run_id: build(item) for run_id, (build, item) in current.items()
                   if now - self._written.get(run_id, float("-inf")) >= self.interval}
            if due:
                await self.redis.hset(self.key, mapping=due)
                self._written.update(dict.fromkeys(due, now))
            self._failing = False
        except Exception as exc:
            self._failed(exc)

    async def clear(self) -> None:
        """At a clean stop, once run_forever is cancelled."""
        try:
            await asyncio.wait_for(self.redis.delete(self.key), CLEAR_TIMEOUT_SECONDS)
            self._written.clear()
        except Exception as exc:
            self._failed(exc)

    async def run_forever(self, *, tick: float = RUN_TICK_SECONDS) -> None:
        while True:
            self._wake.clear()
            await self.tick()
            try:
                await asyncio.wait_for(self._wake.wait(), tick)
            except asyncio.TimeoutError:
                pass


class WorkspacePublisher:
    """Keeps the `workspaces` hash, the way RunPublisher keeps `runs`: emptied
    first, after a failed write and by clear() at a clean stop. It only looks
    at the manager's state, from outside, so a slow or missing Redis never
    holds up a workspace. A change is written on the next tick; every
    `interval` all of it is written again and anything else taken off, so a
    Redis that came back empty or from an older copy is soon right."""

    def __init__(self, redis, instance: str, *, states, clock=time.monotonic,
                 interval: float = RUN_INTERVAL_SECONDS):
        """`states()` gives Workspaces.states()."""
        self.redis = redis
        self.key = protocol.key(instance, protocol.WORKSPACES)
        self.interval = interval
        self._states = states
        self._clock = clock
        self._written: dict[str, str] = {}
        self._full_at = float("-inf")
        self._emptied = False
        self._failing = False

    def _failed(self, exc: Exception) -> None:
        log = logger.debug if self._failing else logger.warning
        log(f"Could not tell the dashboard about the workspaces: {exc!r}")
        self._failing = True
        self._emptied = False

    async def tick(self) -> None:
        """One round. Never raises an ordinary error."""
        try:
            if not self._emptied:
                await self.redis.delete(self.key)
                self._emptied = True
                self._written = {}
                self._full_at = float("-inf")
            current = {guild: protocol.workspace_entry(*state) for guild, state in self._states().items()}
            now = self._clock()
            full = now - self._full_at >= self.interval
            known = await self.redis.hkeys(self.key) if full else self._written
            gone = [guild for guild in known if guild not in current]
            if gone:
                await self.redis.hdel(self.key, *gone)
            due = {guild: text for guild, text in current.items()
                   if full or self._written.get(guild) != text}
            if due:
                await self.redis.hset(self.key, mapping=due)
            self._written = current
            if full:
                self._full_at = now
            self._failing = False
        except Exception as exc:
            self._failed(exc)

    async def clear(self) -> None:
        """At a clean stop, once run_forever is cancelled."""
        try:
            await asyncio.wait_for(self.redis.delete(self.key), CLEAR_TIMEOUT_SECONDS)
            self._written = {}
        except Exception as exc:
            self._failed(exc)

    async def run_forever(self, *, tick: float = RUN_TICK_SECONDS) -> None:
        while True:
            await self.tick()
            await asyncio.sleep(tick)
