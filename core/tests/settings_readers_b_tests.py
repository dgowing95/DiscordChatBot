"""The setting readers of the voice, web, image and workflow modules take their
values from runtime_settings: the environment with nothing loaded, the stored
value once loaded, a server's override inside use_guild, and an explicit
`env` mapping before all of them.

Run from the repo root: pytest core/tests/settings_readers_b_tests.py
"""
import pytest

from classes import (image_generation, image_prompt, image_review, research_format, runtime_settings,
                     voice_policy, web_policy, workflow_policy, workflow_store,
                     workspace_snapshot_store)
from classes.text_llm_handler import persona_max_turns

GUILD = 100000000000000001


def stored(values, guilds=None):
    report = runtime_settings.load(values, guilds)
    assert not report.unknown and not report.invalid


# reader, setting, env text, what it gives, stored text, what it gives
MANAGED = [
    (lambda **kw: voice_policy.settings(**kw)["history_limit"], "VOICE_HISTORY_LIMIT", "4", 4, "6", 6),
    (lambda **kw: web_policy.settings(**kw)["part_chars"], "WEB_FETCH_PART_CHARS", "500", 500, "700", 700),
    (lambda **kw: research_format.settings(**kw)["pages"], "RESEARCH_PAGES", "1", 1, "2", 2),
    (image_generation.image_generation_enabled, "IMAGE_GEN_ENABLED", "1", True, "0", False),
    (image_review.review_retries, "IMAGE_REVIEW_RETRIES", "0", 0, "2", 2),
    (image_prompt.rewrite_enabled, "IMAGE_PROMPT_REWRITE_ENABLED", "0", False, "1", True),
    (workflow_policy.max_steps, "WORKFLOW_MAX_STEPS", "3", 3, "5", 5),
    (persona_max_turns, "PERSONA_MAX_TURNS", "2", 2, "7", 7),
]
# Not managed, so never stored: the environment or an explicit mapping.
UNMANAGED = [
    (image_generation.diffusion_base_url, "DIFFUSION_URL", "http://one:1/", "http://one:1"),
    (workflow_store.instance, "WORKSPACE_INSTANCE", "one", "one"),
    (workspace_snapshot_store.snapshot_max_bytes, "WORKSPACE_SNAPSHOT_MAX_BYTES", "11", 11),
    (workspace_snapshot_store.snapshot_ttl_seconds, "WORKSPACE_SNAPSHOT_TTL_SECONDS", "12", 12),
]


@pytest.mark.parametrize("reader, name, text, value",
                         [row[:4] for row in MANAGED] + UNMANAGED)
def test_reads_the_environment_with_nothing_loaded(monkeypatch, reader, name, text, value):
    monkeypatch.setenv(name, text)
    assert reader() == value


@pytest.mark.parametrize("reader, name, text, value, new_text, new_value", MANAGED)
def test_a_stored_value_beats_the_environment(monkeypatch, reader, name, text, value, new_text, new_value):
    monkeypatch.setenv(name, text)
    stored({name: new_text})
    assert reader() == new_value


@pytest.mark.parametrize("reader, name, text, value",
                         [row[:4] for row in MANAGED] + UNMANAGED)
def test_an_explicit_env_wins(monkeypatch, reader, name, text, value):
    monkeypatch.delenv(name, raising=False)
    stored({row[1]: row[4] for row in MANAGED})
    assert reader(env={name: text}) == value


@pytest.mark.parametrize("reader, name, global_text, global_value, own_text, own_value", [
    (workflow_policy.max_cost, "WORKFLOW_MAX_COST", "1.5", 1.5, "2", 2.0),
    (workflow_policy.enabled, "WORKFLOW_ENABLED", "1", True, "0", False),
    (image_generation.image_generation_enabled, "IMAGE_GEN_ENABLED", "1", True, "0", False),
])
def test_a_servers_override(monkeypatch, reader, name, global_text, global_value, own_text, own_value):
    monkeypatch.delenv(name, raising=False)
    stored({name: global_text}, {GUILD: {name: own_text}})
    with runtime_settings.use_guild(GUILD):
        assert reader() == own_value
    assert reader() == global_value


def test_the_reserves_follow_the_stored_limits():
    stored({"WORKFLOW_MAX_TURNS": "50"}, {GUILD: {"WORKFLOW_MAX_COST": "10"}})
    assert workflow_policy.turn_reserve() == 10
    with runtime_settings.use_guild(GUILD):
        assert workflow_policy.cost_reserve() == 2.0


def test_voice_is_on_only_when_the_chart_installed_it(monkeypatch):
    monkeypatch.delenv("VOICE_ENABLED", raising=False)
    stored({"VOICE_ENABLED": "1"})
    assert voice_policy.settings()["enabled"] is False
    monkeypatch.setenv("VOICE_ENABLED", "false")
    assert voice_policy.settings()["enabled"] is False
    monkeypatch.setenv("VOICE_ENABLED", "true")
    assert voice_policy.settings()["enabled"] is True


def test_a_server_can_turn_voice_off(monkeypatch):
    monkeypatch.setenv("VOICE_ENABLED", "true")
    stored({}, {GUILD: {"VOICE_ENABLED": "0"}})
    with runtime_settings.use_guild(GUILD):
        assert voice_policy.settings()["enabled"] is False
    assert voice_policy.settings()["enabled"] is True
