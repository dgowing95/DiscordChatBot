"""One long-lived Docker container per server: the server's workspace.

It replaces the throwaway container every v2 code-tool call used to get.
A server's workspace survives between calls and core restarts, is snapshotted
to Redis on a timer and before it stops, stops after WORKSPACE_IDLE_SECONDS
unused, and gives each call its own folder (jobs/<id>/). The pure rules
(settings, the per-guild state machine) are in workspace_lifecycle.py; this
module does the Docker and Redis work they call for.

Getting a workspace (acquire), in order:

  1. warm in this process: use it ("cached");
  2. a record in Redis (dcb:workspace:v1:guild:{id}) naming a container
     this daemon still has: DockerSandboxClient.resume() re-attaches to it
     ("resumed"; a stopped one is started again);
  3. otherwise a new container.

A NEW container (3, or a failed 2) is filled from the guild's snapshot when
there is one ("snapshot"), else starts empty ("fresh"). A re-attached one never
is: its files are newer than any snapshot. That is why the session has no SDK
RemoteSnapshot (see workspace_snapshot_store.py for what one does on resume).

Checked live against the dev Docker daemon before this was written (phase 2
spike): resume re-attaches across a process restart; persist_workspace() works
while commands run; two Runner.run calls on one session in their own folders
do not mix; containers made by resume() go through the same
docker_client.containers.create the limits wrap; `kill -9 -1` in the container
kills everything but its init and leaves it usable.

Docker is required (main.py exits at startup without it, check_docker). A
daemon lost later is fail-soft: acquire raises WorkspaceUnavailable and the
caller tells the model the workspace is unavailable.

Labels on every container: dcb.role=workspace, dcb.guild, dcb.instance
(WORKSPACE_INSTANCE), so the reaper only ever removes its own containers and
two bots on one daemon never remove each other's.

Nothing in a record is trusted: whoever can write to Redis could name ANY
container on the node, or put in the stored session state what the SDK acts
on (a manifest that copies files from core's disk into the container, a
snapshot path, an image). So only the container id is taken from a record.
_recorded_container checks its three labels against this server and this
instance, and _resume_recorded builds the session state from core's own
values (_resume_state); the stored state is written but never read. A
container that fails the check is never resumed, removed or looked at again,
and the server is treated as having none. One the daemon no longer has is not
resumed either (the SDK would make another). A new path that takes an id from
a record must go through the check. Ids from the reaper's label filter, or of
a container this process made, are already known to be ours.
"""
import asyncio
import contextlib
import json
import logging
import posixpath
import time
import uuid
from dataclasses import dataclass, field

from classes import metrics
from classes import workspace_lifecycle as wl
from classes.workspace_snapshot_store import SnapshotTooLargeError, WorkspaceSnapshotStore

logger = logging.getLogger(__name__)

RECORD_KEY = wl.RECORD_KEY
DEFAULT_ROOT = "/workspace"
EXEC_TIMEOUT = 30
DELETE_TIMEOUT = 30
WAIT_SLICE = 5.0  # a missed wake-up only ever delays a waiting acquire this long
DOCKER_WAIT_SECONDS = 60
# A pre-warm waits this long for a slot, then gives up: it is only a head
# start, and the brain call waits for itself.
PREWARM_WAIT_SECONDS = 30
# How long shutdown waits for cancelled calls to give their workspace back. It
# comes out of the time for the saves, at most a quarter of it.
SHUTDOWN_FREE_SECONDS = 5.0


class WorkspaceUnavailable(Exception):
    """The server's workspace could not be got: Docker is down, or every
    warm workspace stayed busy for the caller's whole timeout."""


class _ForeignContainer(Exception):
    """A record names a container that is not this server's workspace."""


# --- Docker client and limits -------------------------------------------------

def memory_limit(env=None) -> int | None:
    """Memory cap in bytes for each workspace container (WORKSPACE_MEMORY_LIMIT,
    Docker's notation: "4g", "4gb", "512m" or plain bytes). Empty = no cap.

    The containers run on the node's Docker daemon, beside Kubernetes rather
    than inside it, so no pod limit covers them; one heavy task could take the
    RAM an LLM server on the same node was planned around. An unparseable
    value is logged and ignored (the chart refuses one at render time)."""
    from docker.utils import parse_bytes

    raw = wl._env_str("WORKSPACE_MEMORY_LIMIT", env)
    if not raw:
        return None
    try:
        limit = int(parse_bytes(raw))
    except Exception:
        limit = 0
    if limit <= 0:
        logger.error("WORKSPACE_MEMORY_LIMIT=%r is not a size like 4g or 512m; "
                     "workspaces run WITHOUT a memory cap", raw)
        return None
    return limit


def container_limits(env=None) -> dict:
    """The create() arguments for the WORKSPACE_* limits that are set."""
    limits = {}
    memory = memory_limit(env)
    if memory:
        limits["mem_limit"] = memory
        # The same figure for memory + swap, so swapping cannot dodge the cap.
        limits["memswap_limit"] = memory
    cpus = wl.cpu_limit(env)
    if cpus:
        limits["nano_cpus"] = int(cpus * 1_000_000_000)
    pids = wl.pids_limit(env)
    if pids:
        limits["pids_limit"] = pids
    return limits


class _LimitedContainers:
    """`docker_client.containers`, with the limits added to create()."""

    def __init__(self, containers, limits: dict):
        self._containers = containers
        self._limits = limits

    def create(self, *args, **kwargs):
        for key, value in self._limits.items():
            kwargs.setdefault(key, value)
        return self._containers.create(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._containers, name)


class _LimitedDockerClient:
    """A docker client that applies the limits to every container it creates.

    The SDK has no option for them: DockerSandboxClientOptions carries only
    image, ports, network mode and labels. Wrapping the client it is handed is
    the one seam that does not depend on SDK internals, and resume() creates
    its replacement containers through the same containers.create (spike
    check 7). Everything else passes straight through."""

    def __init__(self, client, limits: dict):
        self._client = client
        self.containers = _LimitedContainers(client.containers, limits)

    def __getattr__(self, name):
        return getattr(self._client, name)


def build_docker_client(env=None):
    from docker import from_env

    client = from_env()
    limits = container_limits(env)
    return _LimitedDockerClient(client, limits) if limits else client


def check_docker(*, wait_seconds: float = DOCKER_WAIT_SECONDS, from_env=None,
                 sleep=time.sleep, clock=time.monotonic, image: str | None = None) -> str | None:
    """None when the Docker daemon answers and the workspace image is there
    (pulled if missing), else the error to log before exiting. Retries the
    daemon for up to wait_seconds (one still starting); a missing socket
    fails instantly, so this does not stall a misconfigured start. Blocking:
    main.py calls it before the event loop starts."""
    if from_env is None:
        from docker import from_env
    image = image or wl.workspace_image()
    deadline = clock() + wait_seconds
    while True:
        try:
            client = from_env()
            client.ping()
            break
        except Exception as e:
            if clock() >= deadline:
                return (f"The server workspace needs Docker, and the Docker daemon could not be "
                        f"reached ({e}). Mount its socket into core (docker compose and the chart "
                        f"do) and make sure the daemon is running.")
            sleep(2)
    try:
        if not client.images.list(name=image):
            from docker.utils import parse_repository_tag
            logger.info(f"Pulling the workspace image {image}")
            repo, tag = parse_repository_tag(image)
            client.images.pull(repo, tag=tag or None)
    except Exception as e:
        return f"The workspace image {image} is missing and could not be pulled ({e})."
    return None


# --- one guild's workspace ----------------------------------------------------

@dataclass
class GuildWorkspace:
    """A warm workspace. Shared by every call in the guild: per-call details
    are on the Lease."""
    guild_id: str
    session: object
    sandbox_client: object
    root: str = DEFAULT_ROOT
    started_wall: float = field(default_factory=time.time)
    # Snapshot, process cleanup and stop never overlap (each runs commands
    # in the container that the others would break).
    ops: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Its saved snapshot could not be restored and no call has been told yet.
    # Kept here, not only on the starting call's Lease: a pre-warm usually
    # starts it, and the brain call after it would never hear.
    restore_failed_untold: bool = False

    @property
    def container_id(self) -> str:
        return self.session.state.container_id


@dataclass
class Lease:
    """What one call gets from acquire(): the shared workspace plus how it
    was made ready for this call."""
    workspace: GuildWorkspace
    kind: str
    restore_failed: bool = False
    # Set by the call once it has told the user about restore_failed. A call
    # that ends without doing so (an error, a cancel) gives it back, so the
    # next call tells them instead.
    restore_reported: bool = False

    @property
    def session(self):
        return self.workspace.session

    @property
    def sandbox_client(self):
        return self.workspace.sandbox_client

    @property
    def root(self) -> str:
        return self.workspace.root

    @property
    def guild_id(self) -> str:
        return self.workspace.guild_id

    def job_dir(self, job_id: str) -> str:
        """The call's folder relative to the workspace root (what the model
        and exec_command's workdir see)."""
        return wl.job_dir(job_id)

    def job_path(self, job_id: str) -> str:
        return posixpath.join(self.root, wl.job_dir(job_id))


class Workspaces:
    """Every server's workspace for this core process. One instance
    (workspaces()); tests build their own with fakes."""

    def __init__(self, *, sandbox_client=None, docker_client=None, store=None, redis=None,
                 clock=time.monotonic, env=None):
        self._env = env
        self._sandbox_client = sandbox_client
        self._docker = docker_client
        self._store = store
        self._redis = redis
        self._clock = clock
        self.lifecycle = wl.Lifecycle(
            idle=wl.idle_seconds(env), interval=wl.snapshot_interval_seconds(env),
            max_warm=wl.max_warm(env))
        self._live: dict[str, GuildWorkspace] = {}
        self._changed = asyncio.Condition()
        # Record writes are load-merge-set, so one guild's are serialized:
        # a release and a timed snapshot could otherwise drop each other's
        # fields.
        self._record_locks: dict[str, asyncio.Lock] = {}
        # Pre-warms in flight (see prewarm), so a burst of messages starts
        # one, and the tasks themselves, so none is garbage-collected early.
        self._prewarming: set[str] = set()
        self._prewarm_tasks: set[asyncio.Task] = set()

    # --- wiring -------------------------------------------------------------

    @property
    def docker(self):
        if self._docker is None:
            self._docker = build_docker_client(self._env)
        return self._docker

    @property
    def sandbox_client(self):
        if self._sandbox_client is None:
            from agents.sandbox.sandboxes.docker import DockerSandboxClient
            self._sandbox_client = DockerSandboxClient(self.docker)
        return self._sandbox_client

    @property
    def store(self):
        if self._store is None:
            self._store = WorkspaceSnapshotStore()
        return self._store

    @property
    def redis(self):
        if self._redis is None:
            from classes.redis_client import text_client
            self._redis = text_client()
        return self._redis

    @property
    def max_warm(self) -> int:
        """WORKSPACE_MAX_WARM as this process started with it."""
        return self.lifecycle.max_warm

    def _instance(self) -> str:
        return wl.instance(self._env)

    def _gauge(self) -> None:
        metrics.set_workspaces_warm(self.lifecycle.warm_count())

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    # --- containers named by a record -------------------------------------

    async def _recorded_container(self, guild: str, container_id: str):
        """THE check for a container id that came from Redis. The container when
        it carries this server's workspace labels, None when the daemon no
        longer has it. Any other container raises _ForeignContainer; a daemon
        that cannot answer raises its own error, so nothing is done to an
        unchecked container."""
        from docker.errors import NotFound

        def _get():
            try:
                return self.docker.containers.get(container_id)
            except NotFound:
                return None
        container = await asyncio.to_thread(_get)
        if container is None:
            return None
        found = getattr(container, "labels", None) or {}
        if any(found.get(k) != v for k, v in wl.labels(guild, self._instance()).items()):
            logger.warning(f"Workspace: guild {guild}'s record names container {container_id}, "
                           f"which is not that server's workspace; leaving it alone")
            raise _ForeignContainer(container_id)
        return container

    def _resume_state(self, guild: str, container_id: str):
        """The session state to re-attach with: what _create's session holds
        once started (no manifest entries, no snapshot), from core's own
        settings. The image only matters if the SDK creates a container, which
        _resume_recorded undoes, so the current one does for _retire too."""
        from agents.sandbox import Manifest
        from agents.sandbox.sandboxes.docker import DockerSandboxSessionState
        from agents.sandbox.snapshot import NoopSnapshot

        session_id = uuid.uuid4()
        return DockerSandboxSessionState(
            session_id=session_id, container_id=container_id,
            image=wl.workspace_image(self._env), labels=wl.labels(guild, self._instance()),
            manifest=Manifest(), snapshot=NoopSnapshot(id=str(session_id)),
            workspace_root_ready=True)

    async def _resume_recorded(self, guild: str, record: dict):
        """A started session on the record's container; None when the daemon no
        longer has it. Only the id is taken from the record."""
        container = await self._recorded_container(guild, record.get("container_id"))
        if container is None:
            return None
        session = await self.sandbox_client.resume(self._resume_state(guild, container.id))
        if session.state.container_id != container.id:
            # It went after the check, and the SDK made another one.
            await self._delete_container(session)
            return None
        await session.start()
        return session

    # --- records ------------------------------------------------------------

    async def _load_record(self, guild: str) -> dict | None:
        try:
            raw = await self.redis.get(RECORD_KEY.format(guild))
            return json.loads(raw) if raw else None
        except Exception as e:
            logger.warning(f"Workspace: could not read guild {guild}'s record: {e}")
            return None

    def _record_lock(self, guild: str) -> asyncio.Lock:
        return self._record_locks.setdefault(guild, asyncio.Lock())

    async def _save_record(self, guild: str, **changes) -> None:
        """Merges changes into the guild's record (best-effort)."""
        try:
            async with self._record_lock(guild):
                record = await self._load_record(guild) or {}
                record.update(changes, instance=self._instance(), updated_at=time.time())
                await self.redis.set(RECORD_KEY.format(guild), json.dumps(record))
        except Exception as e:
            logger.warning(f"Workspace: could not save guild {guild}'s record: {e}")

    async def _delete_record(self, guild: str) -> None:
        try:
            async with self._record_lock(guild):
                await self.redis.delete(RECORD_KEY.format(guild))
        except Exception as e:
            logger.warning(f"Workspace: could not delete guild {guild}'s record: {e}")

    async def _save_session(self, guild: str, session) -> None:
        await self._save_record(
            guild, container_id=session.state.container_id, image=wl.workspace_image(self._env),
            state=self.sandbox_client.serialize_session_state(session.state))

    # --- acquire / release ----------------------------------------------------

    def is_warm(self, guild_id) -> bool:
        return self.lifecycle.is_warm(str(guild_id))

    def prewarm(self, guild_id) -> None:
        """Starts the guild's workspace in the background when it is not
        running (WORKSPACE_PREWARM, on by default), so the brain call the
        reply may make finds it ready. Fire-and-forget and fail-soft: a
        failure is logged, and the brain call tries again itself."""
        guild = str(guild_id)
        if (not wl.prewarm(self._env) or self.lifecycle.is_warm(guild)
                or guild in self._prewarming):
            return
        self._prewarming.add(guild)
        task = asyncio.create_task(self._prewarm(guild))
        self._prewarm_tasks.add(task)
        task.add_done_callback(self._prewarm_tasks.discard)

    async def _prewarm(self, guild: str) -> None:
        try:
            async with self.acquire(guild, timeout=PREWARM_WAIT_SECONDS, prewarm=True):
                pass
        except Exception as e:
            logger.info(f"Workspace: pre-warming guild {guild}'s workspace failed: {e}")
        finally:
            self._prewarming.discard(guild)

    @contextlib.asynccontextmanager
    async def acquire(self, guild_id, *, timeout: float | None = None, prewarm: bool = False):
        """The guild's workspace for one call, as a Lease. Waits (up to
        timeout) while it starts, stops or resets, or while every warm slot
        is busy. Raises WorkspaceUnavailable. A pre-warm's lease never takes
        the lost-snapshot notice (the next real call does; one that ends
        without reporting it gives it back) and its release
        does not count as a change (no snapshot for it)."""
        lease = await self._acquire(str(guild_id), timeout)
        if not prewarm and lease.workspace.restore_failed_untold:
            lease.workspace.restore_failed_untold = False
            lease.restore_failed = True
        try:
            yield lease
        finally:
            if lease.restore_failed and not lease.restore_reported:
                lease.workspace.restore_failed_untold = True
            await self._release(str(guild_id), changed=not prewarm)

    async def _acquire(self, guild: str, timeout: float | None) -> Lease:
        # Real time, not self._clock: this bounds an actual wait, while the
        # injected clock drives the lifecycle's timers (frozen in tests).
        deadline = None if timeout is None else time.monotonic() + timeout
        started = self._clock()
        while True:
            decision = self.lifecycle.acquire(guild, self._clock())
            if decision.action == wl.USE:
                metrics.observe_workspace_start("cached", self._clock() - started)
                return Lease(self._live[guild], "cached")
            if decision.action == wl.START:
                try:
                    workspace, kind, restore_failed = await self._start(guild)
                except BaseException as e:
                    if self.lifecycle.start_failed(guild):
                        await self._wipe(guild)  # a reset asked for while it started
                    await self._notify()
                    if isinstance(e, Exception):
                        logger.warning(f"Workspace: could not start guild {guild}'s workspace: {e}")
                        raise WorkspaceUnavailable(str(e)) from e
                    raise
                self._live[guild] = workspace
                self.lifecycle.started(guild, self._clock(), dirty=kind == "resumed")
                self._gauge()
                workspace.restore_failed_untold = restore_failed
                try:
                    await self._notify()
                except asyncio.CancelledError:
                    # Already counted as held, and no caller has a lease to
                    # give back.
                    await self._release(guild, changed=False)
                    raise
                metrics.observe_workspace_start(kind, self._clock() - started)
                logger.info(f"Workspace: guild {guild} ready ({kind})")
                return Lease(workspace, kind)
            if decision.action == wl.EVICT:
                logger.info(f"Workspace: stopping guild {decision.victim}'s idle workspace "
                            f"to make room for guild {guild}")
                await self._stop(decision.victim)
                continue
            # WAIT
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise WorkspaceUnavailable("every workspace stayed busy")
            wait = WAIT_SLICE if remaining is None else min(WAIT_SLICE, remaining)
            async with self._changed:
                try:
                    await asyncio.wait_for(self._changed.wait(), wait)
                except asyncio.TimeoutError:
                    pass

    async def _release(self, guild: str, changed: bool = True) -> None:
        if not self.lifecycle.release(guild, self._clock(), changed=changed):
            return
        workspace = self._live.get(guild)
        try:
            if workspace is not None:
                async with workspace.ops:
                    await self._kill_leftovers(workspace)
        finally:
            reset = self.lifecycle.cleaned(guild, self._clock())
            await self._notify()
            # In the finally, like _stop's: the guild is STOPPING for it now.
            if reset:
                await self._wipe(guild)  # a reset was waiting for the last call
        if not reset:
            await self._save_record(guild)  # updated_at = last used

    async def _kill_leftovers(self, workspace: GuildWorkspace) -> None:
        """Ends everything a call left running (a server, a sleep loop), so
        it does not hold CPU or memory until the idle stop. The container's
        init (`tail -f /dev/null`, PID 1) is never signalled by kill -1."""
        try:
            with contextlib.suppress(Exception):
                await workspace.session.pty_terminate_all()
            await workspace.session.exec("kill -9 -1 2>/dev/null; true", timeout=EXEC_TIMEOUT)
        except Exception as e:
            logger.warning(f"Workspace: could not stop leftover processes in guild "
                           f"{workspace.guild_id}'s workspace: {e}")

    # --- starting ------------------------------------------------------------

    async def _start(self, guild: str) -> tuple[GuildWorkspace, str, bool]:
        client = self.sandbox_client
        image = wl.workspace_image(self._env)
        record = await self._load_record(guild)
        session, kind = None, None
        if record and record.get("instance") == self._instance() and record.get("container_id"):
            if record.get("image") == image:
                try:
                    session = await self._resume_recorded(guild, record)
                    if session:
                        kind = "resumed"
                except _ForeignContainer:
                    pass  # already logged: as if the record had no container
                except Exception as e:
                    logger.warning(f"Workspace: could not resume guild {guild}'s container, "
                                   f"making a new one: {e}")
                    session = None
            else:
                # WORKSPACE_IMAGE changed: save the old container's files,
                # then move them to a container of the new image.
                await self._retire(guild, record)
        if session is None:
            session = await self._create(guild)
        restore_failed = False
        if kind is None:
            kind, session, restore_failed = await self._fill(guild, session)
        root = await self._root(session)
        workspace = GuildWorkspace(guild, session, client, root)
        await self._exec(session, "mkdir -p " + " ".join(wl.LAYOUT), root)
        await self._save_session(guild, session)
        return workspace, kind, restore_failed

    async def _create(self, guild: str):
        from agents.sandbox.sandboxes.docker import DockerSandboxClientOptions

        options = DockerSandboxClientOptions(
            image=wl.workspace_image(self._env), labels=wl.labels(guild, self._instance()))
        session = await self.sandbox_client.create(options=options, snapshot=None)
        await session.start()
        return session

    async def _fill(self, guild: str, session):
        """A NEW container: the guild's snapshot goes in, if it has one. A
        snapshot that cannot be restored is dropped (it would otherwise fail
        every start until its TTL ran out) and the guild starts empty in a
        clean container, since a half-unpacked tar may be left behind."""
        sid = wl.snapshot_id(guild)
        try:
            if not await self.store.exists(sid):
                return "fresh", session, False
        except Exception as e:
            logger.warning(f"Workspace: could not check guild {guild}'s snapshot: {e}")
            return "fresh", session, False
        try:
            await session.hydrate_workspace(await self.store.download(sid))
            return "snapshot", session, False
        except Exception as e:
            logger.warning(f"Workspace: guild {guild}'s snapshot could not be restored, "
                           f"starting empty: {e}")
        with contextlib.suppress(Exception):
            await self.store.delete(sid)
        await self._delete_container(session)
        return "fresh", await self._create(guild), True

    async def _root(self, session) -> str:
        try:
            result = await session.exec("pwd", shell=False, timeout=EXEC_TIMEOUT)
            root = result.stdout.decode("utf-8", errors="replace").strip()
            if result.ok() and root.startswith("/"):
                return root
        except Exception:
            pass
        return DEFAULT_ROOT

    async def _exec(self, session, command: str, root: str):
        return await session.exec(f"cd {root} && {command}", timeout=EXEC_TIMEOUT)

    # --- snapshot / stop / reset ------------------------------------------

    async def snapshot(self, guild_id) -> bool:
        """Saves a warm guild's workspace now. True when it was saved."""
        guild = str(guild_id)
        workspace = self._live.get(guild)
        if workspace is None:
            return False
        async with workspace.ops:
            return await self._snapshot_locked(workspace)

    async def _snapshot_locked(self, workspace: GuildWorkspace) -> bool:
        guild = workspace.guild_id
        started = self._clock()
        ok, reason = False, None
        try:
            ok = await asyncio.wait_for(self._save_snapshot(workspace),
                                        wl.snapshot_timeout_seconds(self._env))
        except SnapshotTooLargeError as e:
            reason = "too_large"
            logger.warning(f"Workspace: {e}; keeping the previous snapshot")
            await self._save_record(guild, snapshot_too_large=True)
        except asyncio.TimeoutError:
            reason = "timeout"
            logger.warning(f"Workspace: snapshot of guild {guild} timed out")
        except Exception as e:
            reason = "error"
            logger.warning(f"Workspace: snapshot of guild {guild} failed: {e}")
        if reason:
            metrics.inc_workspace_snapshot_failure(reason)
        self.lifecycle.snapshotted(guild, self._clock(), ok)
        logger.info(f"Workspace: guild {guild} snapshot {'saved' if ok else 'not saved'} "
                    f"in {self._clock() - started:.1f}s")
        return ok

    async def _save_snapshot(self, workspace: GuildWorkspace) -> bool:
        # Pruned in the container first: persist_workspace() cannot leave
        # paths out. Old job folders go for good (WORKSPACE_JOB_RETENTION_HOURS),
        # caches are rebuilt on demand.
        minutes = wl.job_retention_hours(self._env) * 60
        await self._exec(
            workspace.session,
            f"find {wl.JOBS_DIR} -mindepth 1 -maxdepth 1 -mmin +{minutes} -exec rm -rf {{}} + ; "
            "find . -name __pycache__ -type d -prune -exec rm -rf {} + ; "
            "rm -rf .cache ; true",
            workspace.root)
        started = self._clock()
        data = await workspace.session.persist_workspace()
        size = await self.store.upload(wl.snapshot_id(workspace.guild_id), data)
        metrics.observe_workspace_snapshot(self._clock() - started, size)
        await self._save_record(workspace.guild_id, last_snapshot_at=time.time(),
                                snapshot_bytes=size, snapshot_too_large=False)
        return True

    async def stop(self, guild_id, *, snapshot: bool = True) -> bool:
        """Snapshot (when changed) and stop an idle guild's workspace. False
        when it is busy or not warm."""
        guild = str(guild_id)
        if not self.lifecycle.begin_stop(guild):
            return False
        await self._stop(guild, snapshot=snapshot)
        return True

    async def _stop(self, guild: str, *, snapshot: bool = True) -> None:
        """The guild is already STOPPING in the lifecycle."""
        workspace = self._live.pop(guild, None)
        try:
            if workspace is not None:
                async with workspace.ops:
                    state = self.lifecycle.state(guild)
                    saved = True
                    if snapshot and state.dirty:
                        saved = await self._snapshot_locked(workspace)
                    await self._put_away(guild, workspace.session, saved)
        finally:
            # In the finally: stopped() has cleared reset_pending and left the
            # guild STOPPING for it, so a skipped wipe would strand the guild.
            if self.lifecycle.stopped(guild):
                await self._wipe(guild)  # asked for while it stopped
            self._gauge()
            await self._notify()
        logger.info(f"Workspace: guild {guild} stopped")

    async def _put_away(self, guild: str, session, saved: bool) -> None:
        """Removes a container whose files are safely in the snapshot. One
        whose snapshot failed (too large, say) is only stopped and its record
        kept: removing it would lose everything since the last snapshot. The
        next call resumes it, files and all; the reaper leaves stopped
        containers alone, and /workspace reset removes it."""
        if saved:
            await self._delete_container(session)
            await self._save_record(guild, container_id=None, state=None)
            return
        logger.warning(f"Workspace: guild {guild}'s workspace could not be saved, so its "
                       f"container is stopped and kept rather than removed")

        def _stop():
            self.docker.containers.get(session.state.container_id).stop(timeout=5)
        try:
            await asyncio.to_thread(_stop)
        except Exception as e:
            logger.warning(f"Workspace: could not stop guild {guild}'s container: {e}")

    async def _delete_container(self, session) -> None:
        """Its files are saved, or are to be wiped. Killed in a thread first:
        the SDK's delete() stops a running container on the event loop, and
        the container only gives in after Docker's 10 s, so the whole bot
        stood still for that long. A cancel waits for the removal: a container
        killed but not removed would stay, since the reaper leaves stopped
        ones alone."""
        def _kill():
            self.docker.containers.get(session.state.container_id).kill()

        async def _remove():
            with contextlib.suppress(Exception):   # gone or stopped already
                await asyncio.to_thread(_kill)
            await self.sandbox_client.delete(session)
        removal = asyncio.create_task(_remove())
        try:
            await asyncio.wait_for(asyncio.shield(removal), DELETE_TIMEOUT)
        except asyncio.CancelledError:
            await asyncio.wait({removal}, timeout=DELETE_TIMEOUT)
            raise
        except Exception as e:
            logger.warning(f"Workspace: could not remove a container: {e}")

    async def reset(self, guild_id) -> str:
        """Wipes the guild's workspace: container, record and snapshot.
        "now", or "later" when calls are running (it happens when the last
        one ends; new calls wait for it)."""
        guild = str(guild_id)
        when = self.lifecycle.request_reset(guild)
        if when == "now":
            await self._wipe(guild)
        return when

    async def _wipe(self, guild: str) -> None:
        """The guild is STOPPING in the lifecycle."""
        try:
            workspace = self._live.pop(guild, None)
            if workspace is not None:
                async with workspace.ops:
                    await self._delete_container(workspace.session)
            record = await self._load_record(guild)
            if record and record.get("container_id"):
                await self._remove_recorded(guild, record["container_id"])
            await self._delete_record(guild)
            with contextlib.suppress(Exception):
                await self.store.delete(wl.snapshot_id(guild))
        finally:
            self.lifecycle.stopped(guild, wiped=True)
            self._gauge()
            await self._notify()
        logger.info(f"Workspace: guild {guild} reset")

    async def _remove_recorded(self, guild: str, container_id: str) -> None:
        """Removes the container a record names, if it is this server's."""
        with contextlib.suppress(Exception):
            container = await self._recorded_container(guild, container_id)
            if container is not None:
                await asyncio.to_thread(container.remove, force=True)

    async def _remove_container_id(self, container_id: str) -> bool:
        """Only for an id from the reaper's own label filter; one from a record
        goes to _remove_recorded."""
        def _remove():
            try:
                self.docker.containers.get(container_id).remove(force=True)
                return True
            except Exception:
                return False
        return await asyncio.to_thread(_remove)

    async def _retire(self, guild: str, record: dict) -> bool:
        """Snapshot and remove a container this process is not using (left
        by an earlier process, or on the old image). Best-effort. False when
        there was none to retire: gone, or not ours."""
        try:
            session = await self._resume_recorded(guild, record)
            if session is None:  # gone: nothing to save or remove
                await self._save_record(guild, container_id=None, state=None)
                return False
            workspace = GuildWorkspace(guild, session, self.sandbox_client,
                                       await self._root(session))
            async with workspace.ops:
                saved = await self._snapshot_locked(workspace)
                await self._put_away(guild, session, saved)
        except _ForeignContainer:
            # Forgotten, or the reaper would try it again on every tick.
            await self._save_record(guild, container_id=None, state=None)
            return False
        except Exception as e:
            # Nothing was retired: the record still names it, so the next
            # tick tries again.
            logger.warning(f"Workspace: could not retire guild {guild}'s old container: {e}")
            return False
        return True

    # --- background --------------------------------------------------------

    async def reap(self) -> int:
        """Removes our labelled containers that no record names (a stale
        process's leftovers), and retires ones whose record says they have
        been unused past WORKSPACE_IDLE_SECONDS while nothing here holds them
        (core restarted and nobody came back). Returns how many it removed."""
        instance = self._instance()

        def _list():
            return self.docker.containers.list(
                all=True, filters={"label": ["dcb.role=workspace", f"dcb.instance={instance}"]})

        try:
            containers = await asyncio.to_thread(_list)
        except Exception as e:
            logger.warning(f"Workspace: could not list containers to reap: {e}")
            return 0
        removed = 0
        for container in containers:
            guild = (getattr(container, "labels", None) or {}).get("dcb.guild")
            live = self._live.get(guild) if guild else None
            if live is not None and live.container_id == container.id:
                continue
            # Being started or stopped here right now: a new container is in
            # no record until its start finishes, so it would look orphaned.
            if guild and self.lifecycle.state(guild).phase in (wl.STARTING, wl.STOPPING):
                continue
            record = await self._load_record(guild) if guild else None
            if not record or record.get("container_id") != container.id:
                if await self._remove_container_id(container.id):
                    removed += 1
                continue
            idle_for = time.time() - float(record.get("updated_at") or 0)
            # Running ones only: a stopped one is a workspace whose snapshot
            # failed (_put_away), kept for its next call.
            running = getattr(container, "status", "running") == "running"
            if (live is None and running and idle_for > self.lifecycle.idle
                    and self.lifecycle.claim_cold(guild)):
                try:
                    if await self._retire(guild, record):
                        removed += 1
                finally:
                    if self.lifecycle.stopped(guild):
                        await self._wipe(guild)  # asked for while it was retired
                    await self._notify()
        if removed:
            metrics.inc_workspace_reaped(removed)
            logger.info(f"Workspace: removed {removed} leftover container(s)")
        return removed

    async def tick(self) -> None:
        """Timed snapshots and idle stops that are due, then the reaper."""
        for guild, action in self.lifecycle.due(self._clock()):
            try:
                if action == wl.STOP:
                    await self.stop(guild)
                else:
                    await self.snapshot(guild)
            except Exception as e:
                logger.warning(f"Workspace: {action} of guild {guild} failed: {e}")
        await self.reap()

    async def run_forever(self) -> None:
        """The 60 s loop main.py starts once the bot is ready."""
        while True:
            try:
                await self.tick()
            except Exception as e:
                logger.warning(f"Workspace: background tick failed: {e}")
            await asyncio.sleep(wl.TICK_SECONDS)

    async def shutdown(self) -> None:
        """Core is closing: snapshot every changed warm workspace, all within
        WORKSPACE_SNAPSHOT_TIMEOUT_SECONDS, and leave the containers running
        for the next process to resume (the reaper cleans up if none does).

        A brain call cancelled with its queue worker is still giving its
        workspace back here: the agents SDK cancels a running tool without
        waiting for it. So this waits a little for every call to let go (and
        for a reset that waited for it), and saves a workspace that is still
        held then as well."""
        timeout = wl.snapshot_timeout_seconds(self._env)

        async def _all():
            await self._until_free(min(SHUTDOWN_FREE_SECONDS, timeout / 4))
            for guild in list(self.lifecycle.warm_guilds()):
                state = self.lifecycle.state(guild)
                if state.dirty or state.refcount:
                    await self.snapshot(guild)
        try:
            await asyncio.wait_for(_all(), timeout)
        except Exception as e:
            logger.warning(f"Workspace: snapshots at shutdown did not all finish: {e}")

    async def _until_free(self, seconds: float) -> None:
        """Until no call holds a workspace and none is being cleaned, stopped
        or wiped, or `seconds` have passed."""
        def free():
            return not any(state.refcount or state.cleaning or state.phase == wl.STOPPING
                           for state in self.lifecycle.guilds.values())
        with contextlib.suppress(asyncio.TimeoutError):
            async with asyncio.timeout(seconds):
                async with self._changed:
                    await self._changed.wait_for(free)

    # --- what the dashboard is told -----------------------------------------

    def states(self) -> dict[str, tuple[bool, int, bool]]:
        """Server id -> (running, calls holding it, a reset is waiting), for
        every server that is any of the three. Reads this process's state
        only: no await, no lock, no Docker."""
        found = {}
        for guild, state in self.lifecycle.guilds.items():
            now = (state.phase == wl.WARM, state.refcount, state.reset_pending)
            if any(now):
                found[guild] = now
        return found

    # --- /workspace status -------------------------------------------------

    async def _container_running(self, guild: str, container_id) -> bool:
        try:
            container = await self._recorded_container(guild, container_id)
        except Exception:
            return False
        return container is not None and container.status == "running"

    async def status(self, guild_id) -> dict:
        guild = str(guild_id)
        record = await self._load_record(guild) or {}
        workspace = self._live.get(guild)
        state = self.lifecycle.state(guild)
        jobs = None
        if workspace is not None:
            try:
                result = await self._exec(workspace.session,
                                          f"ls -1 {wl.JOBS_DIR} 2>/dev/null | wc -l", workspace.root)
                jobs = int(result.stdout.decode().strip() or 0)
            except Exception:
                jobs = None
        try:
            size = await self.store.size(wl.snapshot_id(guild))
        except Exception:
            size = None
        # Not in use by this process, but its container may still be running
        # from before a core restart: the next task re-attaches to it.
        waiting = False
        # Another bot's record (the key is not per instance) names its own
        # container: that is not a forged record, and not ours to look at.
        if (workspace is None and record.get("container_id")
                and record.get("instance") == self._instance()):
            waiting = await self._container_running(guild, record["container_id"])
        return {
            "warm": workspace is not None,
            "waiting": waiting,
            "busy": state.refcount,
            "started_at": workspace.started_wall if workspace is not None else None,
            "last_snapshot_at": record.get("last_snapshot_at"),
            "snapshot_bytes": size,
            "snapshot_too_large": bool(record.get("snapshot_too_large")),
            "jobs": jobs,
        }


_WORKSPACES: Workspaces | None = None


def workspaces() -> Workspaces:
    """The process's one Workspaces."""
    global _WORKSPACES
    if _WORKSPACES is None:
        _WORKSPACES = Workspaces()
    return _WORKSPACES
