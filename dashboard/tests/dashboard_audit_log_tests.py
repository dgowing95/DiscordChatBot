"""The Audit log page: order, paging, the bounded look, the filters and what is
in Redis not being trusted. The log's writing side is dashboard_audit_tests.py."""
import json
import re
from datetime import datetime, timezone
from html import unescape

import pytest

from classes import admin_protocol

from dashboard import auth
from dashboard.views import audit_log

GUILD = "111111111111111111"
KEY = admin_protocol.key("test", admin_protocol.AUDIT)
REFUSED = admin_protocol.key("test", admin_protocol.REFUSED)


def run(awaitable):
    """A fake Redis call never waits, so no event loop is needed: a loop for
    each of hundreds of seeded values can hang on Windows."""
    try:
        awaitable.send(None)
    except StopIteration as done:
        return done.value
    raise AssertionError("it waited")


def add(fake_redis, clock, action="sign-in", by="123456789012345678", name="Ada", **fields):
    clock.advance(1)
    entry = admin_protocol.audit_fields(by=by, name=name, ip="203.0.113.7", action=action,
                                        now=clock(), **fields)
    run(fake_redis.xadd(KEY, entry))


def shown(page):
    return re.findall(r'class="audit-what">\s*<p><strong>(.*?)</strong> (.*?)</p>', page, re.DOTALL)


def link(page, words):
    found = re.search(r'href="([^"]*)">' + words + "<", page)
    return unescape(found[1]) if found else None


def test_newest_first_with_what_the_overview_says(client, fake_redis, clock):
    run(fake_redis.hset(admin_protocol.key("test", admin_protocol.GUILDS), GUILD,
                        json.dumps({"name": "Test server"})))
    add(fake_redis, clock)
    add(fake_redis, clock, "settings.save", target="BRAIN_MAX_TURNS", old="100", new="60", guild=GUILD)
    add(fake_redis, clock, "made.up", target="thing:1", detail="from a later phase")
    page = client.get("/audit").text
    rows = shown(page)
    assert [what for _, what in rows] == [
        "made.up thing:1",
        "changed Model turns per call from 100 to 60 in Test server",
        "signed in"]
    assert "203.0.113.7" in page and "Old value" in page and "from a later phase" in page
    # Looking changes nothing.
    assert run(fake_redis.xlen(KEY)) == 3


def test_pages_go_on_from_the_last_entry_shown(client, fake_redis, clock):
    for number in range(120):
        add(fake_redis, clock, name=f"n{number}")
    page = client.get("/audit").text
    seen = [who for who, _ in shown(page)]
    assert seen[0] == "n119" and len(seen) == 50
    while older := link(page, "Older entries"):
        page = client.get(older).text
        seen += [who for who, _ in shown(page)]
    assert seen == [f"n{number}" for number in range(119, -1, -1)]


def test_exactly_one_page_offers_no_older_one(client, fake_redis, clock):
    for _ in range(50):
        add(fake_redis, clock)
    assert link(client.get("/audit").text, "Older entries") is None


def test_a_rare_match_is_looked_for_a_bounded_way_at_a_time(client, fake_redis, clock, monkeypatch):
    monkeypatch.setattr(audit_log, "SCAN_MAX", 100)
    monkeypatch.setattr(audit_log, "BATCH", 40)
    add(fake_redis, clock, "blocked.add", target="blocked:5")
    for _ in range(250):
        add(fake_redis, clock)
    read = []
    real = fake_redis.xrevrange

    async def counting(*args, **kwargs):
        found = await real(*args, **kwargs)
        read.append(len(found))
        return found

    monkeypatch.setattr(fake_redis, "xrevrange", counting)
    page = client.get("/audit?action=blocked").text
    assert not shown(page) and "Nothing matched among the 100 entries" in page
    assert sum(read) <= 101
    further = link(page, "Look further back")
    assert "action=blocked" in further and "before=" in further
    page = client.get(further).text
    page = client.get(link(page, "Look further back")).text
    assert [what for _, what in shown(page)] == ["blocked user 5"]
    assert link(page, "Look further back") is None and link(page, "Older entries") is None


def test_filters(client, fake_redis, clock):
    clock.now -= 3 * 86400      # not forwards: the session would time out
    add(fake_redis, clock, name="Ada", by="1")
    clock.now += 3 * 86400
    add(fake_redis, clock, "settings.save", name="Bo", by="2", guild=GUILD, target="BRAIN_TIMEOUT")
    today = datetime.fromtimestamp(clock(), timezone.utc).date().isoformat()

    def who(query):
        return [name for name, _ in shown(client.get("/audit?" + query).text)]

    assert who("who=ada") == ["Ada"] and who("who=2") == ["Bo"]
    assert who("action=settings") == ["Bo"] and who("action=sign-in") == ["Ada"]
    assert who("action=sign") == []
    assert who(f"server={GUILD}") == ["Bo"]
    assert who(f"from={today}") == ["Bo"] and who(f"to={today}") == ["Bo", "Ada"]
    first = datetime.fromtimestamp(clock() - 3 * 86400, timezone.utc).date().isoformat()
    assert who(f"from={first}&to={first}") == ["Ada"]
    assert who("who=&action=&server=&from=&to=") == ["Bo", "Ada"]


def test_bad_filter_values_are_said_and_left_out(client, fake_redis, clock):
    add(fake_redis, clock)
    page = client.get("/audit", params={"action": "<x>", "server": "12", "from": "yesterday",
                                         "to": "0001-01-01", "before": "+"})
    assert page.status_code == 200 and len(shown(page.text)) == 1
    for words in ("That action", "That server", "first day is not a date",
                  "last day is not a date", "That position"):
        assert words in page.text
    assert "<x>" not in page.text
    assert client.get("/audit?to=9999-12-31&who=" + "a" * 500).status_code == 200


def test_the_log_is_not_trusted(client, fake_redis, clock):
    run(fake_redis.xadd(KEY, {"at": "inf", "name": "<b>bold</b>", "action": "<script>",
                              "new": "x" * 5000, "guild": "<i>"}))
    run(fake_redis.xadd(KEY, {"junk": "1"}))
    page = client.get("/audit")
    assert page.status_code == 200
    assert "<b>bold" not in page.text and "<script>" not in page.text and "<i>" not in page.text
    assert "x" * 501 not in page.text
    assert client.get("/audit?from=2000-01-01").status_code == 200


def test_refused_sign_ins_are_apart(client, fake_redis):
    for number in range(60):
        run(fake_redis.lpush(REFUSED, json.dumps(
            {"at": 1_800_000_000, "id": str(number), "name": f"<u>{number}</u>", "ip": "198.51.100.1"})))
    run(fake_redis.lpush(REFUSED, "not json"))
    page = client.get("/audit").text
    assert "Refused sign-ins" in page and "198.51.100.1" in page and "<u>" not in page
    assert "Not shown: 10 more" in page
    assert not shown(page)


def test_keys_of_the_wrong_type_are_said_not_an_error(client, fake_redis):
    run(fake_redis.set(KEY, "x"))
    run(fake_redis.set(REFUSED, "x"))
    page = client.get("/audit")
    assert page.status_code == 200
    assert "audit log cannot be read" in page.text and "refused sign-ins cannot be read" in page.text
    assert client.get("/").status_code == 200


def test_no_route_changes_the_log(web, client):
    for route in web.routes:
        if getattr(route, "path", "").startswith(("/audit", "/usage")):
            assert route.methods == {"GET"}, route.path
    assert 'href="/audit"' in client.get("/").text


def test_signed_out_sees_nothing(anon):
    assert anon.get("/audit").status_code == 303


@pytest.mark.parametrize("cursor", ["0-0", "18446744073709551616-1", "1-18446744073709551616", "x-1"])
def test_a_position_redis_would_refuse_starts_from_the_newest(client, fake_redis, clock, cursor):
    add(fake_redis, clock)
    reply = client.get(f"/audit?before={cursor}")
    assert reply.status_code == 200 and "position in the log was not understood" in reply.text
    assert len(shown(reply.text)) == 1


def test_any_position_redis_takes_is_read_on_from(client, fake_redis, clock):
    add(fake_redis, clock)
    page = client.get("/audit?before=18000000000000000000-18446744073709551615").text
    assert "not understood" not in page and len(shown(page)) == 1


def test_an_entry_about_a_server_one_may_not_see_is_left_out(client, fake_redis, clock, monkeypatch):
    add(fake_redis, clock, name="everywhere")
    add(fake_redis, clock, "chat.save", name="hidden", target="temperature", guild=GUILD)
    add(fake_redis, clock, "chat.save", name="seen", target="temperature", guild="222222222222222222")
    real = auth.can
    monkeypatch.setattr(auth, "can",
                        lambda user, action, guild_id=None: guild_id != GUILD and real(user, action, guild_id))
    assert [who for who, _ in shown(client.get("/audit").text)] == ["seen", "everywhere"]


@pytest.mark.parametrize("prefix,action,fields,words", [
    ("schedule", "schedule.pause", {"target": "a1", "detail": "rule"}, "paused a rule (a1)"),
    ("workspace.reset", "workspace.reset", {"new": "now"}, "reset the workspace"),
    ("brain.cancel", "brain.cancel", {"new": "stopped"}, "stopped a brain call"),
    ("workflow.cancel", "workflow.cancel", {"new": "stopped"}, "stopped a workflow"),
    ("skills", "skills.delete", {"target": "charts"}, "deleted skill charts"),
    ("memories", "memories.delete", {"target": "1", "detail": "1 memory"}, "deleted one memory of user 1"),
])
def test_each_later_action_reads_in_words_and_filters_by_its_suggestion(client, fake_redis, clock,
                                                                        prefix, action, fields, words):
    assert prefix in audit_log.ACTIONS
    add(fake_redis, clock)
    add(fake_redis, clock, action, **fields)
    assert [what for _, what in shown(client.get(f"/audit?action={prefix}").text)] == [words]


@pytest.mark.parametrize("path,key,method,words", [
    ("/audit", KEY, "xrevrange", "The audit log cannot be read"),
    ("/audit", REFUSED, "lrange", "The refused sign-ins cannot be read"),
    ("/", KEY, "xrevrange", "The record of changes could not be read"),
])
def test_text_that_is_not_utf8_is_said_and_never_an_error_page(client, fake_redis, monkeypatch,
                                                              path, key, method, words):
    real = getattr(fake_redis, method)

    async def undecodable(name, *args, **kwargs):
        if name == key:
            b"\xff".decode()
        return await real(name, *args, **kwargs)

    monkeypatch.setattr(fake_redis, method, undecodable)
    reply = client.get(path)
    assert reply.status_code == 200 and words in reply.text


def test_the_overview_says_when_the_record_cannot_be_read(client, fake_redis):
    run(fake_redis.set(KEY, "not a stream"))
    page = client.get("/").text
    assert "record of changes could not be read" in page and "Nothing has been changed yet" not in page
