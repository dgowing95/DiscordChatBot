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
