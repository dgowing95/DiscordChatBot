"""Stopping a brain call from outside (core/classes/brain_runs.py and its use
in brain.py), on the real SDK Runner with agents.testing's ScriptedModel; the
`runs` status and the two cancel commands (admin_status.py, main.py).

Run from the repo root:
    pytest core/tests/brain_runs_tests.py
"""
import asyncio
import contextlib
import gc
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agents import function_tool
from prometheus_client import REGISTRY
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

from admin_commands_tests import FakeRedis as StreamRedis
from brain_tests import _brain, _ctx, _Lease, _report_call, _Session
from classes import (admin_commands, admin_protocol as protocol, admin_status, brain, brain_inbox,
                     brain_question, brain_result, brain_runs, llm_lanes, message_queue as mq,
                     tool_functions, workflow_policy as wp, workflow_tools, workflows)
from classes.laned_model import LanedModel

import main as m

LINE = brain_runs.STOPPED_LINE
RUNS = protocol.key("test-bot", protocol.RUNS)


_workers_before = []


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    mq.reset_pool()
    _workers_before[:] = [mq.target_workers()]
    brain_inbox.reset()
    monkeypatch.setattr(brain, "_slots", None)
    monkeypatch.setattr(brain, "_skills_index", AsyncMock(return_value=""))
    yield
    mq.reset_pool()
    brain_inbox.reset()


async def _until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.001)


def _state(state):
    return lambda: any(run.state == state for run in brain_runs.all_runs())


def _only_run():
    (run,) = brain_runs.all_runs()
    return run


def _nothing_left():
    assert brain_runs.all_runs() == []
    assert brain._brain_slots().in_use == 0
    assert [mq.target_workers()] == _workers_before   # no spare worker left counted


class _Leases:
    """Stands in for brain._acquire_workspace: counts what is held, and can
    keep a call waiting."""

    def __init__(self, session=None):
        self.session = session or _Session()
        self.held = 0
        self.free = asyncio.Event()
        self.free.set()

    def __call__(self, guild_id):
        return self._lease()

    @contextlib.asynccontextmanager
    async def _lease(self):
        await self.free.wait()
        self.held += 1
        try:
            yield _Lease(self.session)
        finally:
            self.held -= 1


@contextlib.contextmanager
def _world(monkeypatch, model, extra_tools=(), session=None):
    leases = _Leases(session)
    with _brain(model, session=leases.session, extra_tools=extra_tools), \
         patch.object(brain, "_acquire_workspace", leases):
        yield leases


def _hanging_tool():
    started = asyncio.Event()

    @function_tool
    async def long_job() -> str:
        """Long."""
        started.set()
        await asyncio.sleep(30)
        return "done"

    return long_job, started


def _call(name, args=None, call_id="c1"):
    return ModelStep(output=[function_call(name, args or {}, call_id=call_id)])


def _running_script(monkeypatch):
    """A run that hangs in a tool."""
    tool, started = _hanging_tool()
    session = _Session()
    model = ScriptedModel([_call("long_job")])
    return tool, started, session, model


# --------------------------- cancel, state by state ---------------------------

@pytest.mark.asyncio
async def test_cancel_while_running_is_partial_with_its_files(monkeypatch):
    tool, started, session, model = _running_script(monkeypatch)
    ctx = _ctx()

    async def _deliver(*args, **kwargs):
        return [SimpleNamespace(name="chart.png", data=b"png", caption="")], []

    monkeypatch.setattr("classes.workspace_tools._deliver", _deliver)
    post = AsyncMock(return_value=["chart.png"])
    monkeypatch.setattr(brain, "_post_files", post)
    with _world(monkeypatch, model, [tool], session) as leases:
        call = asyncio.create_task(brain.run_brain(ctx, "Make a chart"))
        await asyncio.wait_for(started.wait(), 5)
        run = _only_run()
        assert run.state == brain_runs.RUNNING
        assert brain_runs.cancel(run.id) == brain_runs.STOPPED
        assert brain_runs.cancel(run.id) == brain_runs.STOPPED   # a second press
        report = await asyncio.wait_for(call, 5)
        assert leases.held == 0
    assert report.status == brain_result.PARTIAL
    assert report.files_posted == ["chart.png"]
    assert LINE in report.note and "Do not ask for the same thing again" in report.note
    post.assert_awaited_once()
    assert ctx["brain_stopped"] and "brain_run" not in ctx
    assert brain_runs.cancel(run.id) == brain_runs.FINISHED
    _nothing_left()


class _HangingModel(ScriptedModel):
    """A model call that never answers."""

    def __init__(self):
        super().__init__([])
        self.called = asyncio.Event()

    async def get_response(self, *args, **kwargs):
        self.called.set()
        await asyncio.sleep(30)


def _cancelled_calls() -> float:
    return REGISTRY.get_sample_value("discord_bot_llm_call_seconds_count",
                                     {"caller": "brain", "outcome": "cancelled"}) or 0


@pytest.mark.asyncio
async def test_cancel_during_a_model_call_frees_the_lane_and_is_counted(monkeypatch):
    llm_lanes.configure_host("test-host", 2, 1)
    inner = _HangingModel()
    before = _cancelled_calls()
    with _world(monkeypatch, LanedModel(inner, "test-host", 60)) as leases:
        call = asyncio.create_task(brain.run_brain(_ctx(), "x"))
        await asyncio.wait_for(inner.called.wait(), 5)
        brain_runs.cancel(_only_run().id)
        report = await asyncio.wait_for(call, 5)
        assert leases.held == 0
    assert report.status == brain_result.PARTIAL and LINE in report.note
    assert _cancelled_calls() == before + 1
    lanes = llm_lanes.lanes_for("test-host")
    assert sum(counts["in_use"] for counts in lanes.snapshot().values()) == 0
    _nothing_left()


@pytest.mark.asyncio
async def test_ask_brain_refuses_for_the_rest_of_the_reply(monkeypatch):
    ran = []

    async def _run_brain(ctx, request, files):
        ran.append(request)
        ctx["brain_stopped"] = True
        return brain_result.BrainReport(status=brain_result.PARTIAL)

    monkeypatch.setattr(brain, "run_brain", _run_brain)
    wrapper = SimpleNamespace(context={}, tool_name="ask_brain", run_config=None)

    async def ask(request):
        return await tool_functions.ask_brain.on_invoke_tool(
            _tool_context(wrapper.context), json.dumps({"request": request}))

    # Two calls of one turn: the second waits on the lock and is then refused.
    results = await asyncio.gather(ask("first"), ask("second"))
    assert ran == ["first"]
    assert results[1] == tool_functions.ADMIN_STOPPED_NO_BRAIN
    assert await ask("third") == tool_functions.ADMIN_STOPPED_NO_BRAIN


def _tool_context(context):
    from agents.tool_context import ToolContext
    return ToolContext(context=context, tool_name="ask_brain", tool_call_id="t",
                       tool_arguments="{}")


@pytest.mark.asyncio
async def test_cancel_while_waiting_for_a_slot_fails_at_once(monkeypatch):
    monkeypatch.setenv("BRAIN_MAX_CONCURRENT", "1")
    with _world(monkeypatch, ScriptedModel([])) as leases:
        slots = brain._brain_slots()
        assert await slots.acquire(1)
        ctx = _ctx()
        call = asyncio.create_task(brain.run_brain(ctx, "x"))
        await _until(_state(brain_runs.WAITING_SLOT))
        await asyncio.sleep(0.01)
        assert brain_runs.cancel(_only_run().id) == brain_runs.STOPPED
        report = await asyncio.wait_for(call, 1)
        slots.release()
        assert leases.held == 0
    assert report.status == brain_result.FAILED and LINE in report.note
    assert ctx["brain_stopped"]
    _nothing_left()


@pytest.mark.asyncio
async def test_cancel_while_waiting_for_the_workspace(monkeypatch):
    with _world(monkeypatch, ScriptedModel([])) as leases:
        leases.free.clear()
        call = asyncio.create_task(brain.run_brain(_ctx(), "x"))
        await _until(_state(brain_runs.WAITING_WORKSPACE))
        assert brain_runs.cancel(_only_run().id) == brain_runs.STOPPED
        report = await asyncio.wait_for(call, 1)
        assert leases.held == 0
    assert report.status == brain_result.FAILED and LINE in report.note
    _nothing_left()


@pytest.mark.asyncio
async def test_cancel_while_the_chat_files_download(monkeypatch):
    async def _hang(ctx, files):
        await asyncio.sleep(30)

    monkeypatch.setattr(brain, "chat_input_files", _hang)
    with _world(monkeypatch, ScriptedModel([])) as leases:
        call = asyncio.create_task(brain.run_brain(_ctx(), "x", ["a.txt"]))
        await _until(_state(brain_runs.LOADING_FILES))
        brain_runs.cancel(_only_run().id)
        report = await asyncio.wait_for(call, 1)
        assert leases.held == 0
    assert report.status == brain_result.FAILED and LINE in report.note
    _nothing_left()


@pytest.mark.asyncio
async def test_cancel_while_its_folder_is_set_up_runs_nothing(monkeypatch):
    go = asyncio.Event()

    async def _earlier(*args):
        await go.wait()
        return []

    with _world(monkeypatch, ScriptedModel([])) as leases:
        monkeypatch.setattr(brain, "_earlier_jobs", _earlier)
        call = asyncio.create_task(brain.run_brain(_ctx(), "x"))
        await _until(lambda: leases.held == 1)
        assert brain_runs.cancel(_only_run().id) == brain_runs.STOPPED
        go.set()
        report = await asyncio.wait_for(call, 5)
        assert leases.held == 0
    assert report.status == brain_result.FAILED and LINE in report.note
    _nothing_left()


def _asking(monkeypatch):
    """brain_question with a real inbox wait and no Discord."""
    message = MagicMock(id=4100)
    closed = AsyncMock()
    monkeypatch.setattr(brain_question, "post", AsyncMock(return_value=(message, MagicMock())))
    monkeypatch.setattr(brain_question, "close", closed)
    monkeypatch.setattr("classes.persona_voice.voice_question", AsyncMock(return_value="which?"))
    return closed


@pytest.mark.asyncio
async def test_cancel_during_ask_user_ends_the_wait(monkeypatch):
    model = ScriptedModel([_call("ask_user", {"question": "Which?"})])
    with _world(monkeypatch, model) as leases:
        closed = _asking(monkeypatch)
        ctx = _ctx()
        call = asyncio.create_task(brain.run_brain(ctx, "x"))
        await _until(lambda: brain_inbox.waiting(4100))
        run = _only_run()
        assert run.state == brain_runs.ASKING
        assert brain_runs.cancel(run.id) == brain_runs.STOPPED
        report = await asyncio.wait_for(call, 5)
        await _until(lambda: not brain_inbox.waiting(4100) and closed.await_count == 1)
        assert leases.held == 0
    assert report.status == brain_result.PARTIAL and LINE in report.note
    _nothing_left()


@pytest.mark.asyncio
async def test_a_call_posting_its_files_is_left_to_finish(monkeypatch):
    go = asyncio.Event()

    async def _post(channel, artifacts):
        await go.wait()
        return ["chart.png"]

    ctx = _ctx()
    with _world(monkeypatch, ScriptedModel([ModelStep(output=[_report_call()])])) as leases:
        monkeypatch.setattr(brain, "_post_files", _post)
        call = asyncio.create_task(brain.run_brain(ctx, "x"))
        await _until(_state(brain_runs.POSTING))
        assert brain_runs.cancel(_only_run().id) == brain_runs.ALREADY_POSTING
        go.set()
        report = await asyncio.wait_for(call, 5)
        assert leases.held == 0
    assert report.status == brain_result.DONE and report.files_posted == ["chart.png"]
    assert "brain_stopped" not in ctx
    _nothing_left()


@pytest.mark.asyncio
async def test_an_automatic_run_still_gets_its_report(monkeypatch):
    tool, started, session, model = _running_script(monkeypatch)
    with _world(monkeypatch, model, [tool], session):
        ctx = _ctx(automatic=True)
        call = asyncio.create_task(brain.run_brain(ctx, "x"))
        await asyncio.wait_for(started.wait(), 5)
        assert _only_run().kind == "automatic"
        brain_runs.cancel(_only_run().id)
        report = await asyncio.wait_for(call, 5)
    # Returned, not raised: the reply goes on and records the run's outcome.
    assert report.status == brain_result.PARTIAL
    _nothing_left()


# --------------------------- a shutdown is not an admin ---------------------------

async def _reach(state, monkeypatch, leases):
    """Starts a call and holds it in `state`; returns its task."""
    hold = asyncio.Event()
    if state == brain_runs.WAITING_SLOT:
        monkeypatch.setenv("BRAIN_MAX_CONCURRENT", "1")
        assert await brain._brain_slots().acquire(1)
    elif state == brain_runs.LOADING_FILES:
        async def _hang(ctx, files):
            await hold.wait()
        monkeypatch.setattr(brain, "chat_input_files", _hang)
    elif state == brain_runs.WAITING_WORKSPACE:
        leases.free.clear()
    elif state == brain_runs.POSTING:
        async def _post(channel, artifacts):
            await hold.wait()
        monkeypatch.setattr(brain, "_post_files", _post)
    elif state == brain_runs.ASKING:
        _asking(monkeypatch)
    ctx = _ctx()
    task = asyncio.create_task(brain.run_brain(ctx, "x"))
    await _until(_state(state))
    await asyncio.sleep(0.01)
    return ctx, task


STATES = [brain_runs.WAITING_SLOT, brain_runs.LOADING_FILES, brain_runs.WAITING_WORKSPACE,
          brain_runs.RUNNING, brain_runs.ASKING, brain_runs.POSTING]


@pytest.mark.asyncio
@pytest.mark.parametrize("admin_too", [False, True])
@pytest.mark.parametrize("state", STATES)
async def test_a_cancelled_worker_still_raises(monkeypatch, state, admin_too):
    tool, _, session, _ = _running_script(monkeypatch)
    first = (_call("ask_user", {"question": "Which?"}) if state == brain_runs.ASKING
             else ModelStep(output=[_report_call()]) if state == brain_runs.POSTING
             else _call("long_job"))
    with _world(monkeypatch, ScriptedModel([first]), [tool], session) as leases:
        ctx, task = await _reach(state, monkeypatch, leases)
        if admin_too:
            brain_runs.cancel(_only_run().id)   # in the same tick as the shutdown
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert leases.held == 0
        if state == brain_runs.WAITING_SLOT:
            brain._brain_slots().release()
    _nothing_left()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [brain_runs.WAITING_SLOT, brain_runs.WAITING_WORKSPACE])
async def test_a_shutdown_just_as_the_wait_succeeds_gives_it_back(monkeypatch, state):
    """The task has its slot or lease, and the worker is cancelled before it
    could read that."""
    real = brain_runs.Run.stoppable

    async def stoppable(run, entered, make):
        async def made():
            result = await make()
            if entered == state:
                worker.cancel()
            return result
        return await real(run, entered, made)

    with _world(monkeypatch, ScriptedModel([])) as leases:
        monkeypatch.setattr(brain_runs.Run, "stoppable", stoppable)
        worker = asyncio.create_task(brain.run_brain(_ctx(), "x"))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 5)
        assert leases.held == 0
    _nothing_left()


@pytest.mark.asyncio
async def test_the_brain_timeout_is_still_a_timeout(monkeypatch):
    tool, started, session, model = _running_script(monkeypatch)
    monkeypatch.setattr(brain.brain_policy, "brain_timeout", lambda env=None: 0.2)
    with _world(monkeypatch, model, [tool], session) as leases:
        ctx = _ctx()
        report = await asyncio.wait_for(brain.run_brain(ctx, "x"), 5)
        assert leases.held == 0
    assert report.status == brain_result.PARTIAL and "ran out of time" in report.note
    assert "brain_stopped" not in ctx
    _nothing_left()


@pytest.mark.asyncio
async def test_a_context_variable_set_in_a_wait_is_seen_by_the_caller():
    from contextvars import ContextVar
    var = ContextVar("v", default=0)
    run = brain_runs.Run()

    async def make():
        var.set(1)

    await run.stoppable(brain_runs.RUNNING, make)
    assert var.get() == 1


# --------------------------- the registry ---------------------------

def test_the_request_is_one_short_line_and_an_unknown_id_is_finished():
    run = brain_runs.start(request="a\n b " + "x" * 300)
    assert run.request.startswith("a b x") and len(run.request) == 200
    assert len(run.id) == 32
    assert brain_runs.cancel("0" * 32) == brain_runs.FINISHED


@pytest.mark.asyncio
async def test_a_run_that_just_ended_by_itself_is_left_to_post():
    run = brain_runs.start()

    async def make():
        return 1

    await run.stoppable(brain_runs.RUNNING, make)
    assert brain_runs.cancel(run.id) == brain_runs.ALREADY_POSTING
    assert not run.stopped_by_admin


# --------------------------- the runs status ---------------------------

class _Hash:
    def __init__(self):
        self.hashes, self.writes, self.down = {}, [], False

    def _check(self):
        if self.down:
            raise ConnectionError("away")

    async def delete(self, name):
        self._check()
        self.writes.append(("delete", name))
        self.hashes.pop(name, None)

    async def hset(self, name, mapping):
        self._check()
        self.writes.append(("hset", sorted(mapping)))
        self.hashes.setdefault(name, {}).update(mapping)

    async def hdel(self, name, *fields):
        self._check()
        self.writes.append(("hdel", sorted(fields)))
        for field in fields:
            self.hashes.get(name, {}).pop(field, None)

    def entries(self):
        return {key: protocol.parse_run(value) for key, value in self.hashes.get(RUNS, {}).items()}


def _workflow(state=wp.RUNNING, question=None):
    record = {"id": "0123456789", "guild_id": 1, "requester_id": 5, "request": "Compare\nprinters",
              "origin_channel_id": 77, "thread_id": 500, "created_at": 1000.5, "state": state}
    return SimpleNamespace(id=record["id"], guild_id=1, state=state, record=record,
                           question=question, turns=4, tokens=900)


@pytest.mark.asyncio
async def test_the_entry_has_every_field_of_the_contract():
    redis = _Hash()
    run = brain_runs.start(guild=111111, channel=222222, user=None, request="Make a chart",
                           kind="automatic", now=1234.5)
    run.progress = lambda: ("Creating the script", 3, 4200)
    run.enter(brain_runs.RUNNING)
    publisher = admin_status.RunPublisher(redis, "test-bot", workflows=lambda: [_workflow()])
    await publisher.tick()
    assert json.loads(redis.hashes[RUNS][run.id]) == {
        "id": run.id, "kind": "automatic", "guild": "111111", "channel": "222222", "user": "",
        "request": "Make a chart", "started": 1234.5, "state": "running",
        "status": "Creating the script", "turns": 3, "tokens": 4200}
    assert redis.entries()["0123456789"] == {
        "id": "0123456789", "kind": "workflow", "guild": "1", "channel": "77", "user": "5",
        "request": "Compare printers", "started": 1000.5, "state": "running", "status": "",
        "turns": 4, "tokens": 900}


@pytest.mark.asyncio
async def test_writes_are_coalesced_to_one_every_five_seconds():
    redis, clock = _Hash(), [100.0]
    publisher = admin_status.RunPublisher(redis, "test-bot", clock=lambda: clock[0])
    redis.hashes[RUNS] = {"left-over": "{}"}
    await publisher.tick()
    assert redis.writes == [("delete", RUNS)] and RUNS not in redis.hashes
    run = brain_runs.start()
    await publisher.tick()                      # on start: at once
    run.enter(brain_runs.RUNNING)
    run.enter(brain_runs.POSTING)
    clock[0] += 4.9
    await publisher.tick()
    assert redis.writes[1:] == [("hset", [run.id])]
    assert redis.entries()[run.id]["state"] == "waiting_slot"
    clock[0] += 0.1
    await publisher.tick()
    assert redis.entries()[run.id]["state"] == "posting"
    brain_runs.finish(run)
    await publisher.tick()                      # on end: at once
    assert redis.writes[-1] == ("hdel", [run.id]) and redis.entries() == {}


@pytest.mark.asyncio
async def test_a_redis_outage_is_logged_once_and_nothing_stays_behind(caplog):
    redis, clock = _Hash(), [0.0]
    publisher = admin_status.RunPublisher(redis, "test-bot", clock=lambda: clock[0])
    run = brain_runs.start()
    await publisher.tick()
    redis.down = True
    brain_runs.finish(run)
    with caplog.at_level("WARNING"):
        await publisher.tick()
        await publisher.tick()
    assert len([r for r in caplog.records if "running" in r.message]) == 1
    redis.down = False
    redis.hashes[RUNS]["from-an-older-copy"] = "{}"
    await publisher.tick()
    assert redis.entries() == {}
    brain_runs.start()
    await publisher.tick()
    await publisher.clear()
    assert RUNS not in redis.hashes


@pytest.mark.asyncio
async def test_the_loop_writes_a_new_run_without_waiting_for_its_tick():
    redis = _Hash()
    publisher = admin_status.RunPublisher(redis, "test-bot")
    brain_runs.on_change(publisher.changed)
    task = asyncio.create_task(publisher.run_forever(tick=60))
    try:
        await _until(lambda: redis.writes)
        run = brain_runs.start()
        await _until(lambda: run.id in redis.hashes.get(RUNS, {}))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# --------------------------- the commands ---------------------------

def _result(text):
    return json.loads(text)["data"]["outcome"]


@pytest.mark.asyncio
async def test_brain_cancel_answers_with_the_outcome():
    run = brain_runs.start()
    assert _result(await m.cancel_brain_call({"run": run.id}, "")) == "stopped"
    run.enter(brain_runs.POSTING)
    assert _result(await m.cancel_brain_call({"run": run.id}, "")) == "posting"
    assert _result(await m.cancel_brain_call({"run": "0" * 32}, "")) == "finished"


@pytest.mark.asyncio
async def test_workflow_cancel_for_a_live_and_an_unknown_workflow(monkeypatch):
    asked = []
    live, over = _workflow(), _workflow(wp.DONE)
    monkeypatch.setattr(workflows, "request_cancel", lambda wf, reason: asked.append((wf, reason)))
    monkeypatch.setattr(workflows, "_RUNNING", {live.id: live})
    assert _result(await m.cancel_workflow({"run": live.id}, "")) == "stopped"
    assert asked == [(live, "an admin stopped it")]
    assert _result(await m.cancel_workflow({"run": "f" * 10}, "")) == "finished"
    workflows._RUNNING[live.id] = over
    assert _result(await m.cancel_workflow({"run": live.id}, "")) == "finished"
    assert len(asked) == 1


@pytest.mark.asyncio
async def test_a_stale_cancel_is_dropped():
    redis = StreamRedis()
    run = brain_runs.start()
    commands = admin_commands.CommandReader(redis, "test-bot")
    commands.register("brain.cancel", m.cancel_brain_call)
    fields = protocol.command_fields("brain.cancel", {"run": run.id}, "1000000", now=1000.0)
    commands._now = lambda: 1016.0
    await commands.handle(fields)
    assert not run.stopped_by_admin and redis.values == {}


@pytest.mark.asyncio
async def test_with_the_dashboard_off_a_call_is_listed_and_nothing_else(monkeypatch):
    monkeypatch.delenv("DASHBOARD_ENABLED", raising=False)
    monkeypatch.setattr(m, "text_client", MagicMock(side_effect=AssertionError))
    bot = m.Bot(intents=m.intents)
    before = asyncio.all_tasks()
    await bot.setup_hook()
    assert asyncio.all_tasks() == before
    assert getattr(bot, "admin_runs", None) is None and brain_runs._listeners == []


def test_the_cancel_commands_have_handlers_with_the_dashboard_on(monkeypatch):
    handlers = {}
    monkeypatch.setattr(m, "text_client", MagicMock())
    monkeypatch.setattr(m.admin_commands, "CommandReader", lambda redis, instance: SimpleNamespace(
        register=handlers.__setitem__, run_forever=MagicMock()))
    monkeypatch.setattr(m.admin_status, "AdminStatus", MagicMock())
    publisher = MagicMock()
    monkeypatch.setattr(m.admin_status, "RunPublisher", MagicMock(return_value=publisher))
    monkeypatch.setattr(m.admin_status, "WorkspacePublisher", MagicMock())
    monkeypatch.setattr(m.asyncio, "get_running_loop", MagicMock())
    bot = m.Bot(intents=m.intents)
    bot._start_admin_tasks()
    assert handlers["brain.cancel"] is m.cancel_brain_call
    assert handlers["workflow.cancel"] is m.cancel_workflow
    assert handlers["workspace.reset"] is m.reset_workspace
    assert brain_runs._listeners == [publisher.changed]


# --------------------------- a job handed to a workflow ---------------------------

@pytest.mark.asyncio
async def test_a_call_that_handed_its_job_to_a_workflow_is_not_called_stopped(monkeypatch):
    """A stop pressed at every point of such a call: the answer is never
    "stopped" for one whose report says a workflow was started."""
    monkeypatch.setattr(workflows, "start_workflow", AsyncMock(return_value=SimpleNamespace(
        ok=True, thread_url="https://thread", text="")))
    seen = set()
    for steps in range(500):
        ctx = _ctx()
        model = ScriptedModel([_call("start_workflow", {"request": "big", "reason": "r"}),
                               ModelStep(output=[assistant_message("done")])])
        with _world(monkeypatch, model, [workflow_tools.start_workflow]):
            call = asyncio.create_task(brain.run_brain(ctx, "x"))
            for _ in range(steps):
                await asyncio.sleep(0)
            if call.done():
                break
            outcomes = [brain_runs.cancel(run.id) for run in brain_runs.all_runs()]
            report = await asyncio.wait_for(call, 5)
        started = report.status == brain_result.STARTED_WORKFLOW
        for outcome in outcomes:
            seen.add((outcome, started))
        if brain_runs.HANDED_OVER in outcomes:
            assert started and "brain_stopped" not in ctx   # nothing was stopped
    assert (brain_runs.STOPPED, True) not in seen
    assert (brain_runs.HANDED_OVER, True) in seen and (brain_runs.STOPPED, False) in seen


@pytest.mark.asyncio
async def test_a_stop_while_the_thread_is_opened_starts_no_workflow(monkeypatch):
    """The real start_workflow under the real Runner: the stop reaches it, and
    the server's slot is given back."""
    opening, held = asyncio.Event(), set()

    async def _open_thread(ctx, request, message):
        opening.set()
        await asyncio.sleep(30)

    async def _claim(guild, workflow_id, limit):
        held.add(workflow_id)
        return True

    async def _release(guild, workflow_id):
        held.discard(workflow_id)

    monkeypatch.setattr(workflows, "_store",
                        lambda: SimpleNamespace(claim=_claim, release=_release))
    monkeypatch.setattr(workflows, "_open_thread", _open_thread)
    model = ScriptedModel([_call("start_workflow", {"request": "big", "reason": "r"})])
    with _world(monkeypatch, model, [workflow_tools.start_workflow]):
        call = asyncio.create_task(brain.run_brain(_ctx(), "x"))
        await asyncio.wait_for(opening.wait(), 5)
        assert brain_runs.cancel(_only_run().id) == brain_runs.STOPPED
        report = await asyncio.wait_for(call, 5)
    await _until(lambda: not held)
    assert report.status == brain_result.PARTIAL and LINE in report.note
    assert workflows.running() == []
    _nothing_left()


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", range(7))
async def test_a_stop_as_the_record_is_saved_starts_no_workflow(monkeypatch, turns):
    """The last await of a start can finish before the stop reaches it."""
    held, states = set(), []

    async def _claim(guild, workflow_id, limit):
        held.add(workflow_id)
        return True

    async def _release(guild, workflow_id):
        held.discard(workflow_id)

    async def _save(record):
        states.append(record["state"])
        if len(states) == 1:
            assert brain_runs.cancel(_only_run().id) == brain_runs.STOPPED
            for _ in range(turns):
                await asyncio.sleep(0)

    monkeypatch.setattr(workflows, "_store", lambda: SimpleNamespace(
        claim=_claim, release=_release, save=_save))
    monkeypatch.setattr(workflows, "_open_thread", AsyncMock(
        return_value=SimpleNamespace(id=500, jump_url="https://thread")))
    monkeypatch.setattr(workflows, "_run", AsyncMock())
    monkeypatch.setattr(workflows, "_run_context", lambda *args: {})
    monkeypatch.setattr(workflows, "_RUNNING", {})
    model = ScriptedModel([_call("start_workflow", {"request": "big", "reason": "r"})])
    with _world(monkeypatch, model, [workflow_tools.start_workflow]):
        report = await asyncio.wait_for(brain.run_brain(_ctx(), "x"), 5)
    await _until(lambda: not held)
    assert report.status == brain_result.PARTIAL and LINE in report.note
    assert workflows.running() == []
    _nothing_left()


@pytest.mark.asyncio
async def test_a_refused_workflow_does_not_count_as_handed_over(monkeypatch):
    monkeypatch.setattr(workflows, "start_workflow", AsyncMock(return_value=SimpleNamespace(
        ok=False, thread_url="", text="Busy.")))
    run = brain_runs.start()
    context = SimpleNamespace(context={"brain_run": run}, tool_name="start_workflow",
                              run_config=None)
    await workflow_tools.start_workflow.on_invoke_tool(
        context, json.dumps({"request": "big", "reason": "r", "draft_steps": None}))
    assert not run.handed_over


@pytest.mark.asyncio
async def test_every_outcome_of_a_cancel_has_words_and_is_in_the_protocol():
    outcomes = {brain_runs.STOPPED, brain_runs.ALREADY_POSTING, brain_runs.FINISHED,
                brain_runs.HANDED_OVER}
    assert outcomes == set(m._CANCELLED) == set(protocol.CANCEL_OUTCOMES)
    run = brain_runs.start()
    run.handed_over = True
    run.enter(brain_runs.POSTING)
    answer = json.loads(await m.cancel_brain_call({"run": run.id}, ""))
    assert answer["data"] == {"outcome": "workflow"} and "workflow" in answer["text"]
    assert not run.stopped_by_admin


# --------------------------- stoppable's own rules ---------------------------

def _slow_to_end(error=None):
    """A wait that takes a while to clean up once cancelled."""
    cleaning, release, ended = asyncio.Event(), asyncio.Event(), []

    async def make():
        try:
            await asyncio.sleep(30)
        finally:
            cleaning.set()
            await release.wait()
            ended.append(1)
            if error:
                raise error

    return make, cleaning, release, ended


async def _started_wait(make):
    run = brain_runs.start()
    call = asyncio.create_task(run.stoppable(brain_runs.RUNNING, make))
    await asyncio.sleep(0.01)
    return run, call


@pytest.mark.asyncio
async def test_a_second_press_does_not_cut_the_clean_up_short():
    make, cleaning, release, ended = _slow_to_end()
    run, call = await _started_wait(make)
    assert run.stop() == brain_runs.STOPPED
    await asyncio.wait_for(cleaning.wait(), 5)
    assert run.stop() == brain_runs.STOPPED
    await asyncio.sleep(0.01)
    release.set()
    with pytest.raises(brain_runs.Stopped):
        await asyncio.wait_for(call, 5)
    assert ended == [1]


@pytest.mark.asyncio
async def test_a_caller_cancelled_twice_still_waits_for_the_wait_to_unwind():
    make, cleaning, release, ended = _slow_to_end()
    _, call = await _started_wait(make)
    call.cancel()
    await asyncio.wait_for(cleaning.wait(), 5)
    call.cancel()
    await asyncio.sleep(0.01)
    assert not call.done()   # the inner task is still cleaning up
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(call, 5)
    assert ended == [1]      # and it was cancelled once


@pytest.mark.asyncio
async def test_an_error_while_unwinding_is_retrieved():
    unhandled = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: unhandled.append(context["message"]))
    try:
        make, _, release, ended = _slow_to_end(RuntimeError("clean-up failed"))
        release.set()
        _, call = await _started_wait(make)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 5)
        del call
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
    assert ended == [1] and unhandled == []


@pytest.mark.asyncio
async def test_a_stop_taken_between_two_waits_keeps_the_next_from_starting():
    run = brain_runs.start()
    assert run.stop() == brain_runs.STOPPED   # no task to cancel
    make = AsyncMock()
    with pytest.raises(brain_runs.Stopped):
        await run.stoppable(brain_runs.LOADING_FILES, make)
    make.assert_not_called()


@pytest.mark.asyncio
async def test_a_callers_swallowed_cancel_still_wins_over_the_admins():
    run = brain_runs.start()

    async def make():
        run.stop()
        await asyncio.sleep(30)

    async def caller():
        asyncio.current_task().cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(0)   # swallowed, with no uncancel()
        await run.stoppable(brain_runs.RUNNING, make)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.create_task(caller()), 5)


@pytest.mark.asyncio
async def test_a_stop_as_the_slot_is_taken_leaves_other_calls_counted(monkeypatch):
    """The call never counted itself for a spare worker, so it must not take
    another call's off the count."""
    real = brain_runs.Run.stoppable

    async def stoppable(run, entered, make):
        async def made():
            await make()
            if entered == brain_runs.WAITING_SLOT:
                run.stop()
        return await real(run, entered, made)

    mq.brain_call_started()   # another call, on its own worker
    before = mq.target_workers()
    with _world(monkeypatch, ScriptedModel([])):
        monkeypatch.setattr(brain_runs.Run, "stoppable", stoppable)
        report = await asyncio.wait_for(brain.run_brain(_ctx(), "x"), 5)
    assert LINE in report.note
    assert brain._brain_slots().in_use == 0 and mq.target_workers() == before


@pytest.mark.asyncio
async def test_shutting_down_empties_the_runs_hash(monkeypatch):
    for name in ("close_http_session",):
        monkeypatch.setattr(m, name, AsyncMock())
    monkeypatch.setattr(m, "message_queue", asyncio.Queue())
    monkeypatch.setattr(workflows, "shutdown", AsyncMock())
    monkeypatch.setattr("classes.workspace_manager.workspaces",
                        lambda: SimpleNamespace(shutdown=AsyncMock()))
    monkeypatch.setattr("classes.voice_bridge.get_bridge", lambda: None)
    redis = _Hash()
    bot = m.Bot(intents=m.intents)
    bot.admin_runs = admin_status.RunPublisher(redis, "test-bot")
    brain_runs.start()
    await bot.admin_runs.tick()
    assert redis.entries()
    await bot._shut_down()
    assert RUNS not in redis.hashes
