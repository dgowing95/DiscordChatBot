"""The dashboard's Redis: core's shared text client, the instance label and the
admin keys (classes.admin_protocol).

The client is looked up on every call rather than held by each module, so a
test (or a local run on another port) can put its own in with `use()`.
"""
import logging
import time

from redis.exceptions import ResponseError

from classes import admin_protocol, redis_client

from dashboard import config

log = logging.getLogger("dashboard.redis")

_client = None
_clock = time.time


def use(client=None, clock=None) -> None:
    """Puts in another client and clock; None goes back to the real ones."""
    global _client, _clock
    _client = client
    _clock = clock or time.time


def redis():
    """The async Redis client (str in, str out)."""
    return redis_client.text_client() if _client is None else _client


def instance() -> str:
    """WORKSPACE_INSTANCE, the label in every key. Core must have the same."""
    return config.current().instance


def now() -> float:
    """Unix seconds. Sessions and the bot's heartbeat are measured with it, so
    a test can move time."""
    return _clock()


def key(part: str) -> str:
    """An admin key of this instance, e.g. key(admin_protocol.GUILDS)."""
    return admin_protocol.key(instance(), part)


BATCH_KEYS = 50
BATCH_BYTES = 8_000_000     # read at once; one larger value goes alone
UNREADABLE = object()


async def capped_values(keys: list, cap: int):
    """(key, value) for many string keys, in few round trips and little memory:
    the sizes of BATCH_KEYS keys at once, then their values in groups of at
    most BATCH_BYTES. A value is the text, None for no key, or UNREADABLE for
    one over `cap` bytes, of another type or not UTF-8. Not in the keys' order.
    The caller must not keep the values."""
    for start in range(0, len(keys), BATCH_KEYS):
        batch = keys[start:start + BATCH_KEYS]
        async with redis().pipeline(transaction=False) as pipe:
            for each in batch:
                pipe.strlen(each)
            sizes = await pipe.execute(raise_on_error=False)
        group, total = [], 0
        for each, size in zip(batch, sizes):
            size = _reply(size)
            if size is UNREADABLE or size > cap:
                yield each, UNREADABLE
                continue
            if group and total + size > BATCH_BYTES:
                async for pair in _values(group):
                    yield pair
                group, total = [], 0
            group.append(each)
            total += size
        if group:
            async for pair in _values(group):
                yield pair


async def _values(keys: list):
    try:
        async with redis().pipeline(transaction=False) as pipe:
            for each in keys:
                pipe.get(each)
            values = await pipe.execute(raise_on_error=False)
    except UnicodeDecodeError:      # one of them: read each alone to find it
        values = [await _read(each, redis().get(each), UNREADABLE) for each in keys]
    for each, value in zip(keys, values):
        yield each, _reply(value)


def _reply(value):
    """One reply of a pipeline that does not raise: UNREADABLE for a key of
    another type. As in _read, any other refusal is raised."""
    if isinstance(value, Exception):
        if not str(value).startswith("WRONGTYPE"):
            raise value
        return UNREADABLE
    return value


async def get_json(redis_key: str) -> dict | None:
    """One stored JSON object, or None. What is in Redis is never trusted: a
    key of another type reads as no object."""
    return admin_protocol.load(await _read(redis_key, redis().get(redis_key)))


async def get_hash(redis_key: str) -> dict | None:
    """A stored hash ({} when there is none), or None when the key is of
    another type."""
    return await _read(redis_key, redis().hgetall(redis_key))


async def get_field(redis_key: str, field: str, unread=None) -> str | None:
    """One field of a hash, or None when there is none. `unread` is what a key
    or value that cannot be read gives, to tell the two apart."""
    return await _read(redis_key, redis().hget(redis_key, field), unread)


async def get_many(redis_keys: list) -> list:
    """One string per key, None for one that is missing or cannot be read."""
    if not redis_keys:
        return []
    try:
        return await redis().mget(redis_keys)
    except UnicodeDecodeError:
        # One value that is not text fails them all: read them one by one.
        return [await _read(name, redis().get(name)) for name in redis_keys]


async def get_entries(redis_key: str, newest: str, oldest: str, count: int) -> list | None:
    """A stream's entries from `newest` down to `oldest` (XREVRANGE's bounds),
    or None when the key is of another type."""
    return await _read(redis_key, redis().xrevrange(redis_key, max=newest, min=oldest, count=count))


async def get_list(redis_key: str, count: int) -> list | None:
    """A list's first `count` (at least 1) items, or None when the key is of another type."""
    return await _read(redis_key, redis().lrange(redis_key, 0, count - 1))


async def _read(redis_key: str, reply, unread=None):
    """The reply, or `unread` for a key of another type or a value that is not
    text (not UTF-8). Any other refusal (no permission, still loading) is Redis
    failing, and is raised."""
    try:
        return await reply
    except ResponseError as exc:
        if not str(exc).startswith("WRONGTYPE"):
            raise
        log.warning("%s is of the wrong type and was not read", redis_key)
        return unread
    except UnicodeDecodeError:
        log.warning("%s holds something that is not text and was not read", redis_key)
        return unread


async def get_length(redis_key: str) -> int | None:
    """The bytes a stored string has, without reading it (0 when there is
    none), or None for a key of another type."""
    return await _read(redis_key, redis().strlen(redis_key))


async def get_newest(redis_key: str, count: int) -> list | None:
    """The `count` (at least 1) members of a sorted set with the highest scores, newest
    first, or None for a key of another type."""
    return await _read(redis_key, redis().zrevrange(redis_key, 0, count - 1))
