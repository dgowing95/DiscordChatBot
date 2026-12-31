"""Every place work for a server starts sets runtime_settings.current_guild,
else its settings readers quietly use the global values (docs/admin-plan.md,
4.4).

Two halves: the source is walked, so a new event handler or a new task started
from an empty context fails here until it is listed; and the entry points that
are easy to drive are run, to see the right server from inside them."""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from classes import automation_runner, message_queue as mq, runtime_settings as rs
from classes.skill_curator import Curator
from classes.workflows import WorkflowDone

import main as m

CORE = Path(__file__).resolve().parents[1]
GUILD, OTHER_GUILD = 111111, 222222

# (file, function): entry points that must set the server themselves.
SETS_SERVER = {
    ("main.py", "on_message"),
    ("main.py", "_process_messages"),               # each queue item
    ("classes/runtime_settings.py", "scope_interactions"),  # commands, buttons, modals
    ("classes/automation_runner.py", "poll_schedules"),     # one due row at a time
    ("classes/skill_curator.py", "tick"),                   # one server at a time
    ("classes/workflows.py", "_enter_server"),      # a workflow's task
    ("classes/workflows.py", "reply_done"),
    ("classes/workflows.py", "_skill_review"),
    ("classes/voice_session.py", "start"),
    ("classes/voice_session.py", "__init__"),
    ("classes/voice_session.py", "_spawn"),         # a call's own tasks
    ("classes/voice_session.py", "begin"),
    ("classes/voice_session.py", "refresh_settings"),
    ("classes/voice_session.py", "_configure_sidecar"),
    ("classes/voice_session.py", "end"),
    ("classes/voice_session.py", "moved"),
    ("classes/voice_session.py", "members_changed"),
    ("classes/voice_session.py", "on_utterance"),
    ("classes/voice_session.py", "heard"),
    ("classes/voice_session.py", "stop_speaking"),
    ("classes/voice_session.py", "speak_line"),
    ("classes/voice_session.py", "speak_sample"),
}

# Discovered below, and right not to set it: why.
NO_SERVER = {
    ("main.py", "on_ready"): "starts process-wide loops and commands; global values",
    ("main.py", "on_raw_message_delete"): "drops cached images; reads no server setting",
    ("main.py", "on_raw_bulk_message_delete"): "drops cached images; reads no server setting",
    ("main.py", "on_raw_message_edit"): "drops cached images; reads no server setting",
    ("main.py", "on_voice_state_update"): "only calls session methods, which set their own",
    ("main.py", "on_guild_join"): "the dashboard's list; the command sync reads every server by id",
    ("main.py", "on_guild_available"): "the dashboard's list; the command sync reads every server by id",
    ("main.py", "on_guild_remove"): "the dashboard's list; the command sync reads every server by id",
    ("main.py", "on_guild_update"): "tells the dashboard a server's name; reads no server setting",
    ("main.py", "on_guild_channel_create"): "tells the dashboard channel names; reads no server setting",
    ("main.py", "on_guild_channel_delete"): "tells the dashboard channel names; reads no server setting",
    ("main.py", "on_guild_channel_update"): "tells the dashboard channel names; reads no server setting",
    ("main.py", "start_worker"): "the worker sets the server of each item it takes",
    ("classes/workflows.py", "start_workflow"): "runs _enter_server in the new context",
}

# The loops on_ready and setup_hook (and what it calls) start: each gets no server of its own, so
# a new one has to say where its server comes from.
STARTUP_LOOPS = {
    "refresh_slot_context_forever": "the LLM servers' slots; global",
    "workspaces().run_forever": "its limits are global settings",
    "schedule_forever": "poll_schedules sets each row's server",
    "curator.run_forever": "Curator.tick sets each server",
    "workflows.interrupt_all": "posts restart notes; reads no server setting",
    "bridge.run_forever": "the session methods it calls set their own",
    "sync.run_forever": "loads the settings themselves",
    "status.run_forever": "the bot's state for the dashboard; global values",
    "commands.run_forever": "the dashboard's commands; none reads a server setting",
    "runs.run_forever": "what is running, for the dashboard; reads no server setting",
    "shown.run_forever": "the workspaces, for the dashboard; reads no server setting",
    "usage.run_forever": "writes the usage counters; each was counted for its server",
}


def _sources():
    for path in [CORE / "main.py", *sorted((CORE / "classes").glob("*.py"))]:
        yield path.relative_to(CORE).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def _functions(tree):
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _name(node):
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)


def _sets_server(function) -> bool:
    if any(_name(d) == "_in_guild" for d in function.decorator_list):
        return True
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and _name(node.func) == "use_guild":
            return True
        # current_guild.set, called or handed to Context.run
        if isinstance(node, ast.Attribute) and node.attr == "set" and _name(node.value) == "current_guild":
            return True
    return False


def _is_event_handler(function) -> bool:
    return any(isinstance(d, ast.Attribute) and d.attr == "event" and _name(d.value) == "client"
               for d in function.decorator_list)


def _starts_empty_context(function) -> bool:
    return any(isinstance(node, ast.Call) and _name(node.func) == "Context"
               for node in ast.walk(function))


def _discovered():
    found = set()
    for file, tree in _sources():
        for function in _functions(tree):
            if (file == "main.py" and _is_event_handler(function)) or _starts_empty_context(function):
                found.add((file, function.name))
    return found


def test_every_listed_entry_point_sets_the_server():
    trees = dict(_sources())
    missing = []
    for file, name in sorted(SETS_SERVER):
        matches = [f for f in _functions(trees[file]) if f.name == name]
        if not any(_sets_server(f) for f in matches):
            missing.append(f"{file}:{name}")
    assert not missing, f"these no longer set runtime_settings.current_guild: {missing}"


def test_every_event_handler_and_empty_context_start_is_accounted_for():
    unknown = _discovered() - SETS_SERVER - set(NO_SERVER)
    assert not unknown, (f"new entry points {sorted(unknown)}: set the server there and add them to "
                         "SETS_SERVER, or add them to NO_SERVER with the reason")


def test_no_allowlist_entry_is_stale():
    assert set(NO_SERVER) <= _discovered()


def test_every_loop_started_at_startup_is_accounted_for():
    main = dict(_sources())["main.py"]
    started = {ast.unparse(node.args[0].func)
               for function in _functions(main) if function.name in ("on_ready", "setup_hook", "_load_stored_settings", "_start_admin_tasks")
               for node in ast.walk(function)
               if isinstance(node, ast.Call) and _name(node.func) == "create_task"}
    assert started == set(STARTUP_LOOPS)


def test_the_walk_notices_a_forgotten_server():
    tree = ast.parse("@client.event\nasync def on_thing(x):\n    await work(x)\n")
    function = _functions(tree)[0]
    assert _is_event_handler(function) and not _sets_server(function)


# ---------------------------------------------------------------- behaviour


@pytest.fixture(autouse=True)
def _clean_pool():
    mq.reset_pool()
    yield
    mq.reset_pool()


def _message(guild_id, seen, name):
    message = MagicMock()
    message.id = guild_id
    message.guild.id = guild_id
    message.content = "hi"

    class Typing:
        async def __aenter__(self):
            seen[name] = rs.current_guild.get()

        async def __aexit__(self, *exc):
            return False

    message.channel.typing = Typing
    return message


@pytest.mark.asyncio
async def test_a_worker_runs_each_item_for_its_server(monkeypatch):
    seen = {}

    async def reply_done(item, client):
        seen["workflow"] = rs.current_guild.get()

    async def execute(job, client):
        seen["automation"] = rs.current_guild.get()

    def record_between():
        seen.setdefault("between", []).append(rs.current_guild.get())
        return False

    handler = MagicMock(return_value=SimpleNamespace(handle_message=AsyncMock(), outcome="error"))
    queue = asyncio.Queue()
    monkeypatch.setattr(m, "message_queue", queue)
    monkeypatch.setattr(m, "MessageHandler", handler)
    monkeypatch.setattr(m, "workflows_reply_done", reply_done)
    monkeypatch.setattr(m.automation_runner, "execute", execute)
    monkeypatch.setattr(m.queue_policy, "claim_exit", record_between)
    queue.put_nowait(_message(GUILD, seen, "chat"))
    queue.put_nowait(automation_runner.AutomationJob([{"guild_id": OTHER_GUILD}], []))
    queue.put_nowait(WorkflowDone(SimpleNamespace(guild_id=GUILD), None))

    worker = asyncio.create_task(m._process_messages())
    await asyncio.wait_for(queue.join(), 5)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)

    assert (seen["chat"], seen["automation"], seen["workflow"]) == (GUILD, OTHER_GUILD, GUILD)
    assert seen["between"] == [None] * 4   # gone before the next item is taken


@pytest.mark.asyncio
async def test_on_message_runs_for_the_messages_server(monkeypatch):
    seen = []

    async def should_handle(message):
        seen.append(rs.current_guild.get())
        return False

    monkeypatch.setattr(m.blocklist, "author_blocked", lambda message: False)
    monkeypatch.setattr(m, "remember_poll", AsyncMock())
    monkeypatch.setattr(m, "client", MagicMock())
    monkeypatch.setattr(m.automation_runner, "match_message", AsyncMock(return_value=False))
    monkeypatch.setattr(m, "should_handle_message", should_handle)
    message = _message(GUILD, {}, "chat")
    message.reference = None

    await m.on_message(message)

    assert seen == [GUILD]
    assert rs.current_guild.get() is None


@pytest.mark.asyncio
async def test_each_due_schedule_is_read_for_its_server(monkeypatch):
    seen = []

    class Store:
        redis = SimpleNamespace(zrem=AsyncMock())

        async def purge_terminal(self):
            pass

        async def due(self):
            return [f"{GUILD}:a", f"{OTHER_GUILD}:b"]

        async def get(self, guild, ident):
            seen.append(rs.current_guild.get())

    monkeypatch.setattr(automation_runner, "AutomationStore", Store)
    await automation_runner.poll_schedules(asyncio.Queue())
    assert seen == [GUILD, OTHER_GUILD]
    assert rs.current_guild.get() is None


@pytest.mark.asyncio
async def test_each_tidy_up_runs_for_its_server():
    seen = []
    curator = Curator(SimpleNamespace(redis=None, count_live=AsyncMock(return_value=0)), None, 1)

    async def curate(guild):
        seen.append(rs.current_guild.get())

    curator.curate = curate
    await curator.tick([GUILD, OTHER_GUILD])
    assert seen == [GUILD, OTHER_GUILD]
    assert rs.current_guild.get() is None
