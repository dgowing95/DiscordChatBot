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


async def get_json(redis_key: str) -> dict | None:
    """One stored JSON object, or None. What is in Redis is never trusted: a
    key of another type reads as no object."""
    return admin_protocol.load(await _read(redis_key, redis().get(redis_key)))


async def get_hash(redis_key: str) -> dict | None:
    """A stored hash ({} when there is none), or None when the key is of
    another type."""
    return await _read(redis_key, redis().hgetall(redis_key))


async def get_field(redis_key: str, field: str) -> str | None:
    """One field of a hash, or None, also when the key is of another type."""
    return await _read(redis_key, redis().hget(redis_key, field))


async def _read(redis_key: str, reply):
    """The reply, or None for a key of another type. Any other refusal (no
    permission, still loading) is Redis failing, and is raised."""
    try:
        return await reply
    except ResponseError as exc:
        if not str(exc).startswith("WRONGTYPE"):
            raise
        log.warning("%s is of the wrong type and was not read", redis_key)
        return None
