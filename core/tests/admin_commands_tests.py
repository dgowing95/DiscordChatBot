"""The dashboard's commands (classes/admin_commands.py) and core's
user.lookup handler. The stream is a small fake that answers as redis-py does."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from classes import admin_commands, admin_protocol as protocol

import main as m

INSTANCE = "test-bot"
STREAM = protocol.key(INSTANCE, protocol.COMMANDS)
USER = "123456789012345678"


class FakeRedis:
    def __init__(self):
        self.entries = []     # (id, fields)
        self.values, self.ttls = {}, {}
        self.failures = {}    # method name -> calls still to fail
        self.reads = 0

    def _check(self, method):
        if self.failures.get(method, 0) > 0:
            self.failures[method] -= 1
            raise RedisConnectionError("away")

    def add(self, fields) -> str:
        self.entries.append((f"{len(self.entries) + 1}-0", fields))
        return fields.get("id")

    async def xrevrange(self, name, count=None):
        assert name == STREAM and count == 1
        self._check("xrevrange")
        return self.entries[-1:]

    async def xread(self, streams, count=None, block=None):
        self._check("xread")
        self.reads += 1
        last = int(streams[STREAM].split("-")[0])
        new = self.entries[last:][:count]
        if not new:
            await asyncio.sleep(0.001)
            return []
        return [[STREAM, new]]

    async def set(self, name, value, ex=None):
        self._check("set")
        self.values[name], self.ttls[name] = value, ex

    def result(self, command_id):
        text = self.values.get(protocol.result_key(INSTANCE, command_id))
        return None if text is None else json.loads(text)


def lookup(at=None, user_id=USER):
    return protocol.command_fields("user.lookup", {"user_id": user_id}, "1000000", now=at)


async def echo(args, by):
    return protocol.result(True, args["user_id"])


def reader(redis, handler=echo, **kwargs):
    commands = admin_commands.CommandReader(redis, INSTANCE, **kwargs)
    commands.register("user.lookup", handler)
    return commands


async def run_until(commands, condition):
    task = asyncio.create_task(commands.run_forever(retry=0.001))
    try:
        async with asyncio.timeout(5):
            while not condition():
                assert not task.done(), task.exception()
                await asyncio.sleep(0.001)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def started(redis):
    """Waits until the loop has taken its start id and read once."""
    reads = redis.reads
    async with asyncio.timeout(5):
        while redis.reads <= reads:
            await asyncio.sleep(0.001)


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier", [0, 2])
async def test_only_commands_added_after_the_start_are_read(earlier):
    redis = FakeRedis()
    old = [redis.add(lookup()) for _ in range(earlier)]
    handled = AsyncMock(side_effect=echo)
    task = asyncio.create_task(reader(redis, handled).run_forever())
    await started(redis)
    new = redis.add(lookup())
    async with asyncio.timeout(5):
        while redis.result(new) is None:
            await asyncio.sleep(0.001)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert redis.result(new) == {"ok": True, "text": USER, "data": {}}
    assert redis.ttls[protocol.result_key(INSTANCE, new)] == protocol.RESULT_TTL_SECONDS
    handled.assert_awaited_once_with({"user_id": USER}, "1000000")
    assert all(redis.result(command_id) is None for command_id in old)


@pytest.mark.asyncio
async def test_an_old_command_gets_no_result():
    redis = FakeRedis()
    handled = AsyncMock(side_effect=echo)
    commands = reader(redis, handled)
    old = lookup(at=time.time() - protocol.COMMAND_MAX_AGE_SECONDS - 1)
    await commands.handle(old)
    assert redis.values == {}
    handled.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_command_that_waited_too_long_behind_another_is_dropped():
    redis = FakeRedis()
    clock = [1000.0]

    async def slow(args, by):
        clock[0] += 20
        return protocol.result(True, "done")

    commands = reader(redis, slow, now=lambda: clock[0])
    task = asyncio.create_task(commands.run_forever())
    await started(redis)
    first, second = redis.add(lookup(at=1000.0)), redis.add(lookup(at=1000.0))
    third = redis.add(lookup(at=1020.0))
    async with asyncio.timeout(5):
        while redis.result(third) is None:
            await asyncio.sleep(0.001)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert redis.result(first)["ok"] and redis.result(second) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"type": "bot.stop"},
    {"args": json.dumps({"user_id": "me"})},
    {"args": "not json"},
    {"args": "[" * 100000},
    {"at": "soon"},
])
async def test_a_bad_command_is_answered_not_carried_out(change):
    redis = FakeRedis()
    handled = AsyncMock(side_effect=echo)
    fields = {**lookup(), **change}
    await reader(redis, handled).handle(fields)
    answer = redis.result(fields["id"])
    assert answer["ok"] is False and answer["text"]
    handled.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_command_without_a_usable_id_gets_no_result():
    redis = FakeRedis()
    await reader(redis).handle({**lookup(), "id": "../core"})
    await reader(redis).handle({})
    assert redis.values == {}


@pytest.mark.asyncio
async def test_a_command_nobody_handles_is_answered():
    redis = FakeRedis()
    fields = lookup()
    await admin_commands.CommandReader(redis, INSTANCE).handle(fields)
    assert redis.result(fields["id"]) == {"ok": False, "text": admin_commands.FAILED, "data": {}}


async def raises(args, by):
    raise RuntimeError("boom")


async def hangs(args, by):
    await asyncio.Event().wait()


async def cancelled_elsewhere(args, by):
    other = asyncio.get_running_loop().create_future()
    other.cancel()
    await other


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [raises, hangs, cancelled_elsewhere])
async def test_a_failing_handler_is_answered_and_the_loop_goes_on(bad):
    redis = FakeRedis()
    calls = []

    async def handler(args, by):
        calls.append(args)
        if len(calls) == 1:
            return await bad(args, by)
        return await echo(args, by)

    commands = reader(redis, handler, handler_timeout=0.05)
    task = asyncio.create_task(commands.run_forever())
    await started(redis)
    first, second = redis.add(lookup()), redis.add(lookup())
    async with asyncio.timeout(5):
        while redis.result(second) is None:
            await asyncio.sleep(0.001)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert redis.result(first) == {"ok": False, "text": admin_commands.FAILED, "data": {}}
    assert redis.result(second)["ok"]


@pytest.mark.asyncio
async def test_shutting_down_during_a_command_ends_the_loop():
    redis = FakeRedis()
    running = asyncio.Event()

    async def handler(args, by):
        running.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(reader(redis, handler).run_forever())
    await started(redis)
    redis.add(lookup())
    await asyncio.wait_for(running.wait(), 5)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


@pytest.mark.asyncio
async def test_redis_errors_do_not_end_the_loop_or_replay_a_command():
    redis = FakeRedis()
    old = redis.add(lookup())
    # A failed start must be tried again, never read from the beginning.
    redis.failures = {"xrevrange": 2, "xread": 2}
    handled = AsyncMock(side_effect=echo)
    commands = reader(redis, handled)
    task = asyncio.create_task(commands.run_forever(retry=0.001))
    await started(redis)
    redis.failures = {"set": 1}
    lost, next_one = redis.add(lookup()), redis.add(lookup())
    async with asyncio.timeout(5):
        while redis.result(next_one) is None:
            await asyncio.sleep(0.001)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert handled.await_count == 2
    assert redis.result(old) is None and redis.result(lost) is None


# ---------------------------------------------------------------- user.lookup


def _user(global_name="Example Person", name="example"):
    return SimpleNamespace(global_name=global_name, name=name)


def _client(monkeypatch, cached=None, fetched=None):
    client = SimpleNamespace(get_user=MagicMock(return_value=cached), fetch_user=AsyncMock(),
                             admin_status=SimpleNamespace(set_user=AsyncMock()))
    if isinstance(fetched, Exception):
        client.fetch_user.side_effect = fetched
    else:
        client.fetch_user.return_value = fetched
    monkeypatch.setattr(m, "client", client)
    return client


async def _look_up():
    return json.loads(await m.lookup_user({"user_id": USER}, "1000000"))


@pytest.mark.asyncio
async def test_a_user_in_the_cache_is_not_fetched(monkeypatch):
    client = _client(monkeypatch, cached=_user())
    assert await _look_up() == {"ok": True, "text": "Example Person",
                                "data": {"id": USER, "name": "Example Person"}}
    client.get_user.assert_called_once_with(int(USER))
    client.fetch_user.assert_not_awaited()
    client.admin_status.set_user.assert_awaited_once_with(USER, "Example Person")


@pytest.mark.asyncio
async def test_a_user_not_in_the_cache_is_fetched(monkeypatch):
    client = _client(monkeypatch, fetched=_user(global_name=None))
    assert (await _look_up())["text"] == "example"
    client.fetch_user.assert_awaited_once_with(int(USER))


@pytest.mark.asyncio
async def test_a_user_that_does_not_exist(monkeypatch):
    missing = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown User")
    client = _client(monkeypatch, fetched=missing)
    assert await _look_up() == {"ok": False, "text": "No such user", "data": {}}
    client.admin_status.set_user.assert_not_awaited()


def test_the_handler_limit_is_the_one_the_dashboard_waits_for():
    commands = admin_commands.CommandReader(FakeRedis(), INSTANCE)
    assert commands.handler_timeout == protocol.HANDLER_TIMEOUT_SECONDS == 10
