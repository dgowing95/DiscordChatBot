"""The Requests page: the open feature requests, Approve and Refuse.

Run from the repo root: pytest dashboard/tests/dashboard_requests_tests.py
"""
import asyncio
import json
import re

import pytest

import settings_script
from classes import feature_requests

PREFIX = "dcb:settings:v1:test:"
REQUESTS = "dcb:admin:v1:test:requests"
GUILD = "222222222222222222"
OTHER = "333333333333333333"
USER = "444444444444444444"
ADMIN = "123456789012345678"
HX = {"HX-Request": "true"}
CHART = {"SKILLS_ENABLED": "0", "IMAGE_GEN_ENABLED": "1", "VOICE_ENABLED": "0", "EVENTS_ENABLED": "0"}


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def redis(fake_redis):
    return settings_script.register(fake_redis)


def put(redis, part, **values):
    run(redis.hset(PREFIX + part, mapping=values))


@pytest.fixture
def started(redis):
    put(redis, "chart", **CHART)
    put(redis, "global", **CHART)
    run(redis.hset("dcb:admin:v1:test:guilds", GUILD, json.dumps({"name": "Placeholder Server"})))
    return redis


def ask(redis, clock, feature="skills", guild=GUILD, name="Placeholder Member"):
    assert run(feature_requests.request(redis, "test", guild_id=guild, feature=feature, user_id=USER,
                                        user_name=name, now=clock())) == feature_requests.REQUESTED


def stored(redis, feature="skills", guild=GUILD):
    return run(feature_requests.get(redis, "test", guild, feature))


def override(redis, guild=GUILD):
    return run(redis.hgetall(PREFIX + "guild:" + guild))


def audit_log(redis):
    return [fields for _, fields in run(redis.xrange("dcb:admin:v1:test:audit"))]


def drawn(page: str, action: str, feature="skills", guild=GUILD) -> dict:
    """The hidden fields of one form, as a browser would send them."""
    form = re.search(rf'<form [^>]*action="/requests/{guild}/{feature}/{action}".*?</form>', page, re.DOTALL)
    assert form, f"no {action} form"
    return dict(re.findall(r'name="(\w+)" value="([^"]*)"', form.group(0)))


def press(client, action, data, feature="skills", guild=GUILD, **kwargs):
    return client.post(f"/requests/{guild}/{feature}/{action}", data=data, **kwargs)


# --- the list -------------------------------------------------------------------------
def test_the_empty_list(client, started):
    page = client.get("/requests").text
    assert "No open requests" in page and "0 open" in page
    assert 'aria-current="page">Requests</a>' in page


def test_the_list_is_oldest_first(client, started, clock):
    ask(started, clock, "events", guild=OTHER)
    clock.advance(60)
    ask(started, clock, "skills")
    page = client.get("/requests").text
    assert page.index(f"request-{OTHER}-events") < page.index(f"request-{GUILD}-skills")
    assert "Server events" in page and "Skills" in page and "Placeholder Server" in page
    assert f">{OTHER}</a>" in page and "Placeholder Member" in page and USER in page
    assert "2027-01-15" in page and "again for 7 days" in page and ">already on<" not in page


# --- approve and refuse ---------------------------------------------------------------
@pytest.mark.parametrize("headers", [HX, {}])
def test_approve(client, started, clock, headers):
    ask(started, clock)
    data = drawn(client.get("/requests").text, "approve")
    reply = press(client, "approve", data, headers=headers)
    assert reply.status_code == (200 if headers else 303)
    assert override(started) == {"SKILLS_ENABLED": "1"}
    request = stored(started)
    assert request.state == feature_requests.APPROVED and request.decided_by == ADMIN
    [entry] = audit_log(started)
    assert entry["action"] == "requests.approve" and entry["target"] == "skills"
    assert entry["guild"] == GUILD and entry["new"] == "approved"
    assert "No open requests" in client.get("/requests").text
    assert "approved the request for Skills in Placeholder Server" in client.get("/").text


def test_approve_over_a_server_switched_off(client, started, clock):
    put(started, "guild:" + GUILD, SKILLS_ENABLED="0")
    ask(started, clock)
    data = drawn(client.get("/requests").text, "approve")
    assert data["expected"] == "0" and press(client, "approve", data, headers=HX).status_code == 200
    assert override(started) == {"SKILLS_ENABLED": "1"}


@pytest.mark.parametrize("headers", [HX, {}])
def test_refuse(client, started, clock, headers):
    ask(started, clock)
    reply = press(client, "refuse", drawn(client.get("/requests").text, "refuse"), headers=headers)
    assert reply.status_code == (200 if headers else 303)
    assert stored(started).state == feature_requests.REFUSED and override(started) == {}
    [entry] = audit_log(started)
    assert entry["action"] == "requests.refuse" and entry["target"] == "skills" and entry["guild"] == GUILD
    assert "refused the request for Skills" in client.get("/").text


def test_an_already_on_request_is_closed_without_a_setting(client, started, clock):
    put(started, "guild:" + GUILD, SKILLS_ENABLED="1")
    ask(started, clock)
    page = client.get("/requests").text
    assert ">already on<" in page and "Close as approved" in page and "/refuse" not in page
    rev = run(started.get(PREFIX + "rev"))
    assert press(client, "approve", drawn(page, "approve"), headers=HX).status_code == 200
    assert stored(started).state == feature_requests.APPROVED
    assert override(started) == {"SKILLS_ENABLED": "1"} and run(started.get(PREFIX + "rev")) == rev
    [entry] = audit_log(started)
    assert entry["action"] == "requests.approve" and entry["detail"] == "it was already on"


# --- conflicts ------------------------------------------------------------------------
def nothing_done(redis):
    assert override(redis) == {} and audit_log(redis) == []


@pytest.mark.parametrize("action", ["approve", "refuse"])
@pytest.mark.parametrize("headers", [HX, {}])
def test_decided_meanwhile(client, started, clock, action, headers):
    ask(started, clock)
    data = drawn(client.get("/requests").text, action)
    run(feature_requests.decide(started, "test", guild_id=GUILD, feature="skills", approve=False, by=ADMIN,
                                now=clock()))
    reply = press(client, action, data, headers=headers)
    assert reply.status_code == 409 and "Nothing was done" in reply.text
    assert stored(started).state == feature_requests.REFUSED
    nothing_done(started)


@pytest.mark.parametrize("action", ["approve", "refuse"])
def test_replaced_by_a_newer_request(client, started, clock, action):
    ask(started, clock)
    data = drawn(client.get("/requests").text, action)
    run(started.hdel(REQUESTS, f"{GUILD}:skills"))
    clock.advance(5)
    ask(started, clock)
    reply = press(client, action, data, headers=HX)
    assert reply.status_code == 409 and "replaced by a newer one" in reply.text
    assert stored(started).state == feature_requests.OPEN
    nothing_done(started)


@pytest.mark.parametrize("action", ["approve", "refuse"])
def test_switched_on_since_the_page_was_drawn(client, started, clock, action):
    ask(started, clock)
    data = drawn(client.get("/requests").text, action)
    put(started, "global", SKILLS_ENABLED="1")
    reply = press(client, action, data, headers=HX)
    assert reply.status_code == 409 and "since the page was drawn" in reply.text
    assert stored(started).state == feature_requests.OPEN and "Close as approved" in reply.text
    nothing_done(started)


def test_a_feature_the_chart_did_not_install(client, started, clock):
    ask(started, clock, "voice")
    page = client.get("/requests").text
    assert "The chart did not install this" in page and "/approve" not in page
    data = drawn(page, "refuse", "voice")
    reply = press(client, "approve", data, feature="voice", headers=HX)
    assert reply.status_code == 409 and "did not install" in reply.text
    assert stored(started, "voice").state == feature_requests.OPEN
    nothing_done(started)


def test_lost_settings_leave_the_request_open(client, started, clock):
    ask(started, clock)
    data = drawn(client.get("/requests").text, "approve")
    run(started.delete(PREFIX + "global"))
    reply = press(client, "approve", data, headers=HX)
    assert reply.status_code == 409 and "gone from Redis" in reply.text and "/approve" not in reply.text
    assert stored(started).state == feature_requests.OPEN
    nothing_done(started)


def test_a_request_that_could_not_be_closed(client, started, clock, monkeypatch):
    ask(started, clock)
    data = drawn(client.get("/requests").text, "approve")
    decide = feature_requests.decide

    async def fails(*args, **kwargs):
        raise RuntimeError("busy")

    monkeypatch.setattr(feature_requests, "decide", fails)
    reply = press(client, "approve", data, headers=HX)
    assert reply.status_code == 409 and "could not be closed" in reply.text
    assert override(started) == {"SKILLS_ENABLED": "1"} and stored(started).state == feature_requests.OPEN
    monkeypatch.setattr(feature_requests, "decide", decide)
    # The same press again changes nothing; the redrawn row closes it.
    assert press(client, "approve", data, headers=HX).status_code == 409
    closing = drawn(reply.text, "approve")
    assert press(client, "approve", closing, headers=HX).status_code == 200
    assert stored(started).state == feature_requests.APPROVED
    assert [e["detail"] for e in audit_log(started)] == ["switched on for the server", "it was already on"]


def test_a_key_of_the_wrong_type(client, started):
    run(started.set(REQUESTS, "text"))
    page = client.get("/requests")
    assert page.status_code == 200 and "cannot be read" in page.text
    overview = client.get("/")
    assert overview.status_code == 200 and "feature requests cannot be read" in overview.text
    reply = press(client, "refuse", {"by": USER, "at": "1.0", "was_on": "0"}, headers=HX)
    assert reply.status_code == 409 and "cannot be read" in reply.text


# --- refusals and hostile values -------------------------------------------------------
def test_hostile_names_are_text(client, started, clock):
    ask(started, clock, name='<script>x</script>"')
    run(started.hset("dcb:admin:v1:test:guilds", GUILD, json.dumps({"name": "<script>y</script>"})))
    page = client.get("/requests").text
    assert "<script>x" not in page and "<script>y" not in page and "&lt;script&gt;x" in page


@pytest.mark.parametrize("guild, feature", [("abc", "skills"), ("12345", "skills"), (GUILD, "nothing")])
def test_a_bad_address_is_not_found(client, started, guild, feature):
    assert press(client, "approve", {}, feature=feature, guild=guild).status_code == 404
    assert press(client, "refuse", {}, feature=feature, guild=guild).status_code == 404


@pytest.mark.parametrize("action", ["approve", "refuse"])
def test_csrf_and_signed_out(client, anon, started, clock, settings, action):
    ask(started, clock)
    data = drawn(client.get("/requests").text, action)
    data.pop("csrf")
    reply = press(anon, action, data, headers={"Origin": settings.origin})
    assert reply.status_code == 303 and reply.headers["location"].startswith("/login")
    del client.headers["X-CSRF-Token"]
    assert press(client, action, data).status_code == 403
    assert stored(started).state == feature_requests.OPEN
    nothing_done(started)


# --- the Overview ----------------------------------------------------------------------
def test_the_overview_counts_open_requests(client, started, clock):
    assert 'href="/requests">Answer' not in client.get("/").text
    ask(started, clock)
    assert "1 feature request is waiting" in client.get("/").text
    ask(started, clock, "events")
    page = client.get("/").text
    assert "2 feature requests are waiting" in page and 'href="/requests">Answer on Requests</a>' in page


def test_closed_by_someone_else_after_the_switch(client, started, clock, monkeypatch):
    ask(started, clock)
    data = drawn(client.get("/requests").text, "approve")

    async def closed(*args, **kwargs):
        return feature_requests.NOT_OPEN

    monkeypatch.setattr(feature_requests, "decide", closed)
    reply = press(client, "approve", data, headers=HX)
    assert reply.status_code == 409 and "already closed the request" in reply.text
    assert override(started) == {"SKILLS_ENABLED": "1"} and len(audit_log(started)) == 1


def test_a_refusal_that_could_not_be_saved(client, started, clock, monkeypatch):
    ask(started, clock)
    data = drawn(client.get("/requests").text, "refuse")

    async def fails(*args, **kwargs):
        raise RuntimeError("busy")

    monkeypatch.setattr(feature_requests, "decide", fails)
    reply = press(client, "refuse", data, headers=HX)
    assert reply.status_code == 409 and "could not be saved" in reply.text
    nothing_done(started)


# --- what a forged or late press must not do ---------------------------------------------
def test_approve_acts_on_the_override_the_page_showed(client, started, clock):
    ask(started, clock)
    data = drawn(client.get("/requests").text, "approve")
    put(started, "guild:" + GUILD, SKILLS_ENABLED="0")     # written after the page was drawn
    reply = press(client, "approve", data, headers=HX)
    assert reply.status_code == 409
    assert override(started) == {"SKILLS_ENABLED": "0"} and audit_log(started) == []
    assert stored(started).state == feature_requests.OPEN


def test_a_feature_that_is_on_cannot_be_refused(client, started, clock):
    ask(started, clock)
    data = drawn(client.get("/requests").text, "refuse")
    put(started, "global", SKILLS_ENABLED="1")
    reply = press(client, "refuse", {**data, "was_on": "1"}, headers=HX)
    assert reply.status_code == 409 and stored(started).state == feature_requests.OPEN
    nothing_done(started)


@pytest.mark.parametrize("action", ["approve", "refuse"])
def test_another_members_request_is_not_decided(client, started, clock, action):
    ask(started, clock)
    data = drawn(client.get("/requests").text, action)
    reply = press(client, action, {**data, "by": "555555555555555555"}, headers=HX)
    assert reply.status_code == 409 and stored(started).state == feature_requests.OPEN
    nothing_done(started)


@pytest.mark.parametrize("action", ["approve", "refuse"])
def test_a_newer_request_arriving_during_the_press_stays_open(client, started, clock, monkeypatch, action):
    ask(started, clock)
    data = drawn(client.get("/requests").text, action)
    decide = feature_requests.decide

    async def replaced_first(*args, **kwargs):
        await started.hdel(REQUESTS, f"{GUILD}:skills")
        await feature_requests.request(started, "test", guild_id=GUILD, feature="skills", user_id=USER,
                                       user_name="Placeholder Member", now=clock() + 5)
        return await decide(*args, **kwargs)

    monkeypatch.setattr(feature_requests, "decide", replaced_first)
    reply = press(client, action, data, headers=HX)
    assert reply.status_code == 409 and "newer one" in reply.text
    assert stored(started).state == feature_requests.OPEN


def test_a_request_from_no_real_server_id_is_not_listed(client, started, clock):
    ask(started, clock, guild="12345")
    page = client.get("/requests").text
    assert "No open requests" in page and "12345/skills" not in page
    assert "feature request is waiting" not in client.get("/").text
