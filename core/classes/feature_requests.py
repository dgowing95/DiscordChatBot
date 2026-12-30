"""The features a server can have on or off, and a server's requests for one
that is off for the whole bot (docs/admin-plan.md, 4.7).

`FEATURES` is every feature switch: the "... on" settings with scope server.
A member with Manage Server asks with /features (classes/feature_commands.py)
and an operator approves or refuses in the dashboard. Both use this store, so
nothing here may need discord, the agents SDK, Docker or OpenAI. Each call
takes the async Redis client (decoding to str) and the instance.

One hash, `dcb:admin:v1:<instance>:requests`, field `<guild id>:<feature>`,
value one JSON object. A newer request replaces a decided one. What is read is
checked (Redis is the trust boundary): a wrong shape counts as absent.
Writes watch the hash, so two presses at once make one request.

`is_on`, `on_anywhere` and `can_request` read the settings this process has
loaded (runtime_settings): they are core's. The dashboard, which loads them
only while it resolves a page, decides with its own resolution.

`decide` only records the decision: switching the server's setting on is the
dashboard's job, through its settings store.
"""
import json
import math
from dataclasses import dataclass

from redis.exceptions import WatchError

from classes import admin_protocol, runtime_settings

OPEN, APPROVED, REFUSED = "open", "approved", "refused"
STATES = (OPEN, APPROVED, REFUSED)
# What `request` returns besides REQUESTED, and `decide` besides APPROVED / REFUSED.
REQUESTED = "requested"
ALREADY_OPEN = "already_open"
REFUSED_RECENTLY = "refused_recently"
UNKNOWN_FEATURE = "unknown_feature"
NOT_OPEN = "not_open"

REFUSAL_DAYS = 7
NAME_MAX = 100
ID_MAX = 32             # a user id is at most 20 digits
_TRIES = 8


@dataclass(frozen=True)
class Feature:
    key: str
    switch: str             # the setting that switches it (settings_registry)
    label: str
    about: str
    commands: tuple = ()    # the root slash commands that exist for it


FEATURES: dict[str, Feature] = {f.key: f for f in (
    Feature("workflows", "WORKFLOW_ENABLED", "Big jobs",
            "Large jobs planned and worked on in a thread of their own.", ("task",)),
    Feature("automations", "AUTOMATIONS_ENABLED", "Schedules and rules",
            "Actions that run on a timer, or when a message says a word.", ("schedule", "rule")),
    Feature("events", "EVENTS_ENABLED", "Server events",
            "Making, moving and cancelling Discord events."),
    Feature("skills", "SKILLS_ENABLED", "Skills",
            "Saving how a job was done, to use it again.", ("skills",)),
    Feature("image", "IMAGE_GEN_ENABLED", "Pictures",
            "Drawing and editing pictures.", ("generate_image",)),
    Feature("voice", "VOICE_ENABLED", "Voice calls",
            "Joining a voice channel and talking out loud.", ("voice",)),
)}


def _switch_on(key: str, env) -> bool:
    """The feature's switch as its own parser reads it."""
    if key == "workflows":
        from classes import workflow_policy
        return workflow_policy.enabled(env)
    if key == "automations":
        from classes import automation_policy
        return automation_policy.settings(env)["enabled"]
    if key == "events":
        from classes import event_format
        return event_format.events_enabled(env)
    if key == "skills":
        from classes import skill_format
        return skill_format.enabled(env)
    if key == "voice":
        from classes import voice_policy
        return voice_policy.settings(env)["enabled"]
    if key == "image":
        # image_generation.image_generation_enabled, which cannot be imported
        # here (feature_requests_tests.py keeps the two the same).
        return env.get("IMAGE_GEN_ENABLED", "1").strip().lower() not in ("", "0", "false", "no", "off")
    raise KeyError(key)


def is_on(key: str, guild_id=None) -> bool:
    """Whether the feature is on in this server (None: the global value)."""
    return _switch_on(key, runtime_settings.env(guild_id))


def on_anywhere(key: str, guild_ids=None) -> bool:
    """On globally, or for at least one server: its commands exist then.
    `guild_ids`: the servers the bot is in (runtime_settings.on_anywhere)."""
    return runtime_settings.on_anywhere(lambda env: _switch_on(key, env), guild_ids)


def can_request(key: str, guild_id) -> bool:
    """Only a feature that is off for the whole bot and not on in this server,
    and that the chart installed. Global on with the server off cannot be
    asked for: an operator switched it off on purpose."""
    feature = FEATURES.get(key)
    return (feature is not None and runtime_settings.installed(feature.switch)
            and not is_on(key) and not is_on(key, guild_id))


@dataclass(frozen=True)
class Request:
    guild: int
    feature: str
    by: str                          # the member's user id
    by_name: str
    at: float                        # epoch seconds
    state: str                       # OPEN, APPROVED or REFUSED
    decided_by: str = ""             # the operator's user id
    decided_at: float | None = None

    def refused_until(self) -> float | None:
        """When a refused request may be made again."""
        if self.state != REFUSED or self.decided_at is None:
            return None
        return self.decided_at + REFUSAL_DAYS * 86400


def _key(instance: str) -> str:
    return admin_protocol.key(instance, admin_protocol.REQUESTS)


def _field(guild_id, feature: str) -> str:
    return f"{int(guild_id)}:{feature}"


def _time(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value < 1e11


def _decode(field, raw) -> Request | None:
    """The request stored under `field`, or None when anything about it is off."""
    data = admin_protocol.load(raw)
    if data is None:
        return None
    try:
        guild, feature, state = data["guild"], data["feature"], data["state"]
        by, by_name, at = data["by"], data["by_name"], data["at"]
        decided_by, decided_at = data["decided_by"], data["decided_at"]
    except KeyError:
        return None
    if not (type(guild) is int and guild > 0 and isinstance(feature, str) and feature in FEATURES
            and field == _field(guild, feature) and state in STATES
            and all(isinstance(text, str) for text in (by, by_name, decided_by))
            and by.isascii() and by.isdigit() and _time(at)
            and (decided_at is None if state == OPEN else _time(decided_at))):
        return None
    return Request(guild, feature, by[:ID_MAX], by_name[:NAME_MAX], float(at), state,
                   decided_by[:ID_MAX],
                   None if decided_at is None else float(decided_at))


def _encode(request: Request) -> str:
    return json.dumps(vars(request))


async def _change(redis, instance: str, field: str, change) -> str:
    """Reads one field and writes what `change(current)` gives, as one step:
    it returns (outcome, the Request to store or None)."""
    key = _key(instance)
    for _ in range(_TRIES):
        async with redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                outcome, new = change(_decode(field, await pipe.hget(key, field)))
                if new is None:
                    return outcome
                pipe.multi()
                pipe.hset(key, field, _encode(new))
                await pipe.execute()
                return outcome
            except WatchError:
                continue
    raise RuntimeError("The feature requests kept changing; try again")


async def request(redis, instance: str, *, guild_id, feature: str, user_id, user_name: str,
                  now: float) -> str:
    """Records a request. Whether this server may ask is `can_request`'s
    question, for the caller to answer first. Returns REQUESTED, ALREADY_OPEN,
    REFUSED_RECENTLY or UNKNOWN_FEATURE."""
    if feature not in FEATURES:
        return UNKNOWN_FEATURE

    def change(current):
        if current is not None and current.state == OPEN:
            return ALREADY_OPEN, None
        if current is not None and current.state == REFUSED and now < current.refused_until():
            return REFUSED_RECENTLY, None
        return REQUESTED, Request(int(guild_id), feature, str(int(user_id)),
                                  str(user_name)[:NAME_MAX], float(now), OPEN)

    return await _change(redis, instance, _field(guild_id, feature), change)


async def get(redis, instance: str, guild_id, feature: str) -> Request | None:
    field = _field(guild_id, feature)
    return _decode(field, await redis.hget(_key(instance), field))


async def for_guild(redis, instance: str, guild_id) -> dict:
    """One server's requests by feature, in one read."""
    stored = await redis.hgetall(_key(instance))
    prefix = f"{int(guild_id)}:"
    found = (_decode(field, raw) for field, raw in stored.items() if field.startswith(prefix))
    return {r.feature: r for r in found if r is not None}


async def open_requests(redis, instance: str) -> list[Request]:
    """Every open request, the oldest first."""
    stored = await redis.hgetall(_key(instance))
    found = (_decode(field, raw) for field, raw in stored.items())
    return sorted((r for r in found if r is not None and r.state == OPEN),
                  key=lambda r: (r.at, r.guild, r.feature))


async def count_open(redis, instance: str) -> int:
    return len(await open_requests(redis, instance))


async def decide(redis, instance: str, *, guild_id, feature: str, approve: bool, by,
                 now: float, at: float | None = None) -> str:
    """Closes an open request. Returns APPROVED, REFUSED or NOT_OPEN. With
    `at` (the request's time as the decider saw it), a newer request for the
    same server and feature is left open and NOT_OPEN is returned."""
    if feature not in FEATURES:
        return NOT_OPEN

    def change(current):
        if current is None or current.state != OPEN or (at is not None and current.at != at):
            return NOT_OPEN, None
        state = APPROVED if approve else REFUSED
        return state, Request(current.guild, current.feature, current.by, current.by_name,
                              current.at, state, str(by), float(now))

    return await _change(redis, instance, _field(guild_id, feature), change)
