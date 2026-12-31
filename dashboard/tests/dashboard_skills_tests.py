"""The Skills tab: what it shows of a stored skill, the changes and their
conflicts, the server's limits, and the export.

Run from the repo root: pytest dashboard/tests/dashboard_skills_tests.py
"""
import asyncio
import io
import json
import zipfile

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import WatchError

from classes import skill_curator
from classes.skill_store import SkillStore

from dashboard import published, skills_store

GUILD = "222222222222222222"
NAME = "weekly-chart"
BASE = f"/servers/{GUILD}/skills"
SKILL = f"{BASE}/{NAME}"
PREFIX = "dcb:settings:v1:test:"


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def redis(fake_redis):
    run(fake_redis.hset("dcb:admin:v1:test:guilds", GUILD, json.dumps({"name": "Placeholder Server"})))
    return fake_redis


@pytest.fixture
def store(redis, clock):
    return SkillStore(redis, clock=clock)


def save(store, body="first steps", name=NAME, **kwargs):
    kwargs.setdefault("author_id", 7)
    kwargs.setdefault("files", {"scripts/run.py": "print(1)"})
    run(store.save(int(GUILD), name, "Charts things", body, **kwargs))


def get(store, name=NAME):
    return run(store.get_any(int(GUILD), name))


def limit(redis, name, value, where="global"):
    run(redis.hset(PREFIX + where, name, value))


def audit_log(redis):
    return [fields for _, fields in run(redis.xrange("dcb:admin:v1:test:audit"))]


def post(client, action, notice, **data):
    reply = client.post(f"{SKILL}/{action}", data=data)
    assert reply.status_code == 303 and reply.headers["location"] == f"{SKILL}?notice={notice}", reply.text
    return client.get(reply.headers["location"]).text


def test_the_list_and_a_skill(client, store):
    save(store)
    run(store.record_use(int(GUILD), NAME))
    listed = client.get(BASE).text
    assert f'href="{SKILL}"' in listed and "Charts things" in listed and "Export all" in listed
    page = client.get(SKILL).text
    for expected in ("first steps", "scripts/run.py", "print(1)", "saved by the bot", "used 1 time"):
        assert expected in page


def test_an_old_version_can_be_read(client, store):
    save(store)
    save(store, "second steps")
    page = client.get(SKILL + "?version=1").text
    assert "first steps" in page and "second steps" not in page and "This is version 1" in page
    assert "There is no such skill or version" in client.get(SKILL + "?version=9").text


def test_stored_text_is_shown_as_text(client, store):
    save(store, "<script>alert(1)</script>", files={"references/<b>.md": "</pre><img src=x>"})
    page = client.get(SKILL).text
    assert "<script>alert" not in page and "<img src=x>" not in page and "&lt;script&gt;" in page


@pytest.mark.parametrize("raw", [
    "not json", "[1]", '"text"', "{}", '{"name": "weekly-chart", "versions": []}',
    '{"name": "other", "versions": [{"v": 1, "description": "d", "body": "b", "created_at": 1}]}',
    '{"name": "weekly-chart", "versions": [{"v": "1", "description": "d", "body": "b", "created_at": 1}]}',
    '{"name": "weekly-chart", "versions": [{"v": 1, "description": "d", "body": "b", "created_at": NaN}]}',
    pytest.param("[" * 100000, id="deep"),
])
def test_a_record_of_the_wrong_shape_is_left_out(client, store, redis, raw):
    save(store)
    run(redis.set(f"dcb:skills:v1:{GUILD}:skill:{NAME}", raw))
    listed = client.get(BASE)
    assert listed.status_code == 200 and "1 stored skill cannot be read" in listed.text
    assert "cannot be read" in client.get(SKILL).text
    post_reply = client.post(SKILL + "/delete", data={"version": "1"})
    assert post_reply.headers["location"].endswith("notice=gone")
    assert client.get(SKILL + "/export").status_code == 404
    assert client.get(BASE + "-export").status_code == 200


def test_junk_values_and_huge_ones(client, store, redis, monkeypatch):
    save(store)
    key = f"dcb:skills:v1:{GUILD}:skill:{NAME}"
    doc = json.loads(run(redis.get(key)))
    doc.update(uses="many", successes=[1], last_used_at="soon")
    doc["versions"][0].update(body="x" * 50_000 + "\ud800", author_id="<b>", source=["?"])
    run(redis.set(key, json.dumps(doc)))
    page = client.get(SKILL)
    assert page.status_code == 200 and "x" * 20_000 + "..." in page.text and "x" * 20_001 not in page.text
    monkeypatch.setattr(skills_store, "RECORD_MAX", 1000)
    assert "cannot be read" in client.get(BASE).text


def test_a_list_of_the_wrong_type_is_not_an_error(client, redis):
    run(redis.set(f"dcb:skills:v1:{GUILD}:names", "x"))
    reply = client.get(BASE)
    assert reply.status_code == 200 and "cannot be read" in reply.text
    assert client.get(BASE + "-export").status_code == 422


def test_a_damaged_set_is_not_an_error_page(client, store, redis):
    save(store)
    run(redis.set(f"dcb:skills:v1:{GUILD}:live", "x"))
    assert "is damaged" in post(client, "delete", "broken", version="1")
    assert [(e["action"], e["new"]) for e in audit_log(redis)] == [("skills.delete", "unknown")]


def test_the_list_is_capped(client, store, redis):
    run(redis.sadd(f"dcb:skills:v1:{GUILD}:names", *[f"skill-{i:04}" for i in range(502)]))
    assert "Not shown: 2 more." in client.get(BASE).text
    assert client.get(BASE + "-export").status_code == 422


def test_delete_then_restore(client, store, redis, clock):
    save(store)
    assert "It can be restored" in post(client, "delete", "deleted", version="1")
    assert get(store)["deleted"]
    assert json.loads(run(redis.get(f"dcb:skills:v1:{GUILD}:skill:{NAME}")))["deleted_by"] == "admin"
    assert "Restored" in post(client, "restore", "restored", version="1")
    assert not get(store)["deleted"]
    assert skill_curator.protected(run(store.list(int(GUILD))), clock.now, 60) == {NAME}
    assert [(e["action"], e["target"], e["guild"], e["old"], e["new"]) for e in audit_log(redis)] == [
        ("skills.delete", NAME, GUILD, "version 1", ""), ("skills.restore", NAME, GUILD, "", "version 1")]
    assert "first steps" not in json.dumps(audit_log(redis))
    page = client.get("/audit?action=skills").text
    assert f"deleted skill {NAME}" in page and "first steps" not in page


def test_revert(client, store, redis, clock):
    save(store)
    save(store, "second steps")
    page = post(client, "revert", "reverted", version="2", to="1")
    assert "back to v1, by an admin" in page
    now = get(store)
    assert now["version"] == 3 and now["body"] == "first steps" and now["updated_by"] == 0
    assert skill_curator.protected(run(store.list(int(GUILD))), clock.now, 60) == {NAME}
    [entry] = audit_log(redis)
    assert (entry["action"], entry["old"], entry["new"], entry["detail"]) == (
        "skills.revert", "version 2", "version 3", "back to version 1")
    assert "reverted skill weekly-chart" in client.get("/").text


@pytest.mark.parametrize("action, data", [("delete", {"version": "1"}), ("restore", {"version": "1"}),
                                          ("revert", {"version": "1", "to": "1"})])
def test_a_change_made_meanwhile_is_a_conflict(client, store, redis, action, data):
    save(store)
    save(store, "second steps")
    if action == "restore":
        run(store.delete(int(GUILD), NAME, 7))
    before = get(store)
    assert "changed since the page was drawn" in post(client, action, "conflict", **data)
    assert get(store) == before and audit_log(redis) == []


def test_restore_keeps_the_servers_own_limit(client, store, redis):
    save(store)
    run(store.delete(int(GUILD), NAME, 7))
    save(store, name="other-skill")
    limit(redis, "SKILLS_MAX_PER_GUILD", "100")
    limit(redis, "SKILLS_MAX_PER_GUILD", "1", "guild:" + GUILD)
    assert "at its limit" in post(client, "restore", "full", version="1")
    assert get(store)["deleted"] and audit_log(redis) == []
    run(redis.delete(PREFIX + "guild:" + GUILD))
    post(client, "restore", "restored", version="1")


def test_revert_keeps_as_many_versions_as_the_server_may(client, store, redis, monkeypatch):
    for number in range(4):
        save(store, f"steps {number}")
    # The dashboard's own environment is not the bot's.
    monkeypatch.setenv("SKILLS_MAX_VERSIONS", "2")
    limit(redis, "SKILLS_MAX_VERSIONS", "10")
    post(client, "revert", "reverted", version="4", to="1")
    assert get(store)["versions"] == 5


def test_unreadable_server_settings_stop_a_restore(client, store, redis):
    save(store)
    run(store.delete(int(GUILD), NAME, 7))
    limit(redis, "SKILLS_ENABLED", "1")
    run(redis.set(PREFIX + "guild:" + GUILD, "not a hash"))
    post(client, "restore", "unreadable", version="1")
    assert get(store)["deleted"]


def test_export_is_a_download_and_the_bots_own_format(client, store):
    save(store)
    save(store, name="other-skill")
    for url, filename, names in (
            (SKILL + "/export", f"{NAME}.zip", {NAME}),
            (BASE + "-export", f"skills-{GUILD}.zip", {NAME, "other-skill"})):
        reply = client.get(url)
        assert reply.headers["content-type"] == "application/zip"
        assert reply.headers["content-disposition"] == f'attachment; filename="{filename}"'
        assert reply.headers["x-content-type-options"] == "nosniff"
        with zipfile.ZipFile(io.BytesIO(reply.content)) as archive:
            assert set(archive.namelist()) == {"history.json"} | {
                f"{n}/{f}" for n in names for f in ("SKILL.md", "scripts/run.py")}
    assert zipfile.ZipFile(io.BytesIO(client.get(BASE + "-export").content)).read("history.json") == \
        zipfile.ZipFile(io.BytesIO(run(store.export(int(GUILD))))).read("history.json")


@pytest.mark.parametrize("name", ["Bad_Name", "a", "weekly-chart%0A", "weekly%3Achart"])
def test_a_name_that_is_not_one_is_not_found(client, store, name):
    save(store)
    assert client.get(f"{BASE}/{name}").status_code == 404
    assert client.get(f"{BASE}/{name}/export").status_code == 404
    assert client.post(f"{BASE}/{name}/delete", data={"version": "1"}).status_code == 404


@pytest.mark.parametrize("version", ["", "x", "-1", "1.5", "9" * 40])
def test_a_press_without_a_version_changes_nothing(client, store, version):
    save(store)
    assert client.post(SKILL + "/delete", data={"version": version}).status_code == 400
    assert not get(store)["deleted"]


def test_a_server_the_bot_is_not_in_is_closed(client, store, redis):
    save(store)
    run(redis.delete("dcb:admin:v1:test:guilds"))
    for url in (BASE, SKILL):
        page = client.get(url).text
        assert "so its skills are not shown" in page and "first steps" not in page
    assert client.get(SKILL + "/export").status_code == 404
    assert client.get(BASE + "-export").status_code == 404
    assert client.post(SKILL + "/delete", data={"version": "1"}).status_code == 303
    assert not get(store)["deleted"]


def test_htmx_is_sent_to_the_page(client, store):
    save(store)
    reply = client.post(SKILL + "/delete", data={"version": "1"}, headers={"HX-Request": "true"})
    assert reply.status_code == 204 and reply.headers["hx-redirect"] == f"{SKILL}?notice=deleted"


@pytest.mark.parametrize("action, data", [("delete", {"version": "2"}), ("restore", {"version": "2"}),
                                          ("revert", {"version": "2", "to": "1"})])
def test_a_change_whose_answer_was_lost_is_recorded_as_unknown(client, store, redis, monkeypatch,
                                                               action, data):
    save(store)
    save(store, "second steps")
    if action == "restore":
        run(store.delete(int(GUILD), NAME, 7))
    real = redis.pipeline

    def pipeline(transaction=True):
        pipe = real(transaction)
        execute = pipe.execute
        if not transaction:
            return pipe

        async def lost(*args, **kwargs):
            await execute(*args, **kwargs)
            monkeypatch.setattr(redis, "pipeline", real)
            try:       # as redis-py raises it
                raise RedisConnectionError("reset by peer")
            except RedisConnectionError:
                raise WatchError("A ConnectionError occurred while watching one or more keys")

        pipe.execute = lost
        return pipe

    monkeypatch.setattr(redis, "pipeline", pipeline)
    assert "may have been done" in post(client, action, "unsure", **data)
    assert [(e["action"], e["new"]) for e in audit_log(redis)] == [(f"skills.{action}", "unknown")]


def test_a_skill_called_busy_is_not_the_store_being_busy(client, store, redis):
    save(store, name="busy-hours")
    run(store.delete(int(GUILD), "busy-hours", 7))
    reply = client.post(f"{BASE}/busy-hours/delete", data={"version": "1"})
    assert reply.headers["location"].endswith("notice=conflict")


def test_a_number_of_hundreds_of_digits_is_not_an_error(client, store, redis):
    save(store)
    key = f"dcb:skills:v1:{GUILD}:skill:{NAME}"
    doc = json.loads(run(redis.get(key)))
    doc["uses"] = 10 ** 400
    run(redis.set(key, json.dumps(doc)))
    assert client.get(BASE).status_code == 200
    doc["versions"][0]["created_at"] = 10 ** 400
    run(redis.set(key, json.dumps(doc)))
    assert "1 stored skill cannot be read" in client.get(BASE).text
    assert client.get(BASE + "-export").status_code == 200


def test_a_name_that_is_not_text_is_not_an_error_page(client, redis, monkeypatch):
    async def scan(*args, **kwargs):
        b"\xff".decode()
        yield ""

    monkeypatch.setattr(redis, "sscan_iter", scan)
    reply = client.get(BASE)
    assert reply.status_code == 200 and "cannot be read" in reply.text


def test_an_export_past_the_limit_is_refused(client, store, monkeypatch):
    save(store)
    monkeypatch.setattr(skills_store, "EXPORT_MAX", 10)
    for url in (BASE + "-export", SKILL + "/export"):
        reply = client.get(url)
        assert reply.status_code == 422 and "too large" in reply.text


def test_published_numbers_of_hundreds_of_digits_read_as_none():
    assert published.number(10 ** 400) is None and published.number(3.5) == 3


@pytest.mark.parametrize("action, data", [("delete", {"version": "2"}), ("restore", {"version": "2"}),
                                          ("revert", {"version": "2", "to": "1"})])
def test_a_skill_race_is_a_conflict_and_not_unknown(client, store, redis, monkeypatch, action, data):
    save(store)
    save(store, "second steps")
    if action == "restore":
        run(store.delete(int(GUILD), NAME, 7))
    real = redis.pipeline
    key = f"dcb:skills:v1:{GUILD}:skill:{NAME}"

    def pipeline(transaction=True):
        pipe = real(transaction)
        execute = pipe.execute
        if not transaction:
            return pipe

        async def raced(*args, **kwargs):
            monkeypatch.setattr(redis, "pipeline", real)
            doc = json.loads(await redis.get(key))
            doc["versions"].append({**doc["versions"][-1], "v": 3})
            doc["deleted"] = False
            await redis.set(key, json.dumps(doc))
            return await execute(*args, **kwargs)     # the real "key changed"

        pipe.execute = raced
        return pipe

    monkeypatch.setattr(redis, "pipeline", pipeline)
    assert "changed since the page was drawn" in post(client, action, "conflict", **data)
    assert audit_log(redis) == []


@pytest.mark.parametrize("lost, notice, entries", [(False, "busy", []), (True, "unsure", ["unknown"])])
def test_a_skill_store_that_stays_busy(client, store, redis, monkeypatch, lost, notice, entries):
    save(store)
    real = redis.pipeline
    first = [lost]

    def pipeline(transaction=True):
        pipe = real(transaction)
        if not transaction:
            return pipe

        async def busy(*args, **kwargs):
            if first[0]:
                first[0] = False
                try:
                    raise RedisConnectionError("reset by peer")
                except RedisConnectionError:
                    raise WatchError("A ConnectionError occurred while watching one or more keys")
            raise WatchError("Watched variable changed.") from None

        pipe.execute = busy
        return pipe

    monkeypatch.setattr(redis, "pipeline", pipeline)
    post(client, "delete", notice, version="1")
    assert [e["new"] for e in audit_log(redis)] == entries


@pytest.mark.parametrize("version", ["abc", "-1", "1.5", "9" * 40])
def test_a_version_that_is_not_a_number_shows_no_skill(client, store, version):
    save(store)
    page = client.get(SKILL, params={"version": version}).text
    assert "There is no such skill or version" in page and "first steps" not in page


def test_the_skill_list_and_export_take_few_round_trips(client, store, redis, monkeypatch):
    for index in range(60):
        save(store, name=f"skill-{index:02}")
    real, executed = redis.pipeline, []

    def pipeline(transaction=True):
        pipe = real(transaction)
        execute = pipe.execute

        async def counted(*args, **kwargs):
            executed.append([method.__name__ for method, _, _ in pipe.queue])
            return await execute(*args, **kwargs)

        pipe.execute = counted
        return pipe

    monkeypatch.setattr(redis, "pipeline", pipeline)
    assert client.get(BASE).text.count("saved</span>") == 60
    assert [len(commands) for commands in executed] == [50, 50, 10, 10]
    executed.clear()
    assert client.get(BASE + "-export").status_code == 200
    assert [len(commands) for commands in executed] == [60]
