"""A server's saved memories, for the Memories tab (docs/admin-plan.md,
section 11): who has some, one person's, deleting one, deleting all.

Memories are personal. The list of people never carries a memory's text, the
audit log never does, and the page that shows them records the look first
(views/memories.py). A memory is named by a digest of its text, never by its
place in the list, and "delete all" only clears what the page showed.

The keys are `guild:<server id>:user:<user id>` (classes.user_memory), found
with SCAN for one server only. What is stored is untrusted: a value that cannot
be read is said, a huge one is not read, lists are capped and texts cut.
"""
import json
import re
from dataclasses import dataclass

from fastapi import Request
from redis.exceptions import ResponseError

from classes.user_memory import MemoryBusy, UserMemory, digest, parse

from dashboard import audit, redis_store
from dashboard.skills_store import clean

SCAN_MAX = 5000             # keys looked at in one server
PEOPLE_MAX = 500            # people listed
MEMORIES_MAX = 500          # of one person shown
TEXT_SHOWN = 2000
VALUE_MAX = 4_000_000       # bytes of one person's list; a larger one is not read
_USER_RE = re.compile(r"[1-9][0-9]{4,24}")


def valid_user(user_id: str) -> bool:
    return bool(_USER_RE.fullmatch(user_id))


def _memory(guild: int, user_id: str) -> UserMemory:
    return UserMemory(user_id, guild, redis=redis_store.redis())


@dataclass(frozen=True)
class Person:
    raw: str | None = None
    memories: list | None = None    # None = stored, but cannot be read

    @property
    def readable(self) -> bool:
        return self.memories is not None


async def read(guild: int, user_id: str) -> Person:
    memory = _memory(guild, user_id)
    try:
        if await redis_store.redis().strlen(memory.key) > VALUE_MAX:
            return Person()
        return _person(await memory.raw())
    except (ResponseError, ValueError):
        return Person()


def _person(raw: str | None) -> Person:
    if raw is None:
        return Person(None, [])
    try:
        # The bot would read an object or a string as its keys or characters:
        # not memories to show, or to rewrite from here.
        if not isinstance(json.loads(raw), list):
            return Person()
        return Person(raw, parse(raw))
    except (ValueError, TypeError, RecursionError):
        return Person()


async def people(guild: int) -> tuple[list, int, bool] | None:
    """([(user id, how many memories or None when unreadable)], how many more
    there are, whether the search stopped early). No text. None when the keys
    cannot be read."""
    prefix = f"guild:{guild}:user:"
    found, cut = set(), False
    try:
        async for key in redis_store.redis().scan_iter(match=prefix + "*", count=1000):
            user_id = key.removeprefix(prefix)
            if valid_user(user_id):
                found.add(user_id)
                if len(found) >= SCAN_MAX:
                    cut = True
                    break
    except UnicodeDecodeError:     # a key that is not text
        return None
    ordered = sorted(found, key=int)
    keys = {_memory(guild, user_id).key: user_id for user_id in ordered[:PEOPLE_MAX]}
    counts = {}
    async for key, raw in redis_store.capped_values(list(keys), VALUE_MAX):
        person = Person() if raw is redis_store.UNREADABLE else _person(raw)
        # "[]" is left when the last memory is removed.
        if person.memories != []:
            counts[keys[key]] = len(person.memories) if person.readable else None
    listed = [(user_id, counts[user_id]) for user_id in ordered if user_id in counts]
    return listed, max(0, len(ordered) - PEOPLE_MAX), cut


def rows(person: Person) -> tuple[list, int]:
    """(the newest memories as [(digest, text)], how many older are not shown).
    Stored oldest first."""
    newest = list(reversed(person.memories or []))
    return ([(digest(text), clean(text, TEXT_SHOWN)) for text in newest[:MEMORIES_MAX]],
            max(0, len(newest) - MEMORIES_MAX))


def drawn(person: Person) -> str:
    """What "delete all" carries: a digest of the stored value."""
    return digest(person.raw) if person.raw is not None else ""


async def _apply(request: Request, guild: int, user_id: str, action: str, memory: UserMemory,
                 run, refused: str) -> tuple:
    """(what `run` returned, "") when it changed something, else (None, the
    outcome). `refused` is the outcome of nothing to do."""
    result = None
    try:
        result = await run()
        outcome = "" if result else refused
    except MemoryBusy:          # nothing of this try was written
        outcome = "busy"
    except Exception:
        # It may have been written before the failure: say so in the log.
        await audit.record(request, action, target=user_id, new="unknown", guild=guild)
        raise
    if outcome and memory.answer_lost:     # it may be our own write
        await audit.record(request, action, target=user_id, new="unknown", guild=guild)
        outcome = "unsure"
    return result, outcome


async def delete_one(request: Request, guild: int, user_id: str, wanted: str) -> str:
    person = await read(guild, user_id)
    text = next((m for m in person.memories or [] if digest(m) == wanted), None)
    if text is None:
        return "gone"
    memory = _memory(guild, user_id)
    _, outcome = await _apply(request, guild, user_id, "memories.delete", memory,
                              lambda: memory.remove(text), "gone")
    if outcome:
        return outcome
    await audit.record(request, "memories.delete", target=user_id, guild=guild, detail="1 memory")
    return "deleted"


async def delete_all(request: Request, guild: int, user_id: str, shown: str) -> str:
    if not (await read(guild, user_id)).readable:
        return "conflict"
    memory = _memory(guild, user_id)
    count, outcome = await _apply(request, guild, user_id, "memories.delete_all", memory,
                                  lambda: memory.clear_if(shown), "conflict")
    if outcome:
        return outcome
    await audit.record(request, "memories.delete_all", target=user_id, guild=guild,
                       detail=f"{count} {'memory' if count == 1 else 'memories'}")
    return "cleared"
