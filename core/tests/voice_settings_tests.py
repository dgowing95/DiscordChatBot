"""
Tests for voice calls and the settings (docs/admin-plan.md): a call's work
runs with its server set, VOICE_* settings are those the call started with,
and a changed block list reaches the calls in progress.

Run from the repo root:
    pytest core/tests/voice_settings_tests.py
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from classes import llm_lanes, runtime_settings, text_llm_handler, voice_gate, voice_policy, voice_session
from classes.brain_tools import brain_tools
from voice_session_tests import (  # noqa: F401  (fixtures)
    GUILD,
    FakeBridge,
    FakeHandler,
    _clean_gate,
    _member,
    _session,
    _settle,
    fake_llm,
)
from voice_prefill_tests import captured  # noqa: F401  (fixture)

BLOCKED = 123456789


@pytest.fixture
def seen():
    """The server each piece of a call's work ran for."""
    record = {}

    def note(what):
        record[what] = runtime_settings.current_guild.get()

    async def generate_streamed(self, *args, **kwargs):
        note("turn")
        record["lane"] = llm_lanes.current_lane.get()
        return "Fine."

    async def prefill(self):
        note("prefill")

    async def greeting(*args, **kwargs):
        note("greeting")
        return "Ahoy!"

    with patch.object(FakeHandler, "generate_streamed", generate_streamed), \
         patch.object(FakeHandler, "prefill", prefill), \
         patch.object(voice_session._greeting_llm, "complete", greeting), \
         patch.object(voice_session.configManager, "get_setting", AsyncMock(return_value=None)):
        yield record


async def _stop(*sessions):
    for session in sessions:
        session.text_channel = None
        await session.end()


@pytest.mark.asyncio
async def test_a_calls_work_runs_for_its_server(monkeypatch, fake_llm, seen):
    session, bridge = _session(monkeypatch, VOICE_PREFILL_MIN_SECONDS=0)
    assert runtime_settings.current_guild.get() is None
    await session.begin()
    session.custom_wake_phrase = "hey sparky"
    await session._greeting_task
    await session.on_utterance({"user_id": "7", "text": "hey sparky, hello"})
    await _settle(session)
    await session._prefill_task
    assert seen["greeting"] == seen["turn"] == seen["prefill"] == GUILD
    # Set for the call's own work only, not left on the caller.
    assert runtime_settings.current_guild.get() is None
    await _stop(session)


@pytest.mark.asyncio
async def test_a_call_carries_nothing_of_whoever_joined_it(monkeypatch, fake_llm, seen):
    """A join from inside a brain call must not leave the call on the brain's
    lane, or on another server."""
    session, bridge = _session(monkeypatch)
    lane = llm_lanes.current_lane.set(llm_lanes.BRAIN)
    try:
        with runtime_settings.use_guild(999):
            await session.begin()
    finally:
        llm_lanes.current_lane.reset(lane)
    session.custom_wake_phrase = "hey sparky"
    await session.heard(7, "Ana", "hey sparky, hello")
    await _settle(session)
    assert seen["turn"] == GUILD and seen["lane"] == llm_lanes.CHAT
    await _stop(session)


@pytest.mark.asyncio
async def test_a_prefill_from_chatter_runs_for_its_server(monkeypatch, fake_llm, seen):
    session, bridge = _session(monkeypatch, VOICE_PREFILL_MIN_SECONDS=0)
    await session.heard(7, "Ana", "some chatter")
    await session._prefill_task
    assert seen["prefill"] == GUILD


@pytest.mark.asyncio
async def test_the_sidecar_is_configured_for_the_server_after_a_move(monkeypatch):
    session, bridge = _session(monkeypatch)
    seen = []

    def blocked_ids():
        seen.append(runtime_settings.current_guild.get())
        return frozenset()

    moved_to = MagicMock()
    moved_to.id = 501
    moved_to.members = [_member(7)]
    with patch.object(voice_session.blocklist, "blocked_ids", blocked_ids):
        session.moved(moved_to)
        await session._config_task
    assert seen and set(seen) == {GUILD}


@pytest.mark.asyncio
async def test_start_reads_the_servers_own_switch(monkeypatch):
    monkeypatch.setenv("VOICE_ENABLED", "1")
    runtime_settings.load({}, {GUILD: {"VOICE_ENABLED": "0"}})
    channel = MagicMock()
    channel.guild.id = GUILD
    with pytest.raises(voice_session.VoiceError, match="switched off"):
        await voice_session.start(MagicMock(), channel, MagicMock(), MagicMock())


# VOICE_* name, its key in voice_policy.settings(), stored text, value
CHANGES = [
    ("VOICE_IDLE_LEAVE_SECONDS", "idle_leave_seconds", "99", 99),
    ("VOICE_FOLLOWUP_SECONDS", "followup_seconds", "3", 3),
    ("VOICE_THINKING", "thinking", "1", True),
    ("VOICE_HISTORY_LIMIT", "history_limit", "4", 4),
    ("VOICE_HISTORY_REFRESH", "history_refresh", "5", 5),
    ("VOICE_PREFILL_MIN_SECONDS", "prefill_min_seconds", "7", 7),
]


@pytest.mark.parametrize("name,key,text,value", CHANGES)
def test_a_changed_setting_applies_from_the_next_call(monkeypatch, name, key, text, value):
    running, _ = _session(monkeypatch)
    before = running.settings[key]
    monkeypatch.setenv(name, text)
    new, _ = _session(monkeypatch)
    assert running.settings[key] == before
    assert new.settings[key] == value


@pytest.mark.parametrize("name,key,text,value", CHANGES)
def test_a_stored_change_applies_from_the_next_call(monkeypatch, name, key, text, value):
    running, _ = _session(monkeypatch)
    before = running.settings[key]
    runtime_settings.load({name: text})
    new, _ = _session(monkeypatch)
    assert running.settings[key] == before
    assert new.settings[key] == value


def test_switching_voice_off_leaves_a_running_call_as_it_was(monkeypatch):
    running, _ = _session(monkeypatch)
    runtime_settings.load({"VOICE_ENABLED": "0"})
    assert running.settings["enabled"] is True
    with runtime_settings.use_guild(GUILD):
        assert voice_policy.settings()["enabled"] is False


async def _prefill_and_turn(session, calls):
    """A prefill and a turn of this call, as the requests the LLM was sent."""
    calls.clear()
    session._last_prefill = 0.0
    await session._prefill_soon()  # logs the fake's error
    await session._turn(7, "hey sparky, hello", 0.0)
    prefill, turn = calls
    return prefill, turn


@pytest.mark.asyncio
@pytest.mark.parametrize("start,then", [("0", "1"), ("1", "0")])
async def test_a_call_sends_the_thinking_it_started_with(monkeypatch, captured, start, then):
    monkeypatch.setitem(text_llm_handler._voice_latch, "send_no_thinking", True)
    runtime_settings.load({"VOICE_THINKING": start})
    running, _ = _session(monkeypatch, VOICE_PREFILL_MIN_SECONDS=0)
    runtime_settings.load({"VOICE_THINKING": then})
    for request in await _prefill_and_turn(running, captured):
        assert bool(request.get("extra_body")) is (start == "0")
    new, _ = _session(monkeypatch, VOICE_PREFILL_MIN_SECONDS=0)
    for request in await _prefill_and_turn(new, captured):
        assert bool(request.get("extra_body")) is (then == "0")


def test_a_voice_turn_can_leave_after_voice_is_switched_off(monkeypatch):
    monkeypatch.setenv("VOICE_ENABLED", "1")
    before = [tool.name for tool in brain_tools(voice=True)]
    runtime_settings.load({"VOICE_ENABLED": "0"})
    assert [tool.name for tool in brain_tools(voice=True)] == before
    assert "leave_voice_channel" in before
    chat = {tool.name for tool in brain_tools()}
    assert not chat & {"join_voice_channel", "leave_voice_channel"}


def _two_calls(monkeypatch):
    one, one_bridge = _session(monkeypatch, members=[_member(7), _member(BLOCKED)])
    two, two_bridge = _session(monkeypatch, members=[_member(8)])
    two.guild.id = 43
    voice_gate.reset()
    voice_gate.enter(GUILD, one)
    voice_gate.enter(43, two)
    return (one, one_bridge), (two, two_bridge)


@pytest.mark.asyncio
async def test_a_new_block_list_reaches_every_call(monkeypatch):
    (one, one_bridge), (two, two_bridge) = _two_calls(monkeypatch)
    monkeypatch.setenv("BLOCKED_USER_IDS", str(BLOCKED))
    assert await voice_session.refresh_ignore_lists() == 2
    for bridge, guild_id in ((one_bridge, "42"), (two_bridge, "43")):
        assert bridge.sent == [{"type": "config", "guild_id": guild_id, "ignore_user_ids": [str(BLOCKED)]}]


@pytest.mark.asyncio
async def test_a_stored_block_list_reaches_every_call(monkeypatch):
    (one, one_bridge), _ = _two_calls(monkeypatch)
    runtime_settings.load({"BLOCKED_USER_IDS": str(BLOCKED)})
    assert await voice_session.refresh_ignore_lists() == 2
    assert one_bridge.sent[-1]["ignore_user_ids"] == [str(BLOCKED)]


@pytest.mark.asyncio
async def test_one_failing_call_does_not_stop_the_others(monkeypatch):
    (one, one_bridge), (two, two_bridge) = _two_calls(monkeypatch)
    one_bridge.send = AsyncMock(side_effect=RuntimeError("down"))
    assert await voice_session.refresh_ignore_lists() == 1
    assert [m["type"] for m in two_bridge.sent] == ["config"]


@pytest.mark.asyncio
async def test_a_call_that_was_not_reached_is_not_counted(monkeypatch):
    session, bridge = _session(monkeypatch)
    bridge.send = AsyncMock(return_value=False)
    assert await voice_session.refresh_ignore_lists() == 0


@pytest.mark.asyncio
async def test_blocking_the_only_person_left_ends_the_call(monkeypatch):
    session, bridge = _session(monkeypatch, members=[_member(BLOCKED)])
    session.settings["idle_leave_seconds"] = 0.01
    monkeypatch.setenv("BLOCKED_USER_IDS", str(BLOCKED))
    await voice_session.refresh_ignore_lists()
    await asyncio.sleep(0.05)
    assert session.ending and not voice_gate.active(GUILD)


@pytest.mark.asyncio
async def test_a_queued_turn_of_a_newly_blocked_user_is_dropped(monkeypatch, fake_llm):
    session, bridge = _session(monkeypatch)
    await session.heard(7, "Ana", "hey sparky what's up")  # no worker yet
    monkeypatch.setenv("BLOCKED_USER_IDS", str(BLOCKED))
    session.turns.get_nowait()
    session.turns.put_nowait((BLOCKED, "hey sparky what's up", 0.0))
    session._worker = session._spawn(session._run_turns())
    await _settle(session)
    assert fake_llm.instances == [] and bridge.spoken() == []
    session._worker.cancel()
