"""A workflow and the runtime settings (classes/runtime_settings.py): it reads
its own server's values, and takes its limits once, when it starts. The seams
and the scripted model are workflows_tests.py's."""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from agents import function_tool

from workflows_tests import (  # noqa: F401 (env is a fixture)
    FakeChannel, LaneModel, _ctx, _finish, _plan_call, _report, _start, env)

from classes import brain_result, runtime_settings, skill_reflection, workflows, workspace_manager
from classes import workflow_policy as wp
from classes.llm_roles import SUBAGENT

GUILD = 1  # the server of workflows_tests' context

STARTING = {"WORKFLOW_MAX_COST": "2", "WORKFLOW_MAX_TOKENS": "1000000",
            "WORKFLOW_MAX_TURNS": "50", "WORKFLOW_TIMEOUT": "1000",
            "SUBAGENT_MAX_OUTPUT_TOKENS": "1234"}
CHANGED = {"WORKFLOW_MAX_COST": "7", "WORKFLOW_MAX_TOKENS": "9000000",
           "WORKFLOW_MAX_TURNS": "200", "WORKFLOW_TIMEOUT": "5000",
           "SUBAGENT_MAX_OUTPUT_TOKENS": "4321"}


@pytest.fixture
def one_workspace_manager(monkeypatch):
    """The process's Workspaces is built once, with whatever was set then."""
    monkeypatch.setattr(workspace_manager, "_WORKSPACES", None)


def _reads() -> dict:
    """What code running inside a workflow reads, with no workflow to hand."""
    view = runtime_settings.env()
    return {"guild": runtime_settings.current_guild.get(),
            "cost": wp.max_cost(view), "tokens": wp.max_tokens(view),
            "turns": wp.max_turns(view), "timeout": wp.timeout(view),
            "output": workflows._model_settings(SUBAGENT).max_tokens}


def _script(env):
    """One researcher step that stops in a tool until `go` is set, then notes
    what it reads."""
    seen, started, go = [], asyncio.Event(), asyncio.Event()

    @function_tool
    async def look() -> str:
        """Look."""
        started.set()
        await go.wait()
        seen.append(_reads())
        return "ok"

    env.subagent_tools = [look]
    env.model = LaneModel([_plan_call(("s1", "researcher", [])), _look(),
                           _report(call_id="a"), _report(call_id="f")])
    return seen, started, go


def _look():
    from agents.testing import ModelStep, function_call
    return ModelStep(output=[function_call("look", {}, call_id="l1")])


async def _run_to_end(env):
    seen, _started, go = _script(env)
    go.set()
    wf, _ = await _start(env)
    await _finish(wf)
    return wf, seen[0]


def _outside(wf) -> dict:
    """The limits as a caller outside the workflow's context sees them."""
    assert runtime_settings.current_guild.get() is None
    wf.tokens, wf.turns = 0, 0
    # Rounded: started + 1000 - started is not exactly 1000 for every clock value.
    return {"seconds": round(wf.deadline() - wf.started, 6), "turns": wf.turns_left()}


@pytest.mark.asyncio
async def test_a_workflow_reads_its_own_servers_settings(env, one_workspace_manager):
    runtime_settings.load({"WORKFLOW_MAX_COST": "1"}, {GUILD: {"WORKFLOW_MAX_COST": "3"}})
    assert runtime_settings.current_guild.get() is None  # nothing for the task to copy
    wf, read = await _run_to_end(env)
    assert read["guild"] == GUILD and read["cost"] == 3
    wf.cost = 2.0
    assert not wf.over_cost()
    wf.cost = 3.0
    assert wf.over_cost()


@pytest.mark.asyncio
async def test_a_workflow_keeps_the_limits_it_started_with(env, one_workspace_manager):
    runtime_settings.load({}, {GUILD: STARTING})
    seen, started, go = _script(env)
    wf, _ = await _start(env)
    # No await since the start: the task has not run a line yet.
    runtime_settings.load({}, {GUILD: CHANGED})
    await asyncio.wait_for(started.wait(), 10)

    assert wf.deadline() - wf.started == pytest.approx(1000)
    assert wf.turns_left() == 50 - wf.turns
    wf_tokens, wf_cost = wf.tokens, wf.cost
    wf.tokens, wf.cost = 1_000_000, 0.0
    assert wf.over_tokens() and not wf.over_cost()
    wf.tokens, wf.cost = 0, 2.0
    assert wf.over_cost() and not wf.over_tokens()
    wf.tokens, wf.cost = wf_tokens, wf_cost

    go.set()
    await _finish(wf)
    assert seen == [{"guild": GUILD, "cost": 2, "tokens": 1_000_000, "turns": 50,
                     "timeout": 1000, "output": 1234}]

    later, read = await _run_to_end(env)
    assert read == {"guild": GUILD, "cost": 7, "tokens": 9_000_000, "turns": 200,
                    "timeout": 5000, "output": 4321}
    assert _outside(later) == {"seconds": 5000, "turns": 200}
    later.cost = 6.0
    assert not later.over_cost()


@pytest.mark.asyncio
async def test_with_nothing_loaded_a_workflow_reads_the_environment(env, monkeypatch,
                                                                    one_workspace_manager):
    monkeypatch.setenv("WORKFLOW_MAX_TURNS", "60")
    wf, read = await _run_to_end(env)
    assert read["turns"] == 60 and read["guild"] == GUILD
    assert _outside(wf)["turns"] == 60
    monkeypatch.setenv("WORKFLOW_MAX_TURNS", "70")
    assert _outside(wf)["turns"] == 70


@pytest.mark.asyncio
async def test_the_workflow_limit_leaves_the_managers_number_of_workspaces(env, monkeypatch):
    monkeypatch.setattr(workspace_manager, "_WORKSPACES", SimpleNamespace(max_warm=2))
    monkeypatch.setenv("WORKSPACE_MAX_WARM", "9")
    monkeypatch.setitem(workflows._RUNNING, "a", object())
    result = await workflows.start_workflow(_ctx(env.origin), "a job", trigger="slash")
    assert not result.ok and "as many workflows" in result.text


def _ended():
    wf = workflows.Workflow(
        record={"id": "a1", "guild_id": GUILD, "requester_id": 5, "state": wp.DONE,
                "request": "count things", "thread_url": "link"},
        ctx={}, thread=FakeChannel(500), origin_channel=FakeChannel(77))
    wf.plan = wp.Plan(goal="g", steps=[wp.Step(id="s1", role="implementer", brief="b")])
    return wf


@pytest.mark.asyncio
async def test_the_completion_reply_and_skill_review_use_the_workflows_server(monkeypatch):
    seen = []

    class Handler:
        def __init__(self, *args, **kwargs):
            pass

        async def generate(self):
            seen.append(("reply", runtime_settings.current_guild.get()))
            return "Done."

    def should_reflect(**kwargs):
        seen.append(("review", runtime_settings.current_guild.get()))
        return False

    monkeypatch.setattr("classes.text_llm_handler.TextLLMHandler", Handler)
    monkeypatch.setattr(skill_reflection, "should_reflect", should_reflect)
    client = MagicMock()
    client.user.id = 42
    await workflows.reply_done(workflows.WorkflowDone(_ended(), brain_result.BrainReport()), client)
    await workflows._skill_review(_ended(), brain_result.BrainReport())
    assert seen == [("reply", GUILD), ("review", GUILD), ("review", GUILD)]
    assert runtime_settings.current_guild.get() is None  # put back
