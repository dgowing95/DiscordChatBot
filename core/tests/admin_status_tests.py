"""What core publishes for the dashboard (classes/admin_status.py)."""
import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from classes import admin_protocol as protocol, admin_status, llm_lanes, runtime_settings as rs

INSTANCE = "test-bot"
CORE, GUILDS, USERS = (protocol.key(INSTANCE, part) for part in (protocol.CORE, protocol.GUILDS, protocol.USERS))
GUILD, OTHER_GUILD = 111111, 222222


class FakeRedis:
    def __init__(self):
        self.values, self.ttls, self.hashes = {}, {}, {}
        self.down = False

    def _check(self):
        if self.down:
            raise RedisConnectionError("away")

    async def set(self, name, value, ex=None):
        self._check()
        self.values[name], self.ttls[name] = value, ex

    async def hset(self, name, field=None, value=None, mapping=None):
        self._check()
        target = self.hashes.setdefault(name, {})
        if field is not None:
            target[field] = value
        target.update(mapping or {})

    async def hkeys(self, name):
        self._check()
        return list(self.hashes.get(name, {}))

    async def hdel(self, name, *fields):
        self._check()
        for field in fields:
            self.hashes.get(name, {}).pop(field, None)


@pytest.fixture(autouse=True)
def _lanes():
    llm_lanes.reset()
    yield
    llm_lanes.reset()


def _status(redis, **kwargs):
    defaults = dict(queue=lambda: {"waiting": 0, "size": 10, "workers": 2},
                    brain=lambda: {"in_use": 0, "limit": 3}, guild_count=lambda: 3,
                    environ={}, now=lambda: 1000.0)
    return admin_status.AdminStatus(redis, INSTANCE, **{**defaults, **kwargs})


def _guild(guild_id, name="Example server", icon=None, members=5):
    return SimpleNamespace(id=guild_id, name=name, member_count=members,
                           icon=SimpleNamespace(url=icon) if icon else None)


def _servers(redis):
    return {field: json.loads(value) for field, value in redis.hashes.get(GUILDS, {}).items()}


@pytest.mark.asyncio
async def test_core_has_every_key_of_the_contract():
    redis = FakeRedis()
    llm_lanes.configure_host("http://llm:8080", 4, 1)
    await llm_lanes.lanes_for("http://llm:8080").acquire(llm_lanes.BRAIN)
    rs.load({"QUEUE_MAX_SIZE": "10"}, base={}, rev=11)
    rs.load({"QUEUE_MAX_SIZE": "20", "BRAIN_MAX_TURNS": "none"},
            {GUILD: {"QUEUE_WORKERS": "3"}}, base={}, rev=12)

    await _status(redis, environ={"APP_VERSION": "v3.12", "VOICE_ENABLED": "1",
                                  "IMAGE_GEN_ENABLED": "0"}).publish_core()

    state = json.loads(redis.values[CORE])
    invalid = state.pop("invalid")
    assert state == {
        "version": "v3.12", "started": 1000.0, "at": 1000.0,
        "queue": {"waiting": 0, "size": 10, "workers": 2},
        "brain": {"in_use": 0, "limit": 3},
        "lanes": [{"host": "http://llm:8080", "slots": 4, "chat_reserved": 1, "in_use": 1}],
        "guild_count": 3,
        "rev": 12,
        "restart_pending": {"QUEUE_MAX_SIZE": {"running": "10", "saved": "20"}},
        "chart_features": {"IMAGE_GEN_ENABLED": False, "VOICE_ENABLED": True},
    }
    assert [(entry["guild"], entry["name"]) for entry in invalid] == [
        (None, "BRAIN_MAX_TURNS"), (str(GUILD), "QUEUE_WORKERS")]
    assert all(entry["reason"] for entry in invalid)
    assert redis.ttls[CORE] == protocol.CORE_TTL_SECONDS == 30


def test_a_value_that_is_not_stored_is_null():
    state = admin_status.core_status(
        version="dev", started=0, at=0, queue={}, brain={}, lanes=[], guild_count=0, rev=0,
        restart_pending={"QUEUE_MAX_SIZE": (None, "20")}, invalid={}, features={})
    assert state["restart_pending"] == {"QUEUE_MAX_SIZE": {"running": None, "saved": "20"}}


@pytest.mark.asyncio
async def test_without_a_version_or_lanes():
    redis = FakeRedis()
    await _status(redis).publish_core()
    state = json.loads(redis.values[CORE])
    assert state["version"] == "dev" and state["lanes"] == []


@pytest.mark.parametrize("raw", [None, "", " ", "0", "false", "No", "off", "1", "true", "yes"])
def test_chart_features_follows_the_rule_that_picks_the_value(raw):
    environ = {} if raw is None else {"VOICE_ENABLED": raw, "IMAGE_GEN_ENABLED": raw}
    features = admin_status.chart_features(environ)
    for setting in rs.registry.SETTINGS:
        if setting.needs_chart:
            assert features[setting.name] == rs._chart_on(setting, environ)


@pytest.mark.asyncio
async def test_the_servers_are_listed_and_the_ones_left_meanwhile_go():
    redis = FakeRedis()
    redis.hashes[GUILDS] = {"999999": "{}"}
    status = _status(redis)
    icon = "https://cdn.discordapp.com/icons/111111/abc.png"

    await status.publish_guilds(lambda: [_guild(GUILD, icon=icon), _guild(OTHER_GUILD, members=None)])

    assert _servers(redis) == {
        str(GUILD): {"name": "Example server", "icon": icon, "members": 5},
        str(OTHER_GUILD): {"name": "Example server", "icon": "", "members": 0},
    }
    await status.publish_guilds(lambda: [])
    assert _servers(redis) == {}


@pytest.mark.asyncio
async def test_an_unavailable_server_keeps_the_entry_it_has():
    redis = FakeRedis()
    status = _status(redis)
    await status.set_guild(_guild(GUILD))
    away = SimpleNamespace(id=GUILD, name="", icon=None, member_count=None, unavailable=True)
    await status.publish_guilds(lambda: [away])
    await status.set_guild(away)
    assert _servers(redis)[str(GUILD)]["name"] == "Example server"


@pytest.mark.asyncio
async def test_a_server_joined_renamed_and_left():
    redis = FakeRedis()
    status = _status(redis)
    await status.set_guild(_guild(GUILD))
    await status.set_guild(_guild(GUILD, name="Renamed server"))
    assert _servers(redis)[str(GUILD)]["name"] == "Renamed server"
    await status.remove_guild(GUILD)
    assert _servers(redis) == {}


@pytest.mark.asyncio
async def test_a_users_name_is_kept_with_its_time():
    redis = FakeRedis()
    await _status(redis).set_user(333333, "Example user")
    assert json.loads(redis.hashes[USERS]["333333"]) == {"name": "Example user", "at": 1000.0}


@pytest.mark.asyncio
async def test_an_outage_is_logged_once_and_the_servers_are_written_again(caplog):
    redis = FakeRedis()
    status = _status(redis)
    redis.down = True
    with caplog.at_level(logging.INFO, logger="classes.admin_status"):
        await status.publish_guilds(lambda: [_guild(GUILD)])   # must not raise
        await status.set_guild(_guild(GUILD))
        await status.remove_guild(GUILD)
        await status.tick()
        await status.tick()
        assert [r.levelname for r in caplog.records] == ["WARNING"]
        redis.down = False
        await status.tick()
    assert CORE in redis.values and str(GUILD) in _servers(redis)


@pytest.mark.asyncio
async def test_the_loop_goes_on_at_its_interval_past_errors(monkeypatch):
    redis = FakeRedis()
    status = _status(redis)
    redis.down = True
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        redis.down = False
        if len(waits) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(admin_status.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await status.run_forever()
    assert waits == [10, 10] and CORE in redis.values
