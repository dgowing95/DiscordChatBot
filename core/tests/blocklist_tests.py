"""Tests for core/classes/blocklist.py and every place it is checked.

A blocked user (BLOCKED_USER_IDS) must get nothing from the bot and never be
told: no reply, card or reaction to a message, no interaction handled, not
heard in a call, no automation run on their behalf, and nothing of theirs in
what the bot reads for others.

Run from the repo root:
    pytest core/tests/blocklist_tests.py
"""
import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from classes import automation_runner, blocklist

BLOCKED = 123456789012345678
OTHER = 234567890123456789


@pytest.fixture(autouse=True)
def _blocked(monkeypatch):
    monkeypatch.setenv("BLOCKED_USER_IDS", f"{BLOCKED}")


# ------------------------------------------------------------------ the list


def test_parse_accepts_commas_and_spaces():
    assert blocklist.parse(f" {BLOCKED}, {OTHER}\n12345 ") == {BLOCKED, OTHER, 12345}


def test_parse_empty_is_nobody():
    assert blocklist.parse(None) == frozenset()
    assert blocklist.parse(" , ") == frozenset()


# The voice sidecar refuses a whole config frame with an id outside 5-25
# digits, so core must refuse it first ("00123" would also become "123").
@pytest.mark.parametrize("raw", ["abc", "1.23e+17", "-5", "<@123>", "123", "00123", "1" * 26,
                                 "１２３４５"])
def test_parse_refuses_anything_that_is_not_an_id(raw):
    with pytest.raises(blocklist.InvalidBlocklist):
        blocklist.parse(raw)


def test_startup_check(monkeypatch):
    assert blocklist.check() is None
    monkeypatch.setenv("BLOCKED_USER_IDS", "12345,oops")
    assert "oops" in blocklist.check()


def test_is_blocked(monkeypatch):
    assert blocklist.is_blocked(BLOCKED)
    assert blocklist.is_blocked(str(BLOCKED))
    assert not blocklist.is_blocked(OTHER)
    assert not blocklist.is_blocked(None)
    monkeypatch.delenv("BLOCKED_USER_IDS")
    assert not blocklist.is_blocked(BLOCKED)


def test_author_blocked():
    assert blocklist.author_blocked(SimpleNamespace(author=SimpleNamespace(id=BLOCKED)))
    assert not blocklist.author_blocked(SimpleNamespace(author=SimpleNamespace(id=OTHER)))
    assert not blocklist.author_blocked(None)


# ------------------------------------------------------------- interactions


def test_interaction_user_id_reads_member_then_user():
    assert blocklist.interaction_user_id({"member": {"user": {"id": "5"}}, "user": {"id": "6"}}) == "5"
    assert blocklist.interaction_user_id({"user": {"id": "6"}}) == "6"
    assert blocklist.interaction_user_id({"type": 2}) is None
    assert blocklist.interaction_user_id(None) is None


def _payload(user_id):
    return {"type": 3, "member": {"user": {"id": str(user_id)}}, "data": {}}


def test_gate_drops_blocked_users_against_the_real_discord_client():
    """Pins discord.py's private parser table: an upgrade that moves it must
    fail here, not quietly unblock everyone."""
    client = discord.Client(intents=discord.Intents.default())
    parsers = client._connection.parsers
    assert "INTERACTION_CREATE" in parsers
    seen = []
    parsers["INTERACTION_CREATE"] = seen.append
    blocklist.gate_interactions(parsers)
    blocklist.gate_interactions(parsers)  # once only, however often it is called
    parsers["INTERACTION_CREATE"](_payload(BLOCKED))
    parsers["INTERACTION_CREATE"](_payload(OTHER))
    parsers["INTERACTION_CREATE"]({"type": 1})
    assert seen == [_payload(OTHER), {"type": 1}]


def test_gate_is_installed_on_the_gateways_own_parser_table():
    """The gateway reads client._connection.parsers itself (the same dict),
    so wrapping its entry is what every interaction passes through."""
    import inspect
    from discord import gateway
    assert "ws._discord_parsers = client._connection.parsers" in inspect.getsource(gateway)


@pytest.mark.asyncio
async def test_the_bot_installs_the_gate_at_setup():
    """Removing the setup_hook line would unblock every command and button."""
    main_mod = _main()
    bot = main_mod.Bot(intents=discord.Intents.default())
    with patch.object(main_mod, "install_sigterm_handler"):
        await bot.setup_hook()
    assert bot._connection.parsers["INTERACTION_CREATE"]._blocklist_gate


# --------------------------------------------------------------- on_message


def _main():
    if "main" in sys.modules:
        return sys.modules["main"]
    import main
    return main


@pytest.mark.asyncio
async def test_a_blocked_users_mention_gets_nothing_even_when_the_queue_is_full():
    main_mod = _main()
    bot = MagicMock()
    queue = asyncio.Queue(maxsize=1)
    queue.put_nowait(object())
    msg = MagicMock()
    msg.author.id = BLOCKED
    msg.author.bot = False
    msg.content = "hello"
    msg.mentions = [bot.user]
    msg.channel.send = AsyncMock()
    msg.add_reaction = AsyncMock()
    with patch.object(main_mod, "client", bot), patch.object(main_mod, "message_queue", queue), \
            patch.object(main_mod, "remember_poll", AsyncMock()) as remember, \
            patch.object(main_mod.automation_runner, "match_message", AsyncMock()) as rules:
        await main_mod.on_message(msg)
    msg.channel.send.assert_not_awaited()
    msg.add_reaction.assert_not_awaited()
    remember.assert_not_awaited()
    rules.assert_not_awaited()
    assert queue.qsize() == 1


# ------------------------------------------------------------------ history


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sliding", "anchored"])
async def test_history_leaves_out_blocked_users(monkeypatch, mode):
    from message_history_tests import FakeChannel, _build, _texts
    from classes import history_policy
    history_policy.store().clear()
    monkeypatch.setattr("classes.message_handler.slot_context_tokens", lambda: None)
    monkeypatch.setenv("MSG_HISTORY_MODE", mode)
    monkeypatch.setenv("MSG_HISTORY_LIMIT", "5")
    ch = FakeChannel()
    ch.add(1, "first")
    ch.add(2, "secret", author="mallory", author_id=BLOCKED)
    ch.add(3, "!reset_history", author="mallory", author_id=BLOCKED)
    ch.add(4, "second")
    trigger = ch.add(5, "question")
    texts = _texts(await _build(trigger))
    history_policy.store().clear()
    assert texts == ["Message from 'alice': first", "Message from 'alice': second",
                     "Message from 'alice': question"]


# -------------------------------------------------------------------- voice


@pytest.mark.asyncio
async def test_a_blocked_speaker_is_not_heard(monkeypatch):
    from voice_session_tests import _session
    from classes import voice_gate
    voice_gate.reset()
    session, bridge = _session(monkeypatch)
    try:
        await session.heard(BLOCKED, "Mallory", "hey sparky what time is it")
        assert session.history.messages() == []
        assert session.turns.empty()
    finally:
        voice_gate.reset()


# -------------------------------------------------------------- automations


def _message():
    return SimpleNamespace(guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=4),
                           author=SimpleNamespace(bot=False, id=OTHER), content="wordle", id=99,
                           webhook_id=None)


@pytest.mark.asyncio
async def test_a_rule_a_blocked_user_last_edited_does_not_run(monkeypatch):
    rows = [dict(id="a", guild_id=1, channel_id=4, status="enabled", pattern="wordle",
                 match_mode="word", editor_id=BLOCKED)]

    class Store:
        async def list(self, guild, kind): return rows
        async def claim_rule(self, row, message_id): raise AssertionError("must not claim")

    monkeypatch.setattr(automation_runner, "AutomationStore", Store)
    assert not await automation_runner.match_message(_message(), asyncio.Queue(maxsize=2))


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [
    dict(editor_id=BLOCKED, creator_id=BLOCKED),
    dict(editor_id=OTHER, creator_id=BLOCKED, followup=True),
])
async def test_a_blocked_users_schedule_is_suspended_quietly(monkeypatch, row):
    row = dict(row, id="s1", guild_id=1, status="enabled", revision=3, timing={"type": "once"},
               timezone="UTC", next_run=1)
    calls, details = [], []

    class Store:
        redis = MagicMock()
        async def purge_terminal(self): pass
        async def due(self): return ["1:s1"]
        async def get(self, guild, ident): return row
        async def update(self, guild, ident, actor, revision, **changes):
            calls.append(("update", changes))
        async def finish(self, record, outcome, detail="", started_at=None):
            calls.append(("finish", outcome))
            details.append(detail)
        async def claim(self, row, occurrence): raise AssertionError("must not run")

    monkeypatch.setattr(automation_runner, "AutomationStore", Store)
    queue = asyncio.Queue(maxsize=2)
    await automation_runner.poll_schedules(queue)
    assert calls == [("update", {"status": "suspended"}), ("finish", "suspended")]
    # /schedule shows the detail to the channel: it must not say who is blocked.
    assert "block" not in details[0].lower()
    assert queue.empty()


@pytest.mark.asyncio
async def test_a_plain_schedule_a_blocked_user_only_created_still_runs(monkeypatch):
    """Someone else edited it since, so it runs as theirs; only a follow-up
    names its creator."""
    row = dict(id="s1", guild_id=1, status="enabled", revision=3, timing={"type": "once"},
               timezone="UTC", next_run=1, editor_id=OTHER, creator_id=BLOCKED)
    claimed = []

    class Redis:
        async def exists(self, key): return False

    class Store:
        redis = Redis()
        async def purge_terminal(self): pass
        async def due(self): return ["1:s1"]
        async def get(self, guild, ident): return row
        async def claim(self, row, occurrence):
            claimed.append(occurrence)
            return None

    monkeypatch.setattr(automation_runner, "AutomationStore", Store)
    await automation_runner.poll_schedules(asyncio.Queue(maxsize=2))
    assert claimed == ["1"]


# --------------------------------------------------- history: review findings


def _anchored(monkeypatch):
    from classes import history_policy
    history_policy.store().clear()
    monkeypatch.setattr("classes.message_handler.slot_context_tokens", lambda: None)
    monkeypatch.setenv("MSG_HISTORY_MODE", "anchored")
    monkeypatch.setenv("MSG_HISTORY_LIMIT", "5")
    monkeypatch.setenv("MSG_HISTORY_REFRESH_MESSAGES", "10")


@pytest.mark.asyncio
async def test_a_blocked_burst_still_moves_the_anchored_window(monkeypatch):
    """Filtered before the policy saw them, a burst of blocked messages hid
    the overflow and the window never moved again."""
    from message_history_tests import FakeChannel, _build, _texts
    _anchored(monkeypatch)
    ch = FakeChannel()
    for i in range(1, 5):
        ch.add(i, f"old{i}")
    await _build(ch.add(5, "first trigger"))
    ch.reply(6, "bot reply")
    mid = 7
    for _ in range(12):
        ch.add(mid, "spam", author="mallory", author_id=BLOCKED)
        mid += 1
    for k in range(3):
        ch.add(mid, f"recent{k}")
        mid += 1
    texts = _texts(await _build(ch.add(mid, "q")))
    assert "Message from 'alice': recent2" in texts
    assert not any("spam" in t or "old1" in t for t in texts)


@pytest.mark.asyncio
async def test_a_reset_after_a_blocked_burst_still_resets(monkeypatch):
    from message_history_tests import FakeChannel, _build, _texts
    _anchored(monkeypatch)
    ch = FakeChannel()
    for i in range(1, 5):
        ch.add(i, f"old{i}")
    await _build(ch.add(5, "first trigger"))
    mid = 6
    for _ in range(12):
        ch.add(mid, "spam", author="mallory", author_id=BLOCKED)
        mid += 1
    ch.add(mid, "!reset_history")
    texts = _texts(await _build(ch.add(mid + 1, "after the reset")))
    assert texts == ["Message from 'alice': after the reset"]


@pytest.mark.asyncio
async def test_blocked_messages_do_not_use_up_the_sliding_window(monkeypatch):
    from message_history_tests import FakeChannel, _build, _texts
    from classes import history_policy
    history_policy.store().clear()
    monkeypatch.setattr("classes.message_handler.slot_context_tokens", lambda: None)
    monkeypatch.setenv("MSG_HISTORY_LIMIT", "3")
    ch = FakeChannel()
    ch.add(1, "too old")
    ch.add(2, "a")
    ch.add(3, "b")
    for mid in range(4, 20):
        ch.add(mid, "spam", author="mallory", author_id=BLOCKED)
    texts = _texts(await _build(ch.add(20, "question")))
    assert texts == ["Message from 'alice': a", "Message from 'alice': b",
                     "Message from 'alice': question"]


@pytest.mark.asyncio
async def test_with_nobody_blocked_the_history_read_is_unchanged(monkeypatch):
    from message_history_tests import FakeChannel, _build
    from classes import history_policy
    history_policy.store().clear()
    monkeypatch.setattr("classes.message_handler.slot_context_tokens", lambda: None)
    monkeypatch.delenv("BLOCKED_USER_IDS")
    monkeypatch.setenv("MSG_HISTORY_LIMIT", "3")
    ch = FakeChannel()
    for mid in range(1, 5):
        ch.add(mid, f"m{mid}")
    await _build(ch.add(5, "q"))
    assert ch.history_calls[0]["limit"] == 2


# ------------------------------------------------------------ search tools


def _raw(ident, author_id, content="hi"):
    return {"id": str(ident), "channel_id": "2", "content": content,
            "timestamp": "2026-03-01T12:00:00.000000+00:00",
            "author": {"id": str(author_id), "username": "u", "global_name": "U"},
            "attachments": [], "embeds": []}


def test_search_results_and_context_leave_out_blocked_users():
    from classes import message_search_format as msf
    body = {"total_results": 3,
            "messages": [[_raw(1, OTHER)], [_raw(2, BLOCKED, "secret")], [_raw(3, OTHER)]]}
    # flatten keeps every hit: paging (the search offset) counts Discord's results.
    assert [m["id"] for m in msf.flatten(body)] == ["1", "2", "3"]
    assert [m["id"] for m in msf.visible(msf.flatten(body))] == ["1", "3"]
    results = msf.format_results(body, 1, {})
    assert "secret" not in results and results.startswith("2 messages found")
    text = msf.format_context(_raw(5, OTHER, "anchor"), [_raw(4, BLOCKED, "secret")],
                              [_raw(6, BLOCKED, "secret")], 1, 2, "general", 1, 1)
    assert "secret" not in text and "anchor" in text


def test_a_saved_file_leaves_out_blocked_users():
    from classes.message_search_tools import _Export
    export = _Export(1, {}, 10)
    export.add([_raw(1, OTHER), _raw(2, BLOCKED, "secret"), _raw(3, OTHER)])
    assert len(export.records) == 2 and not any("secret" in r for r in export.records)


@pytest.mark.asyncio
async def test_a_blocked_user_is_no_one_to_search_for():
    from classes.message_search_tools import _find_author
    guild = MagicMock()
    guild.get_member_named.return_value = SimpleNamespace(id=BLOCKED)
    assert await _find_author(guild, f"<@{BLOCKED}>") is None
    assert await _find_author(guild, "mallory") is None
    assert await _find_author(guild, f"<@{OTHER}>") == OTHER


@pytest.mark.asyncio
async def test_reading_around_a_blocked_users_message_reads_as_missing():
    from message_search_tests import _context_env, _read, _link, MEMES_ID
    context, http, _ = _context_env(anchor=_raw(20, BLOCKED, "secret"))
    text = await _read(context, message=_link(20, MEMES_ID))
    assert "doesn't exist" in text and "secret" not in text


# ------------------------------------------------------------- voice, polls


@pytest.mark.asyncio
async def test_a_blocked_user_alone_does_not_keep_the_bot_in_a_call(monkeypatch):
    from voice_session_tests import _session, _member
    from classes import voice_gate
    voice_gate.reset()
    session, bridge = _session(monkeypatch, members=[_member(BLOCKED)])
    try:
        session.settings["idle_leave_seconds"] = 0.01
        session.members_changed()
        await asyncio.sleep(0.05)
        assert session.ending
    finally:
        voice_gate.reset()


@pytest.mark.asyncio
async def test_the_sidecar_never_transcribes_a_blocked_user(monkeypatch):
    from voice_session_tests import _session
    from classes import voice_gate
    voice_gate.reset()
    session, bridge = _session(monkeypatch)
    try:
        await session._configure_sidecar()
        assert str(BLOCKED) in bridge.sent[-1]["ignore_user_ids"]
    finally:
        voice_gate.reset()


@pytest.mark.asyncio
async def test_a_blocked_voter_is_not_named():
    from classes import polls

    class Answer:
        id, vote_count = 1, 2

        def voters(self, limit):
            async def _gen():
                for user in (SimpleNamespace(id=BLOCKED, name="mallory"),
                             SimpleNamespace(id=OTHER, name="alice")):
                    yield user
            return _gen()

    poll = SimpleNamespace(answers=[Answer()], is_finalised=lambda: False)
    with patch.object(polls, "message_poll", return_value=poll):
        assert await polls.poll_voters(SimpleNamespace(id=55)) == {1: ["alice"]}


@pytest.mark.asyncio
async def test_a_blocked_users_files_are_not_given_to_the_brain():
    from classes import brain
    blocked_msg = MagicMock()
    blocked_msg.author.id = BLOCKED
    blocked_msg.reference = None
    def files_of(message):
        assert message is not blocked_msg, "must not read their files"
        return []

    with patch("classes.card.files_of", side_effect=files_of):
        inputs, problems, names = await brain.chat_input_files(
            {"channel": MagicMock(), "original_message": blocked_msg}, [])
    assert inputs == [] and names == []


def test_only_blocked_messages_earlier_is_not_the_start_of_the_channel():
    from classes import message_search_format as msf
    text = msf.format_context(_raw(5, OTHER, "anchor"), [_raw(4, BLOCKED), _raw(3, BLOCKED)], [],
                              1, 2, "general", 2, 0)
    assert "start of the channel" not in text and "Earlier messages:" in text


@pytest.mark.asyncio
async def test_the_greeting_does_not_name_a_blocked_user(monkeypatch):
    from voice_session_tests import _session, _member
    from classes import voice_gate, voice_session
    voice_gate.reset()
    session, bridge = _session(monkeypatch, members=[_member(OTHER, "Alice"),
                                                     _member(BLOCKED, "Mallory")])
    seen = []

    async def complete(messages, **kwargs):
        seen.append(str(messages))
        return "Hello Alice!"

    try:
        with patch.object(voice_session._greeting_llm, "complete", complete), \
                patch.object(voice_session, "configManager") as config:
            config.return_value.get_setting = AsyncMock(return_value="A persona")
            await session._greeting_line()
        assert seen and "Alice" in seen[0] and "Mallory" not in seen[0]
    finally:
        voice_gate.reset()
