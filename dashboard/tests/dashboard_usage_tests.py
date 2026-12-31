"""The usage counters' writing (classes/usage_counters.py) and the Usage page
that reads them, on the fake Redis. Where each thing is counted is in
core/tests/usage_counting_tests.py."""
import asyncio
from types import SimpleNamespace

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from classes import admin_protocol, usage_counters as usage

from dashboard import auth

GUILD, OTHER = "111111111111111111", "222222222222222222"


def run(awaitable):
    """A fake Redis call or a flush never waits, so no event loop is needed:
    a loop for each of hundreds of seeded values can hang on Windows."""
    try:
        awaitable.send(None)
    except StopIteration as done:
        return done.value
    raise AssertionError("it waited")


def day(clock, back=0):
    return usage.date_of(clock() - back * 86400)


@pytest.fixture
def counters(fake_redis, clock):
    started = usage.start(fake_redis, clock=clock)
    yield started
    usage.stop()


def tally(inp=0, out=0, cost=None):
    return SimpleNamespace(input=inp, output=out, cost=cost)


def test_a_flush_writes_the_server_the_total_and_the_list(counters, fake_redis, clock):
    usage.count("messages", GUILD)
    usage.count("messages", GUILD)
    usage.count_tokens(tally(100, 5, 0.25), GUILD)
    usage.count_tokens(tally(1, 0, 0.5), OTHER)
    run(counters.flush())
    key = usage.day_key(GUILD, day(clock))
    assert fake_redis.data[key] == {"messages": "2", "tokens_in": "100", "tokens_out": "5",
                                    "cost": "0.25"}
    total = fake_redis.data[usage.day_key(usage.ALL, day(clock))]
    assert total["tokens_in"] == "101" and float(total["cost"]) == 0.75
    assert fake_redis.data[usage.SERVERS_KEY] == {GUILD: day(clock), OTHER: day(clock)}
    assert run(fake_redis.ttl(key)) == 90 * 86400
    # Nothing left: a second flush writes nothing.
    run(counters.flush())
    assert fake_redis.data[key]["messages"] == "2"


def test_an_outage_keeps_the_numbers_for_the_next_flush(counters, fake_redis, clock, monkeypatch):
    real = fake_redis.pipeline

    def down(transaction=True):
        raise RedisConnectionError("down")

    usage.count("replies", GUILD)
    monkeypatch.setattr(fake_redis, "pipeline", down)
    with pytest.raises(RedisConnectionError):
        run(counters.flush())
    usage.count("replies", GUILD)
    monkeypatch.setattr(fake_redis, "pipeline", real)
    run(counters.flush())
    assert fake_redis.data[usage.day_key(GUILD, day(clock))] == {"replies": "2"}


def test_a_write_whose_answer_was_lost_is_not_written_again(counters, fake_redis, clock, monkeypatch):
    real = fake_redis.pipeline

    def lost(transaction=True):
        pipe = real(transaction)
        execute = pipe.execute

        async def applied_but_unanswered(*args, **kwargs):
            await execute(*args, **kwargs)
            raise RedisConnectionError("no answer")

        pipe.execute = applied_but_unanswered
        return pipe

    usage.count("replies", GUILD)
    monkeypatch.setattr(fake_redis, "pipeline", lost)
    with pytest.raises(RedisConnectionError):
        run(counters.flush())
    monkeypatch.setattr(fake_redis, "pipeline", real)
    usage.count("messages", GUILD)
    run(counters.flush())
    assert fake_redis.data[usage.day_key(GUILD, day(clock))] == {"replies": "1", "messages": "1"}


def test_what_waits_is_bounded(counters, monkeypatch):
    monkeypatch.setattr(usage, "MAX_BUCKETS", 3)
    for server in range(1, 20):
        usage.count("messages", server)
    assert len(counters._pending) == 3
    usage.count("messages", 1)      # a bucket already there still counts
    assert sum(b["messages"] for (s, _), b in counters._pending.items() if s == "1") == 2


def test_close_writes_and_never_raises(counters, fake_redis, clock, monkeypatch):
    usage.count("messages", GUILD)
    asyncio.run(counters.close())
    assert usage.day_key(GUILD, day(clock)) in fake_redis.data
    usage.count("messages", GUILD)
    monkeypatch.setattr(fake_redis, "pipeline", lambda transaction=True: 1 / 0)
    asyncio.run(counters.close())


# --- the page ----------------------------------------------------------------------

def seed(fake_redis, clock, server, back=0, **fields):
    run(fake_redis.hset(usage.day_key(server, day(clock, back)),
                        mapping={name: str(value) for name, value in fields.items()}))
    if server != usage.ALL:
        stored = fake_redis.data.get(usage.SERVERS_KEY, {})
        newest = max(day(clock, back), stored.get(server, ""))
        run(fake_redis.hset(usage.SERVERS_KEY, server, newest))


def name_server(fake_redis, guild_id, name):
    key = admin_protocol.key("test", admin_protocol.GUILDS)
    run(fake_redis.hset(key, guild_id, '{"name": "%s"}' % name))


def test_the_page_adds_up_servers_and_days(client, fake_redis, clock):
    name_server(fake_redis, GUILD, "Test server")
    seed(fake_redis, clock, GUILD, 0, messages=2, tokens_in=1000, cost=0.5)
    seed(fake_redis, clock, GUILD, 1, messages=3)
    seed(fake_redis, clock, GUILD, 20, messages=100)
    seed(fake_redis, clock, usage.NO_SERVER, 0, images=1)
    seed(fake_redis, clock, usage.ALL, 0, messages=2, tokens_in=1234)
    page = client.get("/usage").text
    assert f'<a href="/usage/{GUILD}?days=7">Test server</a>' in page and "No server" in page
    assert '<td class="num">5</td>' in page and "$0.5000" in page and "1,234" in page
    assert "not reported" in page and "Days are UTC" in page
    assert '<td class="num">105</td>' in client.get("/usage?days=30").text

    one = client.get(f"/usage/{GUILD}?days=30").text
    assert "Test server" in one and day(clock, 20) in one and '<span class="stat-value">105</span>' in one
    assert client.get("/usage/none").status_code == 200
    assert client.get("/usage/abc").status_code == 404
    assert client.get("/usage?days=9999&page=x").status_code == 200


def test_a_request_reads_a_bounded_number_of_keys(client, fake_redis, clock, monkeypatch):
    servers = [str(300000000000000000 + n) for n in range(60)]
    for server in servers:
        seed(fake_redis, clock, server, messages=1)
    reads = []
    real = fake_redis.hgetall

    async def counting(name):
        reads.append(name)
        return await real(name)

    monkeypatch.setattr(fake_redis, "hgetall", counting)
    for days, per_page in ((7, 50), (30, 19), (90, 5)):
        reads.clear()
        page = client.get(f"/usage?days={days}").text
        assert len([n for n in reads if n.startswith(usage.PREFIX)]) <= 600 + 1
        assert page.count('<a href="/usage/3') == per_page
        assert f"Not shown: {60 - per_page} more" in page
    assert client.get("/usage?days=7&page=2").text.count('<a href="/usage/3') == 10


def test_stored_values_are_not_trusted(client, fake_redis, clock):
    seed(fake_redis, clock, GUILD, 0, messages="nan", replies="-5", images="1e999",
         tokens_in="<b>x</b>", cost="inf")
    run(fake_redis.set(usage.day_key(OTHER, day(clock)), "not a hash"))
    run(fake_redis.hset(usage.SERVERS_KEY, mapping={OTHER: day(clock), "<script>": day(clock),
                                                    "333333333333333333": "junk"}))
    name_server(fake_redis, GUILD, "<i>name</i>")
    page = client.get("/usage")
    assert page.status_code == 200
    assert "<b>" not in page.text and "<i>name" not in page.text and "<script>" not in page.text
    assert "could not be read" in page.text and "333333333333333333" not in page.text
    run(fake_redis.delete(usage.SERVERS_KEY))
    run(fake_redis.set(usage.SERVERS_KEY, "x"))
    assert "list of servers with usage cannot be read" in client.get("/usage").text


def test_signed_out_sees_nothing(anon):
    for path in ("/usage", f"/usage/{GUILD}"):
        assert anon.get(path).status_code == 303


def test_each_server_is_asked_about_by_its_id(client, fake_redis, clock, monkeypatch):
    seed(fake_redis, clock, GUILD, messages=1)
    seed(fake_redis, clock, OTHER, messages=1)
    asked = []

    def can(user, action, guild_id=None):
        asked.append((action, guild_id))
        return guild_id != OTHER

    monkeypatch.setattr(auth, "can", can)
    page = client.get("/usage").text
    assert f"/usage/{GUILD}" in page and f"/usage/{OTHER}" not in page
    asked.clear()
    assert client.get(f"/usage/{OTHER}").status_code == 403
    assert asked == [("usage.read", OTHER)]


def test_a_day_that_is_not_text_is_left_out_and_the_rest_shown(client, fake_redis, clock, monkeypatch):
    seed(fake_redis, clock, usage.ALL, messages=7)
    seed(fake_redis, clock, GUILD, messages=7)
    bad = usage.day_key(GUILD, day(clock, 1))
    real = fake_redis.hgetall

    async def hgetall(name):
        if name == bad:
            b"\xff".decode()
        return await real(name)

    monkeypatch.setattr(fake_redis, "hgetall", hgetall)
    reply = client.get("/usage")
    assert reply.status_code == 200 and GUILD in reply.text and "could not be read" in reply.text


def test_a_marker_of_another_type_does_not_stop_the_counts(fake_redis):
    counters = usage.UsageCounters(fake_redis)
    run(fake_redis.rpush(counters._marker, "x"))
    counters.add(GUILD, {"messages": 1})
    run(counters.flush())
    assert run(fake_redis.hgetall(usage.day_key(GUILD, usage.date_of(counters.clock()))))["messages"] == "1"
