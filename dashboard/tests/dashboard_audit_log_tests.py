"""The Audit log page: order, paging, the bounded look, the filters and what is
in Redis not being trusted. The log's writing side is dashboard_audit_tests.py."""
import json
import re
from datetime import datetime, timezone
from html import unescape

from classes import admin_protocol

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
    add(fake_redis, clock, "memories.read", target="user:1", detail="from a later phase")
    page = client.get("/audit").text
    rows = shown(page)
    assert [what for _, what in rows] == [
        "memories.read user:1",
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
