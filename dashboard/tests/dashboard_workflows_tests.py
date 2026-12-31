"""A server's Workflows tab: running and recent, and Cancel.

Run from the repo root: pytest dashboard/tests/dashboard_workflows_tests.py
"""
import asyncio
import json

import pytest

from classes import admin_protocol

from dashboard import commands

CORE = "dcb:admin:v1:test:core"
RUNS = "dcb:admin:v1:test:runs"
STREAM = "dcb:admin:v1:test:commands"
AUDIT = "dcb:admin:v1:test:audit"
GUILD = "223456789012345678"
OTHER = "233456789012345678"
RECENT = f"dcb:workflows:v1:{GUILD}:recent"
LIVE_ID, DONE_ID, GONE_ID = "a" * 10, "b" * 10, "c" * 10
PAGE = f"/servers/{GUILD}/workflows"


def do(awaitable):
    return asyncio.run(awaitable)


def record(redis, run_id, guild=GUILD, **changes):
    values = {"id": run_id, "guild_id": int(guild), "instance": "test", "state": "done",
              "requester_id": 987654321098765432, "requester_name": "Example Person",
              "request": "compare the prices", "created_at": redis.clock() - 600, "turns": 12,
              "tokens": 4500, "cost": 0.0123,
              "plan": {"title": "Price report", "steps": [{"id": "s1"}, {"id": "s2"}]},
              "steps": {"s1": {"status": "done"}}, **changes}
    do(redis.set(f"dcb:workflows:v1:{guild}:{run_id}", json.dumps(values)))
    do(redis.zadd(f"dcb:workflows:v1:{guild}:recent", {run_id: redis.clock()}))


def running_entry(redis, run_id=LIVE_ID, guild=GUILD, state="running"):
    do(redis.hset(RUNS, run_id, admin_protocol.run_entry(
        id=run_id, kind="workflow", guild=guild, channel="323456789012345678", user="987654321098765432",
        request="draw it", started=redis.clock() - 60, state=state, turns=3, tokens=900)))


@pytest.fixture
def redis(fake_redis):
    do(fake_redis.set(CORE, json.dumps({"version": "v3.12", "at": fake_redis.clock()})))
    do(fake_redis.hset("dcb:admin:v1:test:guilds", GUILD, admin_protocol.guild_entry("Zeta", "", 5)))
    return fake_redis


@pytest.fixture
def bot(monkeypatch, fake_redis):
    """Core answering a command through the real stream."""
    state = {"now": 0.0, "answer": admin_protocol.result(True, "done", {"outcome": "stopped"})}

    async def sleep(seconds):
        state["now"] += seconds
        _, entry = fake_redis.data[STREAM].entries[-1]
        fake_redis.data[f"dcb:admin:v1:test:result:{entry['id']}"] = state["answer"]

    monkeypatch.setattr(commands, "clock", lambda: state["now"])
    monkeypatch.setattr(commands, "sleep", sleep)
    return state


def page(client, path=PAGE):
    reply = client.get(path)
    assert reply.status_code == 200, reply.text
    return reply.text


def sent(redis):
    return [admin_protocol.parse_command(f)[1:3] for _, f in do(redis.xrange(STREAM))]


def audited(redis):
    return [f for _, f in do(redis.xrange(AUDIT)) if f["action"] == "workflow.cancel"]


def cancel(client, run_id, htmx=True):
    return client.post(f"{PAGE}/{run_id}/cancel", headers={"HX-Request": "true"} if htmx else {})


def test_running_and_recent(client, redis):
    record(redis, LIVE_ID, state="running")
    record(redis, DONE_ID)
    do(redis.zadd(RECENT, {GONE_ID: redis.clock()}))     # its record has expired
    running_entry(redis)
    text = page(client)
    running, recent = text.split("<h2>Recent</h2>")
    assert "Price report" in running and "1 of 2 steps run" in running and "$0.0123" in running
    assert "900 tokens" in running and f'action="{PAGE}/{LIVE_ID}/cancel"' in running
    # The running one is not listed twice, and the expired id not at all.
    assert recent.count("Price report") == 1 and "Finished" in recent and "4,500 tokens" in recent
    assert "cancel" not in recent and GONE_ID not in text
    assert 'aria-current="page" class="filter-current">Workflows' in text


def test_another_instance_or_server_and_bad_records_are_left_out(client, redis):
    record(redis, DONE_ID, instance="other", request="not ours", plan=None)
    record(redis, LIVE_ID, guild_id=int(OTHER), request="not this server", plan=None)
    do(redis.set(f"dcb:workflows:v1:{GUILD}:{GONE_ID}", "[1]"))
    do(redis.zadd(RECENT, {GONE_ID: 1, "../../etc": 2}))
    record(redis, "d" * 10, request="<script>x</script>", plan="no", steps=[1], cost="free",
           tokens=-5, created_at="soon", state=["?"])
    text = page(client)
    assert "not ours" not in text and "not this server" not in text and "etc" not in text
    assert "<script>x" not in text and "&lt;script&gt;x" in text and "Not running" in text


@pytest.mark.parametrize("key", [RECENT, RUNS, CORE, f"dcb:workflows:v1:{GUILD}:{DONE_ID}"])
def test_a_key_of_the_wrong_type_is_never_an_error_page(client, redis, key):
    record(redis, DONE_ID)
    do(redis.delete(key))
    do(redis.sadd(key, "x"))
    assert "Recent" in page(client)


def test_a_record_still_live_is_not_shown_as_running(client, redis):
    record(redis, DONE_ID, state="running")
    text = page(client)
    assert "Not running" in text and "cancel" not in text.split("<h2>Recent</h2>")[1]


def test_no_cancel_while_the_bot_is_not_reporting(client, redis):
    record(redis, LIVE_ID, state="running")
    running_entry(redis)
    do(redis.delete(CORE))
    text = page(client)
    assert "out of date" in text and "/cancel" not in text


@pytest.mark.parametrize("htmx", [True, False])
def test_cancel_sends_the_command_and_is_audited_once(client, redis, bot, htmx):
    record(redis, LIVE_ID, state="running")
    running_entry(redis)
    reply = cancel(client, LIVE_ID, htmx)
    if htmx:
        assert reply.status_code == 200 and "Stopped." in reply.text
        assert f'action="{PAGE}/{LIVE_ID}/cancel"' not in reply.text
    else:
        assert reply.status_code == 303 and reply.headers["location"] == f"{PAGE}?press=stopped"
        assert "Stopped." in page(client, reply.headers["location"])
    assert sent(redis) == [("workflow.cancel", {"run": LIVE_ID})]
    [entry] = audited(redis)
    assert (entry["guild"], entry["new"]) == (GUILD, "stopped")


def test_another_servers_workflow_cannot_be_cancelled_from_here(client, redis, bot):
    running_entry(redis, guild=OTHER)
    record(redis, DONE_ID, guild=OTHER)
    for run_id in (LIVE_ID, DONE_ID, "a" * 32, "nonsense"):
        assert cancel(client, run_id).status_code == 404
    assert STREAM not in redis.data and not audited(redis)


def test_a_finished_one_that_is_no_longer_listed_is_answered(client, redis, bot):
    record(redis, DONE_ID)
    bot["answer"] = admin_protocol.result(True, "done", {"outcome": "finished"})
    assert "It had already finished." in cancel(client, DONE_ID).text
    assert [entry["guild"] for entry in audited(redis)] == [GUILD]
