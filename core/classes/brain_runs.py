"""The brain calls running in this process, so an operator can see and stop
them (docs/admin-plan.md, section 9).

classes/brain.run_brain records each call when it starts and takes it off
when it ends. classes/admin_status.py publishes the list for the dashboard,
and its `brain.cancel` command ends in cancel().

The list is kept whether or not the dashboard is on: it costs next to
nothing, and one code path for every brain call is safer than two. Only the
publishing and the command handlers are behind DASHBOARD_ENABLED; with it off
nothing here is ever read, cancelled or written to Redis.

Cancelling stops the brain, not the reply. Cancelling the queue worker's task
would lose the files and the answer, and for an automatic run its outcome. So
every wait a call can be stopped in (a brain slot, the chat files, the
workspace, the agent run) is a task of its own (Run.stoppable), and a cancel
cancels only that. The task shares the caller's context, so context variables
behave as if it had been awaited in place.

A CancelledError that is the caller's own (shutdown, a voice call ending, the
BRAIN_TIMEOUT around the run) is passed on as ever: it is never reported as
an admin's stop, even when one was asked for too.

A call that has handed its job to a workflow is not stopped: the workflow
runs on by itself and is listed (and cancelled) as its own row, so cancel()
says so instead.

What is listed is not the user's own words: `request` is the persona's
`request` argument to ask_brain, written by the model, and the status line can
be model or search text.

For one event loop only: the functions that change the list never await, so
each is atomic (as in thread_inbox.py).

Pure: stdlib only.
"""
import asyncio
import contextlib
import logging
import time
import uuid

logger = logging.getLogger(__name__)

# The states of a call.
WAITING_SLOT = "waiting_slot"
LOADING_FILES = "loading_files"
WAITING_WORKSPACE = "waiting_workspace"   # and setting its folder up in it
RUNNING = "running"
ASKING = "asking"                         # running, waiting on ask_user
POSTING = "posting"

# What cancel() answers.
STOPPED = "stopped"
ALREADY_POSTING = "posting"
FINISHED = "finished"
HANDED_OVER = "workflow"

# What Discord sees of a cancel: never who did it.
STOPPED_LINE = "An admin stopped it."

REQUEST_CHARS = 200


class Stopped(Exception):
    """An admin stopped this call."""


class Run:
    def __init__(self, *, guild=None, channel=None, user=None, request: str = "",
                 kind: str = "chat", now: float | None = None):
        self.id = uuid.uuid4().hex
        self.guild, self.channel, self.user = guild, channel, user
        text = " ".join(str(request or "").split())
        self.request = text if len(text) <= REQUEST_CHARS else text[:REQUEST_CHARS - 1] + "…"
        self.kind = kind
        self.started = time.time() if now is None else now
        self.stopped_by_admin = False
        self.handed_over = False   # start_workflow gave the job to a workflow
        # () -> (the card's status line, turns, tokens), once there is a run.
        self.progress = None
        self._state = WAITING_SLOT
        self._handle: asyncio.Task | None = None
        self._questions = 0

    @property
    def state(self) -> str:
        return ASKING if self._questions and self._state == RUNNING else self._state

    def details(self) -> tuple[str, int, int]:
        if self.progress is None:
            return "", 0, 0
        try:
            return self.progress()
        except Exception as e:
            logger.warning(f"Brain: could not read a run's progress: {e}")
            return "", 0, 0

    def enter(self, state: str) -> None:
        self._state = state
        _changed(self.id)

    def check(self) -> None:
        """Raises Stopped once an admin has asked for it."""
        if self.stopped_by_admin:
            raise Stopped()

    @contextlib.contextmanager
    def asking(self):
        self._questions += 1
        _changed(self.id)
        try:
            yield
        finally:
            self._questions -= 1
            _changed(self.id)

    async def stoppable(self, state: str, make):
        """Awaits `make()` as a task of its own, in `state`, so cancel() can
        end that wait alone. Raises Stopped when an admin did. Whatever
        `make()` takes hold of (a slot, a lease) it must record itself,
        before it returns, where the caller's clean-up finds it: an admin or
        a shutdown can arrive after it took it and before this returns."""
        # A stop taken while no wait was running (stop() had no task to
        # cancel) must keep the next one from starting. No await from here to
        # the handle, so a cancel lands on one side.
        self.check()
        task = asyncio.create_task(make(), context=asyncio.current_task().get_context())
        self._handle = task
        self.enter(state)
        try:
            # wait, not `await task`: the caller's own cancel must reach the
            # caller, whatever the task does with its.
            await asyncio.wait({task})
        except asyncio.CancelledError:
            # Already ending: an admin's press must not cancel it a second time.
            self._handle = None
            task.cancel()
            # Cancelled again meanwhile: still wait for the task to unwind,
            # and do not cancel it twice.
            while not task.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait({task})
            if not task.cancelled():
                task.exception()   # retrieved: the caller's cancel is what counts
            raise
        if self.stopped_by_admin:
            if not task.cancelled():
                task.exception()
            # The caller's own cancel, swallowed somewhere without uncancel(),
            # still wins over the admin's.
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError()
            raise Stopped()
        return task.result()

    def stop(self) -> str:
        """cancel() for this run."""
        if self.handed_over:
            return HANDED_OVER
        if self._state == POSTING:
            return ALREADY_POSTING
        if self.stopped_by_admin:
            return STOPPED   # once: a second cancel would cut its clean-up short
        running = self._handle is not None and not self._handle.done()
        if self._state == RUNNING and not running:
            return ALREADY_POSTING   # it ended by itself; posting comes next
        self.stopped_by_admin = True
        if running:
            self._handle.cancel()
        _changed(self.id)
        return STOPPED


_RUNS: dict[str, Run] = {}
_listeners: list = []


def on_change(callback) -> None:
    """`callback(run_id)` on every start, end and change of state. It must
    not block; it is called from inside brain calls."""
    _listeners.append(callback)


def _changed(run_id: str) -> None:
    for callback in _listeners:
        try:
            callback(run_id)
        except Exception as e:
            logger.warning(f"Brain: a run listener failed: {e}")


def start(**fields) -> Run:
    run = Run(**fields)
    _RUNS[run.id] = run
    _changed(run.id)
    return run


def finish(run: Run) -> None:
    if _RUNS.pop(run.id, None) is not None:
        _changed(run.id)


def get(run_id: str) -> Run | None:
    return _RUNS.get(run_id)


def all_runs() -> list[Run]:
    return list(_RUNS.values())


def cancel(run_id: str) -> str:
    """STOPPED when the call was running or waiting and is now being
    stopped, ALREADY_POSTING when it is left to finish posting its files,
    HANDED_OVER when its job is a workflow's now (nothing is stopped),
    FINISHED when there is no such call."""
    run = _RUNS.get(run_id)
    return FINISHED if run is None else run.stop()


def reset() -> None:
    """For tests."""
    _RUNS.clear()
    _listeners.clear()
