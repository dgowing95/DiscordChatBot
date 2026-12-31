"""Daily usage counters per server, for the dashboard's Usage page
(docs/admin-plan.md, section 12).

Counting is on only while a UsageCounters is started, which core does only
with the dashboard on. Off, `count` and `count_tokens` return at once.

A count is an addition in memory: no await, and it never raises, so it cannot
slow or break a reply. One task writes what has added up every few seconds, in
one transaction. What could not be written waits for the next write, so a
Redis outage loses nothing until MAX_BUCKETS is reached; a crash loses what
was not yet written.

**Not twice.** The transaction also stores its batch's id, and a batch whose
write was not answered is only sent again when that id is not there. The
transaction is sent watching the id: redis-py re-sends one on its own after a
lost connection or a timeout, which would add a batch twice, but raises
instead while it watches a key.

Keys (days are UTC, each lasting KEEP_DAYS after its last write):

    dcb:usage:v1:<server id | none | all>:<date>   hash of FIELDS
    dcb:usage:v1:servers                           server -> its newest date
    dcb:usage:v1:flush:<process>                   the last batch written

`all` is every server added up, so the page's totals need no read per server.
`none` is work no server could be told for. A field nothing added to is
absent; `cost` is absent until a provider reports one.

Pure: stdlib and runtime_settings only. The dashboard imports the names here.
"""
import asyncio
import logging
import math
import time
import uuid
from datetime import datetime, timezone

from classes import runtime_settings

logger = logging.getLogger(__name__)

FIELDS = ("messages", "replies", "brain_calls", "workflows", "images",
          "tokens_in", "tokens_out", "cost")
PREFIX = "dcb:usage:v1"
SERVERS_KEY = f"{PREFIX}:servers"
NO_SERVER = "none"
ALL = "all"
KEEP_DAYS = 90
TTL_SECONDS = KEEP_DAYS * 86400
FLUSH_SECONDS = 5
FINAL_FLUSH_SECONDS = 5
# (server, date) pairs held while Redis cannot be written.
MAX_BUCKETS = 5000
_MARKER_SECONDS = 7 * 86400

_CURRENT = object()     # count(): no server given


def day_key(server, date: str) -> str:
    return f"{PREFIX}:{server}:{date}"


def date_of(at: float) -> str:
    """The UTC date of a unix time, as the keys spell it."""
    return datetime.fromtimestamp(at, timezone.utc).date().isoformat()


def _server(guild_id) -> str:
    if guild_id is _CURRENT:
        guild_id = runtime_settings.current_guild.get()
    try:
        number = int(guild_id)
    except (TypeError, ValueError):
        return NO_SERVER
    return str(number) if number > 0 else NO_SERVER


class UsageCounters:
    def __init__(self, redis, *, clock=time.time):
        self.redis = redis
        self.clock = clock
        self._pending: dict = {}        # (server, date) -> {field: amount}
        self._unconfirmed = None        # (batch id, batch) not known to be written
        self._marker = f"{PREFIX}:flush:{uuid.uuid4().hex}"
        self._lock = asyncio.Lock()
        self._full = False

    def add(self, server: str, amounts: dict) -> None:
        date = date_of(self.clock())
        for name in (server, ALL):
            bucket = self._pending.get((name, date))
            if bucket is None:
                if len(self._pending) >= MAX_BUCKETS:
                    if not self._full:
                        logger.warning("Usage: too much is waiting to be written; some is not counted")
                        self._full = True
                    continue
                bucket = self._pending[(name, date)] = {}
            for field, amount in amounts.items():
                bucket[field] = bucket.get(field, 0) + amount

    async def flush(self) -> None:
        """Writes what has added up. Raises when Redis cannot take it."""
        async with self._lock:
            if self._unconfirmed is not None:
                await self._write(*self._unconfirmed)
                self._unconfirmed = None
            if not self._pending:
                return
            batch, self._pending, self._full = self._pending, {}, False
            self._unconfirmed = (uuid.uuid4().hex, batch)
            await self._write(*self._unconfirmed)
            self._unconfirmed = None

    async def _write(self, batch_id: str, batch: dict) -> None:
        newest: dict = {}
        async with self.redis.pipeline(transaction=True) as pipe:
            await pipe.watch(self._marker)      # never re-sent by the client
            try:
                written = await pipe.get(self._marker) == batch_id
            except Exception as exc:   # redis-py's ResponseError; no import, to stay pure
                if not str(exc).startswith("WRONGTYPE"):
                    raise
                written = False   # not a marker of ours: the SET below replaces it
            if written:
                return                          # written, only the answer was lost
            pipe.multi()
            pipe.set(self._marker, batch_id, ex=_MARKER_SECONDS)
            for (server, date), amounts in batch.items():
                key = day_key(server, date)
                for field, amount in amounts.items():
                    if field == "cost":
                        pipe.hincrbyfloat(key, field, amount)
                    else:
                        pipe.hincrby(key, field, amount)
                pipe.expire(key, TTL_SECONDS)
                if server != ALL:
                    newest[server] = max(date, newest.get(server, date))
            if newest:
                pipe.hset(SERVERS_KEY, mapping=newest)
                pipe.expire(SERVERS_KEY, TTL_SECONDS)
            await pipe.execute()

    async def run_forever(self) -> None:
        failing = False
        while True:
            await asyncio.sleep(FLUSH_SECONDS)
            try:
                await self.flush()
                failing = False
            except Exception as e:
                # A cancel that lands while a watched pipeline is cleaning up
                # comes out as redis-py's own error: it must still end the loop.
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError from e
                if not failing:
                    logger.warning(f"Usage: could not write the counters, trying again: {e}")
                failing = True

    async def close(self) -> None:
        """The last write at a clean stop. Never raises."""
        try:
            await asyncio.wait_for(self.flush(), FINAL_FLUSH_SECONDS)
        except Exception as e:
            logger.warning(f"Usage: the last counts were not written: {e}")


_counters: UsageCounters | None = None


def start(redis, **kwargs) -> UsageCounters:
    """Turns counting on. The caller runs `run_forever` and calls `close`.
    `redis` must give text back, not bytes (redis_client.text_client): a batch
    already written is known by its id."""
    global _counters
    _counters = UsageCounters(redis, **kwargs)
    return _counters


def stop() -> None:
    global _counters
    _counters = None


def _add(amounts: dict, guild_id) -> None:
    try:
        _counters.add(_server(guild_id), amounts)
    except Exception as e:
        logger.warning(f"Usage: could not count: {e}")


def count(field: str, guild_id=_CURRENT) -> None:
    """One more of `field`, for `guild_id`, else the current server."""
    if _counters is not None:
        _add({field: 1}, guild_id)


def count_tokens(tally, guild_id=_CURRENT) -> None:
    """One model call's token_usage.Tally. A cost the provider reported is
    counted even when it is 0; one it did not report leaves no field."""
    if _counters is None:
        return
    amounts = {}
    if tally.input > 0:
        amounts["tokens_in"] = tally.input
    if tally.output > 0:
        amounts["tokens_out"] = tally.output
    if tally.cost is not None and math.isfinite(tally.cost) and tally.cost >= 0:
        amounts["cost"] = float(tally.cost)
    if amounts:
        _add(amounts, guild_id)
