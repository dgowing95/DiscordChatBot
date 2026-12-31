"""The Running work page and its Cancel button.

Run from the repo root: pytest dashboard/tests/dashboard_running_tests.py
"""
import asyncio
import json
import re

import pytest
from redis.exceptions import ResponseError

from classes import admin_protocol

from dashboard import auth, commands, published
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


def down(monkeypatch, redis, *names):
    async def fail(*args, **kwargs):
        raise ConnectionError("down")

    for name in names:
        monkeypatch.setattr(redis, name, fail)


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
                  "<span>1 turn</span>", "<span>4,200 tokens</span>", "<span>Workflow</span>", "<span>Automatic</span>"):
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


@pytest.mark.parametrize("started", [-1e308, 1e308, 0, 800_000_000, 2_900_000_000])
def test_an_impossible_start_time(client, redis, started):
    put_run(redis, started=started)
    html = page(client)
    assert "draw a chart" in html and "running for" not in html
    assert "The longest has been running" not in page(client, "/")


def test_long_names_are_cut(client, redis, clock):
    do(redis.hset("dcb:admin:v1:test:guilds", GUILD, admin_protocol.guild_entry("s" * 5000, "", 5)))
    do(redis.hset("dcb:admin:v1:test:users", USER, admin_protocol.user_entry("u" * 5000, now=clock())))
    put_run(redis)
    for path in ("/running", "/"):
        html = page(client, path)
        assert "s" * 101 not in html and "u" * 101 not in html
    assert "s" * 100 in page(client) and "u" * 100 in page(client)


def test_five_hundred_runs(client, redis, clock):
    for number in range(500):
        put_run(redis, f"{number:032x}", request=f"job {number:03}", started=clock() - 500 + number)
    html = page(client)
    assert html.count("Yes, stop it") == 200 and html.index("job 000") < html.index("job 199")
    assert "job 200" not in html and "Not shown: 300 more." in html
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
    ("refused", "failed", "The bot could not stop it", "the bot could not"),
])
def test_each_outcome(client, redis, bot, answer, outcome, words, changed):
    put_run(redis)
    if answer is False:
        bot["answer"] = admin_protocol.result(False, "The bot could not do that")
    elif answer == "refused":
        bot["answer"] = admin_protocol.result(False, "x", {"outcome": "stopped"})
    elif answer is not None:
        bot["answer"] = admin_protocol.result(True, "x", answer)
    reply = press(client, BRAIN)
    assert reply.status_code == 200 and f"{words}. " in reply.text and "That was the brain call in Zeta." in reply.text
    [entry] = audited(redis)
    assert entry["new"] == outcome
    do(redis.set(CORE, json.dumps({"at": redis.clock()})))
    html = page(client, "/overview/live")
    assert changed in html and "in Zeta" in html


def test_a_run_that_is_not_listed_is_still_sent(client, redis, bot, admin_id):
    bot["outcome"]("stopped")
    reply = press(client, BRAIN)
    assert reply.status_code == 200 and "Stopped." in reply.text and "That was" not in reply.text
    assert sent(redis) == [("brain.cancel", {"run": BRAIN}, admin_id)]
    [entry] = audited(redis)
    assert (entry["new"], entry["target"], entry["guild"], entry["detail"]) == ("stopped", BRAIN, "", "")


def test_nothing_unlisted_is_sent_to_a_silent_bot(client, redis, bot):
    do(redis.delete(CORE))
    assert "nothing was sent" in press(client, BRAIN).text
    assert STREAM not in redis.data and audited(redis)[0]["new"] == "not sent"


def test_nothing_is_sent_to_a_silent_bot(client, redis, bot):
    put_run(redis)
    do(redis.delete(CORE))
    reply = press(client, BRAIN)
    assert "nothing was sent" in reply.text and STREAM not in redis.data
    assert audited(redis)[0]["new"] == "not sent"


def test_a_plain_form_is_redirected(client, redis, bot):
    put_run(redis)
    bot["outcome"]("stopped")
    reply = press(client, BRAIN, htmx=False)
    assert reply.status_code == 303
    assert reply.headers["location"] == f"/running?press=stopped&work=brain&server={GUILD}"
    html = page(client, reply.headers["location"])
    assert "<title>Running work" in html and "Stopped. That was the brain call in Zeta." in html
    assert "hx-swap-oob" not in html and len(sent(redis)) == 1


def test_only_known_words_come_from_the_address(client, redis):
    assert 'class="notice' not in page(client, "/running?press=hello&work=brain&server=1")
    html = page(client, "/running?press=stopped&work=brain&server=<b>")
    assert "in an unknown server." in html and "<b>" not in html
    assert "That was" not in page(client, "/running?press=stopped&work=other")


@pytest.mark.parametrize("htmx", [True, False])
def test_the_answer_cannot_be_read(client, redis, bot, monkeypatch, caplog, htmx):
    put_run(redis)

    async def fail(seconds):
        raise ConnectionError("down")

    monkeypatch.setattr(commands, "sleep", fail)
    reply = press(client, BRAIN, htmx=htmx)
    assert reply.status_code == (200 if htmx else 303)
    html = reply.text if htmx else page(client, reply.headers["location"])
    assert "The answer could not be read, so it may have been stopped." in html
    assert len(sent(redis)) == 1
    [entry] = audited(redis)
    assert entry["new"] == "unknown"
    assert "may have been stopped" in page(client, "/overview/live")


@pytest.mark.parametrize("htmx", [True, False])
def test_redis_goes_after_the_command(client, redis, bot, monkeypatch, caplog, htmx):
    put_run(redis)
    real = redis.xadd

    async def xadd_then_down(*args, **kwargs):
        await real(*args, **kwargs)
        down(monkeypatch, redis, "xadd", "hgetall", "hget")
        # get stays for the session, but not for the command's answer
        real_get = redis.get

        async def get(name):
            if ":result:" in name or name == CORE:
                raise ConnectionError("down")
            return await real_get(name)

        monkeypatch.setattr(redis, "get", get)

    monkeypatch.setattr(redis, "xadd", xadd_then_down)
    with caplog.at_level("INFO"):
        reply = press(client, BRAIN, htmx=htmx)
    assert reply.status_code == 200 and "it may have been stopped" in reply.text
    assert "Nothing is running." not in reply.text
    assert ("could not be read just now" in reply.text) is not htmx
    lines = [r for r in caplog.records if r.name == "dashboard.audit" and "brain.cancel" in r.getMessage()]
    assert len(lines) == 1 and '"new": "unknown"' in lines[0].getMessage()
    monkeypatch.undo()
    assert len(do(redis.xrange(STREAM))) == 1


def test_an_audit_write_that_fails_is_not_an_error(client, redis, bot, monkeypatch, caplog):
    put_run(redis)
    bot["outcome"]("stopped")
    real = redis.xadd

    async def xadd(name, *args, **kwargs):
        if name == AUDIT:
            raise ConnectionError("down")
        return await real(name, *args, **kwargs)

    monkeypatch.setattr(redis, "xadd", xadd)
    with caplog.at_level("INFO"):
        reply = press(client, BRAIN)
    assert reply.status_code == 200 and "Stopped." in reply.text
    assert sum(r.name == "dashboard.audit" for r in caplog.records) == 1


@pytest.mark.parametrize("guild, asked", [(GUILD, GUILD), ("123", None), ("", None)])
def test_can_is_asked_about_the_runs_server(client, redis, bot, monkeypatch, guild, asked):
    put_run(redis, guild=guild)
    bot["outcome"]("stopped")
    calls = []
    monkeypatch.setattr(auth, "can", lambda user, action, guild_id=None: calls.append((action, guild_id)) or True)
    assert press(client, BRAIN).status_code == 200
    assert calls == [("runs.cancel", None), ("runs.cancel", asked)]


def test_a_refusal_for_that_server_sends_nothing(client, redis, bot, monkeypatch):
    put_run(redis)
    monkeypatch.setattr(auth, "can", lambda user, action, guild_id=None: guild_id != GUILD)
    assert press(client, BRAIN).status_code == 403
    assert STREAM not in redis.data and AUDIT not in redis.data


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
    assert client.post(f"/running/{BRAIN}/cancel", data={"csrf": token}).status_code == 303
    assert len(sent(redis)) == 1


def test_polling_does_not_keep_the_session_alive(client, redis, clock, settings):
    clock.advance(settings.idle_seconds - 10)
    assert client.get("/running/live").status_code == 200
    clock.advance(20)
    assert client.get("/running").status_code == 303


# --- keys of the wrong type, and who may see what ------------------------------------
def test_running_work_of_the_wrong_type_is_not_nothing_running(client, redis):
    do(redis.set(RUNS, "x"))
    for path in ("/running", "/running/live"):
        html = page(client, path)
        assert "could not be read just now" in html and "Nothing is running" not in html
    for path in ("/", "/overview/live"):
        html = page(client, path)
        assert "The running work could not be read just now." in html and "Nothing is running" not in html


@pytest.mark.parametrize("part", ["guilds", "users"])
def test_a_wrong_type_name_list_leaves_the_ids(client, redis, part):
    put_run(redis)
    do(redis.delete(f"dcb:admin:v1:test:{part}"))
    do(redis.rpush(f"dcb:admin:v1:test:{part}", "x"))
    html = page(client)
    assert (GUILD if part == "guilds" else f"asked by {USER}") in html and "Yes, stop it" in html
    page(client, "/")


def test_a_wrong_type_core_key_reads_as_a_silent_bot(client, redis):
    put_run(redis)
    do(redis.delete(CORE))
    do(redis.hset(CORE, "a", "b"))
    html = page(client)
    assert "out of date" in html and "Yes, stop it" not in html
    for path in ("/", "/servers", "/settings"):
        assert "has not reported in" in page(client, path)


def test_a_press_with_the_running_work_of_the_wrong_type_is_sent_and_audited(client, redis, bot):
    do(redis.set(RUNS, "x"))
    bot["outcome"]("stopped")
    reply = press(client, BRAIN)
    assert reply.status_code == 200 and "Stopped." in reply.text
    assert "could not be read just now" in reply.text
    assert len(sent(redis)) == 1 and [entry["new"] for entry in audited(redis)] == ["stopped"]


def test_any_other_refusal_is_still_an_error(client, redis, monkeypatch):
    async def refuse(*args):
        raise ResponseError("NOPERM this user has no permissions")

    monkeypatch.setattr(redis, "hgetall", refuse)
    with pytest.raises(ResponseError):
        do(published.runs())


@pytest.mark.parametrize("answer, stays", [("failed", True), (None, True), ("stopped", False), ("posting", False)])
def test_a_run_that_goes_on_can_be_cancelled_again_at_once(client, redis, bot, answer, stays):
    put_run(redis)
    if answer == "failed":
        bot["answer"] = admin_protocol.result(False, "no")
    elif answer:
        bot["outcome"](answer)
    assert ("Yes, stop it" in press(client, BRAIN).text) is stays


def test_running_work_is_only_shown_to_who_may_see_it(client, redis, monkeypatch):
    put_run(redis)
    assert "Running now" in page(client, "/") and "1 running</a>" in page(client, "/servers")
    real = auth.can
    monkeypatch.setattr(auth, "can", lambda user, action, guild_id=None:
                        action != "runs.read" and real(user, action, guild_id))
    assert "Running now" not in page(client, "/") and "1 running</a>" not in page(client, "/servers")
