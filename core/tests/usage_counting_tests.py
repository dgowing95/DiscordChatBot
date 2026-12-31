"""Each thing the dashboard's Usage page shows is counted once, for the right
server, on every way into the bot (classes/usage_counters.py). The writing and
reading of the counters is tested with the dashboard's page
(dashboard/tests/dashboard_usage_tests.py)."""
import asyncio
import contextvars
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from agents import Agent, Runner
from agents.testing import ModelStep, ScriptedModel, assistant_message
from agents.usage import Usage

from classes import message_queue as mq, runtime_settings as rs, usage_counters, workflows
from classes.laned_model import LanedModel
from classes.side_llm import SideLLM

import automation_runner_tests as automation
import image_generation_tests as images
import main as m
import voice_session_tests as voice
import workflows_tests as wf_tests
from brain_tests import _brain, _ctx, _report_call, brain
from voice_session_tests import _clean_gate, fake_llm  # noqa: F401  (fixtures)
from workflows_tests import env  # noqa: F401  (a fixture)

GUILD, OTHER = 111111, 222222


@pytest.fixture
def counters():
    started = usage_counters.start(None, clock=lambda: 1_800_000_000.0)
    yield started
    usage_counters.stop()


def counted(counters, server=None):
    """Field -> total for one server id, or for every server."""
    total = {}
    for (name, _), bucket in counters._pending.items():
        if name == (usage_counters.ALL if server is None else str(server)):
            for field, value in bucket.items():
                total[field] = total.get(field, 0) + value
    return total


def servers(counters):
    return {name for name, _ in counters._pending} - {usage_counters.ALL}


def test_off_nothing_is_touched(monkeypatch):
    usage_counters.stop()
    added = MagicMock()
    monkeypatch.setattr(usage_counters, "_add", added)
    usage_counters.count("messages")
    usage_counters.count_tokens(object())     # not even looked at
    added.assert_not_called()
    assert usage_counters._counters is None


def test_a_count_with_no_server_is_kept_apart(counters):
    usage_counters.count("messages")
    usage_counters.count("messages", 0)      # main's label for no guild
    with rs.use_guild(GUILD):
        usage_counters.count("messages")
    assert counted(counters, usage_counters.NO_SERVER) == {"messages": 2}
    assert counted(counters, GUILD) == {"messages": 1}
    assert counted(counters) == {"messages": 3}


def test_a_count_never_raises(counters, monkeypatch):
    monkeypatch.setattr(counters, "add", MagicMock(side_effect=RuntimeError("boom")))
    usage_counters.count("messages")


def _usage(cost=None):
    usage = Usage(requests=1, input_tokens=100, output_tokens=20, total_tokens=120)
    if cost is not None:
        usage.cost = cost
    return usage


@pytest.mark.asyncio
async def test_an_agent_run_counts_each_call_once_for_its_server(counters):
    model = LanedModel(ScriptedModel([ModelStep(output=[assistant_message("hi")], usage=_usage())]),
                       "nowhere", 30, role="persona")
    with rs.use_guild(GUILD):
        await Runner.run(Agent(name="P", model=model), "hello")
    assert counted(counters, GUILD) == {"tokens_in": 100, "tokens_out": 20}
    assert servers(counters) == {str(GUILD)}


@pytest.mark.asyncio
async def test_a_side_call_counts_its_tokens_and_the_cost_reported(counters, monkeypatch):
    llm = SideLLM("test", lambda: SimpleNamespace(model="m", host_key="nowhere"))
    reply = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
        usage={"prompt_tokens": 7, "completion_tokens": 3, "cost": 0.0})
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=reply)
    monkeypatch.setattr(llm, "_get_client", lambda: client)
    with rs.use_guild(GUILD):
        await llm.complete([], temperature=0, max_tokens=5)
    # A cost of 0 was reported: the field is there.
    assert counted(counters, GUILD) == {"tokens_in": 7, "tokens_out": 3, "cost": 0.0}


@pytest.mark.asyncio
async def test_a_brain_call_is_counted_for_its_server(counters):
    model = ScriptedModel([ModelStep(output=[_report_call()], usage=_usage())])
    with _brain(LanedModel(model, "nowhere", 30, role="brain")), rs.use_guild(GUILD):
        await brain.run_brain(_ctx(), "do it")
    assert counted(counters, GUILD) == {"brain_calls": 1, "tokens_in": 100, "tokens_out": 20}
    assert servers(counters) == {str(GUILD)}


@pytest.mark.asyncio
async def test_a_brain_call_the_bot_was_too_busy_for_is_not_counted(counters, monkeypatch):
    monkeypatch.setattr(brain, "_take_slot", AsyncMock(return_value=None))
    with rs.use_guild(GUILD):
        report = await brain.run_brain(_ctx(), "do it")
    assert report.status == "failed" and "busy" in report.note
    assert counted(counters, GUILD) == {}


@pytest.mark.asyncio
async def test_a_workflow_counts_its_start_calls_and_reply_for_its_server(env, counters, monkeypatch):
    env.model = wf_tests.LaneModel([
        wf_tests._plan_call(("s1", "researcher", [])),
        wf_tests._report(call_id="a"),
        wf_tests._report(call_id="f"),
    ])
    env.model = LanedModel(env.model, "nowhere", 30, role="brain")
    counted_for = []
    monkeypatch.setattr(env.model, "_count", lambda *a: (
        counted_for.append(rs.current_guild.get()), usage_counters.count("images")))
    # Started with no server set: the workflow's task brings its own.
    wf, _ = await wf_tests._start(env)
    await wf_tests._finish(wf)
    assert counted_for == [wf.guild_id] * 3
    assert counted(counters, wf.guild_id) == {"workflows": 1, "images": 3}

    class Handler:
        def __init__(self, *args, **kwargs):
            pass

        async def generate(self):
            return "All done."

    monkeypatch.setattr("classes.text_llm_handler.TextLLMHandler", Handler)
    client = SimpleNamespace(user=SimpleNamespace(id=42))
    await workflows.reply_done(env.queue.get_nowait(), client)
    assert counted(counters, wf.guild_id)["replies"] == 1
    assert servers(counters) == {str(wf.guild_id)}


@pytest.mark.asyncio
async def test_a_voice_turn_and_its_tasks_count_for_the_calls_server(counters, monkeypatch, fake_llm):
    session, _ = voice._session(monkeypatch)
    guild = session.guild.id
    fake_llm.script = [("text", "Yes. ")]
    await voice._run(session)
    await session.heard(7, "Ana", "Hey Sparky, are you there?")
    await voice._settle(session)
    session._worker.cancel()
    assert counted(counters, guild) == {"replies": 1}

    async def side_call():
        usage_counters.count("images")

    # A call's own tasks (turns, prefill, greeting) start from an empty context.
    await contextvars.Context().run(session._spawn, side_call())
    assert counted(counters, guild) == {"replies": 1, "images": 1}


@pytest.mark.asyncio
async def test_an_automatic_run_is_one_reply(counters, monkeypatch):
    with rs.use_guild(GUILD):
        await automation.test_automatic_run_uses_saved_action_and_origin_channel(monkeypatch)
    assert counted(counters, GUILD) == {"replies": 1}


@pytest.mark.asyncio
async def test_a_picture_is_counted_once_however_many_attempts(counters, monkeypatch):
    patches, api, _, _ = images._patched(images.KLEIN, [b"ONE", b"TWO"],
                                         [images.MISSING_ARMS, images.MATCH], monkeypatch)
    with rs.use_guild(GUILD):
        await images._run(patches, "a cat in a hat")
    assert api.await_count == 2
    assert counted(counters, GUILD) == {"images": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,replies", [("replied", 1), ("llm_error", 0)])
async def test_a_message_and_its_reply_are_counted(counters, monkeypatch, outcome, replies):
    queue = asyncio.Queue()
    monkeypatch.setattr(m, "message_queue", queue)
    monkeypatch.setattr(m.blocklist, "author_blocked", lambda message: False)
    monkeypatch.setattr(m, "remember_poll", AsyncMock())
    monkeypatch.setattr(m, "client", MagicMock())
    monkeypatch.setattr(m.automation_runner, "match_message", AsyncMock(return_value=False))
    monkeypatch.setattr(m, "should_handle_message", AsyncMock(return_value=True))
    monkeypatch.setattr(m, "maybe_announce_whats_new", AsyncMock())
    monkeypatch.setattr(m, "MessageHandler", MagicMock(return_value=SimpleNamespace(
        handle_message=AsyncMock(), outcome=outcome)))
    mq.reset_pool()
    message = MagicMock()
    message.id = GUILD
    message.guild.id = GUILD
    message.content = "hi"
    message.reference = None
    message.channel.typing = MagicMock()

    await m.on_message(message)
    with rs.use_guild(GUILD):
        await m._process_item(queue.get_nowait())

    expected = {"messages": 1, "replies": replies} if replies else {"messages": 1}
    assert counted(counters, GUILD) == expected


@pytest.mark.asyncio
async def test_core_starts_counting_with_the_admin_tasks_and_writes_at_a_clean_stop(monkeypatch):
    monkeypatch.setattr(m, "text_client", lambda: MagicMock())
    bot = SimpleNamespace(guilds=[])
    try:
        m.Bot._start_admin_tasks(bot)
        assert usage_counters._counters is bot.usage
        for task in bot.admin_tasks:
            task.cancel()
        await asyncio.gather(*bot.admin_tasks, return_exceptions=True)
    finally:
        usage_counters.stop()
        from classes import brain_runs
        brain_runs.reset()

    closed = AsyncMock()
    bot = SimpleNamespace(background_tasks=[], settings_task=None, admin_tasks=[], command_sync=None,
                          admin_runs=None, usage=SimpleNamespace(close=closed))
    monkeypatch.setattr(m, "message_queue", asyncio.Queue())
    monkeypatch.setattr(m, "close_http_session", AsyncMock())
    monkeypatch.setattr("classes.voice_bridge.get_bridge", lambda: None)
    monkeypatch.setattr(workflows, "shutdown", AsyncMock())
    monkeypatch.setattr("classes.workspace_manager.workspaces",
                        lambda: SimpleNamespace(shutdown=AsyncMock()))
    await m.Bot._shut_down(bot)
    closed.assert_awaited_once()
