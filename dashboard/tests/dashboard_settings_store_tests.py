"""dashboard/settings_store.py: reading the settings keys, the one-step save,
"use chart value", the chart changes and resolution.

Run from the repo root: pytest dashboard/tests/dashboard_settings_store_tests.py
"""
import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

import settings_script
from classes import admin_protocol, content_guard, runtime_settings
from classes import (automation_policy, event_format, image_generation, image_prompt, image_review,
                     research_format, response_filter, skill_format, voice_policy, whats_new,
                     workflow_policy, workspace_lifecycle)

from dashboard import auth, redis_store, settings_store as store

PREFIX = "dcb:settings:v1:test:"
ADMIN = "123456789012345678"


@pytest.fixture
def redis(web, fake_redis):
    """The fake, with the script registered and the dashboard using it."""
    return settings_script.register(fake_redis)


def run(coroutine):
    return asyncio.run(coroutine)


def put(redis, part, **values):
    run(redis.hset(PREFIX + part, mapping=values))


def take_over(redis, **values):
    """What core's first start with the dashboard on leaves behind."""
    put(redis, "chart", **values)
    put(redis, "global", **values)
    put(redis, "origin", **{name: json.dumps({"source": "chart", "by": "", "at": "2026-01-01T00:00:00+00:00",
                                              "chart": text}) for name, text in values.items()})


def request():
    session = SimpleNamespace(user=auth.User(ADMIN, "Test Admin", ""))
    return SimpleNamespace(state=SimpleNamespace(session=session), client=SimpleNamespace(host="203.0.113.5"),
                           headers={})


def stored():
    return run(store.read(guilds=True))


def row(name):
    return next(r for r in store.rows(stored()) if r.setting.name == name)


def audit_entries(redis):
    return [fields for _, fields in run(redis.xrange("dcb:admin:v1:test:audit"))]


def values(redis):
    return run(redis.hgetall(PREFIX + "global"))


def test_read_with_nothing_stored(redis):
    found = stored()
    assert found.globals == {} and found.chart == {} and found.rev == 0 and found.guilds == {}
    assert run(store.read()).guilds is None
    assert len(store.rows(found)) == len(store.registry.SETTINGS)


def test_read_takes_overrides_and_skips_bad_json(redis):
    put(redis, "guild:123456789012345678", MSG_HISTORY_LIMIT="9")
    put(redis, "origin", BRAIN_TIMEOUT="not json")
    put(redis, "notes", **{"blocked:123456789012345678": json.dumps({"text": "spam"})})
    found = stored()
    assert found.guilds == {123456789012345678: {"MSG_HISTORY_LIMIT": "9"}}
    assert found.origin == {}
    assert found.notes["blocked:123456789012345678"]["text"] == "spam"


def test_a_save_stores_the_canonical_value_with_its_origin(redis):
    take_over(redis, DOUBLE_REPLY_CHANCE="0.1", SHOW_THINKING="0")
    saved = run(store.save(request(), "SHOW_THINKING", " TRUE ", expected="0"))
    assert saved == store.Saved(True, value="1")
    assert values(redis)["SHOW_THINKING"] == "1"
    origin = json.loads(run(redis.hget(PREFIX + "origin", "SHOW_THINKING")))
    assert origin["source"] == "admin" and origin["by"] == ADMIN and origin["chart"] == "0" and origin["at"]
    assert run(redis.get(PREFIX + "rev")) == "1"
    assert redis.published == [(PREFIX + "changed", "x")]
    [entry] = audit_entries(redis)
    assert (entry["action"], entry["target"], entry["old"], entry["new"], entry["by"]) == (
        "settings.save", "SHOW_THINKING", "0", "1", ADMIN)


def test_saving_the_same_value_changes_nothing(redis):
    take_over(redis, BRAIN_TIMEOUT="100")
    assert run(store.save(request(), "BRAIN_TIMEOUT", "100", expected="100")).ok
    assert row("BRAIN_TIMEOUT").origin["source"] == "chart"
    assert run(redis.get(PREFIX + "rev")) is None and not audit_entries(redis)


def test_an_invalid_value_is_refused_with_the_registrys_reason(redis):
    take_over(redis, BRAIN_REPEAT_LIMIT="3")
    saved = run(store.save(request(), "BRAIN_REPEAT_LIMIT", "1", expected="3"))
    assert not saved.ok and not saved.conflict and "below 2" in saved.error
    assert values(redis) == {"BRAIN_REPEAT_LIMIT": "3"} and not audit_entries(redis)


@pytest.mark.parametrize("expected", ["99", None, ""])
def test_a_save_over_someone_elses_change_is_a_conflict(redis, expected):
    take_over(redis, BRAIN_TIMEOUT="100")
    saved = run(store.save(request(), "BRAIN_TIMEOUT", "200", expected=expected))
    assert not saved.ok and saved.conflict and saved.value == "100"
    assert values(redis)["BRAIN_TIMEOUT"] == "100" and not audit_entries(redis)


def test_absent_and_empty_are_told_apart(redis):
    take_over(redis, BRAIN_TIMEOUT="100")
    assert run(store.save(request(), "BLOCKED_USER_IDS", "", expected="")).conflict
    assert run(store.save(request(), "BLOCKED_USER_IDS", "", expected=None)).ok
    assert values(redis)["BLOCKED_USER_IDS"] == ""
    assert run(store.save(request(), "BLOCKED_USER_IDS", "123456789012345678", expected=None)).conflict
    assert run(store.save(request(), "BLOCKED_USER_IDS", "123456789012345678", expected="")).ok


@pytest.mark.parametrize("chart, origin, reason", [
    (False, False, store.NOTHING_STORED), (True, False, store.LOST), (False, True, store.LOST)])
def test_nothing_is_written_into_an_empty_hash(redis, chart, origin, reason):
    if chart:
        put(redis, "chart", BRAIN_TIMEOUT="100")
    if origin:
        put(redis, "origin", BRAIN_TIMEOUT="{}")
    saved = run(store.save(request(), "BRAIN_TIMEOUT", "200", expected=None))
    assert not saved.ok and saved.error == store.LOST
    assert values(redis) == {} and not redis.published
    assert store.locked_reason(stored()) == reason


def test_the_last_stored_value_is_not_removed(redis):
    put(redis, "global", BRAIN_TIMEOUT="100")
    saved = run(store.use_chart_value(request(), "BRAIN_TIMEOUT", expected="100", chart=None))
    assert not saved.ok and saved.error == store.LAST_VALUE
    assert values(redis) == {"BRAIN_TIMEOUT": "100"}


def test_use_chart_value_stores_it_as_from_the_chart(redis):
    take_over(redis, BRAIN_TIMEOUT="100")
    run(store.save(request(), "BRAIN_TIMEOUT", "200", expected="100"))
    assert row("BRAIN_TIMEOUT").differs_from_chart
    saved = run(store.use_chart_value(request(), "BRAIN_TIMEOUT", expected="200", chart="100"))
    assert saved.ok and saved.value == "100"
    after = row("BRAIN_TIMEOUT")
    assert after.stored == "100" and after.origin["source"] == "chart" and not after.differs_from_chart
    assert audit_entries(redis)[-1]["action"] == "settings.use_chart"


@pytest.mark.parametrize("chart", [None, ""])
def test_use_chart_value_removes_what_the_chart_does_not_set(redis, chart):
    take_over(redis, MSG_HISTORY_LIMIT="5")
    if chart is not None:
        put(redis, "chart", BRAIN_TIMEOUT=chart)
    put(redis, "global", BRAIN_TIMEOUT="200")
    put(redis, "origin", BRAIN_TIMEOUT=json.dumps({"source": "admin", "chart": ""}))
    assert run(store.use_chart_value(request(), "BRAIN_TIMEOUT", expected="200", chart=chart)).ok
    assert "BRAIN_TIMEOUT" not in values(redis)
    assert run(redis.hget(PREFIX + "origin", "BRAIN_TIMEOUT")) is None
    assert audit_entries(redis)[-1]["old"] == "200"


def test_a_chart_value_the_registry_refuses_is_not_taken(redis):
    take_over(redis, MSG_HISTORY_LIMIT="5")
    put(redis, "chart", BRAIN_TIMEOUT="soon")
    put(redis, "global", BRAIN_TIMEOUT="200")
    saved = run(store.use_chart_value(request(), "BRAIN_TIMEOUT", expected="200", chart="soon"))
    assert not saved.ok and "not accepted" in saved.error and values(redis)["BRAIN_TIMEOUT"] == "200"


def test_apply_and_keep_mine(redis):
    take_over(redis, BRAIN_TIMEOUT="100", BRAIN_MAX_TURNS="50", MSG_HISTORY_LIMIT="5")
    put(redis, "chart", BRAIN_TIMEOUT="300", BRAIN_MAX_TURNS="70")
    assert [r.setting.name for r in store.rows(stored()) if r.chart_changed] == [
        "BRAIN_MAX_TURNS", "BRAIN_TIMEOUT"]

    # MSG_HISTORY_LIMIT did not change, so it is not written, and says so.
    drawn = {"BRAIN_TIMEOUT": "100", "BRAIN_MAX_TURNS": "50"}
    charts = {"BRAIN_TIMEOUT": "300", "BRAIN_MAX_TURNS": "70"}
    results = run(store.apply_chart(request(), ["BRAIN_TIMEOUT", "MSG_HISTORY_LIMIT"],
                                    expected=drawn, charts=charts))
    assert [(name, saved.ok) for name, saved in results] == [("BRAIN_TIMEOUT", True),
                                                             ("MSG_HISTORY_LIMIT", False)]
    assert results[1][1] == store.Saved(False, store.SETTLED, conflict=True)
    assert values(redis)["BRAIN_TIMEOUT"] == "300" and values(redis)["MSG_HISTORY_LIMIT"] == "5"
    assert row("BRAIN_TIMEOUT").origin["source"] == "chart" and not row("BRAIN_TIMEOUT").chart_changed

    [(name, saved)] = run(store.keep_mine(request(), ["BRAIN_MAX_TURNS"], expected=drawn, charts=charts))
    after = row("BRAIN_MAX_TURNS")
    assert saved.ok and after.stored == "50" and not after.chart_changed and after.differs_from_chart
    assert after.origin == {"source": "chart", "by": "", "at": "2026-01-01T00:00:00+00:00", "chart": "70"}
    assert [e["action"] for e in audit_entries(redis)] == ["settings.apply_chart", "settings.keep_mine"]


def test_apply_refuses_a_value_that_changed_since_the_panel_was_drawn(redis):
    take_over(redis, BRAIN_TIMEOUT="100")
    put(redis, "chart", BRAIN_TIMEOUT="300")
    put(redis, "global", BRAIN_TIMEOUT="150")
    [(_, saved)] = run(store.apply_chart(request(), ["BRAIN_TIMEOUT"], expected={"BRAIN_TIMEOUT": "100"},
                                         charts={"BRAIN_TIMEOUT": "300"}))
    assert saved.conflict and values(redis)["BRAIN_TIMEOUT"] == "150"


def test_the_flags_of_a_row(redis):
    take_over(redis, BRAIN_TIMEOUT="100", DOUBLE_REPLY_CHANCE="0.50")
    put(redis, "global", DOUBLE_REPLY_CHANCE="0.5", BRAIN_MAX_TURNS="lots", MSG_HISTORY_LIMIT="9")

    same = row("DOUBLE_REPLY_CHANCE")
    assert not same.differs_from_chart and not same.chart_changed and same.source == "stored"

    by_hand = row("MSG_HISTORY_LIMIT")
    assert by_hand.origin is None and by_hand.differs_from_chart and not by_hand.chart_changed

    invalid = row("BRAIN_MAX_TURNS")
    assert "not a whole number" in invalid.invalid and invalid.source == "default" and invalid.value == ""

    put(redis, "chart", BRAIN_MAX_TURNS="80")
    assert (row("BRAIN_MAX_TURNS").source, row("BRAIN_MAX_TURNS").value) == ("chart", "80")

    absent = row("BRAIN_QUEUE_WAIT")
    assert absent.stored is None and absent.chart is None and absent.source == "default"
    assert not absent.differs_from_chart
    assert row("VOICE_ENABLED").value == "0"


def test_resolved_follows_cores_rules(redis):
    put(redis, "chart", BRAIN_TIMEOUT="100", BRAIN_MAX_TURNS="50", VOICE_ENABLED="false",
        BLOCKED_USER_IDS="111111111111111111", BROWSER_MIN_CHARS="400", SHOW_THINKING="1")
    put(redis, "global", BRAIN_TIMEOUT="200", BRAIN_MAX_TURNS="lots", VOICE_ENABLED="1",
        BLOCKED_USER_IDS="nobody", SHOW_THINKING="0")
    put(redis, "guild:123456789012345678", BRAIN_TIMEOUT="300")
    found = stored()
    env = store.resolved(found)
    assert env["BRAIN_TIMEOUT"] == "200"           # stored beats the chart
    assert env["BRAIN_MAX_TURNS"] == "50"          # invalid falls through
    assert env["SHOW_THINKING"] == "0"
    assert env["VOICE_ENABLED"] == "0"             # the chart did not install it
    assert env["BLOCKED_USER_IDS"] == "111111111111111111"
    assert env["BROWSER_MIN_CHARS"] == "400" and env.get("BRAIN_QUEUE_WAIT") is None
    assert store.resolved(found, 123456789012345678)["BRAIN_TIMEOUT"] == "300"
    assert env["BRAIN_TIMEOUT"] == "200"           # a view is a snapshot
    assert not runtime_settings.active()


def test_notes(redis):
    run(store.set_note(request(), "blocked:123456789012345678", " spam "))
    assert stored().notes["blocked:123456789012345678"]["text"] == "spam"
    assert stored().notes["blocked:123456789012345678"]["by"] == ADMIN
    run(store.set_note(request(), "blocked:123456789012345678", ""))
    assert stored().notes == {}
    run(store.set_note(request(), "blocked:123456789012345678", ""))    # nothing to delete
    assert [e["action"] for e in audit_entries(redis)] == ["settings.note", "settings.note"]


def test_a_note_written_again_carries_the_new_time(redis, clock):
    run(store.set_note(request(), "blocked:123456789012345678", "spam"))
    first = stored().notes["blocked:123456789012345678"]["at"]
    clock.advance(60)
    run(store.set_note(request(), "blocked:123456789012345678", "spam", record=False))
    assert stored().notes["blocked:123456789012345678"]["at"] != first
    assert len(audit_entries(redis)) == 1


def test_a_callers_entry_replaces_the_saves_own(redis):
    take_over(redis, BRAIN_TIMEOUT="100")
    assert run(store.save(request(), "BRAIN_TIMEOUT", "200", expected="100",
                          entry={"action": "blocked.add", "target": "123456789012345678"})).ok
    assert [(e["action"], e["target"]) for e in audit_entries(redis)] == [("blocked.add", "123456789012345678")]


def test_the_default_read_does_not_scan(redis, client, monkeypatch):
    put(redis, "guild:123456789012345678", MSG_HISTORY_LIMIT="9")
    scans = []
    real = redis.scan_iter

    def scan_iter(match=None, count=None):
        scans.append(match)
        return real(match=match, count=count)

    monkeypatch.setattr(redis, "scan_iter", scan_iter)
    found = run(store.read())
    for path in ("/", "/overview/live", "/settings", "/blocked", "/settings/export"):
        assert client.get(path).status_code == 200
    assert scans == []
    with pytest.raises(ValueError, match="guilds=True"):
        store.resolved(found, 123456789012345678)
    stored()
    assert len(scans) == 1


def test_the_twin_is_of_this_script():
    """Changed the Lua script? Re-read it and settings_script.write_script."""
    assert hashlib.sha256(store._WRITE_SCRIPT.encode()).hexdigest() == settings_script.SCRIPT_SHA256


# name -> core's own reader of it, given an environment
CORE_READERS = {
    "CONTENT_GUARD_ENABLED": lambda env: not content_guard.guard_disabled(env),
    "AUTOMATIONS_ENABLED": lambda env: automation_policy.settings(env)["enabled"],
    "EVENTS_ENABLED": event_format.events_enabled,
    "IMAGE_GEN_ENABLED": image_generation.image_generation_enabled,
    "IMAGE_PROMPT_REWRITE_ENABLED": image_prompt.rewrite_enabled,
    "IMAGE_REVIEW_ENABLED": image_review.review_enabled,
    "RESEARCH_BRIEF_ENABLED": lambda env: research_format.settings(env)["enabled"],
    "WHATS_NEW_ENABLED": whats_new.whats_new_enabled,
    "SKILLS_ENABLED": lambda env: skill_format.settings(env)["enabled"],
    "SKILLS_REFLECTION_ENABLED": lambda env: skill_format.settings(env)["reflection"],
    "SKILLS_CURATOR_ENABLED": lambda env: skill_format.settings(env)["curator"],
    "WORKFLOW_ENABLED": workflow_policy.enabled,
    "VOICE_ENABLED": lambda env: voice_policy.settings(env)["enabled"],
    "VOICE_THINKING": lambda env: voice_policy.settings(env)["thinking"],
    "SHOW_THINKING": response_filter.show_thinking,
    "WORKSPACE_PREWARM": workspace_lifecycle.prewarm,
}


def test_every_switch_has_a_rule():
    switches = {s.name for s in store.registry.SETTINGS if s.kind == store.registry.BOOL}
    assert switches == set(store._SWITCHES) == set(CORE_READERS)


@pytest.mark.parametrize("name", sorted(CORE_READERS))
@pytest.mark.parametrize("text", [None, "", " ", "0", "1", "false", "true", "no", "yes", "off", "on",
                                  " OFF ", "False ", "junk"])
def test_a_switch_is_read_as_core_reads_it(name, text):
    env = {} if text is None else {name: text}
    assert store.switch_on(name, text) is bool(CORE_READERS[name](env))


@pytest.mark.parametrize("name", ["BRAIN_REPEAT_LIMIT", "CONTENT_GUARD_ENABLED", "IMAGE_GEN_ENABLED",
                                  "VOICE_ENABLED", "MSG_HISTORY_MODE"])
@pytest.mark.parametrize("value", [None, "1", "0", "5", "junk"])
@pytest.mark.parametrize("chart", [None, "", "1", "0", "off", "soon"])
def test_a_row_is_what_core_runs_with(name, value, chart):
    found = store.Stored(globals={} if value is None else {name: value}, origin={},
                         chart={} if chart is None else {name: chart}, notes={}, rev=0, guilds=None)
    shown = next(r for r in store.rows(found) if r.setting.name == name)
    runs = store.resolved(found).get(name)
    if shown.setting.kind == store.registry.BOOL:
        assert shown.value == ("1" if store.switch_on(name, runs) else "0")
    else:
        assert shown.value == (shown.setting.default if runs is None else runs)


def test_a_chart_value_the_registry_refuses_is_still_in_force(redis):
    put(redis, "chart", BRAIN_REPEAT_LIMIT="1", CONTENT_GUARD_ENABLED="off", BRAIN_TIMEOUT="",
        IMAGE_PROMPT_REWRITE_ENABLED="", VOICE_ENABLED="false")
    count = row("BRAIN_REPEAT_LIMIT")
    assert (count.value, count.source) == ("1", "chart") and "below 2" in count.chart_refused
    guard = row("CONTENT_GUARD_ENABLED")
    assert guard.value == "0" and guard.chart_refused and store.guard_off(stored())
    empty = row("BRAIN_TIMEOUT")
    assert (empty.value, empty.source, empty.chart_refused) == ("", "chart", "")
    assert row("IMAGE_PROMPT_REWRITE_ENABLED").value == "0"
    put(redis, "global", VOICE_ENABLED="1")
    assert row("VOICE_ENABLED").value == "0"      # the chart did not install it


def test_the_same_switch_written_two_ways_does_not_differ(redis):
    take_over(redis, MSG_HISTORY_LIMIT="5")
    put(redis, "chart", CONTENT_GUARD_ENABLED="off")
    put(redis, "global", CONTENT_GUARD_ENABLED="0")
    assert not row("CONTENT_GUARD_ENABLED").differs_from_chart


def test_export_and_import(redis):
    take_over(redis, BRAIN_TIMEOUT="100", SHOW_THINKING="1")
    put(redis, "global", BRAIN_MAX_TURNS="lots", SOMETHING_ELSE="1")
    exported = store.export(stored())
    assert exported["version"] == 1 and exported["instance"] == "test" and exported["exported_at"]
    assert exported["global"] == {"BRAIN_TIMEOUT": "100", "SHOW_THINKING": "1"}

    data = {"version": 1, "global": {"BRAIN_TIMEOUT": "500", "SHOW_THINKING": "true",
                                     "DISCORD_TOKEN": "x", "MSG_HISTORY_LIMIT": "0"}}
    drawn = {name: old for name, old, _ in store.plan_import(stored(), data).changes}
    report = run(store.import_(request(), data, drawn))
    assert report.applied == ("BRAIN_TIMEOUT",) and not report.failed
    assert [name for name, _ in report.refused] == ["DISCORD_TOKEN", "MSG_HISTORY_LIMIT"]
    assert values(redis)["BRAIN_TIMEOUT"] == "500" and "DISCORD_TOKEN" not in values(redis)
    assert [(e["action"], e["target"]) for e in audit_entries(redis)] == [("settings.import", "BRAIN_TIMEOUT")]


@pytest.mark.parametrize("data", [None, [], {}, {"version": 2, "global": {}}, {"version": 1, "global": []}])
def test_what_is_not_an_export_is_refused_whole(redis, data):
    with pytest.raises(store.BadImport):
        store.plan_import(stored(), data)


def test_a_name_the_caller_did_not_carry_is_a_conflict_even_if_never_stored(redis):
    take_over(redis, BRAIN_TIMEOUT="100")
    report = run(store.import_(request(), {"version": 1, "global": {"QUEUE_WORKERS": "3"}}, {}))
    assert report.applied == () and report.failed == (("QUEUE_WORKERS", store.CONFLICT),)
    assert "QUEUE_WORKERS" not in values(redis)
    put(redis, "chart", BRAIN_TIMEOUT="300")
    for do in (store.apply_chart, store.keep_mine):
        for expected, charts in (({}, {"BRAIN_TIMEOUT": "300"}), ({"BRAIN_TIMEOUT": "100"}, {})):
            [(_, saved)] = run(do(request(), ["BRAIN_TIMEOUT"], expected=expected, charts=charts))
            assert saved.conflict and not saved.ok
    assert values(redis) == {"BRAIN_TIMEOUT": "100"} and not audit_entries(redis)


# --- one server's overrides ------------------------------------------------------
GUILD = 222222222222222222
GUILD_KEY = PREFIX + f"guild:{GUILD}"


def overrides(redis):
    return run(redis.hgetall(GUILD_KEY))


def audit_log(redis):
    return [fields for _, fields in run(redis.xrange("dcb:admin:v1:test:audit"))]


def test_the_twin_is_of_the_servers_script():
    """Changed the Lua script? Re-read it and settings_script.guild_script."""
    assert hashlib.sha256(store._GUILD_SCRIPT.encode()).hexdigest() == settings_script.GUILD_SCRIPT_SHA256


def test_a_server_override_and_use_global(redis):
    take_over(redis, BRAIN_TIMEOUT="1800")
    saved = run(store.save_guild(request(), GUILD, "BRAIN_TIMEOUT", " 60 ", expected=None))
    assert saved.ok and overrides(redis) == {"BRAIN_TIMEOUT": "60"}
    assert run(redis.get(PREFIX + "rev")) == "1" and redis.published == [(PREFIX + "changed", "x")]

    assert run(store.use_global(request(), GUILD, "BRAIN_TIMEOUT", expected="60")).ok
    assert overrides(redis) == {} and run(redis.get(PREFIX + "rev")) == "2"
    assert len(redis.published) == 2
    entries = audit_log(redis)
    assert [(e["action"], e["guild"], e["target"], e["old"], e["new"]) for e in entries] == [
        ("settings.override", str(GUILD), "BRAIN_TIMEOUT", "", "60"),
        ("settings.use_global", str(GUILD), "BRAIN_TIMEOUT", "60", "")]


def test_saving_the_same_override_writes_nothing(redis):
    take_over(redis, BRAIN_TIMEOUT="1800")
    put(redis, f"guild:{GUILD}", BRAIN_TIMEOUT="60")
    assert run(store.save_guild(request(), GUILD, "BRAIN_TIMEOUT", "60", expected="60")).ok
    assert run(store.use_global(request(), GUILD, "SHOW_THINKING", expected=None)).ok
    assert not redis.published and not audit_log(redis)


@pytest.mark.parametrize("expected", [None, "90"])
def test_a_stale_server_save_is_a_conflict(redis, expected):
    take_over(redis, BRAIN_TIMEOUT="1800")
    put(redis, f"guild:{GUILD}", BRAIN_TIMEOUT="60")
    for saved in (run(store.save_guild(request(), GUILD, "BRAIN_TIMEOUT", "70", expected=expected)),
                  run(store.use_global(request(), GUILD, "BRAIN_TIMEOUT", expected="90"))):
        assert saved.conflict and saved.value == "60"
    assert overrides(redis) == {"BRAIN_TIMEOUT": "60"}
    assert not redis.published and not audit_log(redis)


@pytest.mark.parametrize("name", ["CONTENT_GUARD_ENABLED", "QUEUE_WORKERS", "BLOCKED_USER_IDS",
                                  "DISCORD_TOKEN"])
def test_only_a_per_server_setting_is_written_for_a_server(redis, name):
    take_over(redis, BRAIN_TIMEOUT="1800")
    assert run(store.save_guild(request(), GUILD, name, "1", expected=None)).error == store.NOT_PER_SERVER
    assert run(store.use_global(request(), GUILD, name, expected="1")).error == store.NOT_PER_SERVER
    assert overrides(redis) == {} and not redis.published


def test_a_refused_value_for_a_server(redis):
    take_over(redis, BRAIN_TIMEOUT="1800")
    saved = run(store.save_guild(request(), GUILD, "BRAIN_TIMEOUT", "0", expected=None))
    assert not saved.ok and "below 1" in saved.error and overrides(redis) == {}


def test_nothing_is_saved_for_a_server_into_a_lost_store(redis):
    put(redis, "chart", BRAIN_TIMEOUT="1800")
    put(redis, f"guild:{GUILD}", BRAIN_TIMEOUT="60")
    for saved in (run(store.save_guild(request(), GUILD, "SHOW_THINKING", "1", expected=None)),
                  run(store.use_global(request(), GUILD, "BRAIN_TIMEOUT", expected="60"))):
        assert saved.error == store.LOST
    assert overrides(redis) == {"BRAIN_TIMEOUT": "60"} and not redis.published


@pytest.mark.parametrize("features, chart, allowed", [
    ({"VOICE_ENABLED": False}, "1", False), ({"VOICE_ENABLED": True}, "0", True),
    ({}, "0", False), ({}, "1", True),
])
def test_a_feature_the_chart_did_not_install(redis, features, chart, allowed):
    take_over(redis, VOICE_ENABLED=chart)
    run(redis.set("dcb:admin:v1:test:core", json.dumps({"chart_features": features})))
    saved = run(store.save_guild(request(), GUILD, "VOICE_ENABLED", "1", expected=None))
    assert saved.ok is allowed
    assert overrides(redis) == ({"VOICE_ENABLED": "1"} if allowed else {})


def test_a_server_key_of_another_type(redis):
    take_over(redis, BRAIN_TIMEOUT="1800")
    run(redis.set(GUILD_KEY, "text"))
    assert run(store.read(guild=GUILD)).unreadable == {GUILD}
    assert run(store.read(guilds=True)).unreadable == {GUILD}
    for saved in (run(store.save_guild(request(), GUILD, "BRAIN_TIMEOUT", "60", expected=None)),
                  run(store.use_global(request(), GUILD, "BRAIN_TIMEOUT", expected="60"))):
        assert saved.error == store.UNREADABLE
    assert run(redis.get(GUILD_KEY)) == "text" and not redis.published
