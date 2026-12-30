"""The feature requests store, and who may ask for what
(core/classes/feature_requests.py).

Run from the repo root:
    pytest core/tests/feature_requests_tests.py
"""
import asyncio
import json

import pytest

from classes import admin_protocol, feature_requests as fr, runtime_settings as rs, settings_registry
from classes.image_generation import image_generation_enabled
from hash_redis import HashRedis

INSTANCE = "test-bot"
GUILD, OTHER = 111111, 222222
NOW = 1_800_000_000.0
DAY = 86400
KEY = admin_protocol.key(INSTANCE, "requests")


async def _ask(redis, now=NOW, feature="skills", guild=GUILD, user=42):
    return await fr.request(redis, INSTANCE, guild_id=guild, feature=feature, user_id=user,
                            user_name="Alex", now=now)


async def _decide(redis, approve, now=NOW, feature="skills"):
    return await fr.decide(redis, INSTANCE, guild_id=GUILD, feature=feature, approve=approve,
                           by="99999", now=now)


def test_features_are_every_switch_with_a_server_scope():
    # The "... on" rows of docs/admin-settings.md with scope server.
    switches = {s.name for s in settings_registry.SETTINGS
                if s.scope == settings_registry.SERVER and s.label.endswith(" on")}
    assert {f.switch for f in fr.FEATURES.values()} == switches
    assert all(key == f.key and f.label and f.about for key, f in fr.FEATURES.items())


@pytest.mark.asyncio
async def test_a_request_is_recorded_once_and_listed():
    redis = HashRedis()
    assert await _ask(redis) == "requested"
    assert await _ask(redis, user=43) == "already_open"
    assert await _ask(redis, feature="nonsense") == "unknown_feature"
    got = await fr.get(redis, INSTANCE, GUILD, "skills")
    assert (got.guild, got.feature, got.by, got.by_name, got.at, got.state) == (
        GUILD, "skills", "42", "Alex", NOW, "open")
    assert got.decided_at is None
    assert await fr.get(redis, INSTANCE, OTHER, "skills") is None
    await _ask(redis, now=NOW - 5, guild=OTHER, feature="voice")
    assert [(r.guild, r.feature) for r in await fr.open_requests(redis, INSTANCE)] == [
        (OTHER, "voice"), (GUILD, "skills")]
    assert await fr.count_open(redis, INSTANCE) == 2


@pytest.mark.asyncio
async def test_two_presses_at_once_make_one_request():
    redis = HashRedis()
    read = redis.hget

    async def slow_hget(name, key):
        value = await read(name, key)
        await asyncio.sleep(0)      # both read before either writes
        return value

    redis.hget = slow_hget
    outcomes = await asyncio.gather(_ask(redis), _ask(redis, user=43))
    assert sorted(outcomes) == ["already_open", "requested"]


@pytest.mark.asyncio
async def test_a_refused_request_waits_seven_days():
    redis = HashRedis()
    await _ask(redis)
    assert await _decide(redis, False) == "refused"
    assert await _decide(redis, True) == "not_open"
    got = await fr.get(redis, INSTANCE, GUILD, "skills")
    assert (got.state, got.decided_by, got.decided_at) == ("refused", "99999", NOW)
    assert got.refused_until() == NOW + 7 * DAY
    assert await fr.count_open(redis, INSTANCE) == 0
    assert await _ask(redis, now=NOW + 7 * DAY - 1) == "refused_recently"
    assert await _ask(redis, now=NOW + 7 * DAY) == "requested"


@pytest.mark.asyncio
async def test_approving_records_it_and_a_later_request_may_follow():
    redis = HashRedis()
    assert await _decide(redis, True) == "not_open"
    await _ask(redis)
    assert await _decide(redis, True) == "approved"
    assert (await fr.get(redis, INSTANCE, GUILD, "skills")).state == "approved"
    assert await _ask(redis, now=NOW + 1) == "requested"


GOOD = {"guild": GUILD, "feature": "skills", "by": "42", "by_name": "Alex", "at": NOW,
        "state": "open", "decided_by": "", "decided_at": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "not json", "[1]", json.dumps({}),
    *(json.dumps({**GOOD, **bad}) for bad in (
        {"guild": str(GUILD)}, {"guild": OTHER}, {"feature": "voice"}, {"feature": ["skills"]},
        {"state": "maybe"}, {"by": "<@1>"}, {"by_name": 3}, {"at": "soon"}, {"at": float("inf")},
        {"state": "refused"}, {"decided_at": NOW})),
])
async def test_a_wrong_shape_is_treated_as_absent(raw):
    redis = HashRedis()
    await redis.hset(KEY, f"{GUILD}:skills", raw)
    assert await fr.get(redis, INSTANCE, GUILD, "skills") is None
    assert await fr.open_requests(redis, INSTANCE) == []
    assert await _decide(redis, True) == "not_open"
    assert await _ask(redis) == "requested"


@pytest.mark.parametrize("key", list(fr.FEATURES))
@pytest.mark.parametrize("on, override, can", [
    ("1", None, False),     # on for everyone
    ("1", "0", False),      # an operator switched it off here on purpose
    ("0", None, True),
    ("0", "1", False),      # already on here
])
def test_who_can_ask(monkeypatch, key, on, override, can):
    switch = fr.FEATURES[key].switch
    monkeypatch.setenv(switch, "1")     # installed by the chart
    rs.load({switch: on}, {GUILD: {switch: override}} if override else {})
    assert fr.can_request(key, GUILD) is can


@pytest.mark.parametrize("key", ["image", "voice"])
def test_what_the_chart_did_not_install_cannot_be_asked_for(monkeypatch, key):
    switch = fr.FEATURES[key].switch
    monkeypatch.setenv(switch, "0")
    rs.load({switch: "0"}, {GUILD: {switch: "1"}})
    assert not fr.can_request(key, OTHER)
    assert not fr.is_on(key, GUILD) and not fr.on_anywhere(key)


@pytest.mark.parametrize("raw", ["1", "true", "yes", "on", "0", "false", "no", "off", "", " OFF "])
def test_the_picture_switch_reads_as_its_own_parser_does(monkeypatch, raw):
    monkeypatch.setenv("IMAGE_GEN_ENABLED", raw)
    assert fr.is_on("image") is image_generation_enabled()


@pytest.mark.asyncio
async def test_long_texts_are_cut_when_a_request_is_read():
    redis = HashRedis()
    record = {**GOOD, "state": "approved", "decided_at": NOW,
              "by": "1" * 100_000, "by_name": "x" * 100_000, "decided_by": "2" * 100_000}
    await redis.hset(KEY, f"{GUILD}:skills", json.dumps(record))
    got = await fr.get(redis, INSTANCE, GUILD, "skills")
    assert (len(got.by), len(got.by_name), len(got.decided_by)) == (fr.ID_MAX, fr.NAME_MAX, fr.ID_MAX)


@pytest.mark.asyncio
async def test_a_decision_never_lands_on_a_newer_request():
    redis = HashRedis()
    await _ask(redis)

    async def decide(at):
        return await fr.decide(redis, INSTANCE, guild_id=GUILD, feature="skills", approve=True, by="9",
                               now=NOW + 5, at=at)

    assert await decide(NOW - 1) == fr.NOT_OPEN
    assert (await fr.get(redis, INSTANCE, GUILD, "skills")).state == fr.OPEN
    assert await decide(float(NOW)) == fr.APPROVED
