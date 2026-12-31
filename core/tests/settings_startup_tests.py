"""main.py's wiring of the stored settings: the first load in setup_hook, the
on-change hooks, the loops that check their switch, and interactions running
for their server (runtime_settings.scope_interactions, against the installed
discord.py)."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from classes import admin_protocol, message_queue as mq
from classes import usage_counters
from classes import response_filter, runtime_settings as rs, settings_sync
from message_handler_tests import _reasoning_llm, _run_with_llm
from settings_sync_tests import FakeRedis

import main as m

CORE = Path(__file__).resolve().parents[1]
INSTANCE = "test-bot"
GUILD, OTHER_GUILD, USER = 111111, 222222, 333333
GLOBAL = rs.key(INSTANCE, rs.GLOBAL)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    settings_sync.reset()
    mq.reset_pool()
    monkeypatch.setenv("WORKSPACE_INSTANCE", INSTANCE)
    monkeypatch.delenv("DASHBOARD_ENABLED", raising=False)
    # setup_hook may rebuild the queue: undone after the test
    monkeypatch.setattr(m, "message_queue", m.message_queue)
    monkeypatch.setattr(m, "install_sigterm_handler", lambda *a: False)
    yield
    settings_sync.reset()
    mq.reset_pool()


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(settings_sync, "text_client", lambda: fake)
    # What the dashboard's own loops use (main.py).
    monkeypatch.setattr(m, "text_client", lambda: fake)
    return fake


@pytest.fixture
def quiet_shutdown(monkeypatch):
    """_shut_down without a real workspace manager or workflows."""
    from classes import workflows, workspace_manager
    monkeypatch.setattr(workflows, "shutdown", AsyncMock())
    monkeypatch.setattr(workspace_manager, "workspaces", lambda: SimpleNamespace(shutdown=AsyncMock()))


def _bot():
    return m.Bot(intents=discord.Intents.default())


# --------------------------------------------------------------- setup_hook


@pytest.mark.asyncio
async def test_with_the_dashboard_off_setup_reads_nothing_and_starts_nothing(monkeypatch):
    start = AsyncMock(side_effect=AssertionError("no load with the dashboard off"))
    monkeypatch.setattr(settings_sync, "start", start)
    monkeypatch.setattr(settings_sync, "text_client", MagicMock(side_effect=AssertionError))
    monkeypatch.setattr(m, "text_client", MagicMock(side_effect=AssertionError))
    scope = MagicMock()
    monkeypatch.setattr(rs, "scope_interactions", scope)
    queue = m.message_queue
    bot = _bot()
    before = asyncio.all_tasks()

    await bot.setup_hook()

    start.assert_not_awaited()
    scope.assert_not_called()
    assert bot.usage is None and usage_counters._counters is None     # nothing is counted
    assert asyncio.all_tasks() == before
    assert m.message_queue is queue
    assert getattr(bot, "settings_task", None) is None
    assert bot.admin_status is None and getattr(bot, "admin_tasks", None) is None
    assert settings_sync._hooks == {}
    assert bot._connection.parsers["INTERACTION_CREATE"]._blocklist_gate


@pytest.mark.asyncio
async def test_with_the_dashboard_on_the_load_comes_first_and_the_queue_is_rebuilt(
        monkeypatch, redis, quiet_shutdown):
    monkeypatch.setenv("DASHBOARD_ENABLED", "1")
    redis.hashes[GLOBAL] = {"QUEUE_MAX_SIZE": "25"}
    loaded_at_gate = []
    gate = m.blocklist.gate_interactions

    def recording_gate(parsers):
        loaded_at_gate.append(rs.active())
        gate(parsers)

    monkeypatch.setattr(m.blocklist, "gate_interactions", recording_gate)
    queue = m.message_queue
    bot = _bot()

    await bot.setup_hook()

    assert loaded_at_gate == [True]
    assert m.message_queue is not queue and m.message_queue.maxsize == 25
    assert not bot.settings_task.done()
    # on_ready starts its loops only while this list is empty
    assert not getattr(bot, "background_tasks", None)
    assert len(bot.admin_tasks) == 5 and not any(task.done() for task in bot.admin_tasks)
    await bot._shut_down()
    assert bot.settings_task.cancelled()
    assert all(task.cancelled() for task in bot.admin_tasks)


@pytest.mark.asyncio
async def test_the_state_told_to_the_dashboard_is_the_running_bots(monkeypatch, redis, quiet_shutdown):
    monkeypatch.setenv("DASHBOARD_ENABLED", "1")
    redis.hashes[GLOBAL] = {"QUEUE_MAX_SIZE": "25"}
    bot = _bot()
    await bot.setup_hook()
    written = {}

    async def keep(name, value, ex=None):
        written[name] = value

    bot.admin_status.redis = SimpleNamespace(set=keep)
    await bot.admin_status.publish_core()
    state = json.loads(written[admin_protocol.key(INSTANCE, admin_protocol.CORE)])
    assert state["queue"] == {"waiting": 0, "size": 25, "workers": 0}
    assert isinstance(state["brain"]["in_use"], int) and state["brain"]["limit"] >= 1
    assert state["guild_count"] == 0
    await bot._shut_down()


@pytest.mark.asyncio
async def test_a_blocked_user_is_dropped_before_their_server_is_even_set(
        monkeypatch, redis, quiet_shutdown):
    monkeypatch.setenv("DASHBOARD_ENABLED", "1")
    redis.hashes[GLOBAL] = {"BLOCKED_USER_IDS": str(USER)}
    bot = _bot()
    seen = []
    bot._connection.parsers["INTERACTION_CREATE"] = lambda data: seen.append(rs.current_guild.get())
    await bot.setup_hook()
    entered = []
    real = rs.use_guild
    monkeypatch.setattr(rs, "use_guild", lambda g: entered.append(g) or real(g))

    parse = bot._connection.parsers["INTERACTION_CREATE"]
    parse({"type": 3, "guild_id": str(GUILD), "member": {"user": {"id": str(USER)}}})
    assert seen == [] and entered == []
    parse({"type": 3, "guild_id": str(GUILD), "member": {"user": {"id": "444444"}}})
    assert seen == [GUILD]
    await bot._shut_down()


def test_a_failed_first_load_ends_the_process_with_exit_code_1():
    """The real Client.run and __main__ block, in a process of their own: only
    the login, the startup checks and Redis are stubbed. A stored block list
    that is not valid is a failure no retry can fix."""
    script = f"""
import runpy, sys
sys.path[:0] = [{str(CORE)!r}, {str(CORE / "tests")!r}]
from unittest.mock import AsyncMock
import discord
from settings_sync_tests import FakeRedis
import classes.settings_sync, classes.settings_check, classes.workspace_manager
redis = FakeRedis()
redis.hashes[{GLOBAL!r}] = {{"BLOCKED_USER_IDS": "not-an-id"}}
classes.settings_sync.text_client = lambda: redis
classes.settings_check.check = lambda: None
classes.workspace_manager.check_docker = lambda: None
async def login(self, token):
    await self.setup_hook()
discord.Client.login = login
discord.Client.connect = AsyncMock(side_effect=AssertionError("connected anyway"))
runpy.run_path({str(CORE / "main.py")!r}, run_name="__main__")
"""
    env = dict(os.environ, DASHBOARD_ENABLED="1", WORKSPACE_INSTANCE=INSTANCE,
               DISCORD_TOKEN="x", LLM_MODEL="test-model", REDIS_HOST="localhost")
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True,
                            text=True, timeout=120)
    assert result.returncode == 1, result.stderr
    assert "ERROR    __main__" in result.stderr and "not-an-id" in result.stderr
    assert "connected anyway" not in result.stderr


# -------------------------------------------------------------------- hooks


async def _change(redis, sync, values):
    redis.hashes[GLOBAL] = {**redis.hashes.get(GLOBAL, {}), **values}
    await sync.reload()
    await asyncio.gather(*list(m._hook_tasks))


@pytest.mark.asyncio
async def test_each_hook_does_its_job(monkeypatch, redis):
    from classes import voice_session
    ignore = AsyncMock(return_value=0)
    lanes = AsyncMock()
    monkeypatch.setattr(voice_session, "refresh_ignore_lists", ignore)
    monkeypatch.setattr(m.TextLLMHandler, "refresh_slot_context", lanes)
    monkeypatch.setattr(m, "client", SimpleNamespace(workers_started=True))
    monkeypatch.setattr(m, "start_worker", mq.worker_started)
    m.register_settings_hooks()
    sync = await settings_sync.start()
    for _ in range(2):
        mq.worker_started()

    await _change(redis, sync, {"BLOCKED_USER_IDS": str(USER)})
    ignore.assert_awaited_once()
    lanes.assert_not_awaited()

    await _change(redis, sync, {"LLM_CHAT_RESERVED": "2"})
    lanes.assert_awaited_once()

    await _change(redis, sync, {"QUEUE_WORKERS": "5"})
    assert mq.pool_workers() == 5
    ignore.assert_awaited_once()

    # lowered: nothing is started or cancelled, workers leave on their own
    await _change(redis, sync, {"QUEUE_WORKERS": "1"})
    assert mq.pool_workers() == 5 and mq.claim_exit()


def test_no_workers_are_started_before_the_pool(monkeypatch):
    started = MagicMock()
    monkeypatch.setattr(m, "client", SimpleNamespace())
    monkeypatch.setattr(m, "start_worker", started)
    m.top_up_workers()
    started.assert_not_called()


# -------------------------------------------------------------------- loops


async def _ready(monkeypatch, admin_status=None, **attrs):
    """Runs on_ready against stubs; returns the names of the loops it started
    and the voice bridge's start mock."""
    from classes import skill_curator, skill_store, voice_bridge, workflows, workspace_manager

    async def schedule_forever():
        pass

    async def curator_forever(guild_ids):
        pass

    async def interrupt_all(client):
        pass

    async def idle():
        pass

    started = []

    def create_task(coro):
        started.append(coro.__name__)
        coro.close()

    bridge_start = MagicMock(return_value=SimpleNamespace(run_forever=idle))
    client = MagicMock(background_tasks=None, workers_started=True, admin_status=admin_status,
                       **attrs)
    client.loop.create_task = create_task
    monkeypatch.setattr(m, "client", client)
    monkeypatch.setattr(m, "start_metrics_server_from_env", lambda: None)
    monkeypatch.setattr(m, "register_commands", AsyncMock())
    monkeypatch.setattr(m, "schedule_forever", schedule_forever)
    monkeypatch.setattr(m.TextLLMHandler, "check_model_ready", AsyncMock())
    monkeypatch.setattr(workspace_manager, "workspaces", lambda: SimpleNamespace(run_forever=idle))
    monkeypatch.setattr(workflows, "configure", MagicMock())
    monkeypatch.setattr(workflows, "interrupt_all", interrupt_all)
    monkeypatch.setattr(voice_bridge, "start_bridge", bridge_start)
    monkeypatch.setattr(skill_store, "SkillStore", MagicMock())
    monkeypatch.setattr(skill_curator, "Curator",
                        MagicMock(return_value=SimpleNamespace(run_forever=curator_forever)))
    await m.on_ready()
    return started, bridge_start


@pytest.mark.asyncio
@pytest.mark.parametrize("dashboard", [False, True])
async def test_the_loops_start_as_the_dashboard_says(monkeypatch, dashboard):
    monkeypatch.setenv("AUTOMATIONS_ENABLED", "0")
    monkeypatch.setenv("SKILLS_ENABLED", "0")
    if dashboard:
        monkeypatch.setenv("DASHBOARD_ENABLED", "1")
        rs.load({})
    started, _ = await _ready(monkeypatch)
    assert ("schedule_forever" in started) is dashboard
    assert ("curator_forever" in started) is dashboard


@pytest.mark.asyncio
async def test_with_the_dashboard_off_ready_and_server_events_tell_it_nothing(monkeypatch):
    monkeypatch.setattr(m, "text_client", MagicMock(side_effect=AssertionError("Redis while off")))
    status = MagicMock()
    started, _ = await _ready(monkeypatch, admin_status=status)
    assert "run_forever" not in started     # the status and command loops
    assert not status.mock_calls

    monkeypatch.setattr(m, "client", SimpleNamespace(admin_status=None))
    guild = MagicMock()
    await m.on_guild_join(guild)
    await m.on_guild_update(guild, guild)
    await m.on_guild_available(guild)
    await m.on_guild_remove(guild)
    assert not guild.mock_calls


@pytest.mark.asyncio
async def test_every_ready_publishes_the_servers(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ENABLED", "1")
    rs.load({})
    status = SimpleNamespace(publish_guilds=AsyncMock())
    await _ready(monkeypatch, admin_status=status)
    await m.on_ready()     # a reconnect
    assert status.publish_guilds.await_count == 2
    servers = status.publish_guilds.await_args.args[0]
    assert servers() is m.client.guilds


@pytest.mark.asyncio
async def test_server_events_update_the_dashboards_list(monkeypatch):
    status = SimpleNamespace(set_guild=AsyncMock(), remove_guild=AsyncMock())
    monkeypatch.setattr(m, "client", SimpleNamespace(admin_status=status))
    joined, renamed = SimpleNamespace(id=GUILD), SimpleNamespace(id=OTHER_GUILD)
    await m.on_guild_join(joined)
    await m.on_guild_update(joined, renamed)
    await m.on_guild_available(joined)     # Discord had it down when the bot became ready
    await m.on_guild_remove(renamed)
    assert [c.args for c in status.set_guild.await_args_list] == [(joined,), (renamed,), (joined,)]
    status.remove_guild.assert_awaited_once_with(OTHER_GUILD)


@pytest.mark.asyncio
@pytest.mark.parametrize("chart,stored,expected", [("1", "0", True), ("0", "1", False)])
async def test_the_voice_bridge_follows_the_chart_not_the_stored_switch(
        monkeypatch, chart, stored, expected):
    monkeypatch.setenv("VOICE_ENABLED", chart)
    rs.load({"VOICE_ENABLED": stored})
    _, bridge_start = await _ready(monkeypatch)
    assert bridge_start.called is expected


@pytest.mark.asyncio
async def test_a_schedule_tick_does_nothing_while_the_switch_is_off(monkeypatch):
    from classes import automation_runner
    monkeypatch.setattr(automation_runner, "AutomationStore",
                        MagicMock(side_effect=AssertionError("read while off")))
    rs.load({"AUTOMATIONS_ENABLED": "0"})
    await automation_runner.poll_schedules(asyncio.Queue())


@pytest.mark.asyncio
async def test_a_schedule_tick_leaves_a_server_that_is_switched_off_alone(monkeypatch):
    """Global on, one server off: its due schedule is neither read nor run,
    and stays due; another server's is read as before."""
    from types import SimpleNamespace
    from classes import automation_runner
    read = []

    class Store:
        redis = SimpleNamespace(zrem=AsyncMock())

        async def purge_terminal(self):
            pass

        async def due(self):
            return ["111:a", "222:b"]

        async def get(self, guild, ident):
            read.append(guild)

    monkeypatch.setattr(automation_runner, "AutomationStore", Store)
    rs.load({"AUTOMATIONS_ENABLED": "1"}, {111: {"AUTOMATIONS_ENABLED": "0"}})
    await automation_runner.poll_schedules(asyncio.Queue())
    assert read == ["222"]
    Store.redis.zrem.assert_awaited_once()      # only 222's missing row left the due set


def test_a_stored_queue_workers_typo_cannot_start_workers_without_end():
    from classes import settings_registry
    with pytest.raises(settings_registry.Invalid):
        settings_registry.parse("QUEUE_WORKERS", "2000000000")
    assert settings_registry.parse("QUEUE_WORKERS", "100") == 100


@pytest.mark.asyncio
async def test_a_tidy_up_round_skips_a_server_with_skills_off():
    from classes.skill_curator import Curator
    rs.load({"SKILLS_ENABLED": "1"}, {GUILD: {"SKILLS_ENABLED": "0"}})
    store = SimpleNamespace(redis=None, count_live=AsyncMock(return_value=3))
    curator = Curator(store, None, 1)
    curator.curate = AsyncMock()
    await curator.tick([GUILD, OTHER_GUILD])
    curator.curate.assert_awaited_once_with(OTHER_GUILD)
    store.count_live.assert_awaited_once_with(OTHER_GUILD)


# ------------------------------------------------------------ SHOW_THINKING


@pytest.mark.asyncio
async def test_thinking_stored_for_one_server_shows_only_there():
    rs.load({"SHOW_THINKING": "0"}, {GUILD: {"SHOW_THINKING": "1"}})
    shown = {}
    for guild, channel in ((GUILD, 401), (OTHER_GUILD, 402)):
        sends = []
        with rs.use_guild(guild):
            await _run_with_llm(_reasoning_llm("i reasoned about it"), channel, sends)
        shown[guild] = any("i reasoned about it" in s for s in sends)
    assert shown == {GUILD: True, OTHER_GUILD: False}


def test_show_thinking_has_one_parser():
    from classes import automation_runner, message_handler
    assert message_handler.show_thinking is response_filter.show_thinking
    assert automation_runner.show_thinking is response_filter.show_thinking


# ------------------------------------------------------------- interactions


def _user():
    return {"id": str(USER), "username": "someone", "discriminator": "0", "avatar": None}


def _interaction(kind, data, **extra):
    return {"id": "10", "application_id": "20", "type": kind, "token": "t", "version": 1,
            "attachment_size_limit": 1, "guild_id": str(GUILD),
            "member": {"user": _user(), "roles": [], "joined_at": None, "permissions": "0",
                       "deaf": False, "mute": False, "flags": 0},
            "channel": {"id": "60", "type": 0, "name": "general", "position": 0},
            "data": data, **extra}


@pytest.mark.asyncio
async def test_every_interaction_path_of_the_installed_discord_py_sees_the_server():
    """A slash command, its autocomplete, a view's button, a dynamic item and a
    modal: each callback runs for the server, and the gateway's own context
    does not keep it."""
    client = discord.Client(intents=discord.Intents.default())
    await client._async_setup_hook()
    client._connection.user = discord.ClientUser(state=client._connection, data=_user())
    seen = {}
    done = {name: asyncio.Event() for name in ("command", "autocomplete", "button", "dynamic", "modal")}

    async def record(name):
        await asyncio.sleep(0)   # after the parser has returned
        seen[name] = rs.current_guild.get()
        done[name].set()

    tree = discord.app_commands.CommandTree(client)

    async def suggest(interaction, current: str):
        await record("autocomplete")
        return []

    @tree.command(name="ping", description="ping")
    @discord.app_commands.autocomplete(q=suggest)
    async def ping(interaction, q: str = ""):
        await record("command")

    class Button(discord.ui.Button):
        async def callback(self, interaction):
            await record("button")

    view = discord.ui.View(timeout=None)
    view.add_item(Button(custom_id="plain"))
    client.add_view(view)

    class Dynamic(discord.ui.DynamicItem[discord.ui.Button], template=r"dyn:(?P<n>\d+)"):
        @classmethod
        async def from_custom_id(cls, interaction, item, match):
            return cls(discord.ui.Button(custom_id=match.string))

        async def callback(self, interaction):
            await record("dynamic")

    client.add_dynamic_items(Dynamic)

    class Modal(discord.ui.Modal, title="t"):
        async def on_submit(self, interaction):
            await record("modal")

    client._connection._view_store.add_view(Modal(custom_id="modal"))

    parsers = client._connection.parsers
    rs.scope_interactions(parsers)
    rs.scope_interactions(parsers)   # once only
    m.blocklist.gate_interactions(parsers)

    message = {"id": "50", "channel_id": "60", "type": 0, "content": "", "author": _user(),
               "attachments": [], "embeds": [], "mentions": [], "mention_roles": [],
               "mention_everyone": False, "pinned": False, "tts": False,
               "timestamp": "2026-01-01T00:00:00+00:00", "edited_timestamp": None,
               "components": [{"type": 1, "components": [
                   {"type": 2, "style": 2, "custom_id": "dyn:1", "label": "x"}]}]}
    payloads = [
        _interaction(2, {"id": "30", "name": "ping", "type": 1}),
        _interaction(4, {"id": "30", "name": "ping", "type": 1,
                         "options": [{"name": "q", "type": 3, "value": "a", "focused": True}]}),
        _interaction(3, {"custom_id": "plain", "component_type": 2}),
        _interaction(3, {"custom_id": "dyn:1", "component_type": 2}, message=message),
        _interaction(5, {"custom_id": "modal", "components": []}),
    ]
    for payload in payloads:
        parsers["INTERACTION_CREATE"](payload)
        assert rs.current_guild.get() is None
    await asyncio.wait_for(asyncio.gather(*(event.wait() for event in done.values())), 10)
    assert seen == dict.fromkeys(done, GUILD)


def test_scoped_interactions_without_a_server_and_after_an_error():
    seen = []

    def parser(data):
        seen.append(rs.current_guild.get())
        if data.get("fail"):
            raise KeyError("boom")

    parsers = {"INTERACTION_CREATE": parser}
    rs.scope_interactions(parsers)
    with rs.use_guild(OTHER_GUILD):
        parsers["INTERACTION_CREATE"]({"type": 1})
        with pytest.raises(KeyError):
            parsers["INTERACTION_CREATE"]({"guild_id": str(GUILD), "fail": True})
        assert rs.current_guild.get() == OTHER_GUILD
    assert seen == [None, GUILD]


# ------------------------------------------------------------- slash commands


@pytest.mark.asyncio
async def test_the_commands_are_registered_once(monkeypatch):
    await _ready(monkeypatch, command_sync=None)
    m.register_commands.assert_awaited_once()
    await _ready(monkeypatch, command_sync=MagicMock())    # the gateway came back
    m.register_commands.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_request_button_works_after_a_restart(monkeypatch):
    monkeypatch.setenv("AUTOMATIONS_ENABLED", "0")
    monkeypatch.setenv("SKILLS_ENABLED", "0")
    await _ready(monkeypatch)
    added = [c.args[0] for c in m.client.add_dynamic_items.call_args_list]
    assert m.feature_commands.RequestButton in added


@pytest.mark.asyncio
async def test_a_changed_feature_switch_asks_for_a_command_sync(monkeypatch, redis):
    command_sync = MagicMock()
    monkeypatch.setattr(m, "client", SimpleNamespace(command_sync=command_sync))
    m.register_settings_hooks()
    sync = await settings_sync.start()
    await _change(redis, sync, {"SKILLS_ENABLED": "0"})
    command_sync.request.assert_called_once()


@pytest.mark.asyncio
async def test_shutting_down_cancels_a_waiting_command_sync(quiet_shutdown):
    bot = _bot()
    task = asyncio.get_running_loop().create_task(asyncio.sleep(60))
    bot.command_sync = SimpleNamespace(task=task)
    await bot._shut_down()
    assert task.cancelled()
