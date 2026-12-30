import os
from collections.abc import Mapping

import pytest

from classes import runtime_settings as rs

GUILD, OTHER = 111111, 222222


def load(global_values=None, guilds=None, **kwargs):
    kwargs.setdefault("base", {})
    return rs.load(global_values or {}, guilds, **kwargs)


def test_resolution_order():
    base = {"BRAIN_MAX_TURNS": "10"}
    load({}, base=base)
    assert rs.env(GUILD).get("BRAIN_MAX_TURNS") == "10"
    assert rs.env(GUILD).get("MSG_HISTORY_MODE", "default") == "default"
    load({"BRAIN_MAX_TURNS": "20"}, base=base)
    assert rs.env(GUILD).get("BRAIN_MAX_TURNS") == "20"
    load({"BRAIN_MAX_TURNS": "20"}, {GUILD: {"BRAIN_MAX_TURNS": "30"}}, base=base)
    assert rs.env(GUILD)["BRAIN_MAX_TURNS"] == "30"
    assert rs.env(OTHER)["BRAIN_MAX_TURNS"] == "20"
    assert rs.env(None)["BRAIN_MAX_TURNS"] == "20"


@pytest.mark.parametrize("name, stored, expected", [
    ("BLOCKED_USER_IDS", "", ""),
    ("WORKFLOW_MAX_COST", "0", "0.0"),
    ("SHOW_THINKING", "false", "0"),
])
def test_stored_beats_the_env_var_even_when_empty_or_off(name, stored, expected):
    base = {name: "123456" if name == "BLOCKED_USER_IDS" else "1"}
    load({name: stored}, base=base)
    assert rs.env()[name] == expected
    load({}, base=base)
    assert rs.env()[name] == base[name]


def test_an_override_only_counts_for_a_server_setting():
    report = load({}, {GUILD: {"QUEUE_WORKERS": "9", "SHOW_THINKING": "1"}})
    assert rs.env(GUILD).get("QUEUE_WORKERS") is None
    assert rs.env(GUILD)["SHOW_THINKING"] == "1"
    assert (GUILD, "QUEUE_WORKERS") in report.invalid


def test_env_is_os_environ_with_nothing_loaded(monkeypatch):
    assert rs.env() is os.environ
    assert rs.env(GUILD) is os.environ
    monkeypatch.setenv("BRAIN_MAX_TURNS", "7")
    assert rs.env()["BRAIN_MAX_TURNS"] == "7"
    assert not rs.active()


def test_a_loaded_view_reads_os_environ_below_the_stored_values(monkeypatch):
    rs.load({})
    monkeypatch.setenv("BRAIN_MAX_TURNS", "8")
    assert rs.env()["BRAIN_MAX_TURNS"] == "8"


def test_an_invalid_value_falls_through_and_is_listed():
    report = load({"BRAIN_MAX_TURNS": "lots", "NOT_A_SETTING": "1"}, base={"BRAIN_MAX_TURNS": "5"})
    assert rs.env()["BRAIN_MAX_TURNS"] == "5"
    assert (None, "BRAIN_MAX_TURNS") in rs.invalid()
    assert report.unknown == {"NOT_A_SETTING"}


def test_the_block_list_keeps_the_previous_list():
    load({"BLOCKED_USER_IDS": "123456"})
    report = load({"BLOCKED_USER_IDS": "oops"})
    assert rs.env()["BLOCKED_USER_IDS"] == "123456"
    assert (None, "BLOCKED_USER_IDS") in report.invalid
    assert "BLOCKED_USER_IDS" not in report.changed


def test_a_bad_block_list_at_the_first_load_is_unsafe():
    with pytest.raises(rs.Unsafe):
        load({"BLOCKED_USER_IDS": "oops"})
    assert not rs.active()


@pytest.mark.parametrize("stored, chart, expected", [
    ("1", None, "0"),
    ("1", "0", "0"),
    ("1", "", "0"),
    ("1", "1", "1"),
    ("0", "1", "0"),
])
def test_needs_chart(stored, chart, expected):
    load({"VOICE_ENABLED": stored}, base={} if chart is None else {"VOICE_ENABLED": chart})
    assert rs.env()["VOICE_ENABLED"] == expected


def test_use_guild_sets_the_current_server():
    load({"SHOW_THINKING": "0"}, {GUILD: {"SHOW_THINKING": "1"}})
    assert rs.env()["SHOW_THINKING"] == "0"
    with rs.use_guild(GUILD):
        assert rs.current_guild.get() == GUILD
        assert rs.env()["SHOW_THINKING"] == "1"
        assert rs.env(None)["SHOW_THINKING"] == "0"
        with rs.use_guild(None):
            assert rs.env()["SHOW_THINKING"] == "0"
    assert rs.current_guild.get() is None


def test_pin_new_work_keeps_new_work_values_only():
    load({"BRAIN_MAX_TURNS": "10", "SHOW_THINKING": "0"})
    rs.pin_new_work()
    load({"BRAIN_MAX_TURNS": "20", "WORKFLOW_MAX_COST": "2", "SHOW_THINKING": "1"})
    assert rs.env()["BRAIN_MAX_TURNS"] == "10"
    assert rs.env().get("WORKFLOW_MAX_COST") is None    # unset then, unset now
    assert rs.env()["SHOW_THINKING"] == "1"             # live


def test_pin_new_work_does_nothing_with_nothing_loaded():
    rs.pin_new_work()
    load({"BRAIN_MAX_TURNS": "20"})
    assert rs.env()["BRAIN_MAX_TURNS"] == "20"


def test_restart_settings_keep_the_first_value():
    load({"QUEUE_MAX_SIZE": "5"})
    assert rs.restart_pending() == {}
    report = load({"QUEUE_MAX_SIZE": "9"})
    assert rs.env()["QUEUE_MAX_SIZE"] == "5"
    assert "QUEUE_MAX_SIZE" not in report.changed
    assert rs.restart_pending() == {"QUEUE_MAX_SIZE": ("5", "9")}


def test_a_restart_setting_unset_at_start_stays_unset():
    load({})
    load({"QUEUE_MAX_SIZE": "9"})
    assert rs.env().get("QUEUE_MAX_SIZE") is None
    assert rs.restart_pending() == {"QUEUE_MAX_SIZE": (None, "9")}


def test_freeze_restart_false_shows_the_stored_value():
    load({"QUEUE_MAX_SIZE": "5"}, freeze_restart=False)
    load({"QUEUE_MAX_SIZE": "9"}, freeze_restart=False)
    assert rs.env()["QUEUE_MAX_SIZE"] == "9"
    assert rs.restart_pending() == {}


def test_base_stands_in_for_the_environment(monkeypatch):
    monkeypatch.setenv("BRAIN_MAX_TURNS", "3")
    load({}, base={})
    assert rs.env().get("BRAIN_MAX_TURNS") is None


def test_report_changed_covers_global_and_server_values():
    assert load({"SHOW_THINKING": "0"}).changed == set()
    assert load({"SHOW_THINKING": "0"}).changed == set()
    assert load({"SHOW_THINKING": "1"}, {GUILD: {"BRAIN_MAX_TURNS": "4"}}).changed == {
        "SHOW_THINKING", "BRAIN_MAX_TURNS"}
    assert load({"SHOW_THINKING": "1"}).changed == {"BRAIN_MAX_TURNS"}


def test_a_view_handed_out_is_a_snapshot():
    load({"SHOW_THINKING": "0"}, {GUILD: {"BRAIN_MAX_TURNS": "4"}})
    view = rs.env(GUILD)
    load({"SHOW_THINKING": "1"})
    assert view["SHOW_THINKING"] == "0"
    assert view["BRAIN_MAX_TURNS"] == "4"


def test_a_view_is_a_read_only_mapping():
    load({"SHOW_THINKING": "1"}, base={"BRAIN_MAX_TURNS": "5"})
    view = rs.env()
    assert isinstance(view, Mapping)
    assert view.get("NOPE") is None
    assert "SHOW_THINKING" in view and "BRAIN_MAX_TURNS" in view and "NOPE" not in view
    assert sorted(view) == ["BRAIN_MAX_TURNS", "SHOW_THINKING"]
    assert len(view) == 2
    with pytest.raises(TypeError):
        view["SHOW_THINKING"] = "0"


def test_one_hostile_value_never_stops_the_rest_from_loading(monkeypatch):
    """A value that makes the registry raise something other than Invalid is
    still only an invalid setting: the block list in the same load applies."""
    monkeypatch.setattr(rs.registry, "canonical",
                        lambda name, text: (_ for _ in ()).throw(ValueError("boom"))
                        if name == "BRAIN_MAX_TURNS" else text)
    report = rs.load({"BRAIN_MAX_TURNS": "9" * 5000, "BLOCKED_USER_IDS": "123456789"},
                                   {7: {"BRAIN_MAX_TURNS": "x"}})
    assert (None, "BRAIN_MAX_TURNS") in report.invalid and (7, "BRAIN_MAX_TURNS") in report.invalid
    assert rs.env().get("BLOCKED_USER_IDS") == "123456789"


def test_a_server_key_with_digits_int_refuses_is_not_a_server():
    """"²".isdigit() is true and int("²") raises: such a key must be skipped,
    not fail every read of the settings."""
    assert rs.guild_of_key(rs.guild_key("i", 42)) == 42
    assert rs.guild_of_key("dcb:settings:v1:i:guild:²") is None
    assert rs.guild_of_key("dcb:settings:v1:i:guild:٣٤") is None


def test_on_anywhere_is_the_global_value_or_any_servers(monkeypatch):
    on = lambda env: env.get("SKILLS_ENABLED", "1") == "1"
    monkeypatch.setenv("SKILLS_ENABLED", "0")
    assert not rs.on_anywhere(on)               # nothing loaded: os.environ
    rs.load({}, {111: {"SKILLS_ENABLED": "1"}})
    with rs.use_guild(222):
        assert rs.on_anywhere(on)               # whichever server asks
    rs.load({"SKILLS_ENABLED": "0"}, {111: {"SKILLS_ENABLED": "0"}})
    assert not rs.on_anywhere(on)


def test_installed_tells_a_stored_off_from_a_chart_without_it(monkeypatch):
    monkeypatch.setenv("VOICE_ENABLED", "1")
    rs.load({"VOICE_ENABLED": "0"})
    assert rs.installed("VOICE_ENABLED") and rs.installed("SKILLS_ENABLED")
    monkeypatch.setenv("VOICE_ENABLED", "0")
    assert not rs.installed("VOICE_ENABLED")
