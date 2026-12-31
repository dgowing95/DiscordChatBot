"""The Memories tab: who is listed, that no look goes unrecorded, and that a
delete takes only what the page showed.

Run from the repo root: pytest dashboard/tests/dashboard_memories_tests.py
"""
import asyncio
import hashlib
import json

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import WatchError

from classes import admin_protocol
from classes.user_memory import UserMemory

from dashboard import memory_store, redis_store

GUILD = "222222222222222222"
OTHER = "333333333333333333"
USER = "555555555555555555"
BASE = f"/servers/{GUILD}/memories"
PERSON = f"{BASE}/{USER}"
SECRET = "keeps a pet axolotl"


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def redis(fake_redis):
    run(fake_redis.hset("dcb:admin:v1:test:guilds", GUILD, json.dumps({"name": "Placeholder Server"})))
    return fake_redis


def remember(redis, *memories, user=USER, guild=GUILD):
    run(redis.set(f"guild:{guild}:user:{user}", json.dumps(list(memories))))


def stored(redis, user=USER):
    return run(redis.get(f"guild:{GUILD}:user:{user}"))


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def audit_log(redis):
    return [fields for _, fields in run(redis.xrange("dcb:admin:v1:test:audit"))]


def test_the_list_shows_people_and_counts_and_no_text(client, redis, clock):
    remember(redis, SECRET, "second")
    remember(redis, "elsewhere", user="666666666666666666", guild=OTHER)
    remember(redis, user="777777777777777777")     # the last one removed
    run(redis.set(f"guild:{GUILD}:user:not-an-id", "[]"))
    run(redis.hset("dcb:admin:v1:test:users", USER,
                   admin_protocol.user_entry("Placeholder Person", now=clock.now)))
    page = client.get(BASE).text
    assert "Placeholder Person" in page and "2 memories" in page and f'href="{PERSON}"' in page
    assert SECRET not in page and "666666666666666666" not in page and "777777777777777777" not in page
    assert audit_log(redis) == []


def test_every_look_is_recorded_without_the_text(client, redis):
    remember(redis, "first words", SECRET)
    page = client.get(PERSON).text
    assert page.index(SECRET) < page.index("first words")
    assert "recorded in the audit log" in page
    main = page.split("<main")[1]
    assert "hx-get" not in main and "hx-trigger" not in main
    client.get(PERSON)
    entries = audit_log(redis)
    assert [(e["action"], e["target"], e["guild"]) for e in entries] == [("memories.read", USER, GUILD)] * 2
    assert SECRET not in json.dumps(entries)
    assert "looked at the memories of user" in client.get("/").text


def test_a_look_that_cannot_be_recorded_shows_nothing(client, redis, monkeypatch):
    remember(redis, SECRET)

    async def refuse(*args, **kwargs):
        raise RedisConnectionError("down")

    monkeypatch.setattr(redis, "xadd", refuse)
    reply = client.get(PERSON)
    assert reply.status_code == 503 and SECRET not in reply.text and "could not be written" in reply.text


@pytest.mark.parametrize("header", ["Sec-Purpose", "Purpose", "X-Moz"])
def test_a_prefetch_is_refused(client, redis, header):
    remember(redis, SECRET)
    reply = client.get(PERSON, headers={header: "prefetch"})
    assert reply.status_code == 503 and SECRET not in reply.text and audit_log(redis) == []


def test_delete_one_takes_that_memory_and_no_other(client, redis):
    remember(redis, "first", SECRET)
    client.get(PERSON)
    remember(redis, "new one", "first", SECRET)     # saved after the page was drawn
    reply = client.post(PERSON + "/delete", data={"memory": sha(SECRET)})
    assert reply.status_code == 303 and reply.headers["location"] == PERSON + "?notice=deleted"
    assert json.loads(stored(redis)) == ["new one", "first"]
    entry = audit_log(redis)[-1]
    assert (entry["action"], entry["target"], entry["detail"]) == ("memories.delete", USER, "1 memory")
    assert SECRET not in json.dumps(audit_log(redis))
    page = client.get("/audit?action=memories").text
    assert "deleted one memory of user" in page and SECRET not in page


def test_a_memory_already_gone_deletes_nothing(client, redis):
    remember(redis, "first")
    reply = client.post(PERSON + "/delete", data={"memory": sha("another")})
    assert reply.headers["location"] == PERSON + "?notice=gone"
    assert json.loads(stored(redis)) == ["first"] and audit_log(redis) == []


def test_delete_all_only_what_the_page_showed(client, redis):
    remember(redis, "first", SECRET)
    drawn = sha(stored(redis))
    assert drawn in client.get(PERSON).text
    remember(redis, "first", SECRET, "saved meanwhile")
    reply = client.post(PERSON + "/delete-all", data={"drawn": drawn})
    assert reply.headers["location"] == PERSON + "?notice=conflict"
    assert len(json.loads(stored(redis))) == 3
    assert [e["action"] for e in audit_log(redis)] == ["memories.read"]

    reply = client.post(PERSON + "/delete-all", data={"drawn": sha(stored(redis))})
    assert reply.headers["location"] == BASE + "?notice=cleared" and stored(redis) is None
    entry = audit_log(redis)[-1]
    assert (entry["action"], entry["detail"]) == ("memories.delete_all", "3 memories")
    assert "All their memories are deleted" in client.get(BASE + "?notice=cleared").text


def test_the_delete_and_the_bots_save_do_not_undo_each_other(redis, monkeypatch):
    remember(redis, "first", SECRET)
    real = redis.pipeline

    def pipeline(transaction=True):
        """Gives the other change a turn after each read and before each write."""
        pipe = real(transaction)
        watch, execute = pipe.watch, pipe.execute

        async def slow_watch(*keys):
            await watch(*keys)
            fetch = redis.get

            async def get(name):
                value = await fetch(name)
                await asyncio.sleep(0)
                return value
            monkeypatch.setattr(redis, "get", get)

        async def slow_execute(*args, **kwargs):
            await asyncio.sleep(0)
            return await execute(*args, **kwargs)

        pipe.watch, pipe.execute = slow_watch, slow_execute
        return pipe

    monkeypatch.setattr(redis, "pipeline", pipeline)

    async def both():
        memory = UserMemory(USER, GUILD, redis=redis)
        await asyncio.gather(memory.remove(SECRET), memory.append("saved meanwhile"))

    run(both())
    assert json.loads(stored(redis)) == ["first", "saved meanwhile"]


@pytest.mark.parametrize("raw", ["not json", "5", "[{}]", '{"a": 1}', '"text"', pytest.param("[" * 100000, id="deep")])
def test_a_value_that_cannot_be_read_is_left_alone(client, redis, raw):
    run(redis.set(f"guild:{GUILD}:user:{USER}", raw))
    assert "cannot be read" in client.get(BASE).text
    reply = client.get(PERSON)
    assert reply.status_code == 200 and "cannot be read" in reply.text and "delete-all" not in reply.text
    for action, data in (("delete", {"memory": sha("x")}), ("delete-all", {"drawn": sha(raw)})):
        assert client.post(f"{PERSON}/{action}", data=data).status_code == 303
    assert stored(redis) == raw


def test_a_key_of_the_wrong_type_is_not_an_error(client, redis):
    run(redis.hset(f"guild:{GUILD}:user:{USER}", "a", "b"))
    assert "cannot be read" in client.get(BASE).text
    assert client.get(PERSON).status_code == 200
    assert client.post(PERSON + "/delete-all", data={"drawn": "x"}).status_code == 303


def test_markup_and_length(client, redis):
    remember(redis, "<img src=x>", "y" * 5000 + "\ud800")
    page = client.get(PERSON).text
    assert "<img src=x>" not in page and "&lt;img" in page
    assert "y" * 2000 + "..." in page and "y" * 2001 not in page


def test_the_lists_are_capped(client, redis):
    remember(redis, *[f"memory {i}" for i in range(503)])
    assert "Not shown: 3 more." in client.get(PERSON).text
    for index in range(501):
        remember(redis, "one", user=str(600000000000000000 + index))
    assert "Not shown: 2 more." in client.get(BASE).text


def test_a_server_the_bot_is_not_in_is_closed(client, redis):
    remember(redis, SECRET)
    run(redis.delete("dcb:admin:v1:test:guilds"))
    for url in (BASE, PERSON):
        page = client.get(url).text
        assert "so its memories are not shown" in page and SECRET not in page and USER not in client.get(BASE).text
    assert client.post(PERSON + "/delete", data={"memory": sha(SECRET)}).status_code == 303
    assert json.loads(stored(redis)) == [SECRET] and audit_log(redis) == []


def test_a_person_id_that_is_not_one(client, redis):
    assert client.get(BASE + "/abc").status_code == 404
    assert client.get(BASE + "/12%3A34567").status_code == 404


def connection_lost():
    """As redis-py raises it: from inside the handling of the connection's error."""
    try:
        raise RedisConnectionError("reset by peer")
    except RedisConnectionError:
        raise WatchError("A ConnectionError occurred while watching one or more keys")


def drop_after_apply(redis, monkeypatch):
    """A connection that drops once EXEC has applied: redis-py's WatchError."""
    real = redis.pipeline

    def pipeline(transaction=True):
        pipe = real(transaction)
        execute = pipe.execute

        async def lost(*args, **kwargs):
            await execute(*args, **kwargs)
            monkeypatch.setattr(redis, "pipeline", real)
            connection_lost()

        pipe.execute = lost
        return pipe

    monkeypatch.setattr(redis, "pipeline", pipeline)


@pytest.mark.parametrize("path, action", [("delete", "memories.delete"), ("delete-all", "memories.delete_all")])
def test_a_delete_whose_answer_was_lost_is_recorded_as_unknown(client, redis, monkeypatch, path, action):
    remember(redis, SECRET)
    data = {"memory": sha(SECRET), "drawn": sha(stored(redis))}
    drop_after_apply(redis, monkeypatch)
    reply = client.post(f"{PERSON}/{path}", data=data)
    assert reply.headers["location"] == PERSON + "?notice=unsure"
    assert [(e["action"], e["new"]) for e in audit_log(redis)] == [(action, "unknown")]
    assert "may have been deleted" in client.get(reply.headers["location"]).text


def test_a_key_that_is_not_text_is_not_an_error_page(client, redis, monkeypatch):
    async def scan(*args, **kwargs):
        b"\xff".decode()
        yield ""

    monkeypatch.setattr(redis, "scan_iter", scan)
    reply = client.get(BASE)
    assert reply.status_code == 200 and "cannot be read" in reply.text


@pytest.mark.parametrize("path, data", [("delete", {"memory": sha(SECRET)}), ("delete-all", {})])
def test_a_plain_race_is_not_recorded_as_unknown(client, redis, monkeypatch, path, data):
    remember(redis, SECRET)
    data = data or {"drawn": sha(stored(redis))}
    real = redis.pipeline

    def pipeline(transaction=True):
        pipe = real(transaction)
        execute = pipe.execute

        async def raced(*args, **kwargs):
            monkeypatch.setattr(redis, "pipeline", real)
            await redis.set(f"guild:{GUILD}:user:{USER}", json.dumps(["another"]))
            return await execute(*args, **kwargs)     # the real "key changed"

        pipe.execute = raced
        return pipe

    monkeypatch.setattr(redis, "pipeline", pipeline)
    reply = client.post(f"{PERSON}/{path}", data=data)
    assert reply.headers["location"].endswith("notice=gone" if path == "delete" else "notice=conflict")
    assert audit_log(redis) == [] and json.loads(stored(redis)) == ["another"]


@pytest.mark.parametrize("path, data", [("delete", {"memory": sha(SECRET)}), ("delete-all", {})])
def test_a_store_that_stays_busy_says_so_and_records_nothing(client, redis, monkeypatch, path, data):
    remember(redis, SECRET)
    data = data or {"drawn": sha(stored(redis))}
    real = redis.pipeline

    def pipeline(transaction=True):
        pipe = real(transaction)

        async def busy(*args, **kwargs):
            raise WatchError("Watched variable changed.") from None

        pipe.execute = busy
        return pipe

    monkeypatch.setattr(redis, "pipeline", pipeline)
    reply = client.post(f"{PERSON}/{path}", data=data)
    assert reply.headers["location"] == PERSON + "?notice=busy"
    assert audit_log(redis) == [] and json.loads(stored(redis)) == [SECRET]


@pytest.mark.parametrize("path, action", [("delete", "memories.delete"), ("delete-all", "memories.delete_all")])
def test_a_delete_that_fails_outright_is_an_error_recorded_as_unknown(client, redis, monkeypatch,
                                                                      path, action):
    remember(redis, SECRET)
    data = {"memory": sha(SECRET), "drawn": sha(stored(redis))}
    real = redis.pipeline

    def pipeline(transaction=True):
        pipe = real(transaction)

        async def down(*args, **kwargs):
            raise RedisConnectionError("down")

        pipe.watch = down
        return pipe

    monkeypatch.setattr(redis, "pipeline", pipeline)
    assert client.post(f"{PERSON}/{path}", data=data).status_code == 500
    assert [(e["action"], e["new"]) for e in audit_log(redis)] == [(action, "unknown")]


def test_a_value_just_over_the_size_limit_is_left_alone(client, redis):
    raw = json.dumps(["x" * (memory_store.VALUE_MAX - 3)])
    assert len(raw) == memory_store.VALUE_MAX + 1
    run(redis.set(f"guild:{GUILD}:user:{USER}", raw))
    assert "cannot be read" in client.get(BASE).text
    assert "too large" in client.get(PERSON).text
    for action, data in (("delete", {"memory": sha("x")}), ("delete-all", {"drawn": sha(raw)})):
        assert client.post(f"{PERSON}/{action}", data=data).status_code == 303
    assert stored(redis) == raw and [e["action"] for e in audit_log(redis)] == ["memories.read"]


def test_the_list_takes_few_round_trips(client, redis, monkeypatch):
    for index in range(120):
        remember(redis, "one", user=str(600000000000000000 + index))
    trips = count_trips(redis, monkeypatch)
    assert client.get(BASE).text.count("1 memory") == 120
    assert trips == {"pipeline": 6, "alone": 0}     # sizes and values, per 50
    trips.update(pipeline=0)
    monkeypatch.setattr(redis_store, "BATCH_BYTES", 70)     # 10 values of 7 bytes
    client.get(BASE)
    assert trips == {"pipeline": 3 + 12, "alone": 0}


def count_trips(redis, monkeypatch):
    """Pipelines run, and STRLENs or memory GETs sent one by one."""
    trips = {"pipeline": 0, "alone": 0}
    real, get, strlen, piped = redis.pipeline, redis.get, redis.strlen, []

    def pipeline(transaction=True):
        pipe = real(transaction)
        execute = pipe.execute

        async def counted(*args, **kwargs):
            trips["pipeline"] += 1
            piped.append(True)
            try:
                return await execute(*args, **kwargs)
            finally:
                piped.pop()

        pipe.execute = counted
        return pipe

    def alone(method):
        async def counted(name):
            if not piped and name.startswith(("guild:", "dcb:skills:")):
                trips["alone"] += 1
            return await method(name)
        return counted

    # A queued command looks the method up when it is queued.
    monkeypatch.setattr(redis, "get", alone(get))
    monkeypatch.setattr(redis, "strlen", alone(strlen))
    monkeypatch.setattr(redis, "pipeline", pipeline)
    return trips
