"""What core tells the dashboard it knows (docs/admin-plan.md, section 7).

The dashboard cannot ask Discord or this process, so core writes to Redis:
its state (`core`, every few seconds, expiring so a dead core shows), the
servers' names (`guilds`) and a user's name when it was asked for (`users`).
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

from classes import admin_protocol as protocol, llm_lanes, runtime_settings, settings_registry as registry

logger = logging.getLogger(__name__)

_OFF_WORDS = ("", "0", "false", "no", "off")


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
                guild_count: int, rev: int, restart_pending: dict, invalid: dict, features: dict) -> dict:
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
    }


def _unavailable(guild) -> bool:
    """In a Discord outage a server has its id and nothing else, so what was
    written before is better than what it says now."""
    return getattr(guild, "unavailable", False)


def _guild(guild) -> str:
    icon = getattr(guild, "icon", None)
    return protocol.guild_entry(guild.name, icon.url if icon else None, guild.member_count)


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
            except Exception as exc:
                self._guilds_dirty = True
                self._failed("a server's name", exc)

    async def remove_guild(self, guild_id) -> None:
        async with self._guild_lock:
            try:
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
