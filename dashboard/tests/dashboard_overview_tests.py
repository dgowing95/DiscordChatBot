"""The Overview page. The settings are read through the real settings_store,
from hashes seeded in the fake Redis.

Run from the repo root: pytest dashboard/tests/dashboard_overview_tests.py
"""
import asyncio
import dataclasses
import json
import re

import pytest

from classes import admin_protocol, runtime_settings


@pytest.fixture
def settings(settings):
    """With a Redis password, so that a test of another warning sees only that one."""
    return dataclasses.replace(settings, redis_has_password=True)


def stored_something(fake_redis):
    """A store that was filled, so nothing is locked."""
    settings_hash(fake_redis, runtime_settings.GLOBAL, {"QUEUE_WORKERS": "2"})


def run(awaitable):
    return asyncio.run(awaitable)


def settings_hash(fake_redis, part, values):
    run(fake_redis.hset(runtime_settings.key("test", part), mapping=values))


def put_core(fake_redis, clock, **changes):
    state = {"version": "v3.12", "started": clock() - 7200, "at": clock() - 3,
             "queue": {"waiting": 2, "size": 10, "workers": 4},
             "brain": {"in_use": 1, "limit": 3},
             "lanes": [{"host": "http://llm:8080", "slots": 5, "chat_reserved": 1, "in_use": 2}],
             "guild_count": 3, "rev": 1, "restart_pending": {}, "invalid": [], "chart_features": {}}
    state.update(changes)
    run(fake_redis.set(admin_protocol.key("test", admin_protocol.CORE), json.dumps(state), ex=30))


def put_server(fake_redis, guild_id, name, members=5):
    run(fake_redis.hset(admin_protocol.key("test", admin_protocol.GUILDS), str(guild_id),
                        admin_protocol.guild_entry(name, "", members)))


def put_audit(fake_redis, clock, action, **fields):
    entry = admin_protocol.audit_fields(**{"by": "123456789012345678", "name": "Test Admin", "ip": "",
                                           "action": action, "now": clock(), **fields})
    run(fake_redis.xadd(admin_protocol.key("test", admin_protocol.AUDIT), entry))


def page(client, path="/"):
    reply = client.get(path)
    assert reply.status_code == 200, reply.text
    return reply.text


def live(client):
    return page(client, "/overview/live")


def tiles(html):
    return re.findall(r'class="stat-value">([^<]*)</span><span class="stat-label">([^<]*)<', html)


def test_an_empty_redis_says_what_to_do(client):
    html = page(client)
    assert html.count("Start the bot with the dashboard on") == 1 and "notice-error" in html
    assert "stat-value" not in html and "Servers</h2>" not in html
    assert "Nothing has been changed yet." in html
    assert "Nothing needs attention." not in html
    assert "style=" not in html


def test_a_running_bot_shows_its_numbers(client, fake_redis, clock):
    stored_something(fake_redis)
    put_core(fake_redis, clock)
    put_server(fake_redis, 123456789012345678, "Zeta")
    put_server(fake_redis, 223456789012345678, "<b>alpha</b>", members=42)
    html = page(client)
    assert tiles(html) == [("3", "Servers"), ("2 of 10", "Messages waiting"), ("4", "Queue workers"),
                           ("1 of 3", "Brain calls running"),
                           ("2 of 5", "LLM slots in use on http://llm:8080 (1 kept for chat)")]
    assert "v3.12" in html and "3s ago" in html and "2 hours ago" in html
    assert "&lt;b&gt;alpha&lt;/b&gt;" in html and "<b>alpha" not in html
    assert html.index("alpha") < html.index("Zeta")
    assert ">42</td>" in html
    assert "Nothing needs attention." in html
    assert " more</p>" not in html


def test_only_ten_servers_are_listed(client, fake_redis, clock):
    put_core(fake_redis, clock)
    for number in range(13):
        put_server(fake_redis, 123456789012345000 + number, f"Server {number:02}")
    html = page(client)
    assert "Server 09" in html and "Server 10" not in html
    assert "and 3 more" in html


def test_a_silent_bot_shows_no_old_numbers(client, fake_redis, clock):
    stored_something(fake_redis)
    settings_hash(fake_redis, runtime_settings.CHART, {"MSG_HISTORY_LIMIT": "5"})
    put_core(fake_redis, clock)
    put_server(fake_redis, 123456789012345678, "Zeta")
    assert "Zeta" in page(client)
    clock.advance(120)
    html = live(client)
    assert "The bot has not reported in" in html
    assert "Changes are saved and apply when it is back." in html
    assert "stat-value" not in html and "Zeta" not in html and "v3.12" not in html
    assert "Nothing needs attention." not in html
    assert "Start the bot" not in html


def test_lost_settings_are_a_warning(client, fake_redis, clock):
    put_core(fake_redis, clock)
    settings_hash(fake_redis, runtime_settings.CHART, {"MSG_HISTORY_LIMIT": "5"})
    html = page(client)
    assert "The stored settings are gone from Redis" in html and "notice-error" in html
    assert "Nothing needs attention." not in html
    stored_something(fake_redis)
    assert "Nothing needs attention." in live(client)


def test_a_broken_state_is_not_an_error(client, fake_redis, clock):
    stored_something(fake_redis)
    put_core(fake_redis, clock, queue="x", brain=[1], lanes=[None, {"in_use": "a"}], guild_count=True,
             started="soon", at=None, restart_pending=[1], invalid="x")
    run(fake_redis.hset(admin_protocol.key("test", admin_protocol.GUILDS), "1", "not json"))
    put_audit(fake_redis, clock, "settings.save")
    run(fake_redis.xadd(admin_protocol.key("test", admin_protocol.AUDIT), {"at": "nan"}))
    html = page(client)
    assert "stat-value" not in html
    assert "Nothing needs attention." in html


def test_settings_waiting_for_a_restart(client, fake_redis, clock):
    put_core(fake_redis, clock, restart_pending={"QUEUE_MAX_SIZE": {"running": "10", "saved": "20"}})
    html = page(client)
    assert "1 setting is saved but needs a restart to apply." in html
    assert "Messages waiting</li>" in html
    assert 'href="/settings?filter=restart"' in html
    put_core(fake_redis, clock)
    assert "filter=restart" not in live(client)


def test_a_changed_chart_value(client, fake_redis, clock):
    put_core(fake_redis, clock)
    settings_hash(fake_redis, runtime_settings.GLOBAL, {"MSG_HISTORY_LIMIT": "8"})
    settings_hash(fake_redis, runtime_settings.CHART, {"MSG_HISTORY_LIMIT": "6"})
    origin = {"source": "admin", "by": "123456789012345678", "at": "", "chart": "5"}
    settings_hash(fake_redis, runtime_settings.ORIGIN, {"MSG_HISTORY_LIMIT": json.dumps(origin)})
    html = page(client)
    assert "The chart&#39;s value changed for 1 setting since it was set here." in html
    assert "Messages in a prompt" in html
    assert 'href="/settings?filter=chart"' in html
    settings_hash(fake_redis, runtime_settings.CHART, {"MSG_HISTORY_LIMIT": "5"})
    assert "filter=chart" not in live(client)


def test_refused_values_are_listed_once_each(client, fake_redis, clock):
    put_server(fake_redis, 123456789012345678, "<i>Zeta</i>")
    settings_hash(fake_redis, runtime_settings.GLOBAL, {"BRAIN_MAX_TURNS": "lots"})
    put_core(fake_redis, clock, invalid=[
        {"guild": None, "name": "BRAIN_MAX_TURNS", "reason": "BRAIN_MAX_TURNS: 'lots' is not a whole number"},
        {"guild": "123456789012345678", "name": "BRAIN_TIMEOUT", "reason": "BRAIN_TIMEOUT: too small"}])
    html = page(client)
    assert "2 saved values are refused" in html
    assert html.count("Model turns per call:") == 1
    assert "Seconds per call in &lt;i&gt;Zeta&lt;/i&gt;" in html
    assert 'href="/settings#BRAIN_MAX_TURNS"' in html and "notice-error" in html


def test_a_refused_stored_value_is_shown_with_the_bot_gone(client, fake_redis):
    settings_hash(fake_redis, runtime_settings.GLOBAL, {"BRAIN_MAX_TURNS": "lots"})
    html = page(client)
    assert "1 saved value is refused" in html and "Model turns per call:" in html


@pytest.mark.parametrize("stored, chart, off", [
    ({"CONTENT_GUARD_ENABLED": "0"}, {}, True),
    ({}, {"CONTENT_GUARD_ENABLED": "off"}, True),
    ({"CONTENT_GUARD_ENABLED": "1"}, {"CONTENT_GUARD_ENABLED": "0"}, False),
    ({}, {"CONTENT_GUARD_ENABLED": "1"}, False),
    ({}, {"MSG_HISTORY_LIMIT": "5"}, False),
])
def test_the_content_guard_warning(client, fake_redis, clock, stored, chart, off):
    put_core(fake_redis, clock)
    for part, values in ((runtime_settings.GLOBAL, stored), (runtime_settings.CHART, chart)):
        if values:
            settings_hash(fake_redis, part, values)
    html = page(client)
    assert ("The content guard is off" in html) is off
    assert ('href="/settings#CONTENT_GUARD_ENABLED"' in html) is off


@pytest.mark.parametrize("password", [None, "", "a-test-password"])
def test_redis_without_a_password(make_web, browser, sign_in, fake_redis, clock, password):
    signed = browser(make_web(env={} if password is None else {"REDIS_PASSWORD": password}))
    sign_in(signed)
    put_core(fake_redis, clock)
    html = page(signed)
    assert ("Redis has no password." in html) is (not password)
    assert ("redis.password" in html) is (not password)


def test_recent_changes_newest_first_in_plain_words(client, fake_redis, clock):
    put_server(fake_redis, 123456789012345678, "Zeta")
    put_audit(fake_redis, clock, "sign-in")
    put_audit(fake_redis, clock, "settings.save", target="CONTENT_GUARD_ENABLED", old="1", new="0")
    put_audit(fake_redis, clock, "settings.save", target="MSG_HISTORY_LIMIT", new="9",
              guild="123456789012345678")
    put_audit(fake_redis, clock, "settings.use_chart", target="MSG_HISTORY_LIMIT", old="9")
    put_audit(fake_redis, clock, "blocked.add", target="223456789012345678")
    put_audit(fake_redis, clock, "blocked.note", target="223456789012345678", new="spam")
    put_audit(fake_redis, clock, "blocked.remove", target="323456789012345678", detail="old")
    put_audit(fake_redis, clock, "blocked.add", target="423456789012345678", detail="<b>spam</b>")
    put_audit(fake_redis, clock, "<script>odd</script>", target="x" * 200, name="<u>Eve</u>")
    clock.advance(300)
    html = page(client)
    order = ["&lt;script&gt;odd&lt;/script&gt;",
             "blocked user 423456789012345678 (&lt;b&gt;spam&lt;/b&gt;)",
             "unblocked user 323456789012345678",
             "changed the note on blocked user 223456789012345678",
             "blocked user 223456789012345678",
             "removed the stored value of Messages in a prompt",
             "changed Messages in a prompt to 9 in Zeta",
             "changed Content guard on from on to off",
             "signed in"]
    found = [html.index(text) for text in order]
    assert found == sorted(found)
    assert "<script>odd" not in html and "&lt;u&gt;Eve&lt;/u&gt;" in html
    assert "x" * 60 + "..." in html and "x" * 61 not in html
    assert "5 minutes ago" in html and 'title="2027-01-15 08:00:00 UTC"' in html


def test_a_block_list_change_names_who(client, fake_redis, clock):
    ids = [str(123456789012345000 + number) for number in range(6)]
    put_audit(fake_redis, clock, "settings.save", target="BLOCKED_USER_IDS", new=ids[0])
    html = page(client)
    assert "changed the block list<" in html and ids[0] not in html
    put_audit(fake_redis, clock, "settings.save", target="BLOCKED_USER_IDS",
              old=",".join(ids[:5]), new=",".join(ids))
    put_audit(fake_redis, clock, "settings.save", target="BLOCKED_USER_IDS",
              old=",".join(ids), new=",".join(ids[1:]))
    html = live(client)
    assert f"changed the block list: added {ids[5]}<" in html
    assert f"changed the block list: removed {ids[0]}<" in html


def test_a_cut_block_list_is_not_compared(client, fake_redis, clock):
    ids = ",".join(str(123456789012345000 + number) for number in range(200))
    put_audit(fake_redis, clock, "settings.save", target="BLOCKED_USER_IDS", old="123456789012345678", new=ids)
    assert "changed the block list<" in page(client)


def test_only_the_newest_ten_changes(client, fake_redis, clock):
    for number in range(12):
        put_audit(fake_redis, clock, f"act.{number:02}")
    html = page(client)
    assert "act.11" in html and "act.02" in html and "act.01" not in html


def test_the_live_part_replaces_itself(client, fake_redis, clock):
    put_core(fake_redis, clock)
    html = live(client)
    assert html.count('id="overview-live"') == 1
    assert 'hx-get="/overview/live"' in html and 'hx-trigger="every 10s"' in html
    assert "<html" not in html
    assert page(client).count('id="overview-live"') == 1


def test_polling_does_not_keep_a_session_alive(client, settings, clock):
    step = settings.idle_seconds // 3
    for _ in range(2):
        clock.advance(step)
        assert client.get("/overview/live", headers={"HX-Request": "true"}).status_code == 200
    clock.advance(settings.idle_seconds - 2 * step + 1)
    reply = client.get("/overview/live", headers={"HX-Request": "true"})
    assert reply.status_code == 401
    assert reply.headers["hx-redirect"].startswith("/login")


@pytest.mark.parametrize("fields, words", [
    ({"action": "skills.delete", "target": "weekly-chart"}, "deleted skill weekly-chart"),
    ({"action": "skills.restore", "target": "weekly-chart"}, "restored skill weekly-chart"),
    ({"action": "skills.revert", "target": "weekly-chart", "detail": "back to version 1"},
     "reverted skill weekly-chart (back to version 1)"),
    ({"action": "skills.delete", "target": "weekly-chart", "new": "unknown"},
     "deleted skill weekly-chart; it is not known whether it was done"),
    ({"action": "memories.read", "target": "223456789012345678"},
     "looked at the memories of user 223456789012345678"),
    ({"action": "memories.delete", "target": "223456789012345678", "detail": "1 memory"},
     "deleted one memory of user 223456789012345678"),
    ({"action": "memories.delete_all", "target": "223456789012345678", "detail": "3 memories"},
     "deleted all memories of user 223456789012345678 (3 memories)"),
    ({"action": "memories.delete_all", "target": "223456789012345678", "new": "unknown"},
     "deleted all memories of user 223456789012345678; it is not known whether it was done"),
])
def test_the_words_for_skills_and_memories(client, fake_redis, clock, fields, words):
    put_audit(fake_redis, clock, **fields)
    assert words + "<" in page(client)
