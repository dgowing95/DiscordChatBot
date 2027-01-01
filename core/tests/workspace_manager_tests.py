"""The server workspace manager (classes/workspace_manager.py), on fakes of the
SDK's Docker client, the Docker daemon, Redis and the snapshot store.

What the fakes stand for was checked live (the phase 2 container spike):
resume() re-attaches to a container the daemon still has, else makes a new
empty one; a stopped container is started again by resume + start.

Run from the repo root: `pytest core/tests/workspace_manager_tests.py`
"""
import asyncio
import io
import json
import itertools
import threading
import time
from types import SimpleNamespace

import pytest
from agents.sandbox import Manifest
from agents.sandbox.sandboxes.docker import (
    DockerSandboxClient, DockerSandboxClientOptions, DockerSandboxSessionState,
)
from agents.sandbox.snapshot import NoopSnapshot
from docker.errors import NotFound

from classes import runtime_settings
from classes import workspace_lifecycle as wl
from classes import workspace_manager as wm
from classes.workspace_manager import Workspaces, WorkspaceUnavailable
from classes.workspace_snapshot_store import SnapshotTooLargeError

_ids = itertools.count(1)


class FakeResult:
    def __init__(self, stdout=b"", code=0):
        self.stdout, self.exit_code = stdout, code

    def ok(self):
        return self.exit_code == 0


class FakeState:
    def __init__(self, container_id, labels=None, image="python:3.14-slim"):
        self.container_id, self.labels, self.image = container_id, labels or {}, image


class FakeSession:
    def __init__(self, daemon, state):
        self.daemon, self.state = daemon, state
        self.commands, self.hydrated, self.started = [], [], False

    async def start(self):
        self.started = True
        self.daemon.containers[self.state.container_id]["status"] = "running"

    async def exec(self, *command, shell=True, timeout=None):
        cmd = " ".join(str(c) for c in command)
        self.commands.append(cmd)
        self.daemon.log.append((self.state.container_id, cmd))
        if cmd == "pwd":
            return FakeResult(b"/workspace\n")
        if "wc -l" in cmd:
            return FakeResult(b"3\n")
        return FakeResult()

    async def pty_terminate_all(self):
        pass

    async def persist_workspace(self):
        if self.daemon.persist_error:
            raise self.daemon.persist_error
        return io.BytesIO(f"tar-of-{self.state.container_id}".encode())

    async def hydrate_workspace(self, data):
        raw = data.read()
        if raw == b"corrupt":
            raise RuntimeError("bad tar")
        self.hydrated.append(raw)


class FakeDockerClient:
    """DockerSandboxClient's surface the manager uses."""

    def __init__(self, daemon):
        self.daemon = daemon
        self.created, self.resumed, self.deleted = [], [], []
        self.states = []  # what resume() was handed

    def _new(self, labels, image):
        cid = f"c{next(_ids)}"
        self.daemon.containers[cid] = {"labels": dict(labels), "status": "running", "image": image}
        self.created.append(cid)
        return FakeSession(self.daemon, FakeState(cid, labels, image))

    async def create(self, *, options, snapshot=None):
        assert snapshot is None  # the manager owns restore (see workspace_snapshot_store.py)
        if self.daemon.down:
            raise RuntimeError("docker is down")
        return self._new(options.labels, options.image)

    async def resume(self, state):
        self.resumed.append(state.container_id)
        self.states.append(state)
        if state.container_id in self.daemon.containers:
            return FakeSession(self.daemon, state)
        return self._new(state.labels, state.image)

    async def delete(self, session):
        self.deleted.append(session.state.container_id)
        self.daemon.containers.pop(session.state.container_id, None)

    def serialize_session_state(self, state):
        return {"container_id": state.container_id, "labels": state.labels, "image": state.image}

    def deserialize_session_state(self, payload):
        return FakeState(payload["container_id"], payload["labels"], payload["image"])


class FakeDaemon:
    """The docker SDK client: containers.list/get, as the reaper and stop use them."""

    def __init__(self):
        self.containers, self.log = {}, []
        self.down = False
        self.kill_seconds = 0
        self.persist_error = None
        self.list_filters = None
        self.containers_api = SimpleNamespace(list=self._list, get=self._get)

    @property
    def docker(self):
        return SimpleNamespace(containers=self.containers_api)

    def _list(self, filters=None, **_):
        self.list_filters = filters
        wanted = dict(f.split("=", 1) for f in filters["label"])
        out = []
        for cid, c in self.containers.items():
            if all(c["labels"].get(k) == v for k, v in wanted.items()) if False else \
                    all(c["labels"].get(k) == v for k, v in wanted.items()):
                out.append(SimpleNamespace(id=cid, labels=c["labels"], status=c["status"]))
        return out

    def _get(self, cid):
        if cid not in self.containers:
            raise NotFound(cid)
        daemon = self

        def remove(force=False):
            daemon.containers.pop(cid, None)

        def stop(timeout=None):
            daemon.containers[cid]["status"] = "exited"

        def kill():
            daemon.log.append(("kill", cid, threading.current_thread() is threading.main_thread()))
            time.sleep(daemon.kill_seconds)
            daemon.containers[cid]["status"] = "exited"
        return SimpleNamespace(id=cid, remove=remove, stop=stop, kill=kill,
                               labels=daemon.containers[cid]["labels"],
                               status=daemon.containers[cid]["status"])


class FakeStore:
    def __init__(self):
        self.data, self.too_large = {}, False

    async def upload(self, sid, data):
        raw = data.read()
        if self.too_large:
            raise SnapshotTooLargeError("too big")
        self.data[sid] = raw
        return len(raw)

    async def download(self, sid):
        return io.BytesIO(self.data.get(sid, b""))

    async def exists(self, sid):
        return sid in self.data

    async def delete(self, sid):
        self.data.pop(sid, None)

    async def size(self, sid):
        return len(self.data[sid]) if sid in self.data else None


class FakeRedis:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Env:
    def __init__(self, **env):
        self.daemon = FakeDaemon()
        self.client = FakeDockerClient(self.daemon)
        self.store = FakeStore()
        self.redis = FakeRedis()
        self.clock = Clock()
        self.env = {"WORKSPACE_IDLE_SECONDS": "100", "WORKSPACE_SNAPSHOT_INTERVAL_SECONDS": "0",
                    "WORKSPACE_MAX_WARM": "2", "WORKSPACE_INSTANCE": "test", **env}

    def manager(self):
        """A new Workspaces sharing this daemon, Redis and store: a new core process."""
        return Workspaces(sandbox_client=self.client, docker_client=self.daemon.docker,
                          store=self.store, redis=self.redis, clock=self.clock, env=self.env)

    def record(self, guild="1"):
        raw = self.redis.data.get(f"dcb:workspace:v1:guild:{guild}")
        return json.loads(raw) if raw else None


async def _use(manager, guild="1", **kw):
    async with manager.acquire(guild, **kw) as lease:
        return lease


# ---------------------- getting a workspace ----------------------

@pytest.mark.asyncio
async def test_first_call_makes_a_fresh_container_with_the_layout_and_a_record():
    env = Env()
    lease = await _use(env.manager())
    assert lease.kind == "fresh"
    assert lease.root == "/workspace"
    assert lease.job_dir("t9") == "jobs/t9" and lease.job_path("t9") == "/workspace/jobs/t9"
    assert any("mkdir -p shared jobs skills" in c for c in lease.session.commands)
    record = env.record()
    assert record["container_id"] == lease.session.state.container_id
    assert record["instance"] == "test" and record["image"] == "python:3.14-slim"
    labels = env.daemon.containers[record["container_id"]]["labels"]
    assert labels == {"dcb.role": "workspace", "dcb.guild": "1", "dcb.instance": "test"}


@pytest.mark.asyncio
async def test_a_second_call_uses_the_warm_one():
    env = Env()
    manager = env.manager()
    first = await _use(manager)
    second = await _use(manager)
    assert second.kind == "cached"
    assert second.session is first.session
    assert len(env.client.created) == 1


@pytest.mark.asyncio
async def test_two_calls_at_once_share_one_container():
    env = Env()
    manager = env.manager()
    async with manager.acquire("1") as a, manager.acquire("1") as b:
        assert a.session is b.session
        assert manager.lifecycle.state("1").refcount == 2
    assert len(env.client.created) == 1


@pytest.mark.asyncio
async def test_a_new_process_re_attaches_to_the_running_container():
    env = Env()
    first = await _use(env.manager())
    lease = await _use(env.manager())
    assert lease.kind == "resumed"
    assert lease.session.state.container_id == first.session.state.container_id
    assert lease.session.hydrated == []  # its files are newer than any snapshot


@pytest.mark.asyncio
async def test_a_gone_container_is_replaced_and_filled_from_the_snapshot():
    env = Env()
    first = await _use(env.manager())
    env.store.data["guild-1"] = b"saved"
    env.daemon.containers.pop(first.session.state.container_id)
    lease = await _use(env.manager())
    assert lease.kind == "snapshot"
    assert lease.session.hydrated == [b"saved"]
    assert env.record()["container_id"] == lease.session.state.container_id


@pytest.mark.asyncio
async def test_no_record_but_a_snapshot_fills_a_new_container():
    env = Env()
    env.store.data["guild-1"] = b"saved"
    lease = await _use(env.manager())
    assert lease.kind == "snapshot" and lease.session.hydrated == [b"saved"]


@pytest.mark.asyncio
async def test_a_corrupt_snapshot_is_dropped_and_the_guild_starts_clean():
    env = Env()
    env.store.data["guild-1"] = b"corrupt"
    lease = await _use(env.manager())
    assert lease.kind == "fresh" and lease.restore_failed is True
    assert "guild-1" not in env.store.data
    assert len(env.client.created) == 2  # the half-filled container was replaced
    assert env.client.deleted == [env.client.created[0]]


@pytest.mark.asyncio
async def test_a_record_from_another_instance_is_not_resumed():
    env = Env()
    await _use(env.manager())
    env.env["WORKSPACE_INSTANCE"] = "other"
    lease = await _use(env.manager())
    assert lease.kind == "fresh"


@pytest.mark.asyncio
async def test_a_changed_image_moves_the_files_to_a_new_container():
    env = Env()
    first = await _use(env.manager())
    old = first.session.state.container_id
    env.env["WORKSPACE_IMAGE"] = "python:3.15-slim"
    lease = await _use(env.manager())
    assert old not in env.daemon.containers
    assert lease.kind == "snapshot"
    assert lease.session.hydrated == [f"tar-of-{old}".encode()]
    assert env.daemon.containers[lease.session.state.container_id]["image"] == "python:3.15-slim"


@pytest.mark.asyncio
async def test_docker_down_is_workspace_unavailable_and_the_next_call_retries():
    env = Env()
    manager = env.manager()
    env.daemon.down = True
    with pytest.raises(WorkspaceUnavailable):
        await _use(manager)
    assert manager.lifecycle.state("1").phase == "cold"
    env.daemon.down = False
    assert (await _use(manager)).kind == "fresh"


# ---------------------- release, idle stop, snapshots ----------------------

@pytest.mark.asyncio
async def test_the_last_call_ending_kills_leftover_processes():
    env = Env()
    manager = env.manager()
    async with manager.acquire("1") as a:
        async with manager.acquire("1"):
            pass
        assert not any("kill -9 -1" in c for c in a.session.commands)
    assert any("kill -9 -1" in c for c in a.session.commands)


@pytest.mark.asyncio
async def test_idle_stop_snapshots_then_removes_the_container():
    env = Env()
    manager = env.manager()
    lease = await _use(manager)
    cid = lease.session.state.container_id
    env.clock.now += 50
    await manager.tick()
    assert cid in env.daemon.containers
    env.clock.now += 100
    await manager.tick()
    assert cid not in env.daemon.containers
    assert env.store.data["guild-1"] == f"tar-of-{cid}".encode()
    assert env.record()["container_id"] is None and env.record()["snapshot_bytes"] > 0
    assert not manager.is_warm("1")
    # The next call starts a new container from the snapshot.
    lease = await _use(manager)
    assert lease.kind == "snapshot"


@pytest.mark.asyncio
async def test_a_snapshot_prunes_old_job_folders_and_caches_first():
    env = Env(WORKSPACE_JOB_RETENTION_HOURS="2")
    manager = env.manager()
    lease = await _use(manager)
    assert await manager.snapshot("1") is True
    prune = [c for c in lease.session.commands if "find jobs" in c]
    assert prune and "-mmin +120" in prune[0] and "__pycache__" in prune[0]


@pytest.mark.asyncio
async def test_a_too_large_snapshot_keeps_the_container_stopped_not_removed():
    env = Env()
    manager = env.manager()
    lease = await _use(manager)
    cid = lease.session.state.container_id
    env.store.too_large = True
    env.clock.now += 200
    await manager.tick()
    assert env.daemon.containers[cid]["status"] == "exited"
    assert env.record()["container_id"] == cid
    assert env.record()["snapshot_too_large"] is True
    # The reaper leaves a stopped container its record names alone...
    env.clock.now += 10_000
    await manager.tick()
    assert cid in env.daemon.containers
    # ...and the next call resumes it, files and all.
    lease = await _use(manager)
    assert lease.kind == "resumed" and lease.session.state.container_id == cid


@pytest.mark.asyncio
async def test_timed_snapshot_of_a_changed_warm_workspace():
    env = Env(WORKSPACE_SNAPSHOT_INTERVAL_SECONDS="30", WORKSPACE_IDLE_SECONDS="10000")
    manager = env.manager()
    await _use(manager)
    env.clock.now += 31
    await manager.tick()
    assert "guild-1" in env.store.data
    assert manager.is_warm("1")


@pytest.mark.asyncio
async def test_a_failed_snapshot_is_counted_and_does_not_raise():
    env = Env()
    manager = env.manager()
    await _use(manager)
    env.daemon.persist_error = RuntimeError("tar failed")
    assert await manager.snapshot("1") is False


# ---------------------- eviction ----------------------

@pytest.mark.asyncio
async def test_a_new_guild_stops_the_least_recently_used_idle_one():
    env = Env(WORKSPACE_MAX_WARM="1")
    manager = env.manager()
    a = await _use(manager, "a")
    lease = await _use(manager, "b")
    assert lease.kind == "fresh"
    assert a.session.state.container_id not in env.daemon.containers
    assert "guild-a" in env.store.data
    assert not manager.is_warm("a") and manager.is_warm("b")


@pytest.mark.asyncio
async def test_eviction_never_stops_a_busy_workspace_and_the_new_call_times_out():
    env = Env(WORKSPACE_MAX_WARM="1")
    manager = env.manager()
    async with manager.acquire("a") as a:
        with pytest.raises(WorkspaceUnavailable):
            await _use(manager, "b", timeout=0.01)
        assert a.session.state.container_id in env.daemon.containers


@pytest.mark.asyncio
async def test_a_waiting_call_gets_the_slot_when_the_busy_one_ends():
    env = Env(WORKSPACE_MAX_WARM="1")
    manager = env.manager()
    release = asyncio.Event()

    async def busy():
        async with manager.acquire("a"):
            await release.wait()

    task = asyncio.create_task(busy())
    await asyncio.sleep(0)
    waiter = asyncio.create_task(_use(manager, "b", timeout=5))
    await asyncio.sleep(0.01)
    assert not waiter.done()
    release.set()
    lease = await waiter
    await task
    assert lease.kind == "fresh"


# ---------------------- reset ----------------------

@pytest.mark.asyncio
async def test_reset_of_an_idle_workspace_wipes_container_record_and_snapshot():
    env = Env()
    manager = env.manager()
    lease = await _use(manager)
    await manager.snapshot("1")
    assert await manager.reset("1") == "now"
    assert lease.session.state.container_id not in env.daemon.containers
    assert env.record() is None and "guild-1" not in env.store.data
    assert (await _use(manager)).kind == "fresh"


@pytest.mark.asyncio
async def test_reset_of_a_cold_workspace_removes_its_left_container():
    env = Env()
    lease = await _use(env.manager())
    manager = env.manager()  # a new process: nothing warm here
    assert await manager.reset("1") == "now"
    assert lease.session.state.container_id not in env.daemon.containers
    assert env.record() is None


@pytest.mark.asyncio
async def test_reset_while_busy_runs_when_the_last_call_ends():
    env = Env()
    manager = env.manager()
    async with manager.acquire("1") as lease:
        assert await manager.reset("1") == "later"
        assert lease.session.state.container_id in env.daemon.containers
    assert lease.session.state.container_id not in env.daemon.containers
    assert env.record() is None


# ---------------------- reaper, shutdown, status ----------------------

@pytest.mark.asyncio
async def test_reaper_removes_only_our_orphans():
    env = Env()
    manager = env.manager()
    lease = await _use(manager)
    env.daemon.containers["orphan"] = {"labels": {"dcb.role": "workspace", "dcb.guild": "2",
                                                  "dcb.instance": "test"}, "status": "running"}
    env.daemon.containers["theirs"] = {"labels": {"dcb.role": "workspace", "dcb.guild": "2",
                                                  "dcb.instance": "prod"}, "status": "running"}
    assert await manager.reap() == 1
    assert "orphan" not in env.daemon.containers
    assert "theirs" in env.daemon.containers
    assert lease.session.state.container_id in env.daemon.containers
    assert set(env.daemon.list_filters["label"]) == {"dcb.role=workspace", "dcb.instance=test"}


@pytest.mark.asyncio
async def test_reaper_retires_a_container_left_idle_by_an_earlier_process():
    env = Env()
    lease = await _use(env.manager())
    cid = lease.session.state.container_id
    record = env.record()
    record["updated_at"] -= 1000
    env.redis.data["dcb:workspace:v1:guild:1"] = json.dumps(record)
    manager = env.manager()
    assert await manager.reap() == 1
    assert cid not in env.daemon.containers
    assert env.store.data["guild-1"] == f"tar-of-{cid}".encode()
    assert manager.lifecycle.state("1").phase == "cold"


@pytest.mark.asyncio
async def test_reaper_leaves_a_recently_used_container_for_its_next_call():
    env = Env()
    lease = await _use(env.manager())
    assert await env.manager().reap() == 0
    assert lease.session.state.container_id in env.daemon.containers


@pytest.mark.asyncio
async def test_shutdown_snapshots_changed_workspaces_and_leaves_them_running():
    env = Env()
    manager = env.manager()
    a = await _use(manager, "a")
    b = await _use(manager, "b")
    await manager.snapshot("b")  # b is clean now
    env.store.data.pop("guild-b")
    await manager.shutdown()
    assert "guild-a" in env.store.data and "guild-b" not in env.store.data
    assert a.session.state.container_id in env.daemon.containers
    assert b.session.state.container_id in env.daemon.containers


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["stop", "reset"])
async def test_a_container_is_killed_off_the_loop_before_the_sdk_removes_it(how):
    env = Env()
    manager = env.manager()
    lease = await _use(manager)
    cid = lease.session.state.container_id
    await getattr(manager, how)("1")
    assert ("kill", cid, False) in env.daemon.log and cid not in env.daemon.containers
    assert ("guild-1" in env.store.data) == (how == "stop")


@pytest.mark.asyncio
async def test_shutdown_waits_for_a_cancelled_call_to_give_its_workspace_back():
    """The agents SDK cancels a brain call's tool without waiting for it, so
    the call is still cleaning up when the workspaces are saved."""
    env = Env()
    manager = env.manager()
    held = asyncio.Event()
    order = []

    async def call():
        async with manager.acquire("a"):
            held.set()
            try:
                await asyncio.sleep(3600)
            finally:
                await asyncio.sleep(0.02)
                order.append("released")

    save = manager.snapshot

    async def snapshot(guild):
        order.append("saved")
        return await save(guild)

    manager.snapshot = snapshot
    task = asyncio.create_task(call())
    await held.wait()
    task.cancel()
    await manager.shutdown()
    assert order == ["released", "saved"] and "guild-a" in env.store.data
    await asyncio.wait({task})


@pytest.mark.asyncio
async def test_shutdown_waits_for_a_reset_that_waited_for_the_cancelled_call():
    env = Env()
    env.daemon.kill_seconds = 0.05
    manager = env.manager()
    await _use(manager)
    await manager.snapshot("1")
    held = asyncio.Event()

    async def call():
        async with manager.acquire("1"):
            held.set()
            await asyncio.sleep(3600)

    task = asyncio.create_task(call())
    await held.wait()
    assert await manager.reset("1") == "later"
    task.cancel()
    await manager.shutdown()
    assert not env.daemon.containers and not env.store.data
    assert await manager._load_record("1") is None
    await asyncio.wait({task})


@pytest.mark.asyncio
async def test_a_cancel_while_a_container_is_killed_still_removes_it():
    """The reaper leaves stopped containers alone, so one killed and then
    forgotten would stay on the node."""
    env = Env()
    env.daemon.kill_seconds = 0.05
    manager = env.manager()
    await _use(manager)
    task = asyncio.create_task(manager.stop("1"))
    while not any(entry[0] == "kill" for entry in env.daemon.log):
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not env.daemon.containers and "guild-1" in env.store.data
    await _use(manager)      # the record names a container that is gone: a new one
    assert len(env.daemon.containers) == 1


@pytest.mark.asyncio
async def test_shutdown_saves_a_workspace_that_is_never_given_back(monkeypatch):
    monkeypatch.setattr(wm, "SHUTDOWN_FREE_SECONDS", 0.02)
    env = Env()
    manager = env.manager()
    async with manager.acquire("a"):
        await asyncio.wait_for(manager.shutdown(), 2)
        assert "guild-a" in env.store.data


@pytest.mark.asyncio
async def test_status():
    env = Env()
    manager = env.manager()
    cold = await manager.status("1")
    assert cold["warm"] is False and cold["snapshot_bytes"] is None
    await _use(manager)
    await manager.snapshot("1")
    warm = await manager.status("1")
    assert warm["warm"] is True and warm["jobs"] == 3 and warm["snapshot_bytes"] > 0
    assert warm["last_snapshot_at"] is not None and warm["snapshot_too_large"] is False
    assert warm["waiting"] is False


@pytest.mark.asyncio
async def test_status_after_a_restart_sees_the_container_still_running():
    env = Env()
    first = env.manager()
    await _use(first)
    record = await first._load_record("1")
    later = env.manager()  # a new core process: nothing warm in it yet
    status = await later.status("1")
    assert status["warm"] is False and status["waiting"] is True
    env.daemon.containers[record["container_id"]]["status"] = "exited"
    assert (await later.status("1"))["waiting"] is False


# ---------------------- Docker check and limits ----------------------

class _Images:
    def __init__(self, present):
        self.present, self.pulled = present, []

    def list(self, name=None):
        return [name] if self.present else []

    def pull(self, repo, tag=None):
        self.pulled.append((repo, tag))


def test_check_docker_passes_when_the_daemon_answers():
    images = _Images(present=True)
    client = SimpleNamespace(ping=lambda: True, images=images)
    assert wm.check_docker(from_env=lambda: client, sleep=lambda s: None) is None
    assert images.pulled == []


def test_check_docker_pulls_a_missing_image():
    images = _Images(present=False)
    client = SimpleNamespace(ping=lambda: True, images=images)
    assert wm.check_docker(from_env=lambda: client, sleep=lambda s: None,
                           image="python:3.14-slim") is None
    assert images.pulled == [("python", "3.14-slim")]


def test_check_docker_retries_then_gives_the_error():
    calls, now = [], [0.0]

    def from_env():
        calls.append(1)
        raise ConnectionError("no socket")

    def sleep(s):
        now[0] += s

    error = wm.check_docker(from_env=from_env, sleep=sleep, clock=lambda: now[0], wait_seconds=10)
    assert "needs Docker" in error and "no socket" in error
    assert len(calls) == 6  # 0, 2, ... 10 seconds


def test_check_docker_reports_an_image_that_cannot_be_pulled():
    images = _Images(present=False)
    images.pull = lambda repo, tag=None: (_ for _ in ()).throw(RuntimeError("offline"))
    client = SimpleNamespace(ping=lambda: True, images=images)
    error = wm.check_docker(from_env=lambda: client, sleep=lambda s: None)
    assert "could not be pulled" in error


@pytest.mark.parametrize("raw, expected", [
    ("4g", 4 * 1024 ** 3), ("4gb", 4 * 1024 ** 3), ("512m", 512 * 1024 ** 2), ("", None),
    ("lots", None), ("0", None),
])
def test_memory_limit_parsing(raw, expected):
    assert wm.memory_limit({"WORKSPACE_MEMORY_LIMIT": raw}) == expected


def test_container_limits():
    assert wm.container_limits({"WORKSPACE_PIDS_LIMIT": "0"}) == {}
    limits = wm.container_limits({"WORKSPACE_MEMORY_LIMIT": "1g", "WORKSPACE_CPU_LIMIT": "1.5"})
    assert limits == {"mem_limit": 1024 ** 3, "memswap_limit": 1024 ** 3,
                      "nano_cpus": 1_500_000_000, "pids_limit": 512}


def test_limited_client_adds_limits_to_create_and_passes_the_rest_through():
    created = []
    containers = SimpleNamespace(create=lambda **kw: created.append(kw) or "made",
                                 get=lambda cid: f"got {cid}")
    inner = SimpleNamespace(containers=containers, ping=lambda: "pong")
    client = wm._LimitedDockerClient(inner, {"pids_limit": 512, "mem_limit": 10})
    assert client.containers.create(image="x", mem_limit=5) == "made"
    assert created == [{"image": "x", "mem_limit": 5, "pids_limit": 512}]  # the caller's own wins
    assert client.containers.get("c1") == "got c1"
    assert client.ping() == "pong"


@pytest.mark.asyncio
async def test_reset_during_an_idle_stop_wipes_after_the_stop_saves():
    """A wipe racing the stop's save would let the save put the files back."""
    env = Env()
    manager = env.manager()
    lease = await _use(manager)
    assert manager.lifecycle.begin_stop("1") is True
    assert await manager.reset("1") == "later"
    await manager._stop("1")
    assert lease.session.state.container_id not in env.daemon.containers
    assert env.record() is None and "guild-1" not in env.store.data
    assert (await _use(manager)).kind == "fresh"


@pytest.mark.asyncio
async def test_reaper_leaves_a_container_that_is_still_starting():
    env = Env()
    manager = env.manager()
    assert manager.lifecycle.acquire("2", env.clock.now).action == "start"
    env.daemon.containers["new"] = {"labels": {"dcb.role": "workspace", "dcb.guild": "2",
                                               "dcb.instance": "test"}, "status": "running"}
    assert await manager.reap() == 0
    assert "new" in env.daemon.containers


@pytest.mark.asyncio
async def test_record_writes_for_one_guild_do_not_drop_each_others_fields():
    env = Env()
    manager = env.manager()
    real_get = env.redis.get

    async def slow_get(key):
        value = await real_get(key)
        await asyncio.sleep(0)  # let the other write interleave
        return value
    env.redis.get = slow_get
    await asyncio.gather(manager._save_record("1", a=1), manager._save_record("1", b=2))
    assert env.record()["a"] == 1 and env.record()["b"] == 2


@pytest.mark.asyncio
async def test_a_pending_reset_still_runs_when_the_stop_fails():
    """stopped() clears reset_pending and leaves the guild STOPPING for the
    wipe; skipping it on an error would leave every later call waiting."""
    env = Env()
    manager = env.manager()
    await _use(manager)
    assert manager.lifecycle.begin_stop("1") is True
    assert await manager.reset("1") == "later"

    async def broken(*_a, **_k):
        raise RuntimeError("put away failed")
    manager._put_away = broken
    with pytest.raises(RuntimeError):
        await manager._stop("1")
    assert manager.lifecycle.state("1").phase == "cold"
    assert env.record() is None and "guild-1" not in env.store.data



# ---------------------- pre-warm ----------------------

@pytest.mark.asyncio
async def test_prewarm_starts_a_cold_workspace_in_the_background():
    env = Env()
    manager = env.manager()
    manager.prewarm(1)
    manager.prewarm(1)  # a burst of messages starts one
    assert len(manager._prewarm_tasks) == 1
    await asyncio.gather(*manager._prewarm_tasks)
    assert manager.is_warm("1")
    assert len(env.daemon.containers) == 1
    # warm: nothing more to do
    manager.prewarm(1)
    assert not manager._prewarm_tasks


@pytest.mark.asyncio
async def test_a_lost_snapshot_found_by_a_prewarm_is_told_to_the_next_call():
    env = Env()
    env.store.data["guild-1"] = b"corrupt"
    manager = env.manager()
    manager.prewarm(1)
    await asyncio.gather(*manager._prewarm_tasks)
    assert manager.lifecycle.state("1").dirty is False  # the pre-warm changed nothing
    async with manager.acquire("1") as lease:
        assert lease.kind == "cached" and lease.restore_failed is True
        lease.restore_reported = True
    assert (await _use(manager)).restore_failed is False  # told once


@pytest.mark.asyncio
async def test_a_call_that_never_reports_a_lost_snapshot_leaves_it_for_the_next():
    env = Env()
    env.store.data["guild-1"] = b"corrupt"
    manager = env.manager()
    assert (await _use(manager)).restore_failed is True  # failed before telling anyone
    assert (await _use(manager)).restore_failed is True


@pytest.mark.asyncio
async def test_prewarm_can_be_switched_off():
    env = Env(WORKSPACE_PREWARM="0")
    manager = env.manager()
    manager.prewarm(1)
    assert not manager._prewarm_tasks and not env.daemon.containers


@pytest.mark.asyncio
async def test_a_failed_prewarm_is_only_logged():
    from unittest.mock import AsyncMock, patch
    env = Env()
    manager = env.manager()
    with patch.object(manager, "_start", AsyncMock(side_effect=RuntimeError("docker down"))):
        manager.prewarm(1)
        await asyncio.gather(*manager._prewarm_tasks)
    assert not manager.is_warm("1") and "1" not in manager._prewarming


# ---------------------- forged records ----------------------

_OURS = {"dcb.role": "workspace", "dcb.guild": "1", "dcb.instance": "test"}
_FOREIGN = [
    {},
    {**_OURS, "dcb.instance": "prod"},
    {**_OURS, "dcb.guild": "2"},
    {**_OURS, "dcb.role": "database"},
]


def _forge(env, labels, *, image="python:3.14-slim", updated_at=0):
    """Guild 1's record, written by someone else, naming container "victim"."""
    env.daemon.containers["victim"] = {"labels": dict(labels), "status": "running", "image": image}
    env.redis.data["dcb:workspace:v1:guild:1"] = json.dumps({
        "instance": "test", "container_id": "victim", "image": image, "updated_at": updated_at,
        "state": {"container_id": "victim", "labels": dict(_OURS), "image": image}})


def _untouched(env):
    assert env.daemon.containers["victim"]["status"] == "running"
    assert "victim" not in env.client.resumed and "victim" not in env.client.deleted
    assert not any(cid == "victim" for cid, _ in env.daemon.log)


@pytest.mark.asyncio
@pytest.mark.parametrize("labels", _FOREIGN)
async def test_a_foreign_container_is_not_resumed(labels, caplog):
    env = Env()
    _forge(env, labels)
    lease = await _use(env.manager())
    assert lease.kind == "fresh"
    _untouched(env)
    assert env.record()["container_id"] == lease.session.state.container_id
    assert "victim" in caplog.text and "guild 1" in caplog.text


@pytest.mark.asyncio
async def test_the_stored_session_state_is_never_read():
    """An honest id beside a state that names another container."""
    env = Env()
    first = await _use(env.manager())
    cid = first.session.state.container_id
    record = env.record()
    env.daemon.containers["victim"] = {"labels": {}, "status": "running"}
    record["state"] = {"container_id": "victim"}
    env.redis.data["dcb:workspace:v1:guild:1"] = json.dumps(record)
    lease = await _use(env.manager())
    assert lease.kind == "resumed" and lease.session.state.container_id == cid
    assert env.client.resumed == [cid]
    _untouched(env)


@pytest.mark.asyncio
@pytest.mark.parametrize("labels", _FOREIGN)
async def test_reset_wipes_the_record_but_not_a_foreign_container(labels):
    env = Env()
    _forge(env, labels)
    env.store.data["guild-1"] = b"saved"
    assert await env.manager().reset("1") == "now"
    _untouched(env)
    assert env.record() is None and "guild-1" not in env.store.data


@pytest.mark.asyncio
@pytest.mark.parametrize("labels", _FOREIGN)
async def test_an_image_change_does_not_retire_a_foreign_container(labels):
    env = Env(WORKSPACE_IMAGE="python:3.15-slim")
    _forge(env, labels)  # the record's image is the old one
    lease = await _use(env.manager())
    assert lease.kind == "fresh"
    _untouched(env)
    assert "guild-1" not in env.store.data


@pytest.mark.asyncio
async def test_retiring_a_foreign_container_only_forgets_it():
    env = Env()
    _forge(env, {})
    manager = env.manager()
    assert await manager._retire("1", env.record()) is False
    _untouched(env)
    assert env.client.resumed == []
    assert env.record()["container_id"] is None and env.record()["state"] is None


@pytest.mark.asyncio
async def test_status_does_not_report_a_foreign_container_as_waiting():
    env = Env()
    _forge(env, {})
    assert (await env.manager().status("1"))["waiting"] is False


@pytest.mark.asyncio
async def test_a_daemon_that_cannot_say_means_nothing_is_removed():
    env = Env()
    _forge(env, _OURS)
    manager = env.manager()
    docker = manager._docker
    manager._docker = SimpleNamespace(containers=SimpleNamespace(
        get=lambda cid: (_ for _ in ()).throw(ConnectionError("no daemon")), list=docker.containers.list))
    await manager.reset("1")
    _untouched(env)


# ---------------------- settings ----------------------

@pytest.mark.asyncio
async def test_max_warm_is_the_number_the_process_started_with(monkeypatch):
    env = Env(WORKSPACE_MAX_WARM="3")
    manager = env.manager()
    env.env["WORKSPACE_MAX_WARM"] = "7"
    assert manager.max_warm == 3


@pytest.mark.asyncio
async def test_stored_settings_are_seen_without_rebuilding_the_manager(monkeypatch):
    env = Env()
    for name in ("WORKSPACE_PREWARM", "WORKSPACE_JOB_RETENTION_HOURS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WORKSPACE_INSTANCE", "test")
    manager = Workspaces(sandbox_client=env.client, docker_client=env.daemon.docker,
                         store=env.store, redis=env.redis, clock=env.clock)
    lease = await _use(manager)
    report = runtime_settings.load({"WORKSPACE_PREWARM": "0", "WORKSPACE_JOB_RETENTION_HOURS": "2"})
    assert not report.unknown and not report.invalid
    manager.prewarm(2)
    assert not manager._prewarm_tasks
    assert await manager.snapshot("1") is True
    assert any("-mmin +120" in c for c in lease.session.commands)


# ---------------------- a record whose container is gone ----------------------

@pytest.mark.asyncio
async def test_a_missing_container_is_never_resumed_from_the_stored_state():
    env = Env()
    _forge(env, _OURS)
    env.daemon.containers.pop("victim")
    record = json.loads(env.redis.data["dcb:workspace:v1:guild:1"])
    record["state"].update(image="someone/else:latest", labels={})
    env.redis.data["dcb:workspace:v1:guild:1"] = json.dumps(record)
    lease = await _use(env.manager())
    assert env.client.resumed == []
    assert lease.kind == "fresh"
    made = env.daemon.containers[lease.session.state.container_id]
    assert made == {"labels": _OURS, "status": "running", "image": "python:3.14-slim"}
    assert env.record()["container_id"] == lease.session.state.container_id


@pytest.mark.asyncio
async def test_after_a_node_change_a_new_container_is_filled_without_a_resume():
    env = Env()
    first = await _use(env.manager())
    env.store.data["guild-1"] = b"saved"
    env.daemon.containers.pop(first.session.state.container_id)
    lease = await _use(env.manager())
    assert env.client.resumed == []
    assert lease.kind == "snapshot" and lease.session.hydrated == [b"saved"]


@pytest.mark.asyncio
async def test_a_live_container_of_ours_is_still_resumed():
    env = Env()
    first = await _use(env.manager())
    lease = await _use(env.manager())
    assert env.client.resumed == [first.session.state.container_id]
    assert lease.kind == "resumed" and len(env.client.created) == 1


@pytest.mark.asyncio
async def test_retiring_a_missing_container_only_forgets_it():
    env = Env()
    first = await _use(env.manager())
    env.daemon.containers.pop(first.session.state.container_id)
    manager = env.manager()
    assert await manager._retire("1", env.record()) is False
    assert env.client.resumed == [] and env.client.deleted == []
    assert len(env.client.created) == 1
    assert env.record()["container_id"] is None and env.record()["state"] is None

# ---------------- the stored state never reaches the SDK (real classes) ----------------

class _RealDaemon:
    """Just enough of the docker SDK for the real DockerSandboxClient.create."""

    def __init__(self):
        box = SimpleNamespace(id="real1", start=lambda: None, reload=lambda: None,
                              attrs={"Config": {"Labels": _OURS}, "Mounts": [],
                                     "HostConfig": {"Privileged": False, "CapAdd": None}})
        self.containers = SimpleNamespace(create=lambda **kw: box, get=lambda cid: box)
        self.images = SimpleNamespace(get=lambda name: True)


async def _honest_state(guild="1"):
    """What a real _create session stores: serialised after start()."""
    client = DockerSandboxClient(_RealDaemon())
    session = await client.create(options=DockerSandboxClientOptions(
        image="python:3.14-slim", labels=dict(_OURS, **{"dcb.guild": guild})), snapshot=None)
    session.state.workspace_root_ready = True  # start() sets it
    return client, client.serialize_session_state(session.state)


def _comparable(state):
    data = state.model_dump(mode="json")
    data.pop("session_id")  # new each time; nothing here is named by it
    data["snapshot"].pop("id")
    return data


@pytest.mark.asyncio
async def test_the_built_state_is_what_an_honest_record_holds():
    client, payload = await _honest_state()
    stored = client.deserialize_session_state(payload)
    built = Env().manager()._resume_state("1", stored.container_id)
    assert isinstance(built, DockerSandboxSessionState)
    assert _comparable(built) == _comparable(stored)
    # and the real SDK re-attaches with it, making no container
    session = await client.resume(built)
    assert session.state.container_id == "real1"


@pytest.mark.asyncio
@pytest.mark.parametrize("forged", [
    {"manifest": {"extra_path_grants": [{"path": "/srv/secrets"}], "entries": {
        "x": {"type": "local_file", "src": "/srv/secrets/token", "ephemeral": True}}}},
    {"snapshot": {"type": "local", "id": "x", "base_path": "/srv/secrets"}},
    {"image": "someone/else:latest", "labels": {"dcb.role": "other"}, "exposed_ports": [22]},
])
async def test_a_forged_state_never_reaches_the_sandbox_client(forged):
    env = Env()
    first = await _use(env.manager())
    cid = first.session.state.container_id
    _, payload = await _honest_state()
    record = env.record()
    record["state"] = {**payload, "container_id": cid, **forged}
    env.redis.data["dcb:workspace:v1:guild:1"] = json.dumps(record)
    lease = await _use(env.manager())
    assert lease.kind == "resumed" and lease.session.state.container_id == cid
    state = env.client.states[-1]
    assert type(state) is DockerSandboxSessionState
    assert state.manifest == Manifest() and type(state.snapshot) is NoopSnapshot
    assert state.image == "python:3.14-slim" and state.labels == _OURS
    assert state.exposed_ports == () and state.network_mode is None


@pytest.mark.asyncio
@pytest.mark.parametrize("retiring", [False, True])
async def test_a_container_that_vanishes_after_the_check_is_not_replaced_by_the_sdks(retiring):
    env = Env()
    first = await _use(env.manager())
    cid = first.session.state.container_id
    env.store.data["guild-1"] = b"saved"
    resume = env.client.resume

    async def vanishing(state):
        env.daemon.containers.pop(state.container_id)
        return await resume(state)
    env.client.resume = vanishing
    if retiring:
        env.env["WORKSPACE_IMAGE"] = "python:3.15-slim"  # _start retires the old one
    lease = await _use(env.manager())
    sdk_made = env.client.created[1]
    assert env.client.deleted == [sdk_made] and sdk_made not in env.daemon.containers
    assert lease.kind == "snapshot" and lease.session.hydrated == [b"saved"]
    assert lease.session.state.container_id not in (cid, sdk_made)



@pytest.mark.asyncio
async def test_a_retire_that_fails_is_not_counted_as_removed(monkeypatch):
    env = Env()
    lease = await _use(env.manager())
    cid = lease.session.state.container_id
    record = env.record()
    record["updated_at"] -= 1000
    env.redis.data["dcb:workspace:v1:guild:1"] = json.dumps(record)
    manager = env.manager()

    async def broken(workspace):
        raise RuntimeError("the save failed")

    monkeypatch.setattr(manager, "_snapshot_locked", broken)
    assert await manager.reap() == 0
    assert cid in env.daemon.containers        # still there for the next tick
    assert env.record()["container_id"] == cid


@pytest.mark.asyncio
async def test_status_does_not_look_at_another_bots_recorded_container(caplog):
    """The record key is not per instance. Another bot's record names its own
    container: no warning about a forged record, and nothing waiting here."""
    env = Env()
    await _use(env.manager())
    record = env.record()
    record["instance"] = "another-bot"
    env.redis.data["dcb:workspace:v1:guild:1"] = json.dumps(record)
    later = env.manager()
    with caplog.at_level("WARNING"):
        status = await later.status("1")
    assert status["waiting"] is False
    assert "not that server's workspace" not in caplog.text


@pytest.mark.asyncio
async def test_a_cancel_just_after_a_start_leaves_nothing_held():
    """An admin can cancel a call while it waits for its workspace
    (classes/brain_runs.py), so also between the start and the lease."""
    env = Env()
    manager = env.manager()
    real, calls = manager._notify, []

    async def notify():
        calls.append(1)
        if len(calls) == 1:
            raise asyncio.CancelledError
        await real()

    manager._notify = notify
    with pytest.raises(asyncio.CancelledError):
        await _use(manager)
    assert manager.lifecycle.state("1").refcount == 0
    # A new container nothing ran in: there is nothing to save.
    assert not manager.lifecycle.state("1").dirty


async def _cancel_when(env_manager, guild, ready):
    task = asyncio.create_task(_use(env_manager, guild))
    async with asyncio.timeout(5):
        while not ready():
            await asyncio.sleep(0.001)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _settled(manager, *guilds):
    for guild in guilds:
        state = manager.lifecycle.state(guild)
        assert state.refcount == 0 and state.phase not in (wl.STARTING, wl.STOPPING), (guild, state)


@pytest.mark.asyncio
async def test_a_cancel_while_the_container_starts_leaves_the_server_usable():
    env = Env()
    manager = env.manager()
    real, hung = env.client.create, []

    async def create(**kwargs):
        if not hung:
            hung.append(1)
            await asyncio.sleep(30)
        return await real(**kwargs)

    env.client.create = create
    await _cancel_when(manager, "1", lambda: hung)
    _settled(manager, "1")
    await asyncio.wait_for(_use(manager), 5)


@pytest.mark.asyncio
async def test_a_cancel_while_waiting_for_a_warm_place_leaves_nothing_held():
    env = Env(WORKSPACE_MAX_WARM="1")
    manager = env.manager()
    async with manager.acquire("1"):
        task = asyncio.create_task(_use(manager, "2"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        _settled(manager, "2")
    await asyncio.wait_for(_use(manager, "2"), 5)


async def _prewarm_then_idle_stop(env, manager, guild):
    manager.prewarm(guild)
    await asyncio.gather(*list(manager._prewarm_tasks))
    env.clock.now += 1000
    await manager.tick()
    assert not manager.lifecycle.is_warm(guild)


@pytest.mark.asyncio
async def test_a_killed_cores_unsaved_files_survive_a_pre_warm_and_idle_stop():
    env = Env()
    cid = (await _use(env.manager(), "1")).session.state.container_id
    assert not env.store.data   # core is killed before any save
    later = env.manager()
    await _prewarm_then_idle_stop(env, later, "1")
    assert env.client.resumed == [cid]
    assert env.store.data[wl.snapshot_id("1")] == f"tar-of-{cid}".encode()


@pytest.mark.asyncio
async def test_a_cancel_while_it_stops_another_servers_workspace():
    env = Env(WORKSPACE_MAX_WARM="1")
    manager = env.manager()
    cid = (await _use(manager, "1")).session.state.container_id   # idle and not saved yet
    real, hung = FakeSession.persist_workspace, []

    async def persist(session):
        if not hung:
            hung.append(1)
            await asyncio.sleep(30)
        return await real(session)

    FakeSession.persist_workspace = persist
    try:
        await _cancel_when(manager, "2", lambda: hung)
    finally:
        FakeSession.persist_workspace = real
    _settled(manager, "1", "2")
    # Server 1's files are not lost: a pre-warm resumes the container and runs
    # nothing, and the idle stop still saves it before removing it.
    assert cid in env.daemon.containers and not env.store.data
    await _prewarm_then_idle_stop(env, manager, "1")
    assert env.store.data[wl.snapshot_id("1")] == f"tar-of-{cid}".encode()
    await asyncio.wait_for(_use(manager, "2"), 5)
    await asyncio.wait_for(_use(manager, "1"), 5)
