import asyncio
import os
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from redis.exceptions import WatchError

from classes import redis_client
from classes.user_memory import UserMemory, digest

@pytest.fixture
def mock_redis(monkeypatch):
    mock_redis_instance = MagicMock()
    mock_redis_instance.get = AsyncMock()
    monkeypatch.setenv('REDIS_HOST', 'localhost')
    monkeypatch.setattr('redis.asyncio.Redis', MagicMock(return_value=mock_redis_instance))
    # The clients are shared and cached (classes/redis_client.py), so the
    # cache must be dropped either side of the patch or the first test's
    # mock would be handed to every later one.
    redis_client.reset_clients()
    yield mock_redis_instance
    redis_client.reset_clients()

@pytest.mark.asyncio
async def test_get_returns_deduped_set(mock_redis):
    # Simulate redis returning a JSON array with duplicates
    data = ['a', 'b', 'a', 'c']
    mock_redis.get.return_value = json.dumps(data)
    um = UserMemory(user_id=1, guild_id=2)
    result = set(await um.get())
    assert result == set(['a', 'b', 'c'])

@pytest.mark.asyncio
async def test_get_returns_none_when_no_data(mock_redis):
    mock_redis.get.return_value = None
    um = UserMemory(user_id=1, guild_id=2)
    result = await um.get()
    assert result is None

@pytest.mark.asyncio
async def test_get_returns_empty_set_when_empty_list(mock_redis):
    mock_redis.get.return_value = json.dumps([])
    um = UserMemory(user_id=1, guild_id=2)
    result = await um.get()
    assert result == list()

# To run this pytest file from the command line, use:
# PYTHONPATH=$(pwd) pytest core/tests/user_memory_tests.py


@pytest.mark.asyncio
async def test_get_keeps_the_order_memories_were_saved_in(mock_redis):
    # The persona is shown the NEWEST memories, so the order matters.
    mock_redis.get.return_value = json.dumps(["old", "mid", "old", "new"])
    assert await UserMemory(user_id=1, guild_id=2).get() == ["old", "mid", "new"]


# --- changes made at the same moment -----------------------------------------
# Every change is one WATCH/MULTI on the person's key.
class _Pipe:
    def __init__(self, redis):
        self.redis, self.seen, self.queued = redis, None, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def watch(self, key):
        self.seen = (key, self.redis.writes)

    async def unwatch(self):
        self.seen = None

    async def get(self, key):
        value = self.redis.data.get(key)
        await asyncio.sleep(0)   # lets the other change read the same value
        return value

    def multi(self):
        self.queued = []

    def set(self, key, value):
        self.queued.append((key, value))

    def delete(self, key):
        self.queued.append((key, None))

    async def execute(self):
        await asyncio.sleep(0)
        if self.seen[1] != self.redis.writes:
            raise WatchError()
        for key, value in self.queued:
            self.redis.write(key, value)


class _Redis:
    def __init__(self, memories=None):
        self.data, self.writes = {}, 0
        if memories is not None:
            self.data["guild:2:user:1"] = memories

    def write(self, key, value):
        self.writes += 1
        if value is None:
            self.data.pop(key, None)
        else:
            self.data[key] = value

    def pipeline(self, transaction=True):
        return _Pipe(self)

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, key):
        self.write(key, None)


def _memory(redis):
    return UserMemory(user_id=1, guild_id=2, redis=redis)


def _together(*changes):
    async def run():
        return await asyncio.gather(*changes)
    return asyncio.run(run())


def test_two_appends_at_once_keep_both():
    redis = _Redis('["old"]')
    _together(_memory(redis).append("a"), _memory(redis).append("b"))
    stored = json.loads(redis.data["guild:2:user:1"])
    assert stored[0] == "old" and sorted(stored[1:]) == ["a", "b"]


def test_a_remove_and_an_append_at_once_do_not_undo_each_other():
    redis = _Redis('["old", "keep"]')
    removed, _ = _together(_memory(redis).remove("old"), _memory(redis).append("new"))
    assert removed is True
    assert json.loads(redis.data["guild:2:user:1"]) == ["keep", "new"]


def test_a_clear_during_an_append_is_not_undone():
    redis = _Redis('["old"]')
    _together(_memory(redis).append("new"), _memory(redis).clear())
    assert json.loads(redis.data["guild:2:user:1"]) == ["new"]


def test_clear_if_leaves_a_value_that_changed():
    redis = _Redis('["old"]')
    drawn = digest(redis.data["guild:2:user:1"])
    _, cleared = _together(_memory(redis).append("new"), _memory(redis).clear_if(drawn))
    assert cleared is None and json.loads(redis.data["guild:2:user:1"]) == ["old", "new"]
    assert _together(_memory(redis).clear_if(digest(redis.data["guild:2:user:1"]))) == [2]
    assert not redis.data
    assert _together(_memory(redis).clear_if(drawn)) == [None]


@pytest.mark.parametrize("stored", ["not json", "5", "null", "true", "[{}]"])
def test_an_append_never_writes_over_what_it_cannot_read(stored):
    redis = _Redis(stored)
    with pytest.raises((ValueError, TypeError)):
        asyncio.run(_memory(redis).append("new"))
    assert redis.data["guild:2:user:1"] == stored


def test_a_change_that_keeps_losing_gives_up():
    class _Always(_Pipe):
        async def execute(self):
            raise WatchError()

    redis = _Redis()
    redis.pipeline = lambda transaction=True: _Always(redis)
    with pytest.raises(RuntimeError):
        asyncio.run(_memory(redis).append("new"))
    assert not redis.data
