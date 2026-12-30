"""The Running work page and its Cancel button.

Run from the repo root: pytest dashboard/tests/dashboard_running_tests.py
"""
import asyncio
import json
import re

import pytest

from classes import admin_protocol

from dashboard import commands
from dashboard.views import running

CORE = "dcb:admin:v1:test:core"
RUNS = "dcb:admin:v1:test:runs"
STREAM = "dcb:admin:v1:test:commands"
AUDIT = "dcb:admin:v1:test:audit"
GUILD = "223456789012345678"
CHANNEL = "323456789012345678"
USER = "987654321098765432"
BRAIN = "a" * 32
FLOW = "b" * 10


def do(awaitable):
    return asyncio.run(awaitable)


@pytest.fixture
def redis(fake_redis):
    """The bot is reporting in."""
    do(fake_redis.set(CORE, json.dumps({"version": "v3.12", "at": fake_redis.clock()})))
    do(fake_redis.hset("dcb:admin:v1:test:guilds", GUILD, admin_protocol.guild_entry("Zeta", "", 5)))
    return fake_redis


def put_run(redis, run_id=BRAIN, field=None, **changes):
    values = {"id": run_id, "kind": "workflow" if len(run_id) == 10 else "chat", "guild": GUILD,
              "channel": CHANNEL, "user": USER, "request": "draw a chart", "started": redis.clock() - 30,
              "state": "running", **changes}
    do(redis.hset(RUNS, field or run_id, admin_protocol.run_entry(**values)))


def put_raw(redis, field, text):
    do(redis.hset(RUNS, field, text))


@pytest.fixture
def bot(monkeypatch, fake_redis):
    """Core answering a command through the real stream. `answer` is the text
    of the result, or None for no answer."""
    state = {"now": 0.0, "answer": None}

    def outcome(name):
        state["answer"] = admin_protocol.result(True, "done", {"outcome": name})

    async def sleep(seconds):
        state["now"] += seconds
        if state["answer"] is not None:
            _, entry = fake_redis.data[STREAM].entries[-1]
            fake_redis.data[f"dcb:admin:v1:test:result:{entry['id']}"] = state["answer"]

    monkeypatch.setattr(commands, "clock", lambda: state["now"])
    monkeypatch.setattr(commands, "sleep", sleep)
    state["outcome"] = outcome
    return state


def sent(redis):
    return [admin_protocol.parse_command(fields)[1:] for _, fields in do(redis.xrange(STREAM))]


def audited(redis):
    return [fields for _, fields in do(redis.xrange(AUDIT)) if fields["action"].endswith(".cancel")]


def page(client, path="/running"):
    reply = client.get(path)
    assert reply.status_code == 200, reply.text
    return reply.text


def press(client, run_id, htmx=True):
    return client.post(f"/running/{run_id}/cancel", headers={"HX-Request": "true"} if htmx else {})


# --- the list ---------------------------------------------------------------------
def test_nothing_running(client, redis):
    html = page(client)
    assert "Nothing is running." in html and "out of date" not in html
    assert 'hx-get="/running/live"' in html and 'hx-trigger="every 5s"' in html


def test_the_list(client, redis, clock):
    do(redis.hset("dcb:admin:v1:test:users", USER, admin_protocol.user_entry("Someone", now=clock() - 60)))
    put_run(redis, BRAIN, request="newer", started=clock() - 45, turns=1, tokens=4200,
            status="Creating the script")
    put_run(redis, FLOW, request="older", started=clock() - 3900, state="awaiting_approval")
    put_run(redis, "c" * 32, request="scheduled", started=clock() - 600, kind="automatic", user="",
            guild="423456789012345678", state="waiting_slot")
    html = page(client)
    assert html.index("older") < html.index("scheduled") < html.index("newer")
    assert "Zeta" in html and "423456789012345678" in html
    assert f'<span class="muted mono">#{CHANNEL}</span>' in html
    assert "asked by Someone" in html and "asked by automatic" in html
    for words in ("Waiting for a free slot", "Waiting for the plan to be approved", "Working",
                  "Creating the script", "running for 45 s", "running for 10 min", "running for 1 h 5 min",
                  "1 turn &middot; 4,200 tokens", "Workflow &middot;", "Automatic &middot;"):
        assert words in html, words
    assert html.count("Yes, stop it") == 3
    assert f'id="cancel-{BRAIN}" hx-preserve="true"' in html
    assert "stop it" in page(client, "/running/live") and "<title>" not in page(client, "/running/live")


def test_an_old_name_shows_as_the_id(client, redis, clock):
    do(redis.hset("dcb:admin:v1:test:users", USER, admin_protocol.user_entry("Someone", now=clock() - 90000)))
    put_run(redis)
    html = page(client)
    assert f"asked by {USER}" in html and "Someone" not in html


def test_every_state_and_kind_has_words():
    assert set(running.STATES) == set(admin_protocol.RUN_STATES)
    assert set(running.KINDS) == set(admin_protocol.RUN_KINDS)


def test_what_was_written_is_shown_as_text(client, redis):
    do(redis.hset("dcb:admin:v1:test:guilds", GUILD, admin_protocol.guild_entry("<i>Zeta</i>", "", 5)))
    do(redis.hset("dcb:admin:v1:test:users", USER, admin_protocol.user_entry("<b>me</b>", now=redis.clock())))
    put_run(redis, request="<script>alert(1)</script>", status="<img src=x>")
    html = page(client)
    for raw in ("<script>alert", "<img src=x>", "<i>Zeta", "<b>me"):
        assert raw not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_wrong_shapes_are_skipped(client, redis):
    put_run(redis, request="good one")
    put_run(redis, "d" * 32, state="exploding", request="unknown state")
    put_run(redis, "e" * 32, kind="other", request="unknown kind")
    put_run(redis, "f" * 32, field="1" * 32, request="wrong field")
    put_run(redis, "2" * 32, guild="<x>", request="bad server")
    put_raw(redis, "3" * 32, "not json")
    put_raw(redis, "4" * 32, "[1]")
    put_raw(redis, "5" * 32, '{"id": "%s"}' % ("5" * 32))
    html = page(client)
    assert "good one" in html and html.count("Yes, stop it") == 1
    for text in ("unknown state", "unknown kind", "wrong field", "bad server"):
        assert text not in html


@pytest.mark.parametrize("started", [-1e308, 1e308, 0])
def test_an_impossible_start_time(client, redis, started):
    put_run(redis, started=started)
    assert "draw a chart" in page(client)
    assert page(client, "/")


def test_five_hundred_runs(client, redis, clock):
    for number in range(500):
        put_run(redis, f"{number:032x}", request=f"job {number:03}", started=clock() - 500 + number)
    html = page(client)
    assert html.count("Yes, stop it") == 500 and html.index("job 000") < html.index("job 499")
    assert "500 brain calls." in page(client, "/")


def test_an_ended_workflow_has_no_button(client, redis):
    put_run(redis, FLOW, state="cancelled")
    html = page(client)
    assert "Cancelled" in html and "Yes, stop it" not in html
    assert "Nothing is running." in page(client, "/")


def test_a_silent_bot(client, redis, clock):
    put_run(redis)
    do(redis.delete(CORE))
    html = page(client)
    assert "this list is out of date" in html and "draw a chart" in html
    assert "Yes, stop it" not in html and "running for" not in html and "started 20" in html
    do(redis.delete(RUNS))
    html = page(client)
    assert "No running work was on record." in html and "Nothing is running." not in html


# --- the Overview ------------------------------------------------------------------
def test_the_overview(client, redis, clock):
    html = page(client, "/overview/live")
    assert "Running now" in html and "Nothing is running." in html and 'href="/running"' in html
    put_run(redis, BRAIN, started=clock() - 30)
    put_run(redis, "c" * 32, started=clock() - 60)
    put_run(redis, FLOW, started=clock() - 240)
    put_run(redis, "d" * 10, started=clock() - 999, state="done")
    html = page(client, "/overview/live")
    assert "2 brain calls and 1 workflow. The longest has been running for 4 min." in html
    do(redis.delete(CORE))
    assert "Running now" not in page(client, "/overview/live")


# --- cancel ------------------------------------------------------------------------
@pytest.mark.parametrize("run_id, kind", [(BRAIN, "brain.cancel"), (FLOW, "workflow.cancel")])
def test_the_command(client, redis, bot, admin_id, run_id, kind):
    put_run(redis, run_id)
    bot["outcome"]("stopped")
    reply = press(client, run_id)
    assert reply.status_code == 200
    assert sent(redis) == [(kind, {"run": run_id}, admin_id)]
    [(_, fields)] = do(redis.xrange(STREAM))
    assert json.loads(fields["args"]) == {"run": run_id}
    [entry] = audited(redis)
    assert (entry["action"], entry["target"], entry["guild"], entry["new"], entry["by"]) == (
        kind, run_id, GUILD, "stopped", admin_id)
    assert entry["detail"] == f"{'workflow' if len(run_id) == 10 else 'chat'}, channel {CHANNEL}, user {USER}"
    assert "draw a chart" not in json.dumps(entry)
    # The notice, and the list redrawn with this row's box gone.
    assert "Stopped. That was the " in reply.text and "in Zeta." in reply.text
    assert 'id="running-live"' in reply.text and 'hx-swap-oob="true"' in reply.text
    assert "Yes, stop it" not in reply.text and "<title>" not in reply.text


def test_other_boxes_stay(client, redis, bot):
    put_run(redis, BRAIN)
    put_run(redis, FLOW)
    bot["outcome"]("stopped")
    text = press(client, BRAIN).text
    assert f'id="cancel-{FLOW}"' in text and f'id="cancel-{BRAIN}"' not in text


@pytest.mark.parametrize("answer, outcome, words, changed", [
    ({"outcome": "stopped"}, "stopped", "Stopped", "stopped a brain call"),
    ({"outcome": "posting"}, "posting", "It is already posting its files, so it was left to finish",
     "which was already posting its files"),
    ({"outcome": "finished"}, "finished", "It had already finished", "that had already finished"),
    ({"outcome": "workflow"}, "workflow", "It had already handed the job to a workflow, which was not stopped",
     "that had already handed its job to a workflow"),
    (None, "no answer", "The bot did not answer. This press will not take effect later", "the bot did not answer"),
    ({"outcome": "exploded"}, "failed", "The bot could not stop it", "the bot could not"),
    ({}, "failed", "The bot could not stop it", "the bot could not"),
    (False, "failed", "The bot could not stop it", "the bot could not"),
])
def test_each_outcome(client, redis, bot, answer, outcome, words, changed):
    put_run(redis)
    if answer is False:
        bot["answer"] = admin_protocol.result(False, "The bot could not do that")
    elif answer is not None:
        bot["answer"] = admin_protocol.result(True, "x", answer)
    reply = press(client, BRAIN)
    assert reply.status_code == 200 and f"{words}. " in reply.text and "That was the brain call in Zeta." in reply.text
    [entry] = audited(redis)
    assert entry["new"] == outcome
    do(redis.set(CORE, json.dumps({"at": redis.clock()})))
    html = page(client, "/overview/live")
    assert changed in html and "in Zeta" in html


def test_a_run_that_is_gone(client, redis, bot):
    reply = press(client, BRAIN)
    assert reply.status_code == 200 and "It had already finished." in reply.text
    assert STREAM not in redis.data
    [entry] = audited(redis)
    assert (entry["new"], entry["target"], entry["guild"], entry["detail"]) == ("finished", BRAIN, "", "")


def test_nothing_is_sent_to_a_silent_bot(client, redis, bot):
    put_run(redis)
    do(redis.delete(CORE))
    reply = press(client, BRAIN)
    assert "nothing was sent" in reply.text and STREAM not in redis.data
    assert audited(redis)[0]["new"] == "not sent"


def test_a_plain_form_gets_the_page(client, redis, bot):
    put_run(redis)
    bot["outcome"]("stopped")
    reply = press(client, BRAIN, htmx=False)
    assert reply.status_code == 200 and "<title>Running work" in reply.text
    assert "Stopped. That was the brain call in Zeta." in reply.text and "hx-swap-oob" not in reply.text


@pytest.mark.parametrize("run_id", ["x", "a" * 31, "a" * 33, "b" * 9, "b" * 11, "A" * 32, "g" * 10,
                                    "a" * 32 + "%0A"])
def test_a_bad_id(client, redis, bot, run_id):
    assert press(client, run_id).status_code == 404
    assert STREAM not in redis.data and AUDIT not in redis.data


def test_a_cancel_needs_the_token(client, redis, bot):
    put_run(redis)
    del client.headers["X-CSRF-Token"]
    assert press(client, BRAIN).status_code == 403
    assert STREAM not in redis.data and AUDIT not in redis.data


def test_the_plain_form_carries_the_token(client, redis, bot):
    put_run(redis)
    bot["outcome"]("stopped")
    token = re.search(r'name="csrf" value="([^"]+)"', page(client)).group(1)
    del client.headers["X-CSRF-Token"]
    assert client.post(f"/running/{BRAIN}/cancel", data={"csrf": token}).status_code == 200
    assert len(sent(redis)) == 1


def test_polling_does_not_keep_the_session_alive(client, redis, clock, settings):
    clock.advance(settings.idle_seconds - 10)
    assert client.get("/running/live").status_code == 200
    clock.advance(20)
    assert client.get("/running").status_code == 303
