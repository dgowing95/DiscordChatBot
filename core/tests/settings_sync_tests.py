import asyncio
import fnmatch
import json
import logging

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from classes import runtime_settings as rs
from classes import settings_registry as registry
from classes import settings_sync
from classes.settings_sync import SettingsSync, StartupFailed

GUILD = 111111
INSTANCE = "test-bot"


def key(part):
    return rs.key(INSTANCE, part)


GLOBAL, CHART, ORIGIN, REV, CHANGED = (key(p) for p in (rs.GLOBAL, rs.CHART, rs.ORIGIN, rs.REV, rs.CHANGED))


class FakePubSub:
    def __init__(self, redis):
        self.redis = redis
        self.queue = asyncio.Queue()
        self.channels = set()

    async def subscribe(self, channel):
        self.redis._check()
        self.channels.add(channel)
        self.redis.subscribers.append(self)

    async def get_message(self, ignore_subscribe_messages=False, timeout=0):
        self.redis._check()
        try:
            return await asyncio.wait_for(self.queue.get(), timeout)
        except asyncio.TimeoutError:
            return None

    async def aclose(self):
        if self in self.redis.subscribers:
            self.redis.subscribers.remove(self)


class FakeRedis:
    def __init__(self):
        self.hashes = {}
        self.values = {}
        self.subscribers = []
        self.down = False
        self.pubsub_down = False
        self.failures = 0     # calls still to fail

    def _check(self):
        if self.failures > 0:
            self.failures -= 1
            raise RedisConnectionError("away")
        if self.down:
            raise RedisConnectionError("away")

    async def get(self, name):
        self._check()
        return self.values.get(name)

    async def incr(self, name):
        self._check()
        self.values[name] = str(int(self.values.get(name, 0)) + 1)

    async def hgetall(self, name):
        self._check()
        return dict(self.hashes.get(name, {}))

    async def hset(self, name, field=None, value=None, mapping=None):
        self._check()
        target = self.hashes.setdefault(name, {})
        if field is not None:
            target[field] = value
        target.update(mapping or {})

    async def hsetnx(self, name, field, value):
        self._check()
        target = self.hashes.setdefault(name, {})
        if field in target:
            return 0
        target[field] = value
        return 1

    async def hdel(self, name, *fields):
        self._check()
        for field in fields:
            self.hashes.get(name, {}).pop(field, None)

    async def scan_iter(self, match=None):
        self._check()
        for name in list(self.hashes):
            if self.hashes[name] and fnmatch.fnmatchcase(name, match):
                yield name

    def pubsub(self):
        if self.pubsub_down:
            raise RedisConnectionError("no pubsub")
        return FakePubSub(self)

    async def publish(self, channel, message):
        for sub in self.subscribers:
            if channel in sub.channels:
                sub.queue.put_nowait({"type": "message", "channel": channel, "data": message})


@pytest.fixture(autouse=True)
def _no_hooks():
    settings_sync.reset()
    yield
    settings_sync.reset()


def make(redis=None, environ=None):
    redis = redis or FakeRedis()
    return redis, SettingsSync(redis, instance=INSTANCE, environ=environ if environ is not None else {})


async def until(condition):
    for _ in range(400):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("never happened")


async def running(sync, **kwargs):
    kwargs.setdefault("poll", 0.02)
    kwargs.setdefault("retry", 0.01)
    return asyncio.create_task(sync.run_forever(**kwargs))


async def stop(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_the_instance_label_comes_from_the_environment():
    assert SettingsSync(FakeRedis(), environ={"WORKSPACE_INSTANCE": "ns-bot"}).instance == "ns-bot"
    assert SettingsSync(FakeRedis(), environ={}).instance == "dcb-dev"


@pytest.mark.asyncio
async def test_import_copies_the_environment_and_records_the_origin():
    redis, sync = make(environ={"BRAIN_MAX_TURNS": " 60 ", "BLOCKED_USER_IDS": "", "REDIS_HOST": "x"})
    redis.hashes[CHART] = {"SHOW_THINKING": "1"}   # no longer set
    await sync.import_from_chart()
    assert redis.hashes[CHART] == {"BRAIN_MAX_TURNS": "60", "BLOCKED_USER_IDS": ""}
    assert redis.hashes[GLOBAL] == {"BRAIN_MAX_TURNS": "60", "BLOCKED_USER_IDS": ""}
    origin = json.loads(redis.hashes[ORIGIN]["BRAIN_MAX_TURNS"])
    assert origin.pop("at")
    assert origin == {"source": "chart", "by": "", "chart": "60"}
    await sync.reload()
    assert rs.env()["BLOCKED_USER_IDS"] == ""


@pytest.mark.asyncio
async def test_import_is_safe_to_repeat_and_never_overwrites():
    environ = {"BRAIN_MAX_TURNS": "60", "SHOW_THINKING": "1"}
    redis, sync = make(environ=environ)
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "5"}
    redis.hashes[rs.guild_key(INSTANCE, GUILD)] = {"SHOW_THINKING": "0"}
    await sync.import_from_chart()
    before = {name: dict(value) for name, value in redis.hashes.items()}
    await sync.import_from_chart()
    assert redis.hashes == before
    assert redis.hashes[GLOBAL] == {"BRAIN_MAX_TURNS": "5", "SHOW_THINKING": "1"}
    assert list(redis.hashes[ORIGIN]) == ["SHOW_THINKING"]
    assert redis.hashes[rs.guild_key(INSTANCE, GUILD)] == {"SHOW_THINKING": "0"}

    environ["SHOW_THINKING"] = "0"
    await sync.import_from_chart()
    assert redis.hashes[CHART]["SHOW_THINKING"] == "0"
    assert redis.hashes[GLOBAL]["SHOW_THINKING"] == "1"


@pytest.mark.asyncio
async def test_an_invalid_env_value_is_not_imported(caplog):
    redis, sync = make(environ={"BRAIN_MAX_TURNS": "lots"})
    await sync.import_from_chart()
    assert redis.hashes.get(GLOBAL, {}) == {}
    assert redis.hashes[CHART] == {"BRAIN_MAX_TURNS": "lots"}
    assert "BRAIN_MAX_TURNS" in caplog.text
    await sync.reload()
    assert rs.env()["BRAIN_MAX_TURNS"] == "lots"    # the parser decides, as today


@pytest.mark.asyncio
async def test_reload_picks_up_global_and_server_values():
    redis, sync = make()
    redis.values[REV] = "4"
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "20"}
    redis.hashes[rs.guild_key(INSTANCE, GUILD)] = {"BRAIN_MAX_TURNS": "30"}
    redis.hashes[rs.guild_key("another-bot", GUILD)] = {"SHOW_THINKING": "1"}
    await sync.reload()
    assert rs.rev() == 4
    assert rs.env()["BRAIN_MAX_TURNS"] == "20"
    assert rs.env(GUILD)["BRAIN_MAX_TURNS"] == "30"
    assert rs.env(GUILD).get("SHOW_THINKING") is None


@pytest.mark.asyncio
async def test_hooks_run_once_per_hook_for_changed_settings_only():
    calls = []

    def broken():
        raise RuntimeError("boom")

    async def later():
        calls.append("lanes")

    settings_sync.on_change(registry.HOOK_BLOCKLIST, broken)
    settings_sync.on_change(registry.HOOK_BLOCKLIST, lambda: calls.append("blocklist"))
    settings_sync.on_change(registry.HOOK_LANES, later)
    settings_sync.on_change(registry.HOOK_QUEUE_WORKERS, lambda: calls.append("workers"))
    redis, sync = make()
    redis.hashes[GLOBAL] = {"BLOCKED_USER_IDS": "123456", "QUEUE_WORKERS": "2"}
    await sync.reload()
    assert calls == []      # not at the first load
    redis.hashes[GLOBAL].update({"BLOCKED_USER_IDS": "654321", "LLM_CHAT_RESERVED": "2"})
    await sync.reload()
    assert sorted(calls) == ["blocklist", "lanes"]
    await sync.reload()
    assert sorted(calls) == ["blocklist", "lanes"]


@pytest.mark.asyncio
async def test_a_warning_is_logged_once_until_the_value_changes(caplog):
    redis, sync = make()
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "lots", "GONE_SETTING": "1"}
    redis.hashes[rs.guild_key(INSTANCE, GUILD)] = {"SHOW_THINKING": "maybe"}

    def warnings():
        count = len([r for r in caplog.records if r.levelno == logging.WARNING])
        caplog.clear()
        return count

    await sync.reload()
    assert warnings() == 3
    await sync.reload()
    assert warnings() == 0
    redis.hashes[GLOBAL]["BRAIN_MAX_TURNS"] = "more"
    await sync.reload()
    assert warnings() == 1


@pytest.mark.asyncio
async def test_start_retries_and_then_succeeds():
    redis, sync = make(environ={"BRAIN_MAX_TURNS": "60"})
    redis.failures = 2
    await sync.start(attempts=3, delay=0)
    assert rs.env()["BRAIN_MAX_TURNS"] == "60"


@pytest.mark.asyncio
async def test_start_gives_up_when_redis_is_down():
    redis, sync = make()
    redis.down = True
    with pytest.raises(StartupFailed):
        await sync.start(attempts=3, delay=0)
    assert not rs.active()


@pytest.mark.asyncio
async def test_a_bad_stored_block_list_stops_the_start():
    redis, sync = make()
    redis.hashes[GLOBAL] = {"BLOCKED_USER_IDS": "oops"}
    with pytest.raises(StartupFailed, match="not a Discord user id") as info:
        await sync.start(attempts=3, delay=10)   # not retried
    assert isinstance(info.value.__cause__, rs.Unsafe)


@pytest.mark.asyncio
async def test_the_module_start_keeps_one_instance(monkeypatch):
    monkeypatch.setenv("WORKSPACE_INSTANCE", INSTANCE)
    monkeypatch.setenv("BRAIN_MAX_TURNS", "61")
    assert settings_sync.current() is None
    redis = FakeRedis()
    sync = await settings_sync.start(redis)
    assert settings_sync.current() is sync
    assert redis.hashes[GLOBAL]["BRAIN_MAX_TURNS"] == "61"
    assert rs.active()


@pytest.mark.asyncio
async def test_the_loop_reloads_on_a_published_change():
    redis, sync = make()
    await sync.reload()
    task = await running(sync, poll=60)
    await until(lambda: redis.subscribers)
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "60"}
    await redis.publish(CHANGED, "x")
    await until(lambda: rs.env().get("BRAIN_MAX_TURNS") == "60")
    await stop(task)
    assert redis.subscribers == []


@pytest.mark.asyncio
async def test_the_rev_poll_reloads_without_pubsub():
    redis, sync = make()
    await sync.reload()
    redis.pubsub_down = True
    task = await running(sync)
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "60"}
    await redis.incr(REV)
    await until(lambda: rs.env().get("BRAIN_MAX_TURNS") == "60")
    await stop(task)


@pytest.mark.asyncio
async def test_a_redis_error_keeps_the_last_values_and_the_loop_goes_on(caplog):
    redis, sync = make()
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "20"}
    await sync.reload()
    task = await running(sync)
    await until(lambda: redis.subscribers)
    redis.down = True
    await asyncio.sleep(0.1)
    assert rs.env()["BRAIN_MAX_TURNS"] == "20"
    assert not task.done()
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "60"}
    redis.down = False
    await until(lambda: rs.env()["BRAIN_MAX_TURNS"] == "60")
    await stop(task)
