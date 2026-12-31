"""The Schedules pages, the dashboard's pause, resume and delete, and what core
does with a server whose schedules are switched off.

Run from the repo root: pytest dashboard/tests/dashboard_schedules_tests.py
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError, WatchError

from classes import admin_protocol, automation_runner, runtime_settings
from classes.automation_policy import describe, settings as policy_settings
from classes.automation_store import AutomationError, AutomationStore, StaleError

from dashboard import published, settings_store
from dashboard.views import schedules
from fake_redis import FakePipeline

GUILD = "223456789012345678"
OTHER_GUILD = "333456789012345678"
CHANNEL = "423456789012345678"
MEMBER = "987654321098765432"
ADMIN = "123456789012345678"
GLOBAL = "dcb:settings:v1:test:global"
CHART = "dcb:settings:v1:test:chart"
AUDIT = "dcb:admin:v1:test:audit"
PREFIX = "dcb:automations:v1"
BY_ADMIN = {"by": ADMIN, "name": "Example admin"}
LIMITS = {"SCHEDULE_MAX_PER_GUILD": "5", "RULE_MAX_PER_GUILD": "5"}


def do(awaitable):
    return asyncio.run(awaitable)


def override(redis, guild, **values):
    do(redis.hset(f"dcb:settings:v1:test:guild:{guild}", mapping=values))


@pytest.fixture
def redis(fake_redis, monkeypatch):
    for name in ("SCHEDULE_MAX_PER_GUILD", "RULE_MAX_PER_GUILD", "SCHEDULE_MIN_INTERVAL_HOURS",
                 "AUTOMATIONS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    do(fake_redis.hset(GLOBAL, mapping=LIMITS))
    do(fake_redis.hset(CHART, mapping=LIMITS))
    do(fake_redis.hset("dcb:admin:v1:test:guilds", GUILD, admin_protocol.guild_entry("Zeta", "", 5)))
    do(fake_redis.hset(f"dcb:admin:v1:test:guild:{GUILD}:channels", CHANNEL, "announcements"))
    return fake_redis


@pytest.fixture
def store(redis):
    return AutomationStore(redis)


def make(store, guild=GUILD, kind="schedule", action="post the word of the day", **fields):
    if kind == "schedule":
        fields.setdefault("timing", {"type": "daily", "time": "09:00"})
    else:
        fields.setdefault("pattern", "wordle")
    env = {"SCHEDULE_MAX_PER_GUILD": "50", "RULE_MAX_PER_GUILD": "50"}
    runtime_settings.load(env, base={})
    try:
        return do(store.create(int(guild), int(CHANNEL), int(MEMBER), kind, action, **fields))
    finally:
        runtime_settings.reset()


def record(redis, row):
    return json.loads(do(redis.get(f"{PREFIX}:record:{row['guild_id']}:{row['id']}")))


def put(redis, row):
    do(redis.set(f"{PREFIX}:record:{row['guild_id']}:{row['id']}", json.dumps(row)))


def due(redis):
    return dict(do(redis.zrange(f"{PREFIX}:due", 0, -1, withscores=True)))


def press(client, row, verb, revision=None, guild=GUILD, **kwargs):
    revision = record(client.redis, row)["revision"] if revision is None else revision
    return client.post(f"/servers/{guild}/schedules/{row['id']}/{verb}", data={"revision": str(revision)}, **kwargs)


@pytest.fixture
def page(client, redis):
    client.redis = redis
    return client


def audited(redis):
    return [f for _, f in do(redis.xrange(AUDIT)) if f["action"].startswith("schedule.")]


# --- the store ------------------------------------------------------------------
def test_an_admin_pause_keeps_the_editor_and_records_who(store, redis):
    row = make(store)
    paused = do(store.update(int(GUILD), row["id"], None, 1, status="paused", admin_edit=BY_ADMIN))

    assert (paused["editor_id"], paused["updated_at"]) == (row["editor_id"], row["updated_at"])
    assert paused["admin_edit"]["by"] == ADMIN and paused["admin_edit"]["at"]
    assert paused["revision"] == 2 and paused["status"] == "paused" and not due(redis)


def test_without_the_argument_an_update_records_the_editor_as_before(store):
    row = make(store)
    changed = do(store.update(int(GUILD), row["id"], 555, 1, status="paused"))

    assert changed["editor_id"] == 555 and "admin_edit" not in changed
    assert changed["updated_at"] != row["updated_at"]


@pytest.mark.parametrize("changes", [{"action": "new words"}, {"status": "paused", "action": "x"},
                                     {"status": "suspended"}])
def test_an_admin_edit_cannot_change_anything_but_the_status(store, redis, changes):
    row = make(store)
    with pytest.raises(AutomationError):
        do(store.update(int(GUILD), row["id"], None, 1, admin_edit=BY_ADMIN, **changes))
    assert record(redis, row) == row


def test_an_admin_resume_of_an_entry_that_is_on_does_not_move_its_run(store, redis):
    row = make(store)
    with pytest.raises(AutomationError, match="state"):
        do(store.update(int(GUILD), row["id"], None, 1, status="enabled", limits=policy_settings({}),
                        admin_edit=BY_ADMIN))
    assert record(redis, row) == row


def test_the_note_of_the_operator_never_reaches_the_model_or_a_channel(store):
    row = make(store)
    paused = do(store.update(int(GUILD), row["id"], None, 1, status="paused", admin_edit=BY_ADMIN))

    assert "admin_edit" not in describe(paused)
    with pytest.raises(StaleError) as refused:
        do(store.update(int(GUILD), row["id"], 555, 1, status="enabled"))
    assert str(refused.value).startswith("Stale revision") and "Example admin" not in str(refused.value)


def test_a_run_that_ends_after_a_delete_leaves_the_record_its_week(store, redis):
    row = make(store)
    do(store.update(int(GUILD), row["id"], None, 1, status="deleted", admin_edit=BY_ADMIN))
    do(store.finish(row, "completed"))

    key = f"{PREFIX}:record:{GUILD}:{row['id']}"
    assert 0 < do(redis.ttl(key)) <= 604800
    assert record(redis, row)["status"] == "deleted" and not due(redis)


def test_a_run_that_ends_after_a_pause_only_records_its_result(store, redis):
    row = make(store)
    do(store.update(int(GUILD), row["id"], None, 1, status="paused", admin_edit=BY_ADMIN))
    do(store.finish(row, "completed"))

    after = record(redis, row)
    assert (after["status"], after["next_run"]) == ("paused", row["next_run"]) and not due(redis)
    assert after["last_result"]["status"] == "completed"


# --- pause, resume, delete ------------------------------------------------------
def test_pause_resume_and_delete(page, store, redis):
    row = make(store)

    reply = press(page, row, "pause")
    assert reply.status_code == 303 and reply.headers["location"] == f"/servers/{GUILD}/schedules?done=pause"
    assert record(redis, row)["status"] == "paused"
    assert "Paused." in page.get(reply.headers["location"]).text

    assert press(page, row, "resume").status_code == 303
    assert record(redis, row)["status"] == "enabled" and due(redis)

    reply = press(page, row, "delete", headers={"HX-Request": "true"})
    assert reply.status_code == 200 and "Deleted." in reply.text and 'id="schedules-body"' in reply.text
    assert record(redis, row)["status"] == "deleted" and not due(redis)
    assert record(redis, row)["editor_id"] == int(MEMBER)


def test_each_change_is_audited_once_without_the_entrys_text(page, store, redis):
    row = make(store, action="a private sentence")
    press(page, row, "pause")

    (entry,) = audited(redis)
    assert (entry["action"], entry["target"], entry["guild"], entry["old"], entry["new"]) == (
        "schedule.pause", row["id"], GUILD, "enabled", "paused")
    assert "private sentence" not in json.dumps(entry)
    assert f"paused a schedule ({row['id']}) in Zeta" in page.get("/").text


def test_a_press_from_a_stale_page_changes_nothing(page, store, redis):
    row = make(store)
    do(store.update(int(GUILD), row["id"], int(MEMBER), 1, action="something else"))

    for verb in ("pause", "delete"):
        reply = press(page, row, verb, revision=1)
        assert reply.status_code == 409 and schedules.CONFLICT in reply.text
    assert record(redis, row)["status"] == "enabled" and not audited(redis)


def test_a_change_made_between_the_read_and_the_write_is_a_conflict(page, store, redis, monkeypatch):
    row = make(store)
    update = AutomationStore.update

    async def late(self, *args, **kwargs):
        await update(AutomationStore(redis), int(GUILD), row["id"], int(MEMBER), 1, action="newer")
        return await update(self, *args, **kwargs)

    monkeypatch.setattr(AutomationStore, "update", late)
    reply = press(page, row, "delete", revision=1)

    assert reply.status_code == 409 and record(redis, row)["status"] == "enabled" and not audited(redis)


def test_a_resume_checks_no_count_limit_as_in_discord(page, store, redis):
    first = make(store)
    make(store, action="second")
    press(page, first, "pause")
    override(redis, GUILD, SCHEDULE_MAX_PER_GUILD="0")

    assert press(page, first, "resume").status_code == 303
    assert record(redis, first)["status"] == "enabled"


def test_a_resume_is_checked_against_the_servers_own_interval(page, store, redis, monkeypatch):
    # The dashboard's own environment says nothing about the server.
    monkeypatch.setenv("SCHEDULE_MIN_INTERVAL_HOURS", "1")
    row = make(store, timing={"type": "interval", "every": 6, "unit": "hours"})
    press(page, row, "pause")
    override(redis, GUILD, SCHEDULE_MIN_INTERVAL_HOURS="12")

    reply = press(page, row, "resume")

    assert reply.status_code == 422 and "at least 12 hours apart" in reply.text
    assert record(redis, row)["status"] == "paused" and not due(redis)


def test_an_overdue_entry_resumes_at_its_next_time_and_a_past_one_off_does_not(page, store, redis):
    daily = make(store)
    once = make(store, timing={"type": "once", "at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()})
    for row in (daily, once):
        press(page, row, "pause")
        stored = record(redis, row)
        stored["next_run"] = 1000.0
        if stored["timing"]["type"] == "once":
            stored["timing"]["at"] = "2000-01-01T00:00:00+00:00"
        put(redis, stored)

    assert press(page, daily, "resume").status_code == 303
    assert record(redis, daily)["next_run"] > datetime.now(timezone.utc).timestamp()
    reply = press(page, once, "resume")
    assert reply.status_code == 422 and "Its time has passed" in reply.text


def test_nothing_is_resumed_when_the_limits_cannot_be_read(page, store, redis):
    row = make(store)
    press(page, row, "pause")
    do(redis.set(f"dcb:settings:v1:test:guild:{GUILD}", "not a hash"))

    reply = press(page, row, "resume")

    assert reply.status_code == 422 and "limits cannot be read" in reply.text
    assert record(redis, row)["status"] == "paused"


def test_a_server_cannot_change_anothers_entry(page, store, redis):
    row = make(store)
    reply = page.post(f"/servers/{OTHER_GUILD}/schedules/{row['id']}/delete", data={"revision": "1"})
    assert reply.status_code == 409 and record(redis, row)["status"] == "enabled"


@pytest.mark.parametrize("path", ["/servers/x/schedules/{id}/delete", f"/servers/{GUILD}/schedules/NOPE/delete",
                                  f"/servers/{GUILD}/schedules/{{id}}/edit"])
def test_a_wrong_address_is_not_found(page, store, path):
    row = make(store)
    assert page.post(path.format(id=row["id"]), data={"revision": "1"}).status_code == 404


def test_a_press_without_the_token_is_refused(page, store, redis):
    row = make(store)
    reply = press(page, row, "delete", headers={"X-CSRF-Token": "wrong"})
    assert reply.status_code == 403 and record(redis, row)["status"] == "enabled"


# --- a server's page -------------------------------------------------------------
def test_the_tab_lists_each_kind_with_its_channel(page, store):
    make(store)
    make(store, kind="rule", action="cheer them on")
    make(store, followup=True, action="check the poll",
         timing={"type": "once", "at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()})

    text = page.get(f"/servers/{GUILD}/schedules").text

    for part in ("post the word of the day", "cheer them on", "check the poll", "#announcements",
                 "daily at 09:00 (Europe/London)", "When a message says", "not run yet", MEMBER):
        assert part in text


@pytest.mark.parametrize("detail, words", [
    ("The last editor is no longer in the server", "Resuming from here will not help"),
    ("The last editor no longer has access to this channel", "Resuming from here will not help"),
    ("The bot can no longer send in this channel", "once the bot may send there again"),
    ("The channel or the last editor is no longer in the server", "take it over with /schedule resume"),
    ("It can no longer run as configured", "take it over with /schedule resume"),
    ("Repeating schedules must be at least 9 hours apart", "at least 9 hours apart"),
])
def test_a_suspended_entry_says_why(page, store, redis, detail, words):
    row = make(store)
    put(redis, {**row, "status": "suspended",
                "last_result": {"status": "suspended", "detail": detail, "at": "2026-01-01T00:00:00+00:00"}})

    text = page.get(f"/servers/{GUILD}/schedules").text

    assert "Why it is suspended" in text and words in text


def test_hostile_records_are_never_an_error_page_and_are_escaped(page, store, redis):
    make(store, action="<script>alert(1)</script>")
    bad = make(store, action="bad zone")
    put(redis, {**bad, "timezone": "../../etc/passwd", "timing": "soon", "next_run": "later",
                "last_result": "x", "admin_edit": 4, "channel_id": ["x"], "editor_id": None})
    do(redis.set(f"{PREFIX}:record:{GUILD}:aaaaaaaaaa", "{not json"))
    do(redis.set(f"{PREFIX}:record:{GUILD}:bbbbbbbbbb", json.dumps([1])))
    do(redis.zadd(f"{PREFIX}:index:{GUILD}:schedule", {"aaaaaaaaaa": 1, "bbbbbbbbbb": 2, "../x": 3}))
    do(redis.zadd(f"{PREFIX}:due", {"junk": 1, f"{GUILD}:aaaaaaaaaa": 2, f"{GUILD}:{bad['id']}": 3}))

    for path in (f"/servers/{GUILD}/schedules", "/schedules", "/"):
        reply = page.get(path)
        assert reply.status_code == 200 and "<script>alert" not in reply.text
    text = page.get(f"/servers/{GUILD}/schedules").text
    assert "&lt;script&gt;" in text and "could not be read, and are not shown: 2" in text
    reply = page.post(f"/servers/{GUILD}/schedules/aaaaaaaaaa/pause", data={"revision": "1"})
    assert reply.status_code == 409


def test_keys_of_the_wrong_type_are_said(page, redis):
    do(redis.set(f"{PREFIX}:due", "x"))
    do(redis.set(f"{PREFIX}:index:{GUILD}:rule", "x"))
    for path in ("/schedules", f"/servers/{GUILD}/schedules", "/"):
        reply = page.get(path)
        assert reply.status_code == 200 and "could not be read just now" in reply.text


# --- the Schedules page and the Overview --------------------------------------------
def test_the_soonest_come_first_and_the_rest_are_counted(page, store, redis, monkeypatch):
    monkeypatch.setattr(schedules, "SOONEST", 2)
    rows = [make(store, action=f"entry {n}") for n in range(3)]
    for row, score in zip(rows, (3e9, 1.9e9, 2.5e9)):
        do(redis.zadd(f"{PREFIX}:due", {f"{GUILD}:{row['id']}": score}))

    text = page.get("/schedules").text

    assert text.index("entry 1") < text.index("entry 2") and "entry 0" not in text
    assert "Not shown: 1 more" in text and "Zeta" in text and "#announcements" in text
    assert f"/servers/{GUILD}/schedules#entry-{rows[1]['id']}" in text
    assert "entry 0" in page.get("/").text    # the Overview reads its own few


def test_a_switched_off_server_is_marked_as_waiting(page, store, redis):
    make(store)
    make(store, guild=OTHER_GUILD)
    override(redis, GUILD, AUTOMATIONS_ENABLED="0")

    assert page.get("/schedules").text.count("switched off for this server") == 1
    assert "switched off for this server" in page.get(f"/servers/{GUILD}/schedules").text
    do(redis.hset(GLOBAL, "AUTOMATIONS_ENABLED", "0"))
    assert page.get("/schedules").text.count("switched off for the whole bot") == 2


def test_running_work_names_the_channel(page, redis):
    do(redis.hset("dcb:admin:v1:test:runs", "a" * 32, admin_protocol.run_entry(
        id="a" * 32, kind="chat", guild=GUILD, channel=CHANNEL, user=MEMBER, request="draw",
        started=redis.clock(), state="running")))
    assert "#announcements" in page.get("/running").text


# --- core, with a server switched off ------------------------------------------------
def test_a_switched_off_server_keeps_its_due_run_and_never_starves_another(store, redis, monkeypatch):
    """Off for one server: its overdue schedule stays due while another's is
    run. Switched on, it runs once and goes back to its normal times."""
    rows = [make(store), make(store, guild=OTHER_GUILD)]
    past = datetime.now(timezone.utc).timestamp() - 3 * 86400
    for index, row in enumerate(rows):
        put(redis, {**row, "next_run": past + index})
        do(redis.zadd(f"{PREFIX}:due", {f"{row['guild_id']}:{row['id']}": past + index}))

    async def claim(self, row, occurrence, ttl=900):
        return ("claim", "lock", "token")

    monkeypatch.setattr(AutomationStore, "claim", claim)
    monkeypatch.setattr(automation_runner, "AutomationStore", lambda: store)

    async def poll():
        queue = asyncio.Queue(maxsize=1)
        await automation_runner.poll_schedules(queue)
        jobs = []
        while not queue.empty():
            jobs.append(queue.get_nowait())
            jobs[-1].renewal_task.cancel()
        return jobs

    on = {"SCHEDULE_MAX_PER_GUILD": "5"}
    runtime_settings.load(on, {int(GUILD): {"AUTOMATIONS_ENABLED": "0"}}, base={})
    (job,) = do(poll())
    assert job.records[0]["guild_id"] == int(OTHER_GUILD)
    do(store.finish(job.records[0], "completed"))
    assert do(poll()) == [] and due(redis)[f"{GUILD}:{rows[0]['id']}"] == past

    runtime_settings.load(on, {}, base={})
    (job,) = do(poll())
    assert job.records[0]["guild_id"] == int(GUILD)
    do(store.finish(job.records[0], "completed"))
    assert do(poll()) == []
    assert record(redis, rows[0])["next_run"] > datetime.now(timezone.utc).timestamp()


# --- review findings ----------------------------------------------------------------
@pytest.mark.parametrize("followup, words", [(False, "/schedule edit and then resuming"),
                                             (True, "can only be deleted")])
def test_a_suspended_one_off_says_what_a_member_can_still_do(page, store, redis, followup, words):
    row = make(store, followup=followup, timing={
        "type": "once", "at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()})
    put(redis, {**row, "status": "suspended", "last_result": {
        "status": "suspended", "detail": "The last editor is no longer in the server"}})

    assert words in page.get(f"/servers/{GUILD}/schedules").text


HALF = "\ud83d"


@pytest.mark.parametrize("changes", [
    {"action": HALF}, {"timezone": HALF}, {"editor_id": HALF, "creator_id": HALF}, {"channel_id": HALF},
    {"last_result": {"status": HALF, "detail": HALF, "at": HALF}},
    {"admin_edit": {"by": HALF, "name": HALF, "at": HALF}},
    {"timing": {"type": "daily", "time": HALF}},
    {"status": "suspended", "last_result": {"status": "suspended", "detail": HALF}},
    {"kind": "rule", "pattern": HALF},
])
def test_half_a_surrogate_pair_is_shown_and_can_be_deleted(page, store, redis, changes):
    row = make(store, kind=changes.get("kind", "schedule"))
    put(redis, {**row, **changes})

    for path in ("/", "/schedules", f"/servers/{GUILD}/schedules"):
        assert page.get(path).status_code == 200, path
    assert row["id"] in page.get(f"/servers/{GUILD}/schedules").text
    assert press(page, row, "delete").status_code == 303
    assert record(redis, row)["status"] == "deleted"


class _DropsAfterExec(FakePipeline):
    """The connection is lost once EXEC was applied: redis-py says WatchError."""
    drops = 1

    async def execute(self, raise_on_error=True):
        written = any(method.__name__ == "set" for method, _, _ in self.queue)
        result = await super().execute(raise_on_error)
        if written and type(self).drops:
            type(self).drops -= 1
            raise WatchError("connection lost")
        return result


@pytest.fixture
def drops(redis, monkeypatch):
    _DropsAfterExec.drops = 1
    monkeypatch.setattr(redis, "pipeline", lambda transaction=True: _DropsAfterExec(redis))


def test_a_change_applied_before_the_connection_dropped_is_a_success(page, store, redis, request):
    row = make(store)
    request.getfixturevalue("drops")

    assert press(page, row, "pause").status_code == 303

    assert _DropsAfterExec.drops == 0
    assert record(redis, row)["revision"] == 2
    assert [entry["new"] for entry in audited(redis)] == ["paused"]


def test_without_an_admin_edit_that_retry_is_stale_as_before(store, request):
    row = make(store)
    request.getfixturevalue("drops")

    with pytest.raises(StaleError):
        do(store.update(int(GUILD), row["id"], int(MEMBER), 1, status="paused"))
    assert _DropsAfterExec.drops == 0


def test_an_unconfirmed_change_is_an_answer_htmx_shows(page, store, redis, monkeypatch):
    row = make(store)

    async def lost(self, *args, **kwargs):
        raise RedisConnectionError("away")

    monkeypatch.setattr(AutomationStore, "update", lost)
    reply = press(page, row, "delete", headers={"HX-Request": "true"})

    # base.html's htmx config swaps 500 and no other 5xx.
    assert reply.status_code == 500 and schedules.UNKNOWN in reply.text
    assert 'id="schedules-body"' in reply.text
    assert [entry["new"] for entry in audited(redis)] == ["unknown"]


@pytest.mark.parametrize("timing", [
    {"type": "interval", "every": 10 ** 12, "unit": "weeks"},
    {"type": "interval", "every": 1e999, "unit": "hours"},
    {"type": "daily", "time": 5},
    {"type": "weekly"},
    {},
])
def test_a_hostile_timing_is_a_plain_refusal(page, store, redis, timing):
    row = make(store)
    press(page, row, "pause")
    put(redis, {**record(redis, row), "timing": timing})

    reply = press(page, row, "resume")

    assert reply.status_code == 422 and record(redis, row)["status"] == "paused"
    assert len(audited(redis)) == 1


def test_waiting_entries_do_not_crowd_the_next_runs_off_the_overview(page, store, redis):
    override(redis, GUILD, AUTOMATIONS_ENABLED="0")
    for n in range(6):
        row = make(store, action=f"waits {n}")
        do(redis.zadd(f"{PREFIX}:due", {f"{GUILD}:{row['id']}": 1000 + n}))
    make(store, guild=OTHER_GUILD, action="runs next")

    text = page.get("/").text

    assert "runs next" in text and "waits 0" not in text and "are left out" in text
    assert "waits 0" in page.get("/schedules").text


def test_the_overview_with_runs_waiting_runs_and_schedule_changes(page, store, redis, monkeypatch):
    due_row = make(store, guild=OTHER_GUILD, action="due already")
    do(redis.zadd(f"{PREFIX}:due", {f"{OTHER_GUILD}:{due_row['id']}": 1000}))
    make(store, action="waits here")
    override(redis, GUILD, AUTOMATIONS_ENABLED="0")
    changed = make(store, guild=OTHER_GUILD, action="paused one")
    press(page, changed, "pause", guild=OTHER_GUILD)

    async def lost(self, *args, **kwargs):
        raise RedisConnectionError("away")

    monkeypatch.setattr(AutomationStore, "update", lost)
    press(page, due_row, "delete", guild=OTHER_GUILD)

    for path in ("/", "/overview/live"):
        reply = page.get(path)
        text = reply.text
        assert reply.status_code == 200, path
        assert "due already" in text and "waits here" not in text and "are left out" in text
        assert f"paused a schedule ({changed['id']})" in text
        assert f"tried to delete a schedule ({due_row['id']}); it could not be confirmed" in text


@pytest.mark.parametrize("broken", ["server", "global"])
def test_settings_that_cannot_be_read_are_not_called_switched_off(page, store, redis, broken):
    make(store, action="still listed")
    if broken == "server":
        do(redis.set(f"dcb:settings:v1:test:guild:{GUILD}", "not a hash"))
    else:
        do(redis.delete(GLOBAL))

    for path in ("/", "/schedules", f"/servers/{GUILD}/schedules"):
        text = page.get(path).text
        assert "still listed" in text and "could not be read" in text, path
        assert "switched off" not in text and ">Waiting<" not in text, path


def test_each_server_is_resolved_once_and_the_overview_reads_once(page, store, redis, monkeypatch):
    third = "443456789012345678"
    for guild in (GUILD, OTHER_GUILD, third):
        make(store, guild=guild)
        make(store, guild=guild, kind="schedule", followup=True, timing={
            "type": "once", "at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()})
    override(redis, GUILD, AUTOMATIONS_ENABLED="0")
    override(redis, OTHER_GUILD, AUTOMATIONS_ENABLED="1")
    resolved, read, names = [], [], []
    real_resolved, real_read, real_names = settings_store.resolved, settings_store.read, published.servers

    def counting_resolved(stored, guild_id=None):
        resolved.append((guild_id, len(stored.guilds or {})))
        return real_resolved(stored, guild_id)

    async def counting_read(**kwargs):
        read.append(kwargs)
        return await real_read(**kwargs)

    async def counting_names():
        names.append(1)
        return await real_names()

    monkeypatch.setattr(settings_store, "resolved", counting_resolved)
    page.get("/schedules")
    # The global once, each server with values of its own once, never with another's.
    assert sorted(resolved, key=str) == sorted(
        [(None, 0), (int(GUILD), 1), (int(OTHER_GUILD), 1)], key=str)

    monkeypatch.setattr(settings_store, "resolved", real_resolved)
    monkeypatch.setattr(settings_store, "read", counting_read)
    monkeypatch.setattr(published, "servers", counting_names)
    assert page.get("/overview/live").status_code == 200
    assert (len(read), len(names)) == (1, 1)
