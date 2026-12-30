"""A feature switch in one server (docs/admin-plan.md, 4.7): the four rows of
its table for every feature, what the brain, /help, the commands and the loops
make of it, and /features.

Run from the repo root:
    pytest core/tests/feature_switch_tests.py
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from classes import (automation_runner, brain_policy, feature_commands, feature_requests as fr,
                     help_catalog, runtime_settings as rs, settings_registry, settings_sync,
                     workspace_lifecycle)
from classes.brain_tools import brain_tools
from classes.skill_curator import Curator
from card_checks import interaction, replied_text, view_text
from hash_redis import HashRedis
from help_catalog_tests import _text

import main as m

GUILD, OTHER = 111111, 222222
# global, this server's override, the result there
ROWS = [("1", None, True), ("1", "0", False), ("0", None, False), ("0", "1", True)]
TOOL = {"workflows": "start_workflow", "automations": "create_schedule", "events": "create_event",
        "skills": "use_skill", "image": "generate_image", "voice": "join_voice_channel"}
HELP = {"workflows": ("/task", "Big jobs"), "automations": ("/schedule", "Schedules and rules"),
        "events": ("Events",), "skills": ("/skills", "Skills"),
        "image": ("/generate_image", "Make images"), "voice": ("/voice", "Talk in voice")}


@pytest.fixture(autouse=True)
def _installed(monkeypatch):
    for feature in fr.FEATURES.values():
        monkeypatch.setenv(feature.switch, "1")     # voice and pictures: the chart has them
    monkeypatch.setenv("DASHBOARD_ENABLED", "1")


def _load(key, on, override=None):
    switch = fr.FEATURES[key].switch
    rs.load({switch: on}, {GUILD: {switch: override}} if override else {})


def _tools():
    return [tool.name for tool in brain_tools(workflows=brain_policy.effective_tier() >= 3)]


def _command(name, qualified=None):
    return SimpleNamespace(name=name, root_parent=None, qualified_name=qualified or name)


def _ctx(command, guild_id=GUILD, **attrs):
    return interaction(guild_id=guild_id, command=command,
                       type=discord.InteractionType.application_command, **attrs)


@pytest.mark.parametrize("key", list(fr.FEATURES))
@pytest.mark.parametrize("on, override, result", ROWS)
def test_the_switch_table(key, on, override, result):
    _load(key, on, override)
    assert fr.is_on(key, GUILD) is result
    assert fr.is_on(key, OTHER) is (on == "1")
    with rs.use_guild(GUILD):
        names = _tools()
        assert (TOOL[key] in names) is result
        assert names == _tools()    # the same list, in the same order, every time
        text = _text(help_catalog.help_card(fr.is_on("image", GUILD)))
        for word in HELP[key]:
            assert (word in text) is result, word
    for name in fr.FEATURES[key].commands:
        ctx = _ctx(_command(name))
        assert asyncio.run(feature_commands.refusal_check(ctx)) is result
        if result:
            ctx.response.send_message.assert_not_awaited()
        else:
            assert feature_commands.SWITCHED_OFF in replied_text(ctx)
            assert ctx.response.send_message.await_args.kwargs["ephemeral"] is True
    # The commands exist while the feature is on anywhere.
    assert fr.on_anywhere(key) is (on == "1" or override == "1")


@pytest.mark.asyncio
async def test_the_check_leaves_other_commands_and_leaving_a_call_alone():
    _load("voice", "0")
    for command in (_command("system"), _command("leave", "voice leave"), None):
        if command is not None and command.name == "leave":
            command.root_parent = SimpleNamespace(name="voice")
        ctx = _ctx(command)
        assert await feature_commands.refusal_check(ctx) is True
    ctx = _ctx(_command("voice", "voice voice"))
    ctx.type = discord.InteractionType.autocomplete
    ctx.response.autocomplete = AsyncMock()
    assert await feature_commands.refusal_check(ctx) is False
    ctx.response.autocomplete.assert_awaited_once_with([])
    ctx.response.send_message.assert_not_awaited()


# --- loops ---------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("on, override, polled", [("0", None, False), ("0", "1", True), ("1", "0", True)])
async def test_the_schedule_poll_runs_while_on_anywhere_and_skips_servers_that_are_off(
        monkeypatch, on, override, polled):
    read = []

    class Store:
        redis = SimpleNamespace(zrem=AsyncMock())

        async def purge_terminal(self):
            pass

        async def due(self):
            return [f"{GUILD}:a", f"{OTHER}:b"]

        async def get(self, guild, ident):
            read.append(int(guild))

    monkeypatch.setattr(automation_runner, "AutomationStore", Store)
    _load("automations", on, override)
    await automation_runner.poll_schedules(asyncio.Queue())
    expected = [g for g in (GUILD, OTHER) if fr.is_on("automations", g)] if polled else []
    assert read == expected


@pytest.mark.asyncio
async def test_the_tidy_up_runs_only_where_skills_are_on():
    curated = []
    curator = Curator(SimpleNamespace(redis=None, count_live=AsyncMock(return_value=0)), None, 1)

    async def curate(guild):
        curated.append(guild)

    curator.curate = curate
    _load("skills", "0", "1")
    await curator.tick([GUILD, OTHER])
    assert curated == [GUILD]


# --- the command tree ------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_reload_adds_and_removes_a_features_commands_on_the_real_tree(monkeypatch):
    client = discord.Client(intents=discord.Intents.none())
    monkeypatch.setattr(m, "client", client)
    tree = m.make_command_tree()
    monkeypatch.setattr(m, "make_command_tree", lambda: tree)
    tree.sync = AsyncMock(return_value=[])
    for key in fr.FEATURES:
        monkeypatch.setenv(fr.FEATURES[key].switch, "1")
    off = {f.switch: "0" for f in fr.FEATURES.values()}
    rs.load(off)
    client.command_sync = None
    await m.register_commands()
    names = lambda: {c.name for c in tree.get_commands()}
    always = names()
    assert "features" in always and not always & {"schedule", "voice", "task", "generate_image"}
    assert tree.interaction_check is feature_commands.refusal_check

    # No waiting in a test (command_sync_tests.py): a failed sync must fail it,
    # not sleep for a minute.
    client.command_sync.sleep = AsyncMock(side_effect=AssertionError("a sync failed"))
    client.command_sync._last = None
    rs.load(off, {GUILD: {f.switch: "1" for f in fr.FEATURES.values()}})
    await m.sync_commands()
    await client.command_sync.task
    assert names() == always | {"schedule", "rule", "voice", "skills", "task", "generate_image"}

    client.command_sync._last = None
    rs.load(off)
    await m.sync_commands()
    await client.command_sync.task
    assert names() == always
    assert tree.sync.await_count == 3


@pytest.mark.asyncio
async def test_the_hook_does_nothing_before_the_commands_are_registered(monkeypatch):
    monkeypatch.setattr(m, "client", SimpleNamespace(command_sync=None))
    await m.sync_commands()


@pytest.mark.asyncio
async def test_a_changed_server_override_runs_the_commands_hook():
    requested = []
    settings_sync.reset()
    settings_sync.on_change(settings_registry.HOOK_COMMANDS, lambda: requested.append(True))
    try:
        rs.load({})
        report = rs.load({}, {GUILD: {"SKILLS_ENABLED": "0"}})
        await settings_sync._run_hooks(report.changed, 5.0)
    finally:
        settings_sync.reset()
    assert requested == [True]


@pytest.mark.asyncio
async def test_with_the_dashboard_off_there_is_no_features_command_and_no_check(monkeypatch):
    monkeypatch.delenv("DASHBOARD_ENABLED")
    client = discord.Client(intents=discord.Intents.none())
    monkeypatch.setattr(m, "client", client)
    tree = m.make_command_tree()
    monkeypatch.setattr(m, "make_command_tree", lambda: tree)
    tree.sync = AsyncMock(return_value=[])
    client.command_sync = None
    check = tree.interaction_check
    await m.register_commands()
    assert "features" not in {c.name for c in tree.get_commands()}
    assert tree.interaction_check == check
    assert "/features" not in _text(help_catalog.help_card(True))


# --- /features -----------------------------------------------------------------------

@pytest.fixture
def redis(monkeypatch):
    fake = HashRedis()
    monkeypatch.setattr(feature_commands, "text_client", lambda: fake)
    monkeypatch.setenv("WORKSPACE_INSTANCE", "test-bot")
    return fake


def _member(manage, guild_id=GUILD):
    return interaction(guild_id=guild_id, permissions=SimpleNamespace(manage_guild=manage),
                       user=SimpleNamespace(id=42, display_name="Alex"))


def _buttons(card):
    return [block.accessory.key for block in card.body if hasattr(block, "accessory")]


async def _stored(redis, key="skills"):
    return await fr.get(redis, workspace_lifecycle.instance({"WORKSPACE_INSTANCE": "test-bot"}),
                        GUILD, key)


def test_the_card_offers_only_what_can_be_asked_for():
    rs.load({"SKILLS_ENABLED": "0", "EVENTS_ENABLED": "0"}, {GUILD: {"WORKFLOW_ENABLED": "0"}})
    card = feature_commands.features_card(GUILD, {}, manage=True)
    assert _buttons(card) == ["events", "skills"]
    assert _buttons(feature_commands.features_card(GUILD, {}, manage=False)) == []
    text = _text(card)
    assert "switched off for this server" in text and "🟢 On" in text
    requests = {
        "events": fr.Request(GUILD, "events", "42", "Alex", 0.0, "open"),
        "skills": fr.Request(GUILD, "skills", "42", "Alex", 0.0, "refused", "9", 4_000_000_000.0),
    }
    card = feature_commands.features_card(GUILD, requests, manage=True)
    assert _buttons(card) == []
    text = _text(card)
    assert "Requested" in text and f"<t:{4_000_000_000 + 7 * 86400}:R>" in text


@pytest.mark.asyncio
async def test_features_answers_privately(redis):
    rs.load({"SKILLS_ENABLED": "0"})
    commands = {}

    class Tree:
        def command(self, name, description=""):
            def register(fn):
                commands[name] = fn
                return fn
            return register

    feature_commands.register_feature_commands(Tree())
    ctx = _member(manage=False)
    await commands["features"](ctx)
    assert ctx.response.send_message.await_args.kwargs["ephemeral"] is True
    assert "Skills" in replied_text(ctx)


@pytest.mark.asyncio
async def test_pressing_request_needs_manage_server(redis):
    rs.load({"SKILLS_ENABLED": "0"})
    ctx = _member(manage=False)
    await feature_commands.RequestButton("skills").callback(ctx)
    assert feature_commands.NEEDS_MANAGE in replied_text(ctx)
    assert await _stored(redis) is None


@pytest.mark.asyncio
async def test_a_press_records_the_request_and_redraws_the_card(redis):
    rs.load({"SKILLS_ENABLED": "0"})
    ctx = _member(manage=True)
    await feature_commands.RequestButton("skills").callback(ctx)
    got = await _stored(redis)
    assert (got.state, got.by, got.by_name) == ("open", "42", "Alex")
    assert "Requested" in view_text(ctx.response.edit_message.await_args.kwargs["view"])
    await feature_commands.RequestButton("skills").callback(_member(manage=True))
    assert (await _stored(redis)).at == got.at


@pytest.mark.asyncio
async def test_a_press_on_a_feature_that_cannot_be_asked_for_records_nothing(redis):
    rs.load({}, {GUILD: {"SKILLS_ENABLED": "0"}})     # off for this server on purpose
    for key in ("skills", "no_such"):
        ctx = _member(manage=True)
        await feature_commands.RequestButton(key).callback(ctx)
        ctx.response.edit_message.assert_not_awaited()
    assert redis.data == {}


@pytest.mark.asyncio
async def test_an_old_button_with_the_dashboard_off_reads_no_redis(monkeypatch):
    monkeypatch.delenv("DASHBOARD_ENABLED")
    monkeypatch.setattr(feature_commands, "text_client", MagicMock(side_effect=AssertionError))
    ctx = _member(manage=True)
    await feature_commands.RequestButton("skills").callback(ctx)
    assert "not available" in replied_text(ctx)


def test_the_button_comes_back_from_its_id():
    import re
    match = re.fullmatch(feature_commands.TEMPLATE, "feature:request:automations")
    button = asyncio.run(feature_commands.RequestButton.from_custom_id(None, None, match))
    assert button.key == "automations" and button.item.custom_id == "feature:request:automations"
