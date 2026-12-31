"""The Servers pages: the list, a server's Settings tab and its "Personality
and chat" tab.

Run from the repo root: pytest dashboard/tests/dashboard_servers_tests.py
"""
import asyncio
import hashlib
import json
import pathlib
import re

import pytest

import settings_script
from classes import admin_protocol, config_manager, settings_registry as registry

from dashboard import chat_store

PREFIX = "dcb:settings:v1:test:"
GUILD = "222222222222222222"
OTHER = "333333333333333333"
HX = {"HX-Request": "true"}
CHART = {"BRAIN_TIMEOUT": "1800", "SHOW_THINKING": "0", "SKILLS_ENABLED": "1",
         "IMAGE_GEN_ENABLED": "1", "VOICE_ENABLED": "0"}
SERVER_SETTINGS = [s.name for s in registry.SETTINGS if s.scope == registry.SERVER]


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def redis(fake_redis):
    return settings_script.register(fake_redis)


def put(redis, part, **values):
    run(redis.hset(PREFIX + part, mapping=values))


@pytest.fixture
def started(redis):
    """What core's first start with the dashboard on leaves behind."""
    put(redis, "chart", **CHART)
    put(redis, "global", **CHART)
    put(redis, "origin", **{name: json.dumps({"source": "chart", "by": "", "at": "2026-01-01T00:00:00+00:00",
                                              "chart": text}) for name, text in CHART.items()})
    guild(redis, GUILD, "Placeholder Server", members=12)
    return redis


def guild(redis, guild_id, name, **entry):
    run(redis.hset("dcb:admin:v1:test:guilds", guild_id, json.dumps({"name": name, **entry})))


def overrides(redis, guild_id=GUILD):
    return run(redis.hgetall(PREFIX + "guild:" + guild_id))


def audit_log(redis):
    return [fields for _, fields in run(redis.xrange("dcb:admin:v1:test:audit"))]


def chat_value(redis, name):
    return run(redis.get(f"dcb:{GUILD}:{name}"))


def post(client, name, value=None, expected=None, path="", guild_id=GUILD, **kwargs):
    data = {"had_value": "0" if expected is None else "1", "expected": expected or ""}
    if value is not None:
        data["value"] = value
    return client.post(f"/servers/{guild_id}/settings/{name}{path}", data=data, **kwargs)


def drawn(stored):
    return "none" if stored is None else hashlib.sha256(stored.encode()).hexdigest()


def say(client, name, value, stored=None, **kwargs):
    return client.post(f"/servers/{GUILD}/chat/{name}", data={"value": value, "drawn": drawn(stored)}, **kwargs)


def row_of(page: str, row_id: str) -> str:
    match = re.search(rf'<div class="setting[^"]*" id="{row_id}">', page)
    following = re.compile(r'<div class="setting[^"]*" id="').search(page, match.end())
    return page[match.start():following.start() if following else None]


# --- the list -------------------------------------------------------------------------
def test_the_list(client, started):
    guild(started, OTHER, "another one", members=1, icon="https://cdn.discordapp.com/icons/1/a.png")
    put(started, "guild:" + GUILD, SHOW_THINKING="1", BRAIN_TIMEOUT="lots", QUEUE_WORKERS="3",
        NOT_A_SETTING="x")
    put(started, "guild:444444444444444444", SHOW_THINKING="1")
    run(started.set("dcb:555555555555555555:system", "a pirate"))
    run(started.set("dcb:666666666666666666:whats_new_seen", "v3.1"))
    page = client.get("/servers").text
    assert 'aria-current="page">Servers</a>' in page
    links = re.findall(r'<a href="/servers/(\d+)">', page)
    assert links == ["444444444444444444", "555555555555555555", OTHER, GUILD]
    assert "1 override" in page and "0 overrides" in page and "12 members" in page and "1 member<" in page
    assert page.count(">left</span>") == 2
    assert 'src="https://cdn.discordapp.com/icons/1/a.png"' in page


def test_the_list_before_the_bot_reported(client, redis):
    put(redis, "guild:" + GUILD, SHOW_THINKING="1")
    page = client.get("/servers").text
    assert "has not reported its servers" in page and ">left</span>" not in page and GUILD in page


def test_an_empty_list(client, redis):
    assert "No server yet" in client.get("/servers").text


# --- running work on the list --------------------------------------------------------------
CORE = "dcb:admin:v1:test:core"
RUNS = "dcb:admin:v1:test:runs"


def report(redis):
    run(redis.set(CORE, json.dumps({"version": "v3.12"})))


def put_run(redis, run_id, guild_id=GUILD, field=None, **changes):
    values = {"id": run_id, "kind": "workflow" if len(run_id) == 10 else "chat", "guild": guild_id,
              "channel": "323456789012345678", "user": "", "request": "draw a chart",
              "started": redis.clock() - 30, "state": "running", **changes}
    run(redis.hset(RUNS, field or run_id, admin_protocol.run_entry(**values)))


def rows(client):
    """Server id -> the counts part of its row."""
    reply = client.get("/servers")
    assert reply.status_code == 200, reply.text
    return dict(re.findall(r'<a href="/servers/(\d+)">.*?<span class="server-counts muted">(.*?)</li>',
                           reply.text, re.DOTALL))


def test_the_list_counts_the_running_work(client, started):
    guild(started, OTHER, "Quiet Server")
    report(started)
    put_run(started, "a" * 32)
    put_run(started, "b" * 10, state="planning")
    put_run(started, "c" * 10, state="done")                      # ended: not running
    put_run(started, "d" * 32, field="e" * 32)                    # not core's field
    put_run(started, "f" * 32, guild_id="444444444444444444")     # not a listed server
    found = rows(client)
    assert set(found) == {GUILD, OTHER}
    assert '<span><a href="/running">2 running</a></span>' in found[GUILD]
    assert "running" not in found[OTHER]


@pytest.mark.parametrize("core", [None, "not json", "[1]"])
def test_the_list_shows_no_old_work(client, started, core):
    if core is not None:
        run(started.set(CORE, core))
    put_run(started, "a" * 32)
    assert "running" not in rows(client)[GUILD]


def test_the_list_draws_when_the_running_work_cannot_be_read(client, started):
    report(started)
    run(started.rpush(RUNS, "x"))
    assert "running" not in rows(client)[GUILD]


def test_hostile_running_entries_on_the_list(client, started):
    report(started)
    hostile = "<script>x</script>"
    put_run(started, "a" * 32, request=hostile, status=hostile)
    put_run(started, "b" * 32, guild_id=hostile)
    run(started.hset(RUNS, hostile, hostile))
    run(started.hset(RUNS, "c" * 32, "[" * 100000))
    assert ">1 running</a>" in rows(client)[GUILD]
    assert "<script>x" not in client.get("/servers").text


@pytest.mark.parametrize("entry", [
    "not json", "[1]", '{"name": 5, "members": "many", "icon": 7}', '{"name": {"a": 1}}',
    '{"name": "\\ud800"}', '{"members": %s}' % ("9" * 400), '{"members": -3, "name": null}',
    '{"name": "<script>x</script>", "icon": "javascript:alert(1)"}', pytest.param("[" * 100000, id="deep"),
])
def test_a_hostile_guild_entry(client, started, entry):
    run(started.hset("dcb:admin:v1:test:guilds", GUILD, entry))
    run(started.hset("dcb:admin:v1:test:guilds", '"><script>y</script>', json.dumps({"name": "junk"})))
    for path in ("/servers", f"/servers/{GUILD}", f"/servers/{GUILD}/chat"):
        reply = client.get(path)
        assert reply.status_code == 200, path
        assert "<script>x" not in reply.text and "<script>y" not in reply.text
        assert "javascript:" not in reply.text and ">junk<" not in reply.text


@pytest.mark.parametrize("key", ["dcb:admin:v1:test:guilds", PREFIX + "guild:" + GUILD,
                                 f"dcb:{GUILD}:system", f"dcb:{GUILD}:workspace_progress"])
def test_a_key_of_the_wrong_type(client, started, key):
    run(started.delete(key))
    if key.endswith("guilds") or key.startswith(PREFIX):
        run(started.set(key, "text"))
    else:
        run(started.hset(key, "a", "b"))
    for path in ("/servers", f"/servers/{GUILD}", f"/servers/{GUILD}/chat"):
        assert client.get(path).status_code == 200, path


@pytest.mark.parametrize("guild_id", ["abc", "12345", "1234567890123456", "1" * 21, "022222222222222222",
                                      "١" * 18, "22222222222222222*"])
def test_a_bad_server_id_is_not_found(client, started, guild_id):
    before = dict(started.data)
    for path in (f"/servers/{guild_id}", f"/servers/{guild_id}/chat"):
        assert client.get(path).status_code == 404
    assert post(client, "SHOW_THINKING", "1", guild_id=guild_id).status_code == 404
    assert post(client, "SHOW_THINKING", expected="1", path="/global", guild_id=guild_id).status_code == 404
    reply = client.post(f"/servers/{guild_id}/chat/system", data={"value": "x", "drawn": "none"})
    assert reply.status_code == 404
    assert set(started.data) - set(before) <= {k for k in started.data if ":session:" in k}


# --- the Settings tab -----------------------------------------------------------------
def test_the_settings_tab_lists_what_a_server_may_override(client, started):
    page = client.get(f"/servers/{GUILD}").text
    assert re.findall(r'<div class="setting" id="(\w+)">', page) == SERVER_SETTINGS
    assert "CONTENT_GUARD_ENABLED" not in page and "Placeholder Server" in page
    row = row_of(page, "BRAIN_TIMEOUT")
    assert "uses global" in row and "Global: 1800 (From the chart)" in row
    assert 'value="1800"' in row and ">Override</button>" in row and "Use global" not in row


@pytest.mark.parametrize("headers", [HX, {}])
def test_override_and_use_global(client, started, headers):
    reply = post(client, "BRAIN_TIMEOUT", "60", headers=headers)
    assert reply.status_code == (200 if headers else 303)
    assert overrides(started) == {"BRAIN_TIMEOUT": "60"} and run(started.get(PREFIX + "rev")) == "1"
    row = row_of(reply.text if headers else client.get(f"/servers/{GUILD}").text, "BRAIN_TIMEOUT")
    assert "overridden for this server" in row and "Global: 1800" in row and 'name="expected" value="60"' in row

    reply = post(client, "BRAIN_TIMEOUT", expected="60", path="/global", headers=headers)
    assert reply.status_code == (200 if headers else 303)
    assert overrides(started) == {} and run(started.get(PREFIX + "rev")) == "2"
    assert started.published == [(PREFIX + "changed", "x")] * 2
    assert [(e["action"], e["guild"]) for e in audit_log(started)] == [
        ("settings.override", GUILD), ("settings.use_global", GUILD)]
    assert "gave a server its own" in client.get("/").text


@pytest.mark.parametrize("headers", [HX, {}])
def test_use_global_on_an_unreadable_server_key_is_refused(client, started, headers):
    run(started.set(PREFIX + "guild:" + GUILD, "not a hash"))
    reply = post(client, "BRAIN_TIMEOUT", path="/global", headers=headers)
    assert reply.status_code == 422 and "Nothing was saved" in reply.text
    assert run(started.get(PREFIX + "guild:" + GUILD)) == "not a hash" and not audit_log(started)


@pytest.mark.parametrize("shared, own, result, badge", [
    ("1", None, "On", "uses global"),
    ("1", "0", "Off", "overridden for this server"),
    ("0", None, "Off", "uses global"),
    ("0", "1", "On", "overridden for this server"),
])
def test_the_switch_table(client, started, shared, own, result, badge):
    put(started, "global", SKILLS_ENABLED=shared)
    if own is not None:
        assert post(client, "SKILLS_ENABLED", own).status_code == 303
    row = row_of(client.get(f"/servers/{GUILD}").text, "SKILLS_ENABLED")
    assert f"In this server: {result}" in row and badge in row
    assert f"Global: {'On' if shared == '1' else 'Off'}" in row
    assert f'value="{1 if result == "On" else 0}" checked' in row


def test_a_feature_the_chart_did_not_install_has_no_control(client, started):
    row = row_of(client.get(f"/servers/{GUILD}").text, "VOICE_ENABLED")
    assert "The chart did not install this" in row and "<form" not in row
    reply = post(client, "VOICE_ENABLED", "1", headers=HX)
    assert reply.status_code == 422 and "did not install" in reply.text and overrides(started) == {}
    # One already stored can still be taken away.
    put(started, "guild:" + GUILD, VOICE_ENABLED="1")
    row = row_of(client.get(f"/servers/{GUILD}").text, "VOICE_ENABLED")
    assert "Use global" in row and "In this server: Off" in row and 'name="value"' not in row
    assert post(client, "VOICE_ENABLED", expected="1", path="/global").status_code == 303
    assert overrides(started) == {}


@pytest.mark.parametrize("path, value", [("", "60"), ("/global", None)])
@pytest.mark.parametrize("headers", [HX, {}])
def test_a_stale_row_is_a_conflict(client, started, headers, path, value):
    put(started, "guild:" + GUILD, BRAIN_TIMEOUT="90")
    reply = post(client, "BRAIN_TIMEOUT", value, "70", path=path, headers=headers)
    assert reply.status_code == 409 and "Someone else changed this" in reply.text
    assert 'name="expected" value="90"' in reply.text
    assert overrides(started) == {"BRAIN_TIMEOUT": "90"}
    assert not audit_log(started) and not started.published


@pytest.mark.parametrize("headers", [HX, {}])
def test_a_refused_value(client, started, headers):
    reply = post(client, "BRAIN_TIMEOUT", "0", headers=headers)
    assert reply.status_code == 422
    row = row_of(reply.text, "BRAIN_TIMEOUT")
    assert "below 1" in row and 'value="0"' in row and overrides(started) == {}


def test_no_value_at_all(client, started):
    reply = post(client, "SHOW_THINKING", headers=HX)
    assert reply.status_code == 422 and "Choose on or off." in reply.text


@pytest.mark.parametrize("name", ["CONTENT_GUARD_ENABLED", "QUEUE_WORKERS", "BLOCKED_USER_IDS", "NOPE"])
def test_what_a_server_cannot_set(client, started, name):
    assert post(client, name, "1").status_code == 404
    assert post(client, name, expected="1", path="/global").status_code == 404


@pytest.mark.parametrize("text", ['<script>x</script>', '"><script>x</script>', "",
                                  pytest.param("9" * 5000, id="long"), "nan", "line\nbreak"])
def test_a_hostile_override(client, started, text):
    put(started, "guild:" + GUILD, **{name: text for name in SERVER_SETTINGS})
    reply = client.get(f"/servers/{GUILD}")
    assert reply.status_code == 200 and "<script>x" not in reply.text
    assert "invalid, so the bot uses the global value" in row_of(reply.text, "BRAIN_TIMEOUT")
    assert client.get("/servers").status_code == 200 and client.get("/").status_code == 200


def test_an_invalid_override_can_be_removed_and_the_overview_links_to_it(client, started, clock):
    put(started, "guild:" + GUILD, BRAIN_TIMEOUT="lots")
    core = {"at": clock.now, "invalid": [{"guild": GUILD, "name": "BRAIN_TIMEOUT", "reason": "no"}]}
    run(started.set("dcb:admin:v1:test:core", json.dumps(core)))
    assert f'href="/servers/{GUILD}#BRAIN_TIMEOUT"' in client.get("/").text
    assert post(client, "BRAIN_TIMEOUT", expected="lots", path="/global").status_code == 303
    assert overrides(started) == {}


def test_a_lost_store_saves_nothing(client, redis):
    put(redis, "chart", **CHART)
    page = client.get(f"/servers/{GUILD}").text
    assert "stored settings are gone" in page and "disabled>Override" in page
    assert post(client, "SHOW_THINKING", "1", headers=HX).status_code == 422
    assert overrides(redis) == {}


# --- Personality and chat ----------------------------------------------------------------
@pytest.mark.parametrize("name, typed, stored", [
    ("system", "  A pirate.\r\nSays arr.  ", "A pirate.\nSays arr."),
    ("temperature", "0", "0.0"),
    ("temperature", "2", "2.0"),
    ("temperature", ".7", "0.7"),
    ("response_chance", "0", "0"),
    ("response_chance", "50", "50"),
    ("voice_name", " AF_Bella:0.6,am_adam:0.4 ", "af_bella:0.6,am_adam:0.4"),
    ("voice_speed", "0.5", "0.5"),
    ("voice_speed", "2", "2.0"),
    ("voice_wake_word", "Hey, Sparky!", "hey sparky"),
    ("voice_wake_word", "default", ""),
    ("workspace_progress", "1", "True"),
    ("workspace_progress", "0", "False"),
])
def test_a_chat_value_is_stored_as_the_command_stores_it(client, started, name, typed, stored):
    start = {"workspace_progress": "True" if typed == "0" else None, "voice_wake_word": "hey there"}.get(name)
    if start is not None:
        run(started.set(f"dcb:{GUILD}:{name}", start))
    assert say(client, name, typed, start).status_code == 303
    assert chat_value(started, name) == stored
    (entry,) = audit_log(started)
    assert (entry["action"], entry["guild"], entry["target"]) == ("chat.save", GUILD, name)
    assert (entry["old"], entry["new"]) == (start or "", stored)


@pytest.mark.parametrize("name, typed", [
    pytest.param("system", "a" * 6001, id="long-personality"),
    ("temperature", "2.1"), ("temperature", "-0.1"), ("temperature", "nan"), ("temperature", "inf"),
    ("temperature", "1_0"), ("temperature", "١"), ("temperature", "warm"),
    ("response_chance", "51"), ("response_chance", "-1"), ("response_chance", "2.5"),
    ("response_chance", "٣"),
    ("voice_name", "bella"), ("voice_name", "af_a,af_b,af_c,af_d,af_e"),
    ("voice_speed", "0.4"), ("voice_speed", "2.01"),
    ("voice_wake_word", "one two three four five six"), ("voice_wake_word", "!!!"),
    ("workspace_progress", "yes"), ("workspace_progress", ""),
])
def test_a_chat_value_out_of_bounds(client, started, name, typed):
    reply = say(client, name, typed, headers=HX)
    assert reply.status_code == 422 and 'class="field-error"' in reply.text
    assert chat_value(started, name) is None and not audit_log(started)


def test_the_longest_personality(client, started):
    assert say(client, "system", "a" * config_manager.SYSTEM_MAX_CHARS).status_code == 303


@pytest.mark.parametrize("name", [field.name for field in chat_store.FIELDS if field.kind != "switch"])
def test_empty_goes_back_to_the_default(client, started, name):
    run(started.set(f"dcb:{GUILD}:{name}", "kept"))
    assert say(client, name, "", "kept").status_code == 303
    assert chat_value(started, name) == ("" if name == "voice_wake_word" else None)
    assert audit_log(started)[0]["detail"] == "back to the default"
    assert "back to the default" in client.get("/").text


@pytest.mark.parametrize("name, stored, typed", [
    ("system", "two\r\nlines", "two\r\nlines"),
    ("system", None, "   "),
    pytest.param("system", "a" * 9000, "a" * 9000, id="long-personality"),
    ("temperature", "1", "1"),
    ("response_chance", None, ""),
    ("voice_wake_word", None, ""),
    ("workspace_progress", None, "0"),
])
def test_an_untouched_field_writes_nothing(client, started, name, stored, typed):
    if stored is not None:
        run(started.set(f"dcb:{GUILD}:{name}", stored))
    assert say(client, name, typed, stored).status_code == 303
    assert chat_value(started, name) == stored and not audit_log(started)


def test_the_old_progress_value_is_shown_and_not_moved_by_looking(client, started):
    run(started.set(f"dcb:{GUILD}:sandbox_progress_updates", "True"))
    row = row_of(client.get(f"/servers/{GUILD}/chat").text, "chat-workspace_progress")
    assert 'value="1" checked' in row and "In use: On" in row
    assert chat_value(started, "workspace_progress") is None
    assert say(client, "workspace_progress", "0").status_code == 303
    assert chat_value(started, "workspace_progress") == "False"


@pytest.mark.parametrize("typed, word", [("1", "on"), ("0", "off")])
def test_the_overview_says_a_chat_switch_as_on_or_off(client, started, typed, word):
    start = "True" if typed == "0" else None
    if start is not None:
        run(started.set(f"dcb:{GUILD}:workspace_progress", start))
    assert say(client, "workspace_progress", typed, start).status_code == 303
    assert f"changed the live progress: to {word}" in client.get("/").text


@pytest.mark.parametrize("headers", [HX, {}])
def test_a_stale_chat_row_is_a_conflict(client, started, headers):
    run(started.set(f"dcb:{GUILD}:system", "what somebody else wrote"))
    reply = say(client, "system", "mine", "what I saw", headers=headers)
    assert reply.status_code == 409 and "Someone else changed this" in reply.text
    assert "what somebody else wrote" in row_of(reply.text, "chat-system")
    assert chat_value(started, "system") == "what somebody else wrote" and not audit_log(started)


def test_a_chat_save_with_htmx_answers_with_the_row(client, started):
    reply = say(client, "response_chance", "20", headers=HX)
    assert reply.status_code == 200 and reply.text.lstrip().startswith('<div class="setting" id="chat-response_chance">')
    assert "In use: 20%" in reply.text and f'value="{drawn("20")}"' in reply.text


def test_an_unknown_chat_field(client, started):
    assert say(client, "whats_new_seen", "x").status_code == 404
    assert chat_value(started, "whats_new_seen") is None


@pytest.mark.parametrize("text", ['<script>x</script>', '</textarea><script>x</script>',
                                  '"><script>x</script>', "nan", pytest.param("9" * 5000, id="long"),
                                  "a\x00b"])
def test_hostile_chat_values(client, started, text):
    for field in chat_store.FIELDS:
        run(started.set(f"dcb:{GUILD}:{field.name}", text))
    reply = client.get(f"/servers/{GUILD}/chat")
    assert reply.status_code == 200 and "<script>x" not in reply.text
    assert client.get("/servers").status_code == 200


# --- the templates -------------------------------------------------------------------------
def test_no_template_turns_escaping_off_or_holds_inline_code():
    templates = pathlib.Path(__file__).resolve().parents[1] / "templates"
    for path in templates.rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        for banned in ("|safe", "| safe", "style=", "<style"):
            assert banned not in text, f"{path.name}: {banned}"
        assert not re.search(r"<script(?![^>]*src=)", text), path.name


# --- a server the bot is not in ------------------------------------------------------------
NOT_SHOWN = "The bot is not in this server, so its chat settings are not shown."


def test_the_chat_of_a_server_the_bot_left_is_not_shown(client, started):
    run(started.set(f"dcb:{OTHER}:system", "another bot's words"))
    page = client.get(f"/servers/{OTHER}/chat")
    assert page.status_code == 200 and NOT_SHOWN in page.text
    assert "another bot's words" not in page.text and drawn("another bot's words") not in page.text
    assert f"/servers/{OTHER}/chat/" not in page.text and 'name="drawn"' not in page.text
    assert "The bot is not in this server." in page.text and "until you change it" not in page.text
    assert "until you change it" in client.get(f"/servers/{OTHER}").text


@pytest.mark.parametrize("headers", [HX, {}])
def test_a_chat_save_for_a_server_the_bot_left_is_refused(client, started, headers):
    run(started.set(f"dcb:{OTHER}:system", "another bot's words"))
    reply = client.post(f"/servers/{OTHER}/chat/system",
                        data={"value": "mine", "drawn": drawn("another bot's words")}, headers=headers)
    assert reply.status_code == 409 and NOT_SHOWN in reply.text
    assert "another bot's words" not in reply.text and drawn("another bot's words") not in reply.text
    assert run(started.get(f"dcb:{OTHER}:system")) == "another bot's words" and not audit_log(started)


def test_the_overrides_of_a_server_the_bot_left_can_still_be_changed(client, started):
    assert post(client, "SKILLS_ENABLED", "0", guild_id=OTHER, headers=HX).status_code == 200
    assert overrides(started, OTHER) == {"SKILLS_ENABLED": "0"}


@pytest.mark.parametrize("guilds", ["missing", "wrong type"])
@pytest.mark.parametrize("headers", [HX, {}])
def test_before_the_bot_reports_its_servers_no_chat_is_shown_or_saved(client, started, guilds, headers,
                                                                      monkeypatch):
    """Without the bot's word that it is in a server, that server's chat keys
    may be another bot's: the tab fails closed, and does not even read them."""
    async def read(*args, **kwargs):
        raise AssertionError("read another bot's chat key")

    monkeypatch.setattr(chat_store, "read", read)
    run(started.delete("dcb:admin:v1:test:guilds"))
    if guilds == "wrong type":
        run(started.set("dcb:admin:v1:test:guilds", "not a hash"))
    run(started.set(f"dcb:{OTHER}:system", "another bot's words"))
    page = client.get(f"/servers/{OTHER}/chat").text
    assert "has not reported its servers yet" in page and "another bot's words" not in page
    assert f"/servers/{OTHER}/chat/system" not in page
    reply = client.post(f"/servers/{OTHER}/chat/system",
                        data={"value": "mine", "drawn": drawn("another bot's words")}, headers=headers)
    assert reply.status_code == 409 and "has not reported its servers yet" in reply.text
    assert run(started.get(f"dcb:{OTHER}:system")) == "another bot's words" and not audit_log(started)


# --- what a save records, and a save that lost ----------------------------------------------
@pytest.mark.parametrize("headers", [HX, {}])
def test_a_chat_save_that_lost_the_race_is_a_conflict(client, started, monkeypatch, headers):
    async def lost(*args, **kwargs):
        return False

    monkeypatch.setattr(config_manager.configManager, "replace_setting", lost)
    reply = say(client, "system", "mine", headers=headers)
    assert reply.status_code == 409 and "Someone else changed this" in reply.text
    assert not audit_log(started)


def test_a_long_personality_is_cut_in_the_audit_entry(client, started):
    old, new = "a" * 2000, "b" * 201
    run(started.set(f"dcb:{GUILD}:system", old))
    assert say(client, "system", new, old).status_code == 303
    assert chat_value(started, "system") == new
    (entry,) = audit_log(started)
    assert entry["old"] == "a" * 200 + "... (cut, 2000 characters in all)"
    assert entry["new"] == "b" * 200 + "... (cut, 201 characters in all)"


@pytest.mark.parametrize("typed", ["", "  \r\n "])
def test_blank_text_removes_a_blank_stored_personality(client, started, typed):
    run(started.set(f"dcb:{GUILD}:system", "   "))
    assert say(client, "system", typed, "   ").status_code == 303
    assert chat_value(started, "system") is None
    assert audit_log(started)[0]["detail"] == "back to the default"


def test_blank_text_over_a_personality_removes_it(client, started):
    run(started.set(f"dcb:{GUILD}:system", "kept"))
    assert say(client, "system", "   ", "kept").status_code == 303
    assert chat_value(started, "system") is None


# --- when a switch takes hold ------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/settings", f"/servers/{GUILD}"])
def test_switches_with_slash_commands_say_the_commands_take_longer(client, started, path):
    page = client.get(path).text
    slow = "slash commands can take about a minute"
    assert slow in row_of(page, "SKILLS_ENABLED") and slow in row_of(page, "WORKFLOW_ENABLED")
    for name in ("EVENTS_ENABLED", "VOICE_ENABLED", "SHOW_THINKING"):
        assert slow not in row_of(page, name)
