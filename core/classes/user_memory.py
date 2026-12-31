"""A person's saved memories in one server: one JSON list of texts at
`guild:<guild id>:user:<user id>`, oldest first.

Every change is one WATCH/MULTI on that key, retried when something else wrote
meanwhile, so a memory saved, a memory removed and a clear never undo each
other: the brain can run two memory tools at once, and the dashboard deletes
from another process.

The dashboard uses this module too, so it needs only Redis.
"""
import asyncio
import hashlib
import json
import random

from redis.exceptions import WatchError

from classes.redis_client import lost_answer, text_client

RETRIES = 25
_KEEP, _DELETE = object(), object()


class MemoryBusy(RuntimeError):
    """Something else kept writing."""


def parse(value):
    """The memories in a stored value, or None for no value. Raises ValueError
    or TypeError for a value that is not JSON or cannot be iterated, and a
    change then leaves it as it is. A JSON object or string is not refused: it
    reads as its keys or characters, and an append writes those back as a
    list."""
    if value is None:
        return None
    # Order-keeping dedupe: the list is stored oldest first, and the persona is
    # shown the NEWEST memories (text_llm_handler trailing_block). list(set(...))
    # lost that order.
    return [m for m in dict.fromkeys(json.loads(value)) if isinstance(m, str)]


def digest(value: str) -> str:
    """Tells one stored value (or one memory) from another."""
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


class UserMemory:
    def __init__(self, user_id, guild_id, redis=None):
        self.user_id = user_id
        self.guild_id = guild_id
        self.key = f"guild:{self.guild_id}:user:{self.user_id}"
        self._redis = redis
        # The connection failed under a write, which may have been applied:
        # "nothing to do" on the next try may then mean "done".
        self.answer_lost = False

    @property
    def redis(self):
        # Shared, lazily-built client — see classes/redis_client.py. A
        # UserMemory is built per message and again inside each memory tool.
        return text_client() if self._redis is None else self._redis

    async def _change(self, build):
        """Runs build(stored_value) -> (new_text, _KEEP or _DELETE, result)
        inside WATCH/MULTI."""
        for _ in range(RETRIES):
            async with self.redis.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(self.key)
                    new, result = build(await pipe.get(self.key))
                    if new is _KEEP:
                        await pipe.unwatch()
                        return result
                    pipe.multi()
                    if new is _DELETE:
                        pipe.delete(self.key)
                    else:
                        pipe.set(self.key, new)
                    try:
                        await pipe.execute()
                    except WatchError as exc:
                        self.answer_lost = self.answer_lost or lost_answer(exc)
                        raise
                    return result
                except WatchError:
                    pass
            await asyncio.sleep(random.random() * 0.01)
        raise MemoryBusy("Memories are busy right now, please try again")

    async def append(self, new_data):
        def build(value):
            existing = parse(value) or []
            existing.append(new_data)
            return json.dumps(existing), None
        await self._change(build)

    async def raw(self):
        """The stored text, or None."""
        return await self.redis.get(self.key)

    async def get(self):
        return parse(await self.raw())

    async def remove(self, data):
        def build(value):
            memories = parse(value) or []
            if data not in memories:
                return _KEEP, False
            memories.remove(data)
            return json.dumps(memories), True
        return await self._change(build)

    async def clear(self):
        await self.redis.delete(self.key)

    async def clear_if(self, drawn: str) -> int | None:
        """Clears only when the stored value still has the digest `drawn`.
        Returns how many memories went, or None when it was left alone."""
        def build(value):
            if value is None or digest(value) != drawn:
                return _KEEP, None
            return _DELETE, len(parse(value))
        return await self._change(build)
