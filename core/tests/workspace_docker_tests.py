"""The server workspace manager on a REAL Docker daemon: the path a core restart
takes, where a new process re-attaches to the container its record names.
Redis and the snapshot store are in-memory fakes.

Run with WORKSPACE_TEST_DOCKER=1 (needs a Docker daemon and python:3.14-slim):

    WORKSPACE_TEST_DOCKER=1 pytest core/tests/workspace_docker_tests.py

Every container it makes carries an instance label of its own
(dcb-test-<random>), so no other bot's container is ever touched, and they are
all removed afterwards.
"""
import asyncio
import json
import os
import time
import uuid

import pytest

from classes import workspace_lifecycle as wl
from classes.workspace_manager import Workspaces
from workspace_manager_tests import FakeRedis, FakeStore

GUILD = "1"
RECORD = f"dcb:workspace:v1:guild:{GUILD}"


class Real:
    """Real Docker and SDK clients; Redis and the store outlive each "process"."""

    def __init__(self, daemon):
        self.daemon = daemon
        self.instance = f"dcb-test-{uuid.uuid4().hex[:8]}"
        self.other = f"{self.instance}-other"
        self.env = {"WORKSPACE_INSTANCE": self.instance}
        self.redis, self.store = FakeRedis(), FakeStore()

    def manager(self):
        """A new core process: its own Docker and sandbox clients."""
        return Workspaces(redis=self.redis, store=self.store, env=self.env)

    def record(self):
        return json.loads(self.redis.data[RECORD])

    def containers(self, instance=None):
        found = self.daemon.containers.list(
            all=True, filters={"label": f"dcb.instance={instance or self.instance}"})
        return {c.id for c in found}

    def remove_all(self):
        for cid in self.containers() | self.containers(self.other):
            self.daemon.containers.get(cid).remove(force=True)


@pytest.fixture
def real():
    if os.getenv("WORKSPACE_TEST_DOCKER") != "1":
        pytest.skip("Set WORKSPACE_TEST_DOCKER=1 for real Docker tests")
    from docker import from_env

    daemon = from_env()
    env = Real(daemon)
    try:
        yield env
    finally:
        env.remove_all()
        daemon.close()


async def _run(session, command):
    result = await session.exec(command, timeout=60)
    assert result.ok(), (command, result.stdout, result.stderr)
    return result.stdout.decode().strip()


async def _first_process(real):
    """A workspace with a file in it, left running as a core restart leaves it."""
    async with real.manager().acquire(GUILD) as lease:
        assert lease.kind == "fresh"
        await _run(lease.session, "echo before > /workspace/shared/note.txt")
        return lease.session.state.container_id


@pytest.mark.asyncio
async def test_a_restarted_core_re_attaches_to_the_same_container(real):
    manager = real.manager()
    async with manager.acquire(GUILD) as lease:
        cid = lease.session.state.container_id
        await _run(lease.session, "echo before > /workspace/shared/note.txt")
        assert await manager.snapshot(GUILD)  # older than what follows
        await _run(lease.session, "echo after > /workspace/shared/note.txt")

    async with real.manager().acquire(GUILD) as lease:
        assert lease.kind == "resumed" and lease.session.state.container_id == cid
        # The live file, not the snapshot's.
        assert await _run(lease.session, "cat /workspace/shared/note.txt") == "after"
        assert await _run(lease.session, "python -c 'print(6 * 7)'") == "42"
    assert real.containers() == {cid}
    assert real.record()["container_id"] == cid


@pytest.mark.asyncio
async def test_a_resumed_workspace_is_saved_before_an_idle_stop_removes_it(real):
    """Files a core left unsaved when it restarted must survive the next
    core's idle stop, also when nothing ran in the workspace in between (a
    pre-warm only). Without the save the container was removed and they were
    gone."""
    cid = await _first_process(real)
    manager = real.manager()
    async with manager.acquire(GUILD, prewarm=True) as lease:
        assert lease.kind == "resumed" and lease.session.state.container_id == cid
    assert await manager.stop(GUILD)        # what the idle timer does
    assert real.containers() == set()

    async with real.manager().acquire(GUILD) as lease:
        assert lease.kind == "snapshot"
        assert await _run(lease.session, "cat /workspace/shared/note.txt") == "before"


def _posix(path):
    """The SDK takes only POSIX paths in a manifest. On Windows that means no
    drive letter, so the temp folder must be on the current drive."""
    full = str(path.resolve())
    return path.resolve().as_posix()[len(os.path.splitdrive(full)[0]):]


@pytest.mark.asyncio
async def test_a_tampered_state_changes_nothing(real, tmp_path):
    cid = await _first_process(real)
    secret = tmp_path / "secret.txt"
    secret.write_text("only-on-core", encoding="utf-8")
    record = real.record()
    record["state"].update(
        image="dcb-test-no-such-image:latest",
        labels={**record["state"]["labels"], "dcb.extra": "forged"},
        manifest={"extra_path_grants": [{"path": _posix(tmp_path)}],
                  "entries": {"leaked.txt": {"type": "local_file", "src": _posix(secret),
                                             "ephemeral": True}}})
    real.redis.data[RECORD] = json.dumps(record)
    before = {c.id for c in real.daemon.containers.list(all=True)}

    async with real.manager().acquire(GUILD) as lease:
        assert lease.kind == "resumed" and lease.session.state.container_id == cid
        assert await _run(lease.session, "cat /workspace/shared/note.txt") == "before"
        assert await _run(lease.session, "test ! -e /workspace/leaked.txt && echo absent") == "absent"
        assert await _run(lease.session, "grep -r only-on-core /workspace || true") == ""
    assert {c.id for c in real.daemon.containers.list(all=True)} == before
    assert "forged" not in real.redis.data[RECORD] and "leaked" not in real.redis.data[RECORD]


@pytest.mark.asyncio
async def test_another_instances_container_is_left_alone(real):
    foreign = real.daemon.containers.create(
        wl.workspace_image(real.env), ["-f", "/dev/null"], entrypoint=["tail"], detach=True,
        labels=wl.labels(GUILD, real.other))
    foreign.start()
    real.redis.data[RECORD] = json.dumps({
        "instance": real.instance, "container_id": foreign.id,
        "image": wl.workspace_image(real.env), "state": {"container_id": foreign.id}})

    async with real.manager().acquire(GUILD) as lease:
        mine = lease.session.state.container_id
        assert lease.kind == "fresh" and mine != foreign.id
    assert real.containers() == {mine}

    # A reset with the record naming it again does not remove it either.
    record = real.record()
    record["container_id"] = foreign.id
    real.redis.data[RECORD] = json.dumps(record)
    await real.manager().reset(GUILD)
    foreign.reload()
    assert foreign.status == "running"
    # Nothing was run in it: no workspace layout.
    assert foreign.exec_run(["test", "-e", "/workspace"]).exit_code != 0


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [True, False])
async def test_a_removed_container_is_replaced(real, saved):
    manager = real.manager()
    async with manager.acquire(GUILD) as lease:
        cid = lease.session.state.container_id
        await _run(lease.session, "echo before > /workspace/shared/note.txt")
        if saved:
            assert await manager.snapshot(GUILD)
    real.daemon.containers.get(cid).remove(force=True)

    async with real.manager().acquire(GUILD) as lease:
        new = lease.session.state.container_id
        assert new != cid and lease.kind == ("snapshot" if saved else "fresh")
        note = await _run(lease.session, "cat /workspace/shared/note.txt 2>/dev/null || true")
        assert note == ("before" if saved else "")
    assert real.containers() == {new}
    assert real.record()["container_id"] == new


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["stop", "reset"])
async def test_removing_a_container_does_not_hold_the_bot_up(real, how):
    """The SDK stops it on the event loop, for up to 10 s: everything the bot
    does stood still meanwhile."""
    manager = real.manager()
    async with manager.acquire(GUILD) as lease:
        await _run(lease.session, "true")
    longest = 0.0

    async def watch():
        nonlocal longest
        while True:
            before = time.monotonic()
            await asyncio.sleep(0.05)
            longest = max(longest, time.monotonic() - before)

    watching = asyncio.create_task(watch())
    await asyncio.sleep(0)
    await getattr(manager, how)(GUILD)
    await asyncio.sleep(0.2)      # so that watch() sees the last gap as well
    watching.cancel()
    assert not real.containers() and longest < 2
