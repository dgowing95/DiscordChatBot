"""Which slash commands are registered at startup (main.register_commands).
With the dashboard off the set is exactly what it always was for the
environment.

Run from the repo root:
    pytest core/tests/command_registration_tests.py
"""
import pytest

import main as m

ALWAYS = {"system", "get_system", "temperature", "chance", "get_chance", "help", "whats_new",
          "workspace"}
ALL_FEATURES = {"schedule", "rule", "voice", "skills", "task", "generate_image"}
SWITCHES = ("AUTOMATIONS_ENABLED", "VOICE_ENABLED", "SKILLS_ENABLED", "WORKFLOW_ENABLED",
            "IMAGE_GEN_ENABLED")


class Tree:
    def __init__(self, *args, **kwargs):
        self.names = []
        Tree.last = self

    def command(self, name, description=""):
        self.names.append(name)
        return lambda fn: fn

    def add_command(self, command):
        self.names.append(command.name)

    async def sync(self):
        return []


# Every command's description, and whether it is marked server-only itself (all
# are kept out of direct messages by the tree).
COMMANDS = {
    "workspace": ("The server's workspace, where code tasks run", True),
    "system": ("Change the behaviour/personality of the bot", False),
    "get_system": ("See the existing behaviour/personality of the bot", False),
    "temperature": ("Change the randomness of responses, max of 2.0 is max random", False),
    "chance": ("Change the chance (0-50%) that the bot replies without being mentioned, "
               "default 5%", False),
    "get_chance": ("See the current chance that the bot replies without being mentioned", False),
    "help": ("See everything the bot can do", False),
    "whats_new": ("See the new features in the current version", False),
    "schedule": ("Manage scheduled actions", False),
    "rule": ("Manage message rules", False),
    "voice": ("Talk with me in a voice channel", True),
    "skills": ("The skills I have learned in this server", True),
    "task": ("Start a long job in its own thread: a plan you approve, then the work", True),
    "generate_image": ("Generate an image from a text prompt using the image service", False),
}


@pytest.mark.asyncio
async def test_what_discord_is_told_about_each_command(monkeypatch):
    monkeypatch.delenv("DASHBOARD_ENABLED", raising=False)
    for name in SWITCHES:
        monkeypatch.setenv(name, "1")
    client = m.discord.Client(intents=m.discord.Intents.none())
    client.command_sync = None
    monkeypatch.setattr(m, "client", client)
    tree = m.make_command_tree()
    monkeypatch.setattr(m, "make_command_tree", lambda: tree)

    async def sync():
        return []

    tree.sync = sync
    await m.register_commands()
    commands = tree.get_commands()
    assert {c.name: (c.description, c.guild_only) for c in commands} == COMMANDS
    assert all(c.to_dict(tree)["contexts"] == [0] for c in commands)


@pytest.mark.asyncio
async def test_a_first_sync_that_failed_is_tried_again_when_the_gateway_comes_back(monkeypatch):
    """Discord down at startup must not leave the bot without commands until
    its next restart, and a later on_ready never registers them twice."""
    monkeypatch.delenv("DASHBOARD_ENABLED", raising=False)
    client = m.discord.Client(intents=m.discord.Intents.none())
    client.command_sync = None
    monkeypatch.setattr(m, "client", client)
    tree = m.make_command_tree()
    monkeypatch.setattr(m, "make_command_tree", lambda: tree)
    calls = []

    async def sync():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("Discord is down")
        return []

    tree.sync = sync
    with pytest.raises(RuntimeError):
        await m._commands_on_ready()
    sync_task = client.command_sync
    monkeypatch.setattr(sync_task, "_last", None)     # no minute to wait in a test
    await m._commands_on_ready()
    assert client.command_sync is sync_task
    await sync_task.task
    assert len(calls) == 2
    await m._commands_on_ready()
    assert sync_task.task.done() and len(calls) == 2


async def _registered(monkeypatch):
    monkeypatch.setattr(m.discord.app_commands, "CommandTree", Tree)
    await m.register_commands()
    assert len(Tree.last.names) == len(set(Tree.last.names))
    return set(Tree.last.names)


@pytest.mark.asyncio
@pytest.mark.parametrize("env, features", [
    ({}, {"schedule", "rule", "skills", "task", "generate_image"}),     # nothing set
    ({name: "1" for name in SWITCHES}, ALL_FEATURES),
    ({name: "0" for name in SWITCHES}, set()),
    ({"AUTOMATIONS_ENABLED": "0", "VOICE_ENABLED": "1"}, {"voice", "skills", "task", "generate_image"}),
    ({"SKILLS_ENABLED": "0", "WORKFLOW_ENABLED": "0", "IMAGE_GEN_ENABLED": "0"}, {"schedule", "rule"}),
])
async def test_the_commands_with_the_dashboard_off(monkeypatch, env, features):
    for name in (*SWITCHES, "DASHBOARD_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert await _registered(monkeypatch) == ALWAYS | features
