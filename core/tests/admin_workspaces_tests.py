"""Core's side of the dashboard's Workflows and Workspace tabs: the recent
index, the `workspaces` status and `workspace.reset`.

Run from the repo root: pytest core/tests/admin_workspaces_tests.py
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import main as m
from classes import admin_protocol as protocol, admin_status, runtime_settings as rs
from classes import workflow_store, workspace_lifecycle as wl
from classes.workflow_store import RECORD_TTL_SECONDS, WorkflowStore
from classes.workspace_manager import Workspaces
from workflow_store_tests import FakeRedis as WorkflowRedis

KEY = protocol.key("test-bot", protocol.WORKSPACES)
RECENT = workflow_store.recent_key(7)


# --- the recent-workflows index ----------------------------------------------------
class IndexRedis(WorkflowRedis):
    def __init__(self):
        super().__init__()
        self.ttls = {}

    async def expire(self, key, seconds):
        self.ttls[key] = seconds

    async def zremrangebyrank(self, key, start, end):
        zset = self.data.get(key, {})
        ordered = sorted(zset, key=zset.get)
        stop = len(ordered) + end + 1 if end < 0 else end + 1
        for member in ordered[start:max(stop, 0)]:
            del zset[member]


def _record(n, **changes):
    return {"id": f"{n:010x}", "guild_id": 7, "state": "done", "created_at": 1000.0 + n, **changes}


@pytest.mark.asyncio
async def test_with_the_dashboard_off_no_index_is_written(monkeypatch):
    monkeypatch.delenv("DASHBOARD_ENABLED", raising=False)
    redis = IndexRedis()
    await WorkflowStore(redis).save(_record(1))
    assert RECENT not in redis.data and not redis.ttls


@pytest.mark.asyncio
async def test_the_index_keeps_the_newest_fifty_by_start(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ENABLED", "1")
    redis = IndexRedis()
    store = WorkflowStore(redis)
    for n in range(55):
        await store.save(_record(n))
    await store.save(_record(10))     # saved again, too old to come back
    await store.save(_record(5))
    ids = sorted(redis.data[RECENT], key=redis.data[RECENT].get)
    assert ids == [f"{n:010x}" for n in range(5, 55)]
    assert redis.ttls[RECENT] == RECORD_TTL_SECONDS


@pytest.mark.asyncio
async def test_a_failing_index_never_fails_the_save(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ENABLED", "1")
    redis = IndexRedis()

    async def fail(*args, **kwargs):
        raise ConnectionError("down")

    redis.zadd = fail
    record = _record(1)
    assert await WorkflowStore(redis).save(record) is record
    assert await WorkflowStore(redis).get(7, record["id"])


# --- the workspaces status -----------------------------------------------------
class HashRedis:
    def __init__(self):
        self.data = {}
        self.down = False
        self.writes = 0

    def _check(self):
        if self.down:
            raise ConnectionError("down")

    async def delete(self, key):
        self._check()
        self.data.pop(key, None)

    async def hset(self, key, mapping):
        self._check()
        self.writes += 1
        self.data.setdefault(key, {}).update(mapping)

    async def hkeys(self, key):
        self._check()
        return list(self.data.get(key, {}))

    async def hdel(self, key, *fields):
        self._check()
        for field in fields:
            self.data.get(key, {}).pop(field, None)


def _shown(redis):
    return {guild: protocol.parse_workspace(text) for guild, text in redis.data.get(KEY, {}).items()}


@pytest.mark.asyncio
async def test_the_status_follows_the_workspaces():
    spaces = Workspaces(sandbox_client=object(), docker_client=object(), store=object(), redis=object(),
                        env={})
    redis = HashRedis()
    redis.data[KEY] = {"99": "left by the last process"}
    now = [0.0]
    publisher = admin_status.WorkspacePublisher(redis, "test-bot", states=spaces.states,
                                                clock=lambda: now[0])
    await publisher.tick()
    assert _shown(redis) == {}

    spaces.lifecycle.acquire("1", 0)              # starting
    await publisher.tick()
    assert _shown(redis) == {"1": {"running": False, "calls": 1, "reset_waiting": False}}
    spaces.lifecycle.started("1", 0)
    spaces.lifecycle.acquire("1", 0)
    assert spaces.lifecycle.request_reset("1") == "later"
    await publisher.tick()                        # a change is written at once
    assert _shown(redis) == {"1": {"running": True, "calls": 2, "reset_waiting": True}}

    writes = redis.writes
    await publisher.tick()                        # nothing changed
    assert redis.writes == writes

    redis.data.clear()                            # Redis came back empty
    redis.data[KEY] = {"99": "from an older copy"}
    now[0] += admin_status.RUN_INTERVAL_SECONDS
    await publisher.tick()
    assert list(_shown(redis)) == ["1"]

    spaces.lifecycle.stopped("1", wiped=True)
    await publisher.tick()
    assert _shown(redis) == {}


@pytest.mark.asyncio
async def test_a_failed_write_is_logged_once_and_the_hash_started_again(caplog):
    redis = HashRedis()
    states = {"1": (True, 0, False)}
    publisher = admin_status.WorkspacePublisher(redis, "test-bot", states=lambda: states)
    redis.down = True
    await publisher.tick()
    await publisher.tick()
    await publisher.clear()
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    redis.down = False
    redis.data[KEY] = {"99": "stale"}
    await publisher.tick()
    assert list(_shown(redis)) == ["1"]
    await publisher.clear()
    assert KEY not in redis.data


# --- workspace.reset -----------------------------------------------------------
@pytest.mark.parametrize("args", [{}, {"guild": 223456789012345678}, {"guild": "x"}, {"guild": "1\n"}])
def test_the_argument_is_checked(args):
    with pytest.raises(ValueError):
        protocol.validate("workspace.reset", args)


GUILD = "223456789012345678"


def _outcome(result):
    return json.loads(result)["data"]["outcome"]


@pytest.fixture
def known(monkeypatch):
    monkeypatch.setattr(m.client, "is_ready", lambda: True)
    monkeypatch.setattr(m.client, "get_guild", lambda guild_id: object() if guild_id == int(GUILD) else None)


def _spaces(monkeypatch, reset):
    monkeypatch.setattr("classes.workspace_manager.workspaces", lambda: SimpleNamespace(reset=reset))


@pytest.mark.asyncio
async def test_an_unknown_server_is_refused(monkeypatch, known):
    _spaces(monkeypatch, None)
    result = await m.reset_workspace({"guild": "233456789012345678"}, "")
    assert _outcome(result) == "unknown server" and not json.loads(result)["ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["now", "later"])
async def test_the_reset_says_which_it_was(monkeypatch, known, when):
    calls = []

    async def reset(guild_id):
        calls.append((guild_id, rs.current_guild.get()))
        return when

    _spaces(monkeypatch, reset)
    assert _outcome(await m.reset_workspace({"guild": GUILD}, "")) == when
    assert calls == [(int(GUILD), int(GUILD))]


@pytest.mark.asyncio
async def test_a_slow_reset_is_answered_and_never_cut_off(monkeypatch, known):
    monkeypatch.setattr(m, "RESET_ANSWER_SECONDS", 0.01)
    release, ended = asyncio.Event(), []

    async def reset(guild_id):
        await release.wait()
        ended.append(guild_id)
        return "now"

    _spaces(monkeypatch, reset)
    assert _outcome(await m.reset_workspace({"guild": GUILD}, "")) == "started"
    assert len(m._resets) == 1 and not ended
    release.set()
    await asyncio.wait(list(m._resets))
    await asyncio.sleep(0)
    assert ended == [int(GUILD)] and not m._resets


@pytest.mark.asyncio
async def test_even_a_cancelled_handler_leaves_the_reset_running(monkeypatch, known):
    release, ended = asyncio.Event(), []

    async def reset(guild_id):
        await release.wait()
        ended.append(guild_id)
        return "now"

    _spaces(monkeypatch, reset)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(m.reset_workspace({"guild": GUILD}, ""), 0.01)
    release.set()
    await asyncio.wait(list(m._resets))
    assert ended == [int(GUILD)]


@pytest.mark.asyncio
async def test_before_the_gateway_is_ready_nothing_is_reset(monkeypatch, known):
    monkeypatch.setattr(m.client, "is_ready", lambda: False)
    _spaces(monkeypatch, None)
    result = await m.reset_workspace({"guild": GUILD}, "")
    assert _outcome(result) == "starting" and not json.loads(result)["ok"]


# --- a reset at shutdown ---------------------------------------------------------
@pytest.fixture
def closing(monkeypatch, known):
    """A bot whose shutdown has only the workspaces to deal with."""
    from classes import workflows, workspace_manager
    ns = SimpleNamespace(release=asyncio.Event(), log=[], bot=m.Bot(intents=m.intents))

    async def reset(guild_id):
        await ns.release.wait()
        ns.log.append("reset")
        return "now"

    async def saves():
        ns.log.append("saves")
        ns.release.set()

    ns.spaces = SimpleNamespace(reset=reset, shutdown=saves)
    monkeypatch.setattr(workspace_manager, "workspaces", lambda: ns.spaces)
    monkeypatch.setattr(workflows, "shutdown", AsyncMock())
    monkeypatch.setattr(m, "RESET_ANSWER_SECONDS", 0.01)
    return ns


@pytest.mark.asyncio
async def test_shutdown_waits_for_a_reset_beside_the_saves(closing):
    await m.reset_workspace({"guild": GUILD}, "")
    # The reset ends only once the saves have run: one after the other would hang.
    await asyncio.wait_for(closing.bot._shut_down(), 1)
    assert closing.log == ["saves", "reset"]


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_for_ever_and_a_cut_off_reset_is_logged(closing, monkeypatch, caplog):
    monkeypatch.setattr(m, "RESET_SHUTDOWN_SECONDS", 0.01)
    closing.spaces.shutdown = AsyncMock()
    await m.reset_workspace({"guild": GUILD}, "")
    await asyncio.wait_for(closing.bot._shut_down(), 1)
    [task] = m._resets
    assert not task.done()
    task.cancel()                               # as the loop's end does
    await asyncio.wait([task])
    await asyncio.sleep(0)
    assert not m._resets
    [warning] = [r for r in caplog.records if "cut off" in r.getMessage()]
    assert warning.levelname == "WARNING" and GUILD in warning.getMessage()


def test_the_answer_comes_within_the_commands_limit():
    assert m.RESET_ANSWER_SECONDS < protocol.HANDLER_TIMEOUT_SECONDS
