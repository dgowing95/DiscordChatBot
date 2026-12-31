"""A server's Workspace tab and its Reset.

Run from the repo root: pytest dashboard/tests/dashboard_workspace_tests.py
"""
import asyncio
import json

import pytest

from classes import admin_protocol, workspace_lifecycle as wl

from dashboard import commands

CORE = "dcb:admin:v1:test:core"
SHOWN = "dcb:admin:v1:test:workspaces"
GUILDS = "dcb:admin:v1:test:guilds"
STREAM = "dcb:admin:v1:test:commands"
AUDIT = "dcb:admin:v1:test:audit"
GUILD = "223456789012345678"
PAGE = f"/servers/{GUILD}/workspace"
NAME = "Zeta server"


def do(awaitable):
    return asyncio.run(awaitable)


def set_core(redis, **extra):
    do(redis.set(CORE, json.dumps({"version": "v3.12", "at": redis.clock(), **extra})))


def set_record(redis, **changes):
    values = {"instance": "test", "container_id": "abc123secret", "last_snapshot_at": redis.clock() - 120,
              **changes}
    do(redis.set(wl.record_key(GUILD), json.dumps(values)))


@pytest.fixture
def redis(fake_redis):
    set_core(fake_redis, snapshot_max_bytes=2000)
    do(fake_redis.hset(GUILDS, GUILD, admin_protocol.guild_entry(NAME, "", 5)))
    return fake_redis


@pytest.fixture
def bot(monkeypatch, fake_redis):
    state = {"now": 0.0, "answer": admin_protocol.result(True, "done", {"outcome": "now"})}

    async def sleep(seconds):
        state["now"] += seconds
        if state["answer"] is not None:
            _, entry = fake_redis.data[STREAM].entries[-1]
            fake_redis.data[f"dcb:admin:v1:test:result:{entry['id']}"] = state["answer"]

    monkeypatch.setattr(commands, "clock", lambda: state["now"])
    monkeypatch.setattr(commands, "sleep", sleep)
    return state


def page(client, path=PAGE):
    reply = client.get(path)
    assert reply.status_code == 200, reply.text
    return reply.text


def test_the_part_that_redraws_itself(client):
    text = page(client, f"{PAGE}/live")
    assert "Saved size" in text and f'hx-get="{PAGE}/live"' in text and 'hx-trigger="every 5s"' in text
    assert page(client).count('id="workspace-live"') == 1


def reset(client, typed=NAME, shown=NAME, htmx=True):
    return client.post(f"{PAGE}/reset", data={"name": typed, "shown": shown},
                       headers={"HX-Request": "true"} if htmx else {})


def sent(redis):
    return [admin_protocol.parse_command(f)[1:3] for _, f in do(redis.xrange(STREAM))] \
        if STREAM in redis.data else []


def audited(redis):
    return [f for _, f in do(redis.xrange(AUDIT)) if f["action"] == "workspace.reset"] \
        if AUDIT in redis.data else []


def test_a_running_workspace(client, redis):
    do(redis.hset(SHOWN, GUILD, admin_protocol.workspace_entry(True, 2, True)))
    set_record(redis)
    do(redis.set(wl.snapshot_key(GUILD), "x" * 1500))
    text = page(client)
    assert ">Running<" in text and "Reset waiting" in text and "<dd>2</dd>" in text
    assert "1.5 KB" in text and "of at most 2.0 KB" in text and "2 min ago" in text
    assert "abc123secret" not in text and "Its container is kept" not in text
    assert 'aria-current="page" class="filter-current">Workspace' in text


def test_a_stopped_one_with_a_kept_container_and_a_save_too_big(client, redis):
    set_record(redis, snapshot_too_large=True)
    text = page(client)
    assert ">Stopped<" in text and "Nothing saved" in text
    assert "Its container is kept" in text and "too big" in text


def test_a_record_of_another_instance_is_not_shown(client, redis):
    set_record(redis, instance="other")
    do(redis.set(wl.snapshot_key(GUILD), "x" * 10))
    text = page(client)
    assert "None on record" in text and "Nothing saved" in text and "Its container" not in text


def test_without_the_bot_nothing_is_said_to_be_running(client, redis):
    do(redis.hset(SHOWN, GUILD, admin_protocol.workspace_entry(True, 1, False)))
    do(redis.delete(CORE))
    text = page(client)
    assert "not reported in" in text and ">Running<" not in text and "limit not known" in text


@pytest.mark.parametrize("key", [SHOWN, CORE, wl.record_key(GUILD), wl.snapshot_key(GUILD)])
def test_a_key_of_the_wrong_type_is_never_an_error_page(client, redis, key):
    do(redis.delete(key))
    do(redis.sadd(key, "x"))
    assert "Saved size" in page(client)


@pytest.mark.parametrize("bad", ['{"running": "yes", "calls": 1, "reset_waiting": false}',
                                 '{"running": true, "calls": -1, "reset_waiting": false}', "[1]", "nonsense"])
def test_a_bad_status_entry_reads_as_stopped(client, redis, bad):
    do(redis.hset(SHOWN, GUILD, bad))
    assert ">Stopped<" in page(client)


def test_a_server_the_bot_is_not_in(client, redis):
    do(redis.hset(GUILDS, "233456789012345678", admin_protocol.guild_entry("Other", "", 1)))
    do(redis.hdel(GUILDS, GUILD))
    text = page(client)
    assert "not in this server" in text and "workspace/reset" not in text


@pytest.mark.parametrize("htmx", [True, False])
def test_reset_with_the_name_typed(client, redis, bot, htmx):
    reply = reset(client, typed=f"  {NAME} ", htmx=htmx)
    if htmx:
        assert reply.status_code == 200 and "The workspace was reset." in reply.text
        assert 'hx-swap-oob="true"' in reply.text
    else:
        assert reply.status_code == 303 and reply.headers["location"] == f"{PAGE}?press=now"
        assert "The workspace was reset." in page(client, reply.headers["location"])
    assert sent(redis) == [("workspace.reset", {"guild": GUILD})]
    [entry] = audited(redis)
    assert (entry["guild"], entry["target"], entry["new"]) == (GUILD, GUILD, "now")
    assert "reset the workspace in Zeta server" in page(client, "/")


@pytest.mark.parametrize("typed", ["", "zeta server", "Zeta", GUILD])
def test_a_wrong_name_sends_nothing(client, redis, bot, typed):
    assert "nothing was reset" in reset(client, typed=typed).text
    assert not sent(redis) and not audited(redis)


def test_a_name_changed_since_the_page_is_a_conflict(client, redis, bot):
    do(redis.hset(GUILDS, GUILD, admin_protocol.guild_entry("Renamed", "", 5)))
    # Neither the old name nor the new one typed against the old page goes through.
    for typed in (NAME, "Renamed"):
        text = reset(client, typed=typed, shown=NAME).text
        assert "name changed" in text and "Renamed" in text
    assert not sent(redis) and not audited(redis)


def test_a_server_with_no_known_name_asks_for_its_id(client, redis, bot):
    do(redis.hdel(GUILDS, GUILD))
    assert f"Type the server&#39;s id" in page(client) or "Type the server's id" in page(client)
    reset(client, typed=GUILD, shown=GUILD)
    assert sent(redis) == [("workspace.reset", {"guild": GUILD})]


@pytest.mark.parametrize("answer, outcome, words", [
    (admin_protocol.result(True, "x", {"outcome": "later"}), "later", "as soon as it is free"),
    (admin_protocol.result(True, "x", {"outcome": "started"}), "started", "still running"),
    (admin_protocol.result(False, "x", {"outcome": "unknown server"}), "unknown server", "not in this server"),
    (admin_protocol.result(False, "The bot could not do that"), "failed", "could not reset"),
    (None, "no answer", "did not answer, so it may have been reset"),
    (admin_protocol.result(False, "x", {"outcome": "starting"}), "starting", "still starting"),
])
def test_every_answer_is_said_and_audited(client, redis, bot, answer, outcome, words):
    bot["answer"] = answer
    assert words in reset(client).text
    assert [e["new"] for e in audited(redis)] == [outcome]


def test_an_answer_that_cannot_be_read_is_unknown(client, redis, monkeypatch):
    async def fail(*args):
        raise ConnectionError("down")

    monkeypatch.setattr(commands, "send", fail)
    assert "may have been reset" in reset(client).text
    assert [e["new"] for e in audited(redis)] == ["unknown"]


@pytest.mark.parametrize("name", ["Two  spaces", "No\u00a0break"])
def test_a_name_with_odd_spaces_can_be_typed(client, redis, bot, name):
    do(redis.hset(GUILDS, GUILD, admin_protocol.guild_entry(name, "", 5)))
    reset(client, typed=" ".join(name.split()), shown=name)
    assert sent(redis) == [("workspace.reset", {"guild": GUILD})]
    assert "nothing was reset" in reset(client, typed=" ".join(name.split()).lower(), shown=name).text


def test_nothing_is_sent_while_the_bot_is_not_reporting(client, redis, bot):
    do(redis.delete(CORE))
    assert "nothing was sent" in reset(client).text
    assert not sent(redis) and [e["new"] for e in audited(redis)] == ["not sent"]
