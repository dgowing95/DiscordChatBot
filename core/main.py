import logging
import discord
import os
import asyncio
import contextvars
import random
import signal
import time
import aiohttp
import sys
from classes.message_handler import MessageHandler, close_http_session
from classes.text_llm_handler import TextLLMHandler
from classes.llm_roles import PERSONA, role_config, role_warnings
from classes.config_manager import configManager
from classes.image_generation import (
    GENERATED_IMAGE_FILENAME,
    ImageBlocked,
    create_image,
    image_generation_enabled,
)
from classes import attachment_cache, blocklist, brain_inbox, help_catalog, thread_inbox, settings_check, whats_new
from classes import runtime_settings, settings_registry, settings_sync
from classes import admin_commands, admin_protocol, admin_status, brain_runs, usage_counters, workspace_lifecycle
from classes import workflow_policy, workflows
from classes import card, card_kit as K, tool_cards
from classes import feature_commands, feature_requests
from classes.command_sync import CommandGroup, CommandSync
from classes.redis_client import text_client
from classes import automation_runner, skill_format, voice_gate
from classes.polls import remember_poll
from classes.workflows import WorkflowDone, defer_done as workflows_defer_done, reply_done as workflows_reply_done
from classes.automation_policy import settings as automation_settings
from classes.voice_policy import settings as voice_settings
from classes import message_queue as queue_policy
from classes.message_queue import (
    get_channel_lock, make_message_queue, mark_enqueued, mark_unprompted, pop_enqueued, queue_workers,
)
from classes.metrics import (
    inc_messages_processed,
    inc_messages_received,
    inc_queue_drop,
    inc_workflow_thread_message,
    observe_queue_wait,
    set_queue_workers,
    observe_reply_latency,
    set_attachment_cache_bytes,
    set_message_queue_size,
    start_metrics_server_from_env,
)

logger = logging.getLogger(__name__)

# The only logging setup in the app; every module just uses
# logging.getLogger(__name__). LOG_LEVEL tunes it without a code change - these
# were all bare print() calls before, so there was no level to tune.
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
# CONTENT_GUARD_DEBUG=1 (default off) means the guard's per-request detail is
# wanted, which is DEBUG on its own logger rather than on the root.
if os.environ.get("CONTENT_GUARD_DEBUG", "").strip().lower() in ("1", "true", "yes", "on"):
    logging.getLogger("classes.content_guard").setLevel(logging.DEBUG)
# VOICE_DEBUG=1 logs what is heard and said in voice calls (every transcript,
# so off by default); the voice sidecar reads the same switch.
if os.environ.get("VOICE_DEBUG", "").strip().lower() in ("1", "true", "yes", "on"):
    logging.getLogger("classes.voice_session").setLevel(logging.DEBUG)


intents = discord.Intents.default()
intents.message_content = True



class Bot(discord.Client):
    # What the dashboard is told, set only while it is on.
    admin_status = None
    # The daily usage counters (classes/usage_counters.py), likewise.
    usage = None
    # The one command tree and what keeps it in step with the feature
    # switches (classes/command_sync.py); set by register_commands.
    command_sync = None

    async def setup_hook(self):
        install_sigterm_handler(self, asyncio.get_running_loop())
        if runtime_settings.dashboard_enabled():
            # Before the gate below and the gateway: the block list and the
            # limits must be the stored ones from the first event on.
            await self._load_stored_settings()
            # Installed before the gate, so the gate is the outer wrapper and
            # a blocked user is dropped before anything else happens.
            runtime_settings.scope_interactions(self._connection.parsers)
        # A blocked user's slash commands, buttons and modals are dropped
        # before discord.py sees them (classes/blocklist.py).
        blocklist.gate_interactions(self._connection.parsers)

    async def _load_stored_settings(self):
        """The dashboard's settings (classes/settings_sync.py): the first
        load, then the task that keeps them current. Raises StartupFailed,
        which ends the process (see __main__)."""
        global message_queue
        register_settings_hooks()
        sync = await settings_sync.start()
        # The queue was built at import, before there was a stored
        # QUEUE_MAX_SIZE to size it with; nothing has been put on it yet.
        message_queue = make_message_queue()
        # Not in background_tasks: on_ready starts its loops only while that
        # list is empty.
        self.settings_task = asyncio.get_running_loop().create_task(sync.run_forever())
        self._start_admin_tasks()

    def _start_admin_tasks(self):
        """What core tells the dashboard and does for it (classes/admin_status.py,
        classes/admin_commands.py). Started here, once per process, and not in
        on_ready: the state is shown while the gateway is still connecting, and
        "commands since core started" means since now. The servers' names need
        the gateway, so on_ready publishes those."""
        redis = text_client()
        instance = workspace_lifecycle.instance(os.environ)
        self.admin_status = admin_status.AdminStatus(
            redis, instance,
            queue=_queue_status, brain=_brain_status, guild_count=lambda: len(self.guilds))
        commands = admin_commands.CommandReader(redis, instance)
        commands.register("user.lookup", lookup_user)
        commands.register("brain.cancel", cancel_brain_call)
        commands.register("workflow.cancel", cancel_workflow)
        commands.register("workspace.reset", reset_workspace)
        from classes.workspace_manager import workspaces
        self.admin_workspaces = shown = admin_status.WorkspacePublisher(
            redis, instance, states=lambda: workspaces().states())
        self.admin_runs = runs = admin_status.RunPublisher(redis, instance, workflows=workflows.running)
        brain_runs.on_change(runs.changed)
        status = self.admin_status
        self.usage = usage = usage_counters.start(redis)
        loop = asyncio.get_running_loop()
        # Not in background_tasks either, for the same reason as above.
        self.admin_tasks = [loop.create_task(status.run_forever()),
                            loop.create_task(commands.run_forever()),
                            loop.create_task(runs.run_forever()),
                            loop.create_task(shown.run_forever()),
                            loop.create_task(usage.run_forever())]

    async def close(self):
        # super().close() always runs: if our own shutdown raised, the gateway
        # would stay open and client.run() would never return.
        try:
            await self._shut_down()
        finally:
            await super().close()

    async def _shut_down(self):
        self.stopping = True
        deadline = asyncio.get_running_loop().time() + TASK_STOP_SECONDS
        tasks = list(getattr(self, "background_tasks", []))
        if getattr(self, "settings_task", None):
            tasks.append(self.settings_task)
        tasks += getattr(self, "admin_tasks", [])
        if self.command_sync is not None and self.command_sync.task is not None:
            tasks.append(self.command_sync.task)
        for task in tasks:
            task.cancel()
        if tasks:
            # Bounded: no loop may keep the workspaces from being saved.
            done, running = await asyncio.wait(tasks, timeout=TASK_STOP_SECONDS)
            for task in done:
                if not task.cancelled():
                    task.exception()   # retrieved, as gather did
            for task in running:
                logger.error(f"Shutdown: {task.get_coro().__qualname__} did not stop within "
                             f"{TASK_STOP_SECONDS:g}s; going on without it")
        if getattr(self, "admin_runs", None) is not None:
            await self.admin_runs.clear()
        if getattr(self, "admin_workspaces", None) is not None:
            await self.admin_workspaces.clear()
        while not message_queue.empty():
            item = message_queue.get_nowait()
            if isinstance(item, WorkflowDone):
                logger.info("Shutting down with a workflow's completion reply still queued")
            if isinstance(item, automation_runner.AutomationJob) and item.renewal_task:
                item.renewal_task.cancel()
            message_queue.task_done()
        # The image-download session is shared by every prompt build, so it
        # outlives them all and is closed here, once.
        await close_http_session()
        from classes.voice_bridge import get_bridge
        if get_bridge() is not None:
            await get_bridge().close()
        # Changed workspaces are snapshotted; their containers keep running
        # for the next process to re-attach to.
        # Running workflows are cancelled but left live, so the next start
        # marks them interrupted and tells their threads.
        from classes import workflows
        left = deadline - asyncio.get_running_loop().time()
        await workflows.shutdown(max(WORKFLOW_STOP_MIN_SECONDS, left))
        # The last counts, once nothing is left to call a model.
        if self.usage is not None:
            await self.usage.close()
        from classes.workspace_manager import workspaces
        closing = [workspaces().shutdown()]
        # A reset the dashboard asked for is not cut off half-way if it can
        # end. Beside the saves, so it takes nothing from their time.
        if _resets:
            closing.append(asyncio.wait(list(_resets), timeout=RESET_SHUTDOWN_SECONDS))
        await asyncio.gather(*closing)


def install_sigterm_handler(bot, loop) -> bool:
    """Run bot.close() on SIGTERM, once.

    docker stop and Kubernetes stop core with SIGTERM, which Python's default
    handling turns into an immediate exit, so close() never ran: the server
    workspaces were not snapshotted at shutdown (their containers survive,
    so nothing was lost, but the snapshot was older than it had to be).
    discord.py only handles Ctrl+C. Returns False where the loop has no
    signal support (Windows)."""
    closing = []

    async def _close():
        try:
            await bot.close()
        except Exception:
            logger.exception("SIGTERM: closing the bot failed")

    def _on_sigterm():
        if not closing:
            logger.info("SIGTERM: closing")
            closing.append(asyncio.ensure_future(_close()))

    try:
        loop.add_signal_handler(signal.SIGTERM, _on_sigterm)
    except (NotImplementedError, RuntimeError):
        return False
    return True


client = Bot(intents=intents)
config = configManager()

# Bounded queue shared by the worker pool. Sizing (QUEUE_WORKERS /
# QUEUE_MAX_SIZE), the per-channel locks and the concurrency model live in
# classes/message_queue.py (pure, unit-tested in core/tests/).
message_queue = make_message_queue()

# How often the LLM server's per-slot context is re-read, so a restart or a
# changed --ctx-size/--parallel reaches the history token budget and the gauge.
SLOT_CONTEXT_REFRESH_SECONDS = 300


# Hook tasks still running, so none is garbage-collected half way.
_hook_tasks: set = set()


def _in_background(run):
    """An on-change hook that does `await run()` in a task of its own, so a
    slow LLM server or voice sidecar never holds up the settings loop or the
    hooks after it (settings_sync gives a hook it awaits 30 seconds)."""
    async def _logged():
        try:
            await run()
        except Exception:
            logger.exception("A settings hook failed")

    def hook():
        task = asyncio.get_running_loop().create_task(_logged())
        _hook_tasks.add(task)
        task.add_done_callback(_hook_tasks.discard)

    return hook


async def refresh_voice_ignore_lists():
    from classes import voice_session
    await voice_session.refresh_ignore_lists()


async def resize_lanes():
    await TextLLMHandler.refresh_slot_context()


def top_up_workers():
    """A raised QUEUE_WORKERS starts the missing workers now. A lowered one
    needs nothing: a worker above the number exits when it comes back for its
    next item. Before on_ready there is no pool to top up."""
    if not getattr(client, "workers_started", False):
        return
    while queue_policy.pool_workers() < queue_policy.target_workers():
        start_worker()


async def sync_commands():
    """A feature switch changed: its slash commands may have to appear or go.
    Nothing to do before register_commands, which reads the switches itself."""
    if client.command_sync is not None:
        client.command_sync.request()


def register_settings_hooks() -> None:
    """What a changed setting needs beyond its new value (settings_registry's
    HOOK_* names)."""
    settings_sync.on_change(settings_registry.HOOK_BLOCKLIST, _in_background(refresh_voice_ignore_lists))
    settings_sync.on_change(settings_registry.HOOK_LANES, _in_background(resize_lanes))
    settings_sync.on_change(settings_registry.HOOK_QUEUE_WORKERS, top_up_workers)
    settings_sync.on_change(settings_registry.HOOK_COMMANDS, sync_commands)


def _queue_status() -> dict:
    # Read through the module name: the queue is built again after the first
    # load of the stored settings.
    return {"waiting": message_queue.qsize(), "size": message_queue.maxsize,
            "workers": queue_policy.pool_workers()}


def _brain_status() -> dict:
    from classes import brain
    slots = brain._brain_slots()
    return {"in_use": slots.in_use, "limit": slots.limit}


async def lookup_user(args: dict, by: str) -> str:
    """The dashboard's `user.lookup`: a name for an id on its block list page."""
    user_id = int(args["user_id"])
    try:
        user = client.get_user(user_id) or await client.fetch_user(user_id)
    except discord.NotFound:
        return admin_protocol.result(False, "No such user")
    name = user.global_name or user.name
    await client.admin_status.set_user(args["user_id"], name)
    return admin_protocol.result(True, name, {"id": args["user_id"], "name": name})


_CANCELLED = {
    brain_runs.STOPPED: "Stopped",
    brain_runs.ALREADY_POSTING: "It is already posting its files, so it was left to finish",
    brain_runs.FINISHED: "It had already finished",
    brain_runs.HANDED_OVER: ("It had already handed the job to a workflow, which has its own "
                             "row to cancel"),
}


def _cancel_result(outcome: str) -> str:
    return admin_protocol.result(True, _CANCELLED[outcome], {"outcome": outcome})


async def cancel_brain_call(args: dict, by: str) -> str:
    """The dashboard's `brain.cancel`. It only asks: the call ends itself."""
    return _cancel_result(brain_runs.cancel(args["run"]))


async def cancel_workflow(args: dict, by: str) -> str:
    """The dashboard's `workflow.cancel`, for a workflow of this process."""
    wf = workflows.get(args["run"])
    if wf is None or wf.state in workflow_policy.END_STATES:
        return _cancel_result(brain_runs.FINISHED)
    workflows.request_cancel(wf, "an admin stopped it")
    return _cancel_result(brain_runs.STOPPED)


# How long the dashboard's `workspace.reset` is waited for before it is answered
# "started": under the command's own limit, which would cancel the reset.
RESET_ANSWER_SECONDS = 5.0
RESET_SHUTDOWN_SECONDS = 10.0
# The longest shutdown waits for its cancelled loops and then for the cancelled
# workflows, together (a workflow gets its minimum even when the loops used it
# all). It comes out of the 30 s the pod's grace period has beyond the
# workspace saves (templates/core.yaml).
TASK_STOP_SECONDS = 10.0
WORKFLOW_STOP_MIN_SECONDS = 3.0
_resets: set = set()   # the running ones, so none is garbage-collected

_RESET = {
    "now": "The workspace was reset",
    "later": "The workspace is in use, so it resets as soon as it is free",
    "started": "The reset has started and is still running",
    "unknown server": "The bot is not in that server",
    "starting": "The bot is still starting",
}


def _reset_result(outcome: str) -> str:
    refused = outcome in ("unknown server", "starting")
    return admin_protocol.result(not refused, _RESET[outcome], {"outcome": outcome})


def _reset_done(task, guild_id: int) -> None:
    _resets.discard(task)
    if task.cancelled():
        logger.warning(f"The workspace reset of server {guild_id} was cut off before it finished, "
                       "so its files may come back")
    elif task.exception() is not None:
        logger.error(f"The workspace reset of server {guild_id} from the dashboard failed",
                     exc_info=task.exception())


async def reset_workspace(args: dict, by: str) -> str:
    """The dashboard's `workspace.reset`: the same reset as /workspace reset,
    in a task of its own, since removing a container can take longer than a
    command may and a reset cut off half-way would leave its files behind."""
    from classes.workspace_manager import workspaces
    guild_id = int(args["guild"])
    # Before the gateway is ready no server is known yet.
    if not client.is_ready():
        return _reset_result("starting")
    if client.get_guild(guild_id) is None:
        return _reset_result("unknown server")
    with runtime_settings.use_guild(guild_id):
        task = asyncio.create_task(workspaces().reset(guild_id))
    _resets.add(task)
    task.add_done_callback(lambda done: _reset_done(done, guild_id))
    done, _ = await asyncio.wait({task}, timeout=RESET_ANSWER_SECONDS)
    return _reset_result(task.result() if done else "started")


async def refresh_slot_context_forever():
    while True:
        await TextLLMHandler.refresh_slot_context()
        await asyncio.sleep(SLOT_CONTEXT_REFRESH_SECONDS)


def make_command_tree():
    """The slash command tree. Every command is server-only by default
    (allowed_contexts): the bot works only in servers and never answers
    direct messages, so a command must never be offered in one."""
    return discord.app_commands.CommandTree(
        client=client, fallback_to_global=True,
        allowed_contexts=discord.app_commands.AppCommandContext(
            guild=True, dm_channel=False, private_channel=False))


def _add_automation_commands(tree):
    from classes.automation_commands import register_automation_commands
    register_automation_commands(tree)


def _add_voice_commands(tree):
    from classes.voice_commands import register_voice_commands
    register_voice_commands(tree, client)


def _add_skill_commands(tree):
    from classes.skill_commands import register_skill_commands
    register_skill_commands(tree)


def _add_task_commands(tree):
    from classes.task_commands import register_task_commands
    register_task_commands(tree, client)


def _add_image_command(command_tree):
    @command_tree.command(name="generate_image", description="Generate an image from a text prompt using the image service")
    async def generate_image_cmd(ctx, prompt: str):
        # Its prompt rewrite and image check use the LLM, which is the
        # call's while the bot is in voice here.
        if voice_gate.active(ctx.guild_id):
            await card.reply(ctx, K.heads_up(VOICE_BUSY_LABEL, VOICE_BUSY_REPLY))
            return
        # Image generation is slow (queue + GPU): defer first (spinner) so
        # the command doesn't time out, then respond to the deferred
        # interaction via the webhook. ctx is a raw discord.Interaction
        # (the bot is a discord.Client), so: ctx.response.defer() to defer
        # and ctx.edit_original_response() to answer it later — NOT
        # ctx.response.edit_message(), which raises InteractionResponded.
        await ctx.response.defer()
        logger.info(f"Slash command: generating image for prompt: {prompt}")
        # Raw user text, never seen by the agent: this path is the reason
        # the SDXL prompt rules live in image_prompt.py rather than in the
        # generate_image tool's docstring, which only the agent reads.
        # The typed prompt is both the description and the request the
        # result is checked against.
        try:
            result = await create_image(prompt, prompt)
        except ImageBlocked:
            await card.answer_deferred(ctx, K.error(
                "That prompt was blocked by the safety check.", "🚫 Couldn't make the image"))
            return
        except Exception as e:
            logger.warning(f"Image generation failed: {e}")
            await card.answer_deferred(ctx, K.error(
                "The image service may be down or busy. Try again in a minute.",
                "❌ Couldn't make the image"))
            return
        # The picture in its card, uploaded under the name the next edit
        # finds; a long prompt (its footer) goes on in a follow-up.
        await card.answer_deferred(
            ctx, tool_cards.image_card(prompt, filename=GENERATED_IMAGE_FILENAME),
            files={GENERATED_IMAGE_FILENAME: result.png})


# What puts each feature's commands on the tree (feature_requests.FEATURES).
_FEATURE_COMMANDS = {
    "automations": _add_automation_commands,
    "voice": _add_voice_commands,
    "skills": _add_skill_commands,
    "workflows": _add_task_commands,
    "image": _add_image_command,
}


def _voice_installed() -> bool:
    # What the chart installed (the real environment), not the stored switch.
    return voice_settings(os.environ)["enabled"]


def _on_in_some_server(key: str) -> bool:
    # Only servers the bot is in: an override left behind by one it has left
    # must not keep the commands listed everywhere.
    return feature_requests.on_anywhere(key, {guild.id for guild in client.guilds})


def _command_groups() -> list:
    groups = []
    for key, add in _FEATURE_COMMANDS.items():
        feature = feature_requests.FEATURES[key]
        if key == "voice":
            # Never taken off by the stored switch: a call may be running when
            # voice is switched off, and /voice leave has to end it.
            # refusal_check refuses the rest of the group meanwhile.
            wanted = _voice_installed
        else:
            wanted = lambda key=key: _on_in_some_server(key)
        groups.append(CommandGroup(feature.commands, wanted, add))
    return groups


async def register_commands():
    logger.info("Registering commands")
    command_tree = make_command_tree()
    from classes.workspace_commands import register_workspace_commands
    register_workspace_commands(command_tree)
    if runtime_settings.dashboard_enabled():
        # Per-server switches and requests for them exist only then.
        command_tree.interaction_check = feature_commands.refusal_check
        feature_commands.register_feature_commands(command_tree)

    @command_tree.command(name="system", description="Change the behaviour/personality of the bot")
    async def change_system(ctx, system: str):
        await config.update_setting("system", system, ctx.guild.id)
        await card.reply(ctx, K.done("🎭 Personality updated", K.quote(system),
                                     footer="See it any time with /get_system"), ephemeral=False)

    @command_tree.command(name="get_system", description="See the existing behaviour/personality of the bot")
    async def get_system(ctx):
        system = await config.get_setting("system", ctx.guild.id)
        await card.reply(ctx, K.info("🎭 Current personality", K.quote(system or "(none set)"),
                                     footer="Change it with /system"), ephemeral=False)

    @command_tree.command(name="temperature", description="Change the randomness of responses, max of 2.0 is max random")
    async def change_temperature(ctx, temperature: float):
        await config.update_setting("temperature", temperature, ctx.guild.id)
        await card.reply(ctx, K.done("⚙️ Setting changed", f"**Temperature** is now **{temperature}**",
                                     footer="0 is predictable, 2 is very random"), ephemeral=False)

    @command_tree.command(name="chance", description="Change the chance (0-50%) that the bot replies without being mentioned, default 5%")
    async def change_chance(ctx, chance: discord.app_commands.Range[int, 0, 50]):
        await config.update_setting("response_chance", chance, ctx.guild.id)
        await card.reply(ctx, K.done("⚙️ Setting changed", f"**Reply chance** is now **{chance}%**",
                                     footer="How often I join in without being mentioned"),
                         ephemeral=False)

    @command_tree.command(name="get_chance", description="See the current chance that the bot replies without being mentioned")
    async def get_chance(ctx):
        chance = await config.get_setting("response_chance", ctx.guild.id) or 5
        await card.reply(ctx, K.info("⚙️ Reply chance", f"**{chance}%**",
                                     footer="How often I join in without being mentioned · "
                                            "change it with /chance"), ephemeral=False)
    
    # Ephemeral, so neither reply ever lands in channel.history (and so in a
    # prompt), and nobody else's channel fills up with a help listing.
    @command_tree.command(name="help", description="See everything the bot can do")
    async def help_cmd(ctx):
        avatar = getattr(getattr(client.user, "display_avatar", None), "url", None)
        await card.reply(ctx, help_catalog.help_card(image_generation_enabled(), avatar))

    @command_tree.command(name="whats_new", description="See the new features in the current version")
    async def whats_new_cmd(ctx):
        version = whats_new.app_version()
        notes = whats_new.load_notes() if version else []
        if notes:
            await card.reply(ctx, whats_new.notes_card(version, notes))
        elif version:
            await card.reply(ctx, K.info(f"✨ What's new · {version}", "No new features in this version.",
                                         footer="/help shows everything I can do"))
        else:
            await card.reply(ctx, K.info("✨ What's new", "I don't know which version I'm running (a "
                                                         "development build), so there are no release notes.",
                                         footer="/help shows everything I can do"))

    client.command_sync = CommandSync(command_tree, _command_groups())
    synced_commands = await client.command_sync.sync()
    for synced_command in synced_commands:
        logger.info(f"Command '{synced_command.name}' synced")

async def _commands_on_ready() -> None:
    """Once per process: a client has one command tree, and a later on_ready is
    only the gateway coming back. That is also when a first sync that failed
    (Discord down at startup) is tried again: request() does nothing when
    Discord already has the commands."""
    if client.command_sync is None:
        await register_commands()
    else:
        client.command_sync.request()


@client.event
async def on_ready():
    logger.info(f'Logged in as {client.user}')
    # Prometheus /metrics endpoint (METRICS_PORT; empty/0 disables).
    start_metrics_server_from_env()
    # Every role's server (llama.cpp /props): its slots size its lanes, and
    # the persona's per-slot context is what the history token budget is
    # measured against; the same read publishes each total context gauge.
    if not getattr(client, "background_tasks", None):
        client.background_tasks = [client.loop.create_task(refresh_slot_context_forever())]
        # The server workspaces' timed snapshots, idle stops and reaper
        # (classes/workspace_manager.py); the first tick also reaps what an
        # earlier process left behind.
        from classes.workspace_manager import workspaces
        client.background_tasks.append(client.loop.create_task(workspaces().run_forever()))
        # With the dashboard on a switch can change while running, so both
        # loops always start and each tick checks its switch.
        dashboard = runtime_settings.dashboard_enabled()
        if dashboard or automation_settings()["enabled"]:
            client.background_tasks.append(client.loop.create_task(schedule_forever()))
        if dashboard or skill_format.enabled():
            # The daily skills tidy-up (classes/skill_curator.py), which also
            # keeps the live-skills gauge; it checks SKILLS_CURATOR_ENABLED.
            from classes.skill_curator import Curator
            from classes.skill_store import SkillStore
            curator = Curator(SkillStore(), client.get_channel, client.user.id)
            client.background_tasks.append(client.loop.create_task(
                curator.run_forever(lambda: [guild.id for guild in client.guilds])))
        # Tier 3 workflows: the completion reply rides the queue, the plan's
        # buttons work across restarts, and any workflow a previous process
        # left running is marked interrupted (classes/workflows.py).
        from classes import workflow_views, workflows
        workflows.configure(queue=message_queue, client=client)
        client.add_dynamic_items(workflow_views.WorkflowButton)
        # The Restore button on a deleted or retired skill's card.
        from classes.skill_tools import RestoreButton
        client.add_dynamic_items(RestoreButton)
        # The Leave button on a voice call's card.
        from classes.voice_commands import LeaveButton
        client.add_dynamic_items(LeaveButton)
        # The Request button on the /features card.
        client.add_dynamic_items(feature_commands.RequestButton)
        client.background_tasks.append(client.loop.create_task(workflows.interrupt_all(client)))
        # What the chart installed (the real environment), not the stored
        # switch: a switch that is off now may be turned on later.
        voice = voice_settings(os.environ)
        if voice["enabled"]:
            from classes.voice_bridge import start_bridge
            bridge = start_bridge(voice["bridge_url"], client, voice["bridge_token"])
            client.background_tasks.append(client.loop.create_task(bridge.run_forever()))
    # Start the worker pool immediately so the bot still consumes messages
    # even if the model check or command sync fails (e.g. server not up yet
    # after a power cycle).
    count = queue_workers()
    logger.info(f"Starting {count} queue worker(s)")
    if not getattr(client, "workers_started", False):
        client.workers_started = True
        queue_policy.set_spawner(start_worker)
        for _ in range(count):
            start_worker()
    # Every time, not only the first: servers may have changed while the
    # gateway was away.
    if runtime_settings.dashboard_enabled() and client.admin_status is not None:
        await client.admin_status.publish_guilds(lambda: client.guilds)
    try:
        # Same accessor the bot itself uses, so the readiness check verifies
        # the model that is actually requested.
        model = role_config(PERSONA).model
        await TextLLMHandler.check_model_ready(model)
    except Exception as e:
        logger.warning(f"Failed to check model: {e}")
        return
    await _commands_on_ready()
    


async def _servers_changed() -> None:
    """A server's own switches count only while the bot is in it, so joining or
    leaving one can add or remove commands. Only with the dashboard on: without
    it no server has switches of its own."""
    if runtime_settings.dashboard_enabled():
        await sync_commands()


# The servers' names for the dashboard. Nothing to do while it is off
# (client.admin_status is only set when it is on).
@client.event
async def on_guild_join(guild):
    if client.admin_status is not None:
        await client.admin_status.set_guild(guild)
    await _servers_changed()


@client.event
async def on_guild_available(guild):
    # A server Discord had down when the bot became ready is in the
    # dashboard's list only from here. The commands are looked at again, as for
    # a join (nothing is synced when they have not changed).
    if client.admin_status is not None:
        await client.admin_status.set_guild(guild)
    await _servers_changed()


@client.event
async def on_guild_remove(guild):
    if client.admin_status is not None:
        await client.admin_status.remove_guild(guild.id)
    await _servers_changed()


@client.event
async def on_guild_update(before, after):
    if client.admin_status is not None:
        await client.admin_status.set_guild(after)


# Channel names, so a schedule on the dashboard can say where it posts.
@client.event
async def on_guild_channel_create(channel):
    if client.admin_status is not None:
        await client.admin_status.set_channels(channel.guild)


@client.event
async def on_guild_channel_delete(channel):
    if client.admin_status is not None:
        await client.admin_status.set_channels(channel.guild)


@client.event
async def on_guild_channel_update(before, after):
    if client.admin_status is not None and before.name != after.name:
        await client.admin_status.set_channels(after.guild)


def invalidate_attachments(channel_id, message_ids, deleted):
    """Drop cached images of deleted/edited messages, so a deleted image
    is neither kept in memory nor sent to the model again."""
    cache = attachment_cache.cache()
    for message_id in message_ids:
        cache.invalidate_message(channel_id, message_id, deleted=deleted)
    set_attachment_cache_bytes(cache.bytes)


# Raw events: they fire for messages outside discord.py's message cache too.
@client.event
async def on_raw_message_delete(payload):
    invalidate_attachments(payload.channel_id, [payload.message_id], deleted=True)


@client.event
async def on_raw_bulk_message_delete(payload):
    invalidate_attachments(payload.channel_id, payload.message_ids, deleted=True)


@client.event
async def on_raw_message_edit(payload):
    # An edit can remove an attachment; a message that is still there is
    # simply cached again on its next build.
    invalidate_attachments(payload.channel_id, [payload.message_id], deleted=False)


@client.event
async def on_message(message):
    # A blocked user gets nothing at all, so this comes before anything
    # that could react, reply or record (classes/blocklist.py).
    if blocklist.author_blocked(message):
        return
    with runtime_settings.use_guild(message.guild.id if message.guild else None):
        await _receive_message(message)


async def _receive_message(message):
    # Every poll, the bot's own included, is recorded so check_polls can
    # find it after it scrolls out of the history window (no-op otherwise).
    await remember_poll(message)
    # A workflow running in this thread takes its messages (changes to the
    # plan, "stop", answers) instead of the persona (classes/workflows.py).
    if (message.author != client.user and not message.author.bot
            and thread_inbox.is_run_active(message.channel.id)):
        await route_to_workflow(message)
        return
    # A Discord Reply to the brain's open question (ask_user) by the person
    # it asked is the answer, not a new request. Any other message is
    # handled as usual (classes/brain_inbox.py). Before the voice gate, so a
    # reply in a call's thread counts too.
    if message.author != client.user and _answers_brain_question(message):
        await answer_brain_question(message)
        return
    if await voice_dev_inject(message) or await workflow_dev_inject(message):
        return
    # In a voice call in this guild: no text replies, rules or queueing
    # (classes/voice_gate.py).
    if message.guild is not None and voice_gate.active(message.guild.id):
        await voice_busy_notice(message)
        return
    if await automation_runner.match_message(message, message_queue):
        set_message_queue_size(message_queue.qsize())
        return

    # The reply filter runs at receive time so only messages the bot will
    # actually handle ever enter the queue. "Received" = passed this filter
    # and was enqueued (mentioned or random-chance hit); discarded and
    # queue-full messages are not counted.
    if not await should_handle_message(message):
        return
    guild_id = message.guild.id if message.guild else 0

    # Backpressure: the queue is bounded (QUEUE_MAX_SIZE). When it's full the
    # bot is behind (e.g. a 10-minute brain job) — dropping beats answering
    # stale messages against stale history. Mentioned messages get a short
    # busy reply so they aren't silently ignored; random-chance messages
    # drop quietly.
    if message_queue.full():
        logger.warning(f"Message queue full ({message_queue.maxsize}); dropping message {message.id}")
        inc_queue_drop(guild_id)
        if client.user in message.mentions:
            try:
                await card.send_card(message.channel, K.heads_up(
                    "⏳ Busy", "I'm still working through my queue. Try me again in a moment."),
                    reference=message, mention_author=True)
            except Exception as e:
                logger.warning(f"Could not send busy reply to {message.id}: {e}")
        return

    inc_messages_received(guild_id)
    usage_counters.count("messages")
    mark_enqueued(message.id)
    if client.user not in message.mentions:
        mark_unprompted(message.id)
    await message_queue.put(message)
    set_message_queue_size(message_queue.qsize())


def _answers_brain_question(message) -> bool:
    """A Reply (not a forward, which also points at the message) in the
    question's own channel, by the person it asked."""
    reference = getattr(message, "reference", None)
    question_id = getattr(reference, "message_id", None)
    return (question_id is not None and message.guild is not None
            and getattr(reference, "type", None) != discord.MessageReferenceType.forward
            and getattr(reference, "channel_id", None) == message.channel.id
            and brain_inbox.requester(question_id) == message.author.id)


async def answer_brain_question(message) -> None:
    """Hands the reply to the waiting brain call and reacts ✅; a reply
    with no text gets a short note and the question stays open."""
    outcome = brain_inbox.deliver(message.reference.message_id, message.author.id, message.content)
    try:
        if outcome == brain_inbox.ACCEPTED:
            await message.add_reaction("✅")
        elif outcome == brain_inbox.EMPTY:
            await card.send_card(message.channel, K.heads_up(
                "✏️ Answer in words", "I need your answer as text, please."),
                reference=message, mention_author=False)
    except Exception as e:
        logger.warning(f"Could not acknowledge an answer to the brain: {e}")


# What a person sees for each delivery result (thread_inbox.deliver).
# A reaction is the receipt; the replies explain every case where the run
# will NOT act on the message, so nobody mistakes 🚫 for "seen".
_WORKFLOW_REACTIONS = {
    thread_inbox.ACCEPTED: "📨",
}
_WORKFLOW_REPLIES = {
    thread_inbox.EMPTY: (
        "🚫 The running workflow can only read text — send that as a text message."),
    thread_inbox.ATTACHMENT_ONLY: (
        "🚫 The running workflow can't open attachments — paste the relevant part "
        "as text instead."),
    thread_inbox.TOO_LONG: (
        f"🚫 That's too long to pass to the running workflow (max "
        f"{thread_inbox.MAX_MESSAGE_CHARS} characters) — shorten it or split it up."),
    thread_inbox.FULL: (
        "🚫 The workflow has too many unanswered messages right now — give it a "
        "moment to catch up, then send that again."),
}


async def route_to_workflow(message) -> None:
    """Delivers one thread message to the workflow claimed there and
    acknowledges it accurately: 📨 means the run WILL see it, and says
    nothing about whether it has been applied — the workflow's manager
    answers it between steps."""
    from classes.workflow_policy import is_stop_word
    reference = getattr(message, "reference", None)
    outcome = thread_inbox.deliver(
        message.channel.id, message.id,
        message.author.id, message.author.display_name, message.content,
        reply_to=getattr(reference, "message_id", None),
        has_attachments=bool(getattr(message, "attachments", None)),
        stop_word=is_stop_word(message.content or ""),
    )
    inc_workflow_thread_message(outcome)
    if outcome == thread_inbox.DUPLICATE:
        return
    try:
        await message.add_reaction(_WORKFLOW_REACTIONS.get(outcome, "🚫"))
    except Exception as e:
        logger.warning(f"Workflow inbox: could not acknowledge {message.id}: {e}")
    reply = _WORKFLOW_REPLIES.get(outcome)
    if reply is None:
        return
    try:
        await card.send_card(message.channel, K.heads_up("🚫 Not passed on", reply),
                             reference=message, mention_author=False)
    except Exception as e:
        logger.warning(f"Workflow inbox: could not reply to {message.id}: {e}")


VOICE_BUSY_LABEL = "🎙️ In a voice call"
VOICE_BUSY_REPLY = "I'm in a voice call right now. Talk to me there, or use /voice leave."
# How often the "in a call" notice may be posted per channel.
VOICE_NOTICE_SECONDS = 60
_voice_notice_at: dict[int, float] = {}


async def voice_busy_notice(message) -> None:
    """A fixed reply (no LLM) to a mention while the bot is in a call."""
    if message.author == client.user or message.author.bot or client.user not in message.mentions:
        return
    now = time.monotonic()
    if now - _voice_notice_at.get(message.channel.id, -VOICE_NOTICE_SECONDS) < VOICE_NOTICE_SECONDS:
        return
    _voice_notice_at[message.channel.id] = now
    try:
        await card.send_card(message.channel, K.heads_up(VOICE_BUSY_LABEL, VOICE_BUSY_REPLY),
                             reference=message, mention_author=False)
    except Exception as e:
        logger.warning(f"Could not send the in-a-call notice: {e}")


async def workflow_dev_inject(message) -> bool:
    """WORKFLOW_DEV_INJECT=1 only (local testing and E2E, never in the chart):
    "!workflow <request>" starts a workflow, as /task does, with its plan
    approved at once. A webhook cannot use a slash command or press Approve,
    and the brain's own hand-off is the model's choice, so a check going
    through it fails at random."""
    from classes import workflow_policy, workflows
    content = message.content or ""
    if not content.startswith("!workflow ") or message.guild is None:
        return False
    if not workflow_policy.dev_inject() or message.author == client.user:
        return False
    context = {"guild_id": message.guild.id, "user_id": message.author.id,
               "requester_name": message.author.display_name, "channel": message.channel,
               "discord_client": client}
    result = await workflows.start_workflow(context, content.partition(" ")[2],
                                            trigger=workflows.TRIGGER_DEV, message=message)
    if not result.ok:
        await card.send_card(message.channel, K.error(result.text), reference=message,
                             mention_author=False)
    return True


async def voice_dev_inject(message) -> bool:
    """VOICE_DEV_INJECT=1 only (local testing, never in the chart): drive a
    call from text, so the wake -> LLM -> tools -> speech path can be tested
    without anyone speaking. "!voice_join <channel id>" joins, "!voice_say
    <text>" is heard as if the author had said it."""
    content = message.content or ""
    if not content.startswith(("!voice_join", "!voice_say")) or message.guild is None:
        return False
    if not voice_settings()["dev_inject"] or message.author == client.user:
        return False
    from classes import voice_session
    command, _, argument = content.partition(" ")
    try:
        if command == "!voice_join":
            channel = message.guild.get_channel(int(argument.strip()))
            await voice_session.start(client, channel, message.channel, message.author)
        elif command == "!voice_say":
            session = voice_gate.session(message.guild.id)
            if session is not None:
                await session.heard(message.author.id, message.author.display_name, argument)
    except Exception as e:
        logger.warning(f"Voice dev inject failed: {e}")
        await card.send_card(message.channel, K.error(str(e)), reference=message,
                             mention_author=False)
    return True


@client.event
async def on_voice_state_update(member, before, after):
    session = voice_gate.session(member.guild.id)
    if session is None:
        return
    if member.id == client.user.id:
        if after.channel is None:
            await session.end("I was disconnected from the voice channel.")
        else:
            session.moved(after.channel)
        return
    channel_ids = {getattr(before.channel, "id", None), getattr(after.channel, "id", None)}
    if session.voice_channel.id in channel_ids:
        session.members_changed()


async def should_handle_message(message) -> bool:
    # Decides whether the bot should reply to a message; called from
    # on_message before enqueueing, so no-reply messages never reach the
    # queue. Rules (in order): must be in a server (never a direct message),
    # must have content/embeds/attachments, must
    # not be from the bot, must not be a history reset, mentions always
    # reply, otherwise roll the per-guild response chance (default 5%).
    # The bot works only in servers: a direct message is never answered.
    if message.guild is None:
        return False
    if len(message.content) == 0 and len(message.embeds) == 0 and not message.attachments:
        return False
    if message.author == client.user:
        return False
    if message.content.lower() == "!reset_history":
        return False
    if client.user in message.mentions:
        return True
    return await random_chance_reply(message)


async def random_chance_reply(message) -> bool:
    chance = await config.get_setting("response_chance", message.guild.id) or 5
    try:
        chance = min(max(float(chance), 0), 50)
    except (ValueError, TypeError):
        chance = 5
    return random.uniform(0, 100) < chance


async def maybe_announce_whats_new(message) -> None:
    """Posts this version's What's New card in the message's channel the
    first time a guild triggers the bot on it (see classes/whats_new.py).

    One atomic SET ... GET claims the announcement, so two workers handling
    the same guild at once cannot both post it. Only the latest version is
    stored, which is also what skips a version a guild never triggered on.
    A release without features ships an empty notes file and posts nothing.
    Sent under the channel lock, like replies, so it never lands between
    another worker's reply chunks. A failed send gives the claim back, so a
    one-off Discord error does not cost the guild this version's notes.
    Fail-soft: an announcement must never cost a reply."""
    if message.guild is None or not whats_new.whats_new_enabled():
        return
    version = whats_new.app_version()
    if not version:
        return
    try:
        notes = whats_new.load_notes()
        if not notes:
            return
        redis = text_client()
        key = whats_new.seen_key(message.guild.id)
        previous = await redis.set(key, version, get=True)
        if previous == version:
            return
        spec = whats_new.notes_card(version, notes)
        try:
            async with get_channel_lock(message.channel.id):
                await card.send_card(message.channel, spec)
        except Exception:
            if previous is None:
                await redis.delete(key)
            else:
                await redis.set(key, previous)
            raise
    except Exception as e:
        logger.warning(f"What's New announcement failed: {e}")


def start_worker() -> None:
    """Starts one queue worker; also how a brain call gets its spare
    (classes/message_queue.py). Counted in before it runs. A fresh context:
    a spare started from inside a brain call must not inherit its context
    variables (the brain's LLM lane), or every chat reply it handled would
    run as brain work."""
    queue_policy.worker_started()
    set_queue_workers(queue_policy.pool_workers())
    task = asyncio.get_running_loop().create_task(process_messages(), context=contextvars.Context())
    tasks = getattr(client, "background_tasks", None)
    if tasks is None:
        tasks = client.background_tasks = []
    tasks[:] = [t for t in tasks if not t.done()]
    tasks.append(task)


async def process_messages():
    try:
        await _process_messages()
    except BaseException:
        # Cancelled at shutdown, or died: counted out. A worker that exits
        # because the pool is above target was counted out by claim_exit.
        queue_policy.worker_stopped()
        raise
    finally:
        set_queue_workers(queue_policy.pool_workers())


async def _process_messages():
    while True:
        # Before taking an item, so every path through the loop (automatic
        # runs and dropped messages continue early) passes it: the pool
        # shrinks back once brain calls end.
        if queue_policy.claim_exit():
            logger.info("Queue worker exiting: the pool is above target")
            return
        message = await message_queue.get()
        set_message_queue_size(message_queue.qsize())
        # A worker starts in an empty context, so each item brings its server,
        # which is gone again before the next one.
        with runtime_settings.use_guild(_item_guild_id(message)):
            await _process_item(message)
        # A cancel inside a watched pipeline can come out as an ordinary error,
        # which was caught on the way: the worker must still stop. The flag and
        # not cancelling(): an item runs libraries that may take a cancel of
        # their own without uncancel(), which must not end a healthy worker.
        if getattr(client, "stopping", False):
            raise asyncio.CancelledError


def _item_guild_id(item):
    """The server a queue item is for. Never raises: the worker has an item
    it must still mark done."""
    try:
        if isinstance(item, WorkflowDone):
            return item.workflow.guild_id
        if isinstance(item, automation_runner.AutomationJob):
            return item.records[0]["guild_id"]
        return item.guild.id if item.guild else None
    except Exception:
        logger.exception("No server for a queue item; using the global settings")
        return None


async def _process_item(message):
    if isinstance(message, WorkflowDone):
        try:
            # No text in a guild that is in a voice call: tried again
            # once the call ends.
            if voice_gate.active(message.workflow.guild_id):
                workflows_defer_done(message)
            else:
                await workflows_reply_done(message, client)
        finally:
            message_queue.task_done()
        return
    if isinstance(message, automation_runner.AutomationJob):
        try:
            # Its guild went into a voice call while it waited.
            if voice_gate.active(message.records[0]["guild_id"]):
                await automation_runner.discard(message)
            else:
                await automation_runner.execute(message, client)
        finally:
            message_queue.task_done()
        return
    if message.guild is not None and voice_gate.active(message.guild.id):
        # Queued before the bot joined a call here; dropped, not delayed:
        # answered after the call it would be stale.
        pop_enqueued(message.id)
        message_queue.task_done()
        logger.info("Dropping a queued message: the bot is in a voice call in that guild")
        return
    handler = MessageHandler(message, client)

    # Every queued message already passed should_handle_message() in
    # on_message, so handle it directly.
    guild_id = message.guild.id if message.guild else 0
    logger.info("Picking up message from queue")
    # None when the message was not enqueued through on_message: then
    # there is nothing to measure, and no zero is recorded in its place.
    enqueued_at = pop_enqueued(message.id)
    if enqueued_at is not None:
        observe_queue_wait(guild_id, time.monotonic() - enqueued_at)
    outcome = "exception"
    try:
        # The per-channel lock is SCOPED inside handle_message to the two
        # fast phases (build + send) — see classes/message_queue.py — so
        # the worker loop itself never serializes channels or
        # same-channel messages around the LLM run. The typing indicator
        # spans the whole handle, so the channel keeps showing "typing"
        # during the (unlocked) LLM/tool phase.
        async with message.channel.typing():
            await handler.handle_message()
        outcome = getattr(handler, "outcome", "replied")
        # Only after a real reply: not after the ❌ of a failed run.
        if outcome == "replied":
            usage_counters.count("replies", guild_id)
            await maybe_announce_whats_new(message)
        inc_messages_processed(guild_id)
        message_queue.task_done()
        logger.info("Done with message from queue")
    except Exception as e:
        logger.warning("Error handling message: " + str(e))
        message_queue.task_done()
        logger.info("Done with message from queue")
    if enqueued_at is not None:
        observe_reply_latency(guild_id, outcome, time.monotonic() - enqueued_at)


async def schedule_forever():
    while True:
        try:
            await automation_runner.poll_schedules(message_queue)
            set_message_queue_size(message_queue.qsize())
        except Exception:
            logger.exception("Schedule poll failed")
        # A cancel inside a watched pipeline can come out as an ordinary error,
        # which was caught on the way: it must still end the loop.
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        await asyncio.sleep(15)


if __name__ == "__main__":
    # Guarded so the module can be imported (by the tests, and by anything
    # that just wants to inspect it) without connecting to Discord.
    # Renamed or missing settings stop the bot before anything starts
    # (classes/settings_check.py): a stale config must not run on defaults.
    settings_error = settings_check.check()
    if settings_error:
        logger.error(settings_error)
        sys.exit(1)
    blocklist_error = blocklist.check()
    if blocklist_error:
        logger.error(blocklist_error)
        sys.exit(1)
    for warning in role_warnings():
        logger.warning(warning)
    # Docker is required: every server's workspace is a container on it.
    from classes.workspace_manager import check_docker
    docker_error = check_docker()
    if docker_error:
        logger.error(docker_error)
        sys.exit(1)
    automation_settings()
    try:
        client.run(os.environ['DISCORD_TOKEN'])
    except settings_sync.StartupFailed as e:
        # Raised out of setup_hook: discord.py closes the client, then this.
        logger.error(e)
        sys.exit(1)
