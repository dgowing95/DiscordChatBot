"""Settings readers (batch A) see stored settings (classes/runtime_settings.py).

Each reader: the env var with nothing loaded, the stored value once loaded, a
server's override for a per-server setting, and an explicit env= over both.
"""
import pytest

from classes import (automation_policy, blocklist, brain_policy, content_guard, event_format,
                     history_policy, llm_lanes, reply_policy, response_filter, runtime_settings,
                     settings_registry, skill_format, whats_new, workspace_inputs)

GUILD = 111111111111111111
USER_A, USER_B, USER_C = 222222222222222222, 333333333333333333, 444444444444444444

# name, reader(env), env var text, its value, stored text, its value, override text, its value
CASES = [
    ("AUTOMATIONS_TIMEZONE", automation_policy.server_timezone,
     "Europe/Paris", "Europe/Paris", "Asia/Tokyo", "Asia/Tokyo", "America/New_York", "America/New_York"),
    ("SCHEDULE_MAX_PER_GUILD", lambda env=None: automation_policy.settings(env)["schedule_limit"],
     "2", 2, "3", 3, "4", 4),
    ("RULE_COOLDOWN_SECONDS", lambda env=None: automation_policy.settings(env)["cooldown"],
     "70", 70, "80", 80, "90", 90),
    ("MSG_HISTORY_MODE", history_policy.history_mode,
     "anchored", "anchored", "sliding", "sliding", "anchored", "anchored"),
    ("MSG_HISTORY_LIMIT", history_policy.history_limit, "6", 6, "7", 7, "8", 8),
    ("DOUBLE_REPLY_CHANCE", reply_policy.double_reply_chance,
     "0.2", 0.2, "0.3", 0.3, "0.4", 0.4),
    ("EVENTS_ENABLED", event_format.events_enabled, "0", False, "1", True, "0", False),
    ("WHATS_NEW_ENABLED", whats_new.whats_new_enabled, "0", False, "1", True, "0", False),
    ("BRAIN_MAX_TURNS", brain_policy.brain_max_turns, "20", 20, "30", 30, "40", 40),
    ("WORKFLOW_ENABLED", brain_policy.effective_tier,
     "0", brain_policy.TIER_BRAIN, "1", brain_policy.TIER_WORKFLOW, "0", brain_policy.TIER_BRAIN),
    ("SKILLS_INDEX_MAX", lambda env=None: skill_format.settings(env)["index_max"],
     "5", 5, "6", 6, "7", 7),
    ("SHOW_THINKING", response_filter.show_thinking, "1", True, "0", False, "1", True),
]

# The same for global settings, which no server can override.
GLOBAL_CASES = [
    ("DOUBLE_REPLY_COOLDOWN_REPLIES", reply_policy.cooldown_replies, "3", 3, "4", 4),
    ("CONTENT_GUARD_ENABLED", content_guard.guard_disabled, "0", True, "1", False),
    ("WORKSPACE_INPUT_MAX_BYTES", workspace_inputs.max_input_bytes,
     "2000000", 2000000, "3000000", 3000000),
    ("LLM_CHAT_RESERVED", llm_lanes.chat_reserved, "2", 2, "3", 3),
]


def _load(global_values, guild_values=None):
    report = runtime_settings.load(global_values, guild_values)
    assert not report.unknown and not report.invalid


@pytest.mark.parametrize("name,read,env_text,env_value,stored,stored_value,override,override_value",
                         CASES, ids=[case[0] for case in CASES])
def test_per_server_reader(monkeypatch, name, read, env_text, env_value, stored, stored_value,
                           override, override_value):
    assert settings_registry.get(name).scope == settings_registry.SERVER
    monkeypatch.setenv(name, env_text)
    assert read() == env_value

    _load({name: stored}, {GUILD: {name: override}})
    assert read() == stored_value
    with runtime_settings.use_guild(GUILD):
        assert read() == override_value
        assert read(env={name: env_text}) == env_value
    assert read() == stored_value


@pytest.mark.parametrize("name,read,env_text,env_value,stored,stored_value",
                         GLOBAL_CASES, ids=[case[0] for case in GLOBAL_CASES])
def test_global_reader(monkeypatch, name, read, env_text, env_value, stored, stored_value):
    monkeypatch.setenv(name, env_text)
    assert read() == env_value
    _load({name: stored})
    assert read() == stored_value
    assert read(env={name: env_text}) == env_value


def test_stored_block_list_beats_the_env_list(monkeypatch):
    monkeypatch.setenv("BLOCKED_USER_IDS", str(USER_A))
    assert blocklist.is_blocked(USER_A) and not blocklist.is_blocked(USER_B)

    _load({"BLOCKED_USER_IDS": str(USER_B)})
    assert blocklist.is_blocked(USER_B) and not blocklist.is_blocked(USER_A)
    assert blocklist.blocked_ids(env={"BLOCKED_USER_IDS": str(USER_C)}) == {USER_C}


def test_stored_empty_block_list_unblocks_the_env_list(monkeypatch):
    monkeypatch.setenv("BLOCKED_USER_IDS", str(USER_A))
    _load({"BLOCKED_USER_IDS": ""})
    assert not blocklist.is_blocked(USER_A)


def test_block_list_error_message_is_unchanged():
    with pytest.raises(blocklist.InvalidBlocklist) as caught:
        blocklist.parse("someone")
    assert str(caught.value) == "BLOCKED_USER_IDS: 'someone' is not a Discord user id"


@pytest.mark.parametrize("text,shown", [
    ("1", True), (" TRUE ", True), ("yes", True), ("On", True),
    ("0", False), ("false", False), ("", False), ("  ", False), ("maybe", False),
])
def test_show_thinking_words(text, shown):
    assert response_filter.show_thinking({"SHOW_THINKING": text}) is shown


def test_show_thinking_is_off_when_unset():
    assert response_filter.show_thinking({}) is False


# Read by these modules but not managed: they still come from the env var.
def test_unmanaged_settings_still_come_from_the_env_var(monkeypatch):
    monkeypatch.setenv("APP_VERSION", "v1.2")
    monkeypatch.setenv("LLM_SLOTS", "5")
    monkeypatch.setenv("CONTENT_GUARD_CACHE_TTL_SECONDS", "12")
    _load({})
    assert whats_new.app_version() == "v1.2"
    assert llm_lanes.resolve_slots(None) == (5, "env")
    assert content_guard._env_float("CONTENT_GUARD_CACHE_TTL_SECONDS", 600.0) == 12.0
