"""A feature switch in one server (docs/admin-plan.md, 4.7): the four rows of
its table for every feature, what the brain, /help, the commands and the loops
make of it, and /features.

Run from the repo root:
    pytest core/tests/feature_switch_tests.py
"""
import asyncio
import time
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

def _real_tree(monkeypatch, *guilds):
    """main's client and tree, with no Discord behind them; `guilds` are the
    servers the bot is in."""
    client = discord.Client(intents=discord.Intents.none())
    monkeypatch.setattr(m, "client", client)
    monkeypatch.setattr(discord.Client, "guilds",
                        property(lambda self: [SimpleNamespace(id=g) for g in self.in_servers]))
    client.in_servers = list(guilds or (GUILD, OTHER))
    client.admin_status = None
    client._connection.user = discord.user.ClientUser(
        state=client._connection,
        data={"id": "3", "username": "bot", "discriminator": "0", "avatar": None})
    tree = m.make_command_tree()
    monkeypatch.setattr(m, "make_command_tree", lambda: tree)
    tree.sync = AsyncMock(return_value=[])
    client.command_sync = None
    return client, tree


async def _synced(client):
    client.command_sync._last = None
    if client.command_sync.task is not None:
        await client.command_sync.task


@pytest.mark.asyncio
@pytest.mark.parametrize("chart, there", [("1", True), ("0", False)])
async def test_voice_is_registered_exactly_when_the_chart_has_it(monkeypatch, chart, there):
    monkeypatch.setenv("VOICE_ENABLED", chart)
    client, tree = _real_tree(monkeypatch)
    rs.load({"VOICE_ENABLED": "0"}, {GUILD: {"VOICE_ENABLED": "0"}})
    await m.register_commands()
    assert (tree.get_command("voice") is not None) is there
    # Switched off everywhere, the gate still lets a running call be left.
    assert await feature_commands.refusal_check(_ctx(_command("voice", "voice join"))) is False
    leave = SimpleNamespace(name="leave", qualified_name="voice leave",
                            root_parent=SimpleNamespace(name="voice"))
    assert await feature_commands.refusal_check(_ctx(leave)) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("dashboard", [True, False])
async def test_a_server_becoming_available_asks_for_a_command_sync(monkeypatch, dashboard):
    if not dashboard:
        monkeypatch.delenv("DASHBOARD_ENABLED")
    client = SimpleNamespace(admin_status=None, command_sync=MagicMock())
    monkeypatch.setattr(m, "client", client)
    await m.on_guild_available(SimpleNamespace(id=GUILD))
    assert client.command_sync.request.call_count == int(dashboard)


@pytest.mark.asyncio
async def test_a_server_the_bot_has_left_keeps_no_commands(monkeypatch):
    client, tree = _real_tree(monkeypatch, OTHER)
    rs.load({"SKILLS_ENABLED": "0"}, {GUILD: {"SKILLS_ENABLED": "1"}})
    await m.register_commands()
    assert tree.get_command("skills") is None
    client.command_sync.sleep = AsyncMock(side_effect=AssertionError("a sync failed"))

    client.in_servers.append(GUILD)
    client.command_sync._last = None
    await m.on_guild_join(SimpleNamespace(id=GUILD))
    await _synced(client)
    assert tree.get_command("skills") is not None

    client.in_servers.remove(GUILD)
    client.command_sync._last = None
    await m.on_guild_remove(SimpleNamespace(id=GUILD))
    await _synced(client)
    assert tree.get_command("skills") is None


def test_on_anywhere_counts_only_the_servers_given():
    rs.load({"SKILLS_ENABLED": "0"}, {GUILD: {"SKILLS_ENABLED": "1"}})
    assert fr.on_anywhere("skills") and fr.on_anywhere("skills", {GUILD})
    assert not fr.on_anywhere("skills", {OTHER}) and not fr.on_anywhere("skills", set())


def _real_interaction(tree, name, sub=None, guild_id=GUILD, kind=2):
    """A discord.Interaction as the gateway gives it, for `tree`'s client, with
    its answer recorded."""
    data = {"id": "9", "name": name, "type": 1,
            "options": [{"type": 1, "name": sub, "options": []}] if sub else []}
    payload = {"id": "1", "application_id": "2", "type": kind, "token": "x", "version": 1,
               "guild_id": str(guild_id), "data": data, "attachment_size_limit": 1,
               "user": {"id": "42", "username": "alex", "discriminator": "0", "avatar": None}}
    made = discord.Interaction(data=payload, state=tree.client._connection)
    made._cs_response = interaction().response
    return made


@pytest.mark.asyncio
async def test_a_command_discord_still_lists_is_answered_while_the_sync_waits(monkeypatch, caplog):
    client, tree = _real_tree(monkeypatch)
    rs.load({"SKILLS_ENABLED": "1"})
    await m.register_commands()
    release = asyncio.Event()

    async def slow():
        await release.wait()
        return []

    tree.sync = slow
    client.command_sync._last = None
    rs.load({"SKILLS_ENABLED": "0"})
    await m.sync_commands()
    await asyncio.sleep(0)
    assert tree.get_command("skills") is None

    monkeypatch.setattr(discord.Interaction, "original_response", AsyncMock())
    ctx = _real_interaction(tree, "skills", "list")
    await tree._call(ctx)

    sent = ctx.response.send_message.await_args
    assert feature_commands.SWITCHED_OFF in view_text(sent.kwargs["view"])
    assert sent.kwargs["ephemeral"] is True
    release.set()
    await client.command_sync.task


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [None, {}, {"name": 3}, {"name": ["skills"]}, {"name": "system"}])
async def test_an_unknown_command_with_no_usable_name_is_left_to_discord_py(data):
    ctx = _ctx(None, data=data)
    assert await feature_commands.refusal_check(ctx) is True
    ctx.response.send_message.assert_not_awaited()

@pytest.mark.asyncio
async def test_a_reload_adds_and_removes_a_features_commands_on_the_real_tree(monkeypatch):
    client, tree = _real_tree(monkeypatch)
    off = {f.switch: "0" for f in fr.FEATURES.values()}
    rs.load(off)
    await m.register_commands()
    names = lambda: {c.name for c in tree.get_commands()}
    always = names()
    # /voice stays while the chart has voice, so a running call can be left.
    assert {"features", "voice"} <= always and not always & {"schedule", "task", "generate_image"}
    assert tree.interaction_check is feature_commands.refusal_check

    # No waiting in a test (command_sync_tests.py): a failed sync must fail it,
    # not sleep for a minute.
    client.command_sync.sleep = AsyncMock(side_effect=AssertionError("a sync failed"))
    client.command_sync._last = None
    rs.load(off, {GUILD: {f.switch: "1" for f in fr.FEATURES.values()}})
    await m.sync_commands()
    await client.command_sync.task
    assert names() == always | {"schedule", "rule", "skills", "task", "generate_image"}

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


@pytest.mark.asyncio
async def test_the_card_reads_the_requests_once(redis):
    rs.load({"SKILLS_ENABLED": "0", "EVENTS_ENABLED": "0"})
    instance = workspace_lifecycle.instance({"WORKSPACE_INSTANCE": "test-bot"})
    for guild, feature in ((GUILD, "skills"), (OTHER, "events")):
        await fr.request(redis, instance, guild_id=guild, feature=feature, user_id=42,
                         user_name="Alex", now=time.time())
    redis.hget = AsyncMock(side_effect=AssertionError("one read for each feature"))
    redis.hgetall = AsyncMock(wraps=redis.hgetall)
    found = await feature_commands._requests(GUILD)
    assert list(found) == ["skills"] and found["skills"].guild == GUILD
    redis.hgetall.assert_awaited_once()


def _refused(at):
    return fr.Request(GUILD, "skills", "42", "Alex", 0.0, "refused", "9", at)


def _approved(at):
    return fr.Request(GUILD, "skills", "42", "Alex", 0.0, "approved", "9", at)


def test_the_request_button_comes_back_after_seven_days():
    rs.load({"SKILLS_ENABLED": "0"})
    week = fr.REFUSAL_DAYS * 86400
    card = feature_commands.features_card(GUILD, {"skills": _refused(time.time() - week + 60)}, True)
    assert "skills" not in _buttons(card)
    card = feature_commands.features_card(GUILD, {"skills": _refused(time.time() - week - 1)}, True)
    assert "skills" in _buttons(card) and "Refused" not in _text(card)


def test_an_approved_request_waits_to_be_switched_on():
    rs.load({"SKILLS_ENABLED": "0"})
    card = feature_commands.features_card(GUILD, {"skills": _approved(time.time())}, True)
    assert "Approved, waiting to be switched on" in _text(card) and "skills" not in _buttons(card)
    # Still off a few minutes later: it was switched off again, so it can be
    # asked for again.
    assert feature_commands.APPROVED_WAIT_SECONDS <= 600
    old = _approved(time.time() - feature_commands.APPROVED_WAIT_SECONDS - 1)
    card = feature_commands.features_card(GUILD, {"skills": old}, True)
    assert "Approved" not in _text(card) and "skills" in _buttons(card)


@pytest.mark.asyncio
async def test_an_old_button_does_not_replace_an_approval(redis):
    rs.load({"SKILLS_ENABLED": "0"})
    instance = workspace_lifecycle.instance({"WORKSPACE_INSTANCE": "test-bot"})
    await fr.request(redis, instance, guild_id=GUILD, feature="skills", user_id=42,
                     user_name="Alex", now=time.time())
    await fr.decide(redis, instance, guild_id=GUILD, feature="skills", approve=True, by="9",
                    now=time.time())
    ctx = _member(manage=True)
    await feature_commands.RequestButton("skills").callback(ctx)
    assert (await _stored(redis)).state == "approved"
    assert "Approved" in view_text(ctx.response.edit_message.await_args.kwargs["view"])


def test_an_open_request_for_a_feature_switched_off_here_reads_as_switched_off():
    rs.load({"SKILLS_ENABLED": "1"}, {GUILD: {"SKILLS_ENABLED": "0"}})
    request = fr.Request(GUILD, "skills", "42", "Alex", 0.0, "open")
    state = feature_commands.feature_state(fr.FEATURES["skills"], GUILD, request)
    assert "switched off for this server" in state


def _down(how):
    if how == "refused":
        return MagicMock(side_effect=ConnectionError("no Redis"))

    async def hang(*args):
        await asyncio.sleep(60)

    return lambda: SimpleNamespace(hget=hang, hgetall=hang)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["refused", "hangs"])
async def test_redis_down_is_answered_in_time(monkeypatch, how):
    rs.load({"SKILLS_ENABLED": "0"})
    monkeypatch.setattr(feature_commands, "text_client", _down(how))
    monkeypatch.setattr(feature_commands, "REDIS_TIMEOUT_SECONDS", 0.05)

    ctx = _member(manage=True)
    await asyncio.wait_for(feature_commands.RequestButton("skills").callback(ctx), 5)
    assert "couldn't save that" in replied_text(ctx)
    ctx.response.edit_message.assert_not_awaited()

    commands = {}
    feature_commands.register_feature_commands(SimpleNamespace(
        command=lambda name, description="": lambda fn: commands.setdefault(name, fn)))
    ctx = _member(manage=True)
    await asyncio.wait_for(commands["features"](ctx), 5)
    assert "couldn't read the features" in replied_text(ctx)


def test_the_time_given_to_redis_fits_discords_three_seconds():
    assert feature_commands.REDIS_TIMEOUT_SECONDS <= 2


def test_the_button_comes_back_from_its_id():
    import re
    match = re.fullmatch(feature_commands.TEMPLATE, "feature:request:automations")
    button = asyncio.run(feature_commands.RequestButton.from_custom_id(None, None, match))
    assert button.key == "automations" and button.item.custom_id == "feature:request:automations"
