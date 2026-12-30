import asyncio
import fnmatch
import json
import logging

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError, ResponseError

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
        self.drop_after = None  # calls that succeed before one of them fails

    def _check(self):
        if self.drop_after is not None:
            self.drop_after -= 1
            if self.drop_after < 0:
                self.drop_after = None
                raise RedisConnectionError("dropped")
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

    async def eval(self, script, numkeys, global_key, origin_key, name, value, origin):
        # The import's script, run in one step as Redis runs a script.
        assert script == settings_sync._COPY_SCRIPT and numkeys == 2
        self._check()
        target = self.hashes.setdefault(global_key, {})
        if name in target:
            return 0
        target[name] = value
        self.hashes.setdefault(origin_key, {})[name] = origin
        return 1

    async def scan_iter(self, match=None, count=None):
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


@pytest.mark.asyncio
async def test_a_slow_hook_is_stopped_alone_and_does_not_fail_the_reload(caplog):
    calls = []

    async def slow():
        await asyncio.sleep(10)

    async def takes_longer_than_the_redis_limit():
        await asyncio.sleep(0.1)
        calls.append("lanes")

    settings_sync.on_change(registry.HOOK_BLOCKLIST, slow)
    settings_sync.on_change(registry.HOOK_BLOCKLIST, lambda: calls.append("blocklist"))
    settings_sync.on_change(registry.HOOK_LANES, takes_longer_than_the_redis_limit)
    redis = FakeRedis()
    sync = SettingsSync(redis, instance=INSTANCE, environ={}, hook_timeout=0.3)
    await sync.reload()
    redis.hashes[GLOBAL] = {"BLOCKED_USER_IDS": "123456", "LLM_CHAT_RESERVED": "2"}
    report = await sync.reload(timeout=0.02)
    assert report.changed == {"BLOCKED_USER_IDS", "LLM_CHAT_RESERVED"}
    assert calls == ["blocklist", "lanes"]
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "'blocklist' settings hook" in errors[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("calls_before_the_drop", range(8))
async def test_a_dropped_connection_never_leaves_a_copy_without_its_origin(calls_before_the_drop):
    redis, sync = make(environ={"BRAIN_MAX_TURNS": "60", "SHOW_THINKING": "1"})
    redis.drop_after = calls_before_the_drop
    await sync.start(attempts=2, delay=0)
    assert set(redis.hashes[ORIGIN]) == set(redis.hashes[GLOBAL]) == {"BRAIN_MAX_TURNS", "SHOW_THINKING"}


@pytest.mark.asyncio
async def test_a_value_set_by_hand_gets_no_origin():
    redis, sync = make(environ={"BRAIN_MAX_TURNS": "60"})
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "60"}
    await sync.import_from_chart()
    assert redis.hashes.get(ORIGIN, {}) == {}


def errors_in(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_emptied_stored_settings_keep_the_last_values(caplog):
    calls = []
    settings_sync.on_change(registry.HOOK_BLOCKLIST, lambda: calls.append("blocklist"))
    redis, sync = make(environ={"BLOCKED_USER_IDS": ""})
    redis.hashes[GLOBAL] = {"BLOCKED_USER_IDS": "123456"}
    await sync.reload()
    redis.hashes.clear()
    for _ in range(3):
        await sync.reload()
    assert rs.env()["BLOCKED_USER_IDS"] == "123456"
    assert calls == [] and len(errors_in(caplog)) == 1

    redis.hashes[GLOBAL] = {"BLOCKED_USER_IDS": "654321"}
    await sync.reload()
    assert rs.env()["BLOCKED_USER_IDS"] == "654321"
    assert calls == ["blocklist"] and "back in Redis" not in "".join(r.getMessage() for r in errors_in(caplog))

    redis.hashes.clear()      # a second time is logged again
    await sync.reload()
    assert len(errors_in(caplog)) == 2


@pytest.mark.asyncio
async def test_an_empty_hash_at_the_first_load_is_a_fresh_install(caplog):
    redis, sync = make()
    await sync.start(delay=0)
    await sync.reload()
    assert rs.active() and errors_in(caplog) == []


@pytest.mark.asyncio
async def test_the_poll_loads_values_that_come_back_with_the_same_rev():
    redis, sync = make()
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "20"}
    await sync.reload()
    task = await running(sync)
    await until(lambda: redis.subscribers)
    redis.hashes.clear()
    await redis.publish(CHANGED, "x")
    await until(lambda: sync._gone)
    assert rs.env()["BRAIN_MAX_TURNS"] == "20"
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "60"}    # no INCR, no PUBLISH
    await until(lambda: rs.env()["BRAIN_MAX_TURNS"] == "60")
    await stop(task)


@pytest.mark.asyncio
async def test_a_hook_cancelled_from_elsewhere_does_not_end_the_loop(caplog):
    """A hook that awaits a task something else cancelled raises
    CancelledError, which `except Exception` does not catch: the loop that
    keeps the block list current must outlive it, and the next hook still runs."""
    ran = []

    async def cancelled_inside():
        task = asyncio.get_running_loop().create_task(asyncio.sleep(60))
        task.cancel()
        await task

    settings_sync.on_change(registry.HOOK_BLOCKLIST, cancelled_inside)
    settings_sync.on_change(registry.HOOK_QUEUE_WORKERS, lambda: ran.append("workers"))
    with caplog.at_level("ERROR"):
        await settings_sync._run_hooks({"BLOCKED_USER_IDS", "QUEUE_WORKERS"}, 5.0)
    assert ran == ["workers"]
    assert "was cancelled" in caplog.text


@pytest.mark.asyncio
async def test_core_shutting_down_still_cancels_through_a_hook():
    started = asyncio.Event()

    async def slow():
        started.set()
        await asyncio.sleep(60)

    settings_sync.on_change(registry.HOOK_BLOCKLIST, slow)
    task = asyncio.get_running_loop().create_task(settings_sync._run_hooks({"BLOCKED_USER_IDS"}, 30.0))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


class BadKeyRedis(FakeRedis):
    """Keys in `bad` hold something else than a hash, as Redis would say."""

    def __init__(self):
        super().__init__()
        self.bad = set()
        self.error = "WRONGTYPE Operation against a key holding the wrong kind of value"

    async def hgetall(self, name):
        if name in self.bad:
            raise ResponseError(self.error)
        return await super().hgetall(name)


@pytest.mark.asyncio
async def test_one_servers_bad_key_does_not_stop_the_reload(caplog):
    redis, sync = make(BadKeyRedis())
    good, bad = rs.guild_key(INSTANCE, 222), rs.guild_key(INSTANCE, 333)
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "60"}
    redis.hashes[good] = {"BRAIN_MAX_TURNS": "70"}
    redis.hashes[bad] = {"BRAIN_MAX_TURNS": "80"}
    redis.bad.add(bad)
    await sync.start(attempts=1)
    assert rs.env(222)["BRAIN_MAX_TURNS"] == "70" and rs.env(333)["BRAIN_MAX_TURNS"] == "60"
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "61"}
    await sync.reload()
    assert rs.env(333)["BRAIN_MAX_TURNS"] == "61"
    assert [r for r in caplog.records if bad in r.getMessage()] and caplog.text.count(bad) == 1
    redis.bad.clear()
    await sync.reload()
    assert rs.env(333)["BRAIN_MAX_TURNS"] == "80"


@pytest.mark.asyncio
async def test_a_server_key_that_turns_bad_keeps_the_overrides_last_loaded():
    """A switch a server had off must not come back on because its key broke."""
    redis, sync = make(BadKeyRedis())
    key = rs.guild_key(INSTANCE, 333)
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "60"}
    redis.hashes[key] = {"SKILLS_ENABLED": "0"}
    await sync.start(attempts=1)
    assert rs.env(333)["SKILLS_ENABLED"] == "0"
    redis.bad.add(key)
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "61"}
    await sync.reload()
    await sync.reload()
    assert rs.env(333)["SKILLS_ENABLED"] == "0" and rs.env(333)["BRAIN_MAX_TURNS"] == "61"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["NOPERM this user has no permissions to run the 'hgetall' command",
                                   "BUSY Redis is busy running a script", "MASTERDOWN Link with MASTER is down"])
async def test_any_other_refusal_of_a_server_key_fails_the_load(error):
    """Only "not a hash" is skipped: a Redis that refuses the read for another
    reason must not read as a server with no overrides."""
    redis, sync = make(BadKeyRedis())
    key = rs.guild_key(INSTANCE, 333)
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "60"}
    redis.hashes[key] = {"SKILLS_ENABLED": "0"}
    await sync.start(attempts=1)
    redis.bad.add(key)
    redis.error = error
    redis.hashes[GLOBAL] = {"BRAIN_MAX_TURNS": "61"}
    with pytest.raises(ResponseError):
        await sync.reload()
    assert rs.env(333)["SKILLS_ENABLED"] == "0" and rs.env(333)["BRAIN_MAX_TURNS"] == "60"


@pytest.mark.asyncio
async def test_a_bad_global_key_still_fails_the_load():
    redis, sync = make(BadKeyRedis())
    redis.bad.add(GLOBAL)
    with pytest.raises(ResponseError):
        await sync.reload()
