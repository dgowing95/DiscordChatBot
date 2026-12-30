"""The Blocked users page (dashboard/views/blocked.py), on the real
settings_store, with the Python twin of its script (settings_script.py).

Run from the repo root: pytest dashboard/tests/dashboard_blocked_tests.py
"""
import asyncio
import hashlib
import json
import re

import pytest

import settings_script
from classes import admin_protocol

from dashboard import commands, settings_store

SETTINGS = "dcb:settings:v1:test:"
ADMIN = "dcb:admin:v1:test:"
NAME = "BLOCKED_USER_IDS"
ALICE = "222222222222222222"
BOB = "333333333333333333"
OPERATOR = "444444444444444444"
HTMX = {"HX-Request": "true"}


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def redis(fake_redis):
    """Core has filled the global hash, with no block list in it yet."""
    settings_script.register(fake_redis)
    run(fake_redis.hset(SETTINGS + "global", "QUEUE_WORKERS", "2"))
    run(fake_redis.set(ADMIN + "core", "{}"))   # the bot is reporting in
    return fake_redis


@pytest.fixture(autouse=True)
def bot(monkeypatch, fake_redis, admin_id):
    """Core's answer to user.lookup. `names` maps an id to a name, None to "no
    such user"; an id not in it gets no answer."""
    state = {"names": {}, "sent": []}

    async def send(kind, args, by):
        assert kind == "user.lookup" and by == admin_id
        user_id = args["user_id"]
        state["sent"].append(user_id)
        if user_id not in state["names"]:
            return {"ok": False, "text": commands.NO_ANSWER, "data": {}}
        name = state["names"][user_id]
        if name is None:
            return {"ok": False, "text": "No such user", "data": {}}
        return {"ok": True, "text": name, "data": {"id": user_id, "name": name}}

    monkeypatch.setattr(commands, "send", send)
    return state


def block(redis, text, where="global"):
    run(redis.hset(SETTINGS + where, NAME, text))


def stored(redis):
    return run(redis.hget(SETTINGS + "global", NAME))


def note(redis, user_id):
    return admin_protocol.load(run(redis.hget(SETTINGS + "notes", f"blocked:{user_id}")))


def name_is(redis, user_id, name, at):
    run(redis.hset(ADMIN + "users", user_id, admin_protocol.user_entry(name, now=at)))


def audit(redis, action=None):
    entries = [fields for _, fields in run(redis.xrange(ADMIN + "audit"))]
    return [e for e in entries if action is None or e["action"] == action]


def digest(text):
    """What a form carries for the stored text it was drawn with."""
    return "none" if text is None else hashlib.sha256(text.encode()).hexdigest()


def add(client, user_id, note_text="", expected=None, **kwargs):
    """`expected` is the stored list the form was drawn with, None for none."""
    data = {"user_id": user_id, "note": note_text, "expected_hash": digest(expected)}
    return client.post("/blocked", data=data, headers=HTMX, **kwargs)


def remove(client, user_id, expected=None):
    return client.post(f"/blocked/{user_id}/remove", data={"expected_hash": digest(expected)}, headers=HTMX)


# --- the page ---------------------------------------------------------------------
def test_an_empty_redis(client):
    page = client.get("/blocked")
    assert page.status_code == 200
    assert "0 blocked" in page.text and "Nobody is blocked" in page.text
    assert "They are never told." in page.text
    assert "Nothing is stored yet" in page.text and 'action="/blocked' not in page.text
    assert "add their Discord user id" not in page.text
    assert f'name="expected_hash"' not in page.text
    assert "<script>" not in page.text and "style=" not in page.text


def test_a_list(client, redis, clock, admin_id):
    block(redis, f"{ALICE},{BOB}")
    name_is(redis, ALICE, "Alice Example", clock.now)
    run(redis.hset(SETTINGS + "notes", f"blocked:{ALICE}",
                   json.dumps({"text": "<b>spam</b>", "by": admin_id, "at": "2027-01-15T08:00:00+00:00"})))
    run(redis.hset(SETTINGS + "notes", f"blocked:{BOB}",
                   json.dumps({"text": "old", "by": OPERATOR, "at": 1800000000})))
    name_is(redis, OPERATOR, "Other Operator", 0)
    page = client.get("/blocked").text
    assert "2 blocked" in page and "Alice Example" in page and ALICE in page
    assert "&lt;b&gt;spam&lt;/b&gt;" in page and "<b>spam</b>" not in page
    assert "Recorded by Test Admin, 2027-01-15 08:00 UTC" in page
    assert "Recorded by Other Operator, 2027-01-15 08:00 UTC" in page
    assert f'name="expected_hash" value="{digest(f"{ALICE},{BOB}")}"' in page
    assert f'hx-get="/blocked/{BOB}/name" hx-trigger="load"' in page
    assert f'hx-get="/blocked/{ALICE}/name"' not in page
    assert "also a dashboard admin" not in page


def test_the_charts_list_is_in_force_until_one_is_saved(client, redis):
    block(redis, ALICE, "chart")
    page = client.get("/blocked").text
    assert "1 blocked" in page and "list from the chart" in page
    add(client, BOB)
    assert stored(redis) == f"{ALICE},{BOB}"    # the chart's entry is not lost


def test_a_stored_empty_list_is_not_the_charts(client, redis):
    block(redis, ALICE, "chart")
    block(redis, "")
    assert "Nobody is blocked" in client.get("/blocked").text
    assert f'name="expected_hash" value="{digest("")}"' in client.get("/blocked").text
    add(client, BOB, expected="")
    assert stored(redis) == BOB


def test_an_admin_in_the_list_is_marked(client, redis, admin_id):
    assert add(client, admin_id).status_code == 200
    assert "also a dashboard admin" in client.get("/blocked").text


# --- adding -----------------------------------------------------------------------
def test_add(client, redis, admin_id):
    answer = add(client, f" {ALICE} ", "spamming the channel")
    assert answer.status_code == 200
    assert f"Blocked {ALICE}." in answer.text and 'id="blocked-body"' in answer.text
    assert "<html" not in answer.text
    assert f'name="expected_hash" value="{digest(ALICE)}"' in answer.text
    assert f'hx-get="/blocked/{ALICE}/name" hx-trigger="load"' in answer.text
    assert stored(redis) == ALICE
    assert note(redis, ALICE)["text"] == "spamming the channel" and note(redis, ALICE)["by"] == admin_id
    [entry] = audit(redis, "blocked.add")
    assert entry["target"] == ALICE and entry["detail"] == "spamming the channel"
    assert entry["by"] == admin_id
    assert [e["action"] for e in audit(redis)] == ["blocked.add"]


def test_add_without_a_note_still_records_who_and_when(client, redis, admin_id):
    add(client, ALICE)
    assert note(redis, ALICE)["text"] == "No reason given" and note(redis, ALICE)["by"] == admin_id
    assert audit(redis, "blocked.add")[0]["detail"] == ""


def test_a_left_over_note_does_not_keep_its_old_author(client, redis, admin_id):
    run(redis.hset(SETTINGS + "notes", f"blocked:{ALICE}",
                   json.dumps({"text": "spam", "by": OPERATOR, "at": "2020-01-01T00:00:00+00:00"})))
    add(client, ALICE, "spam")
    assert note(redis, ALICE)["by"] == admin_id


def test_a_plain_form(client, redis):
    csrf = client.headers.pop("X-CSRF-Token")
    answer = client.post("/blocked", data={"user_id": ALICE, "note": "", "csrf": csrf,
                                           "expected_hash": "none"})
    assert answer.status_code == 303 and answer.headers["location"] == "/blocked"
    assert stored(redis) == ALICE
    answer = client.post("/blocked", data={"user_id": "nope", "csrf": csrf})
    assert answer.status_code == 422 and "<html" in answer.text


@pytest.mark.parametrize("bad", ["", "abc", "1234", "01234567", "1" * 26, f"{ALICE} {BOB}",
                                 f"{ALICE},{BOB}", ",", "-123456", "<script>"])
def test_a_bad_id(client, redis, bad):
    answer = add(client, bad, "kept")
    assert answer.status_code == 422
    assert "field-error" in answer.text and 'value="kept"' in answer.text
    assert "<script>" not in answer.text
    assert stored(redis) is None and not audit(redis)


def test_a_note_too_long(client, redis):
    answer = add(client, ALICE, "x" * 301)
    assert answer.status_code == 422 and "300 characters" in answer.text
    assert stored(redis) is None
    assert add(client, ALICE, "x" * 300).status_code == 200


def test_already_blocked(client, redis):
    block(redis, ALICE)
    answer = add(client, ALICE, "again", expected=ALICE)
    assert answer.status_code == 200 and "already blocked" in answer.text
    assert stored(redis) == ALICE and note(redis, ALICE) is None and not audit(redis)


def test_a_plain_form_is_told_when_nothing_changed(client, redis):
    block(redis, BOB)
    csrf = client.headers["X-CSRF-Token"]
    answer = client.post("/blocked", data={"user_id": BOB, "expected_hash": digest(BOB), "csrf": csrf})
    assert answer.status_code == 200 and "already blocked" in answer.text and "<html" in answer.text
    answer = client.post(f"/blocked/{ALICE}/remove", data={"expected_hash": digest(BOB), "csrf": csrf})
    assert answer.status_code == 200 and "was not blocked" in answer.text


@pytest.mark.parametrize("drawn", ["", f"{ALICE},{BOB}", None])
def test_a_stale_form_writes_nothing(client, redis, drawn):
    """Drawn before the list became what it is: for an add and a remove."""
    block(redis, BOB)
    for answer in (add(client, OPERATOR, expected=drawn), remove(client, BOB, expected=drawn)):
        assert answer.status_code == 409 and "Someone else changed the list" in answer.text
        # Drawn again, so the next try is from what is stored.
        assert f'value="{digest(BOB)}"' in answer.text
    assert stored(redis) == BOB and not audit(redis)


@pytest.mark.parametrize("fields", [{}, {"expected": BOB}, {"expected_hash": ""}, {"expected_hash": BOB}])
def test_a_form_without_the_digest_is_a_conflict(client, redis, fields):
    block(redis, BOB)
    for path, data in (("/blocked", {"user_id": ALICE}), (f"/blocked/{BOB}/remove", {})):
        assert client.post(path, data={**data, **fields}, headers=HTMX).status_code == 409
    assert stored(redis) == BOB and not audit(redis)


def test_a_list_that_keeps_changing_is_reported(client, redis, monkeypatch):
    async def conflict(*args, **kwargs):
        return settings_store.Saved(False, "changed", conflict=True)

    monkeypatch.setattr(settings_store, "save", conflict)
    answer = add(client, ALICE, "spam")     # the list moved between the read and the write
    assert answer.status_code == 409 and "Someone else changed the list" in answer.text
    assert note(redis, ALICE) is None and not audit(redis)


@pytest.mark.parametrize("left, reason", [("origin", "stored settings are gone"),
                                          (None, "Nothing is stored yet")])
def test_locked_settings_are_said_up_front(client, redis, left, reason):
    run(redis.delete(SETTINGS + "global"))
    block(redis, ALICE, "chart")
    if left:
        run(redis.hset(SETTINGS + left, NAME, "{}"))
    if not left:
        run(redis.delete(SETTINGS + "chart"))
    page = client.get("/blocked").text
    assert reason in page
    assert 'action="/blocked' not in page and ">Remove</summary>" not in page and "Edit note" not in page
    answer = client.post(f"/blocked/{ALICE}/note", data={"note": "x"}, headers=HTMX)
    assert answer.status_code == 409 and reason in answer.text and note(redis, ALICE) is None


def test_lost_settings_are_not_written_into(client, redis):
    run(redis.delete(SETTINGS + "global"))
    block(redis, ALICE, "chart")
    answer = add(client, BOB)
    assert answer.status_code == 409 and "stored settings are gone" in answer.text
    assert stored(redis) is None and not audit(redis)


# --- removing and notes --------------------------------------------------------------
def test_remove(client, redis):
    add(client, ALICE, "spam")
    add(client, BOB, expected=ALICE)
    answer = remove(client, ALICE, expected=f"{ALICE},{BOB}")
    assert answer.status_code == 200 and f"Removed {ALICE}." in answer.text
    assert stored(redis) == BOB and note(redis, ALICE) is None
    [entry] = audit(redis, "blocked.remove")
    assert entry["target"] == ALICE and entry["detail"] == "spam"
    assert [e["action"] for e in audit(redis)] == ["blocked.add", "blocked.add", "blocked.remove"]


def test_remove_the_last_one_stores_an_empty_list(client, redis):
    block(redis, ALICE, "chart")
    answer = remove(client, ALICE)
    assert answer.status_code == 200 and stored(redis) == ""
    assert "Nobody is blocked" in answer.text


def test_remove_one_that_is_not_blocked(client, redis):
    block(redis, BOB)
    answer = remove(client, ALICE, expected=BOB)
    assert "was not blocked" in answer.text and not audit(redis)


def test_edit_the_note(client, redis):
    add(client, ALICE, "spam")
    answer = client.post(f"/blocked/{ALICE}/note", data={"note": "abuse"}, headers=HTMX)
    assert answer.status_code == 200 and note(redis, ALICE)["text"] == "abuse"
    assert [e["action"] for e in audit(redis)] == ["blocked.add", "blocked.note"]
    entry = audit(redis)[-1]
    assert (entry["target"], entry["old"], entry["new"], entry["detail"]) == (ALICE, "spam", "abuse", "abuse")
    client.post(f"/blocked/{ALICE}/note", data={"note": ""}, headers=HTMX)
    assert note(redis, ALICE)["text"] == "No reason given"
    long = client.post(f"/blocked/{ALICE}/note", data={"note": "x" * 301}, headers=HTMX)
    assert long.status_code == 422 and note(redis, ALICE)["text"] == "No reason given"
    other = client.post(f"/blocked/{BOB}/note", data={"note": "x"}, headers=HTMX)
    assert other.status_code == 409 and note(redis, BOB) is None


@pytest.mark.parametrize("path", ["/blocked/abc/remove", "/blocked/1234/note", "/blocked/012345/remove"])
def test_a_bad_id_in_the_address(client, redis, path):
    assert client.post(path, data={}, headers=HTMX).status_code == 404
    assert client.get("/blocked/abc/name").status_code == 404


# --- a list that cannot be read ---------------------------------------------------------
def test_an_invalid_stored_list_is_shown_and_left_alone(client, redis):
    bad = f"{ALICE},<script>alert(1)</script>"
    block(redis, bad)
    page = client.get("/blocked").text
    assert "cannot be read" in page and "import a settings file" in page and "Use chart value" not in page
    assert "&lt;script&gt;alert(1)" in page and "<script>alert" not in page
    assert 'action="/blocked' not in page
    for answer in (add(client, BOB, expected=bad),
                   remove(client, ALICE, expected=bad),
                   client.post(f"/blocked/{ALICE}/note", data={"note": "x"}, headers=HTMX)):
        assert answer.status_code == 409 and "not changed" in answer.text
    assert stored(redis) == bad and note(redis, ALICE) is None and not audit(redis)


def test_an_import_replaces_an_unreadable_list(client, redis):
    """What the page tells the operator to do."""
    block(redis, "nobody")
    text = json.dumps({"version": 1, "global": {NAME: ALICE}})
    answer = client.post("/settings/import", data={"data": text, "confirm": "1", f"had_{NAME}": "1",
                                                   f"expected_{NAME}": "nobody",
                                                   # Nobody knows who the bot's last good list holds.
                                                   "confirm_unblock": "unknown"})
    assert answer.status_code == 200 and stored(redis) == ALICE


# --- size ------------------------------------------------------------------------------
def test_the_page_grows_in_a_straight_line(client, redis):
    """A copy of the list in every row's form made 500 ids a 5.7 MB page."""
    def page(count):
        block(redis, ",".join(str(100_000_000_000_000_000 + n) for n in range(count)))
        return client.get("/blocked").text

    small, large = page(500), page(600)
    assert 'name="expected"' not in small
    assert len(small) < 1_200_000
    assert (len(large) - len(small)) / 100 < 2_200     # the same for every id added


# --- names ------------------------------------------------------------------------------
def test_a_fresh_name_needs_no_command(client, redis, clock, bot):
    name_is(redis, ALICE, "<i>Alice</i>", clock.now - 3600)
    answer = client.get(f"/blocked/{ALICE}/name")
    assert "&lt;i&gt;Alice&lt;/i&gt;" in answer.text and not bot["sent"]


def test_a_stale_name_is_asked_for_once(client, redis, clock, bot):
    name_is(redis, ALICE, "Old Name", clock.now - 90000)
    block(redis, ALICE)
    page = client.get("/blocked").text
    assert "Old Name" not in page and f'hx-get="/blocked/{ALICE}/name"' in page
    bot["names"][ALICE] = "New Name"
    assert "New Name" in client.get(f"/blocked/{ALICE}/name").text
    assert bot["sent"] == [ALICE] and not audit(redis)


@pytest.mark.parametrize("answer, shown", [({ALICE: None}, "Unknown user"),
                                           ({}, f"{ALICE} (name unavailable)")])
def test_one_command_a_minute(client, redis, clock, bot, answer, shown):
    bot["names"] = answer
    for _ in range(3):
        assert shown in client.get(f"/blocked/{ALICE}/name").text
    assert bot["sent"] == [ALICE]
    clock.advance(61)
    client.get(f"/blocked/{ALICE}/name")
    assert bot["sent"] == [ALICE, ALICE]


def test_a_lookup_already_under_way_is_waited_for(client, redis, bot):
    run(redis.set(ADMIN + f"rate:lookup:{ALICE}", "pending", ex=60))
    answer = client.get(f"/blocked/{ALICE}/name").text
    assert 'hx-trigger="load delay:2s"' in answer and not bot["sent"]


def test_a_lookup_does_not_keep_the_session_alive(client, redis, clock, settings):
    clock.advance(settings.idle_seconds - 10)
    assert client.get(f"/blocked/{ALICE}/name").status_code == 200
    clock.advance(20)
    assert client.get("/blocked").status_code == 303


def test_a_bot_that_is_not_reporting_is_not_waited_for(client, redis, bot):
    run(redis.delete(ADMIN + "core"))
    assert "(name unavailable)" in client.get(f"/blocked/{ALICE}/name").text
    assert not bot["sent"]


def test_only_25_names_load_by_themselves(client, redis):
    ids = [str(500000000000000000 + i) for i in range(30)]
    block(redis, ",".join(ids))
    page = client.get("/blocked").text
    assert page.count('hx-trigger="load"') == 25 and page.count(">Look up</button>") == 5
    # One just added loads however far down it sorts.
    answer = add(client, "900000000000000000", expected=",".join(ids)).text
    assert answer.count('hx-trigger="load"') == 26
    assert 'hx-get="/blocked/900000000000000000/name" hx-trigger="load"' in answer


def test_signed_out(anon):
    for response in (anon.get("/blocked"), anon.get(f"/blocked/{ALICE}/name")):
        assert response.status_code == 303 and response.headers["location"].startswith("/login")
