"""A server's saved skills, for the Skills tab (docs/admin-plan.md, section
11). Read and changed through classes.skill_store, whose version check carries
the version the page showed, so a change made meanwhile is a conflict.

Three things differ from the bot's own use of the store:

- This process loads no stored settings, so the server's limits are resolved
  here (settings_store) and passed in.
- An operator is nobody in the server: a revert's author is ADMIN_ACTOR and
  its note says "by an admin"; a delete and a restore are marked "admin". A restore or a revert still counts as a
  person's change, so the daily tidy-up leaves the skill alone
  (skill_curator.protected).
- What is read is untrusted: a record with a wrong shape or a huge size is
  left out and counted, every list is capped and every text is cut.

Every change is one audit entry, without the skill's text. Nothing is posted in
Discord.
"""
import json
import logging

from fastapi import Request
from redis.exceptions import ResponseError

from classes import skill_format
from classes import skill_store as ss

from dashboard import audit, published, redis_store, settings_store

log = logging.getLogger("dashboard.skills")

BY_ADMIN = "admin"           # deleted_by / restored_by: no operator's id
NAMES_MAX = 5000            # names looked at
SKILLS_MAX = 500            # rows listed
RECORD_MAX = 32_000_000     # bytes of one record; a larger one is not read
# Bytes of the records in one export. The zip and its history are built in
# memory, several times this at the peak, and the pod has 256Mi.
EXPORT_MAX = 20_000_000
TEXT_SHOWN = 20_000
FILES_SHOWN = 20
VERSIONS_SHOWN = 100

# Where a version came from, in the words /skills history uses.
SOURCES = {"brain": "saved by the bot", "reflection": "after reviewing a job", "curator": "daily tidy-up",
           "command": "edited with /skills", "revert": "reverted"}


def valid_name(name: str) -> bool:
    return bool(skill_format.NAME_RE.fullmatch(name))


def clean(value, limit: int = TEXT_SHOWN) -> str:
    """Stored text as a page may show it: cut, and with nothing in it that
    cannot be sent (a lone surrogate)."""
    text = str(value)
    cut = text[:limit] + ("..." if len(text) > limit else "")
    return cut.encode("utf-8", "replace").decode("utf-8")


def _store() -> ss.SkillStore:
    return ss.SkillStore(redis_store.redis(), clock=redis_store.now)


async def _size(keys: list) -> int:
    """The bytes of these records together, in one round trip. A key that is
    not text counts nothing: the export leaves it out."""
    async with redis_store.redis().pipeline(transaction=False) as pipe:
        for each in keys:
            pipe.strlen(each)
        sizes = await pipe.execute(raise_on_error=False)
    return sum(size for size in sizes if isinstance(size, int))


async def record(guild: int, name: str) -> dict | None:
    """One skill's whole record, or None: unknown, too large or not the shape
    the store writes."""
    async for _, raw in redis_store.capped_values([ss._key(guild, name)], RECORD_MAX):
        return _record(raw, name)


def _record(raw, name: str) -> dict | None:
    if raw is redis_store.UNREADABLE or raw is None:
        return None
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return doc if ss.sound(doc, name) else None


async def _names(guild: int) -> tuple[list, int, int] | None:
    """(the names to show, how many more there are, how many are not names), or
    None when the server's list cannot be read."""
    client = redis_store.redis()
    found = set()
    try:
        total = await client.scard(ss._names(guild))
        async for name in client.sscan_iter(ss._names(guild), count=500):
            found.add(name)
            if len(found) >= NAMES_MAX:
                break
    except (ResponseError, UnicodeDecodeError):
        return None
    valid = sorted(name for name in found if valid_name(name))
    shown, bad = valid[:SKILLS_MAX], len(found) - len(valid)
    return shown, max(0, total - len(shown) - bad), bad


def _row(doc: dict) -> dict:
    current = doc["versions"][-1]
    return {"name": doc["name"], "description": clean(current["description"], skill_format.DESCRIPTION_CHARS),
            "version": current["v"], "versions": len(doc["versions"]), "deleted": bool(doc.get("deleted")),
            "uses": published.number(doc.get("uses")) or 0,
            "successes": published.number(doc.get("successes")) or 0,
            "last_used": doc.get("last_used_at")}


async def listing(guild: int) -> tuple[list, int, int] | None:
    """(rows, how many are not shown, how many of the shown names could not be
    read), live skills first; None when the list itself cannot be read."""
    names = await _names(guild)
    if names is None:
        return None
    shown, more, broken = names
    rows = []
    keys = {ss._key(guild, name): name for name in shown}
    async for key, raw in redis_store.capped_values(list(keys), RECORD_MAX):
        doc = _record(raw, keys[key])
        if doc is None:
            broken += 1
        else:
            rows.append(_row(doc))
    rows.sort(key=lambda row: (row["deleted"], row["name"]))
    return rows, more, broken


def shown_skill(doc: dict, version: int | None = None) -> dict | None:
    """A record as its page shows it, at its current version or at `version`."""
    current = doc["versions"][-1]
    chosen = current if version is None else next((v for v in doc["versions"] if v["v"] == version), None)
    if chosen is None:
        return None
    files = sorted((chosen.get("files") or {}).items())
    history = [{"v": v["v"], "author": v.get("author_id") if type(v.get("author_id")) is int else 0,
                "source": SOURCES.get(clean(v.get("source"), 40), clean(v.get("source") or "", 40)),
                "at": v["created_at"], "note": clean(v.get("note") or "", skill_format.NOTE_CHARS),
                "current": v is current}
               for v in reversed(doc["versions"])]
    return {
        **_row(doc), "shown": chosen["v"], "description": clean(chosen["description"], 1000),
        "body": clean(chosen["body"]),
        "files": [(clean(path, 200), clean(text)) for path, text in files[:FILES_SHOWN]],
        "more_files": max(0, len(files) - FILES_SHOWN),
        "history": history[:VERSIONS_SHOWN], "more_versions": max(0, len(history) - VERSIONS_SHOWN),
    }


# --- changes ----------------------------------------------------------------------
async def _limits(guild: int) -> dict | None:
    """The server's SKILLS_* values as core resolves them, or None when its
    overrides cannot be read: the shared limits might be looser than its own."""
    stored = await settings_store.read(guild=guild)
    if guild in stored.unreadable:
        return None
    return skill_format.settings(settings_store.resolved(stored, guild))


async def _change(request: Request, guild: int, name: str, action: str, run, done: str) -> str:
    """Runs one change and audits it. `run` returns the audit entry's old, new
    and detail. Returns the outcome's code."""
    if await record(guild, name) is None:
        return "gone"
    store = _store()
    try:
        values = await run(store)
    except ss.SkillError as exc:
        if store.answer_lost:     # it may be our own write that the retry found
            await audit.record(request, action, target=name, new="unknown", guild=guild)
            return "unsure"
        if isinstance(exc, ss.BusyError):
            return "busy"
        return "full" if isinstance(exc, ss.QuotaError) else "conflict"
    except Exception as exc:
        # It may have been written before the failure: say so in the log.
        await audit.record(request, action, target=name, new="unknown", guild=guild)
        if isinstance(exc, ResponseError):     # a set of the server's is not one
            return "broken"
        raise
    await audit.record(request, action, target=name, guild=guild, **values)
    return done


async def delete(request: Request, guild: int, name: str, version: int) -> str:
    async def run(store):
        await store.delete(guild, name, BY_ADMIN, expect_version=version)
        return {"old": f"version {version}"}
    return await _change(request, guild, name, "skills.delete", run, "deleted")


async def restore(request: Request, guild: int, name: str, version: int) -> str:
    limits = await _limits(guild)
    if limits is None:
        return "unreadable"

    async def run(store):
        await store.restore(guild, name, BY_ADMIN, expect_version=version, settings=limits)
        return {"new": f"version {version}"}
    return await _change(request, guild, name, "skills.restore", run, "restored")


async def revert(request: Request, guild: int, name: str, version: int, to: int) -> str:
    """`version`: the current one as the page showed it; `to`: the one to copy."""
    limits = await _limits(guild)
    if limits is None:
        return "unreadable"

    async def run(store):
        new = await store.revert(guild, name, to, ss.ADMIN_ACTOR, expect_version=version,
                                    settings=limits, by="by an admin")
        return {"old": f"version {version}", "new": f"version {new}", "detail": f"back to version {to}"}
    return await _change(request, guild, name, "skills.revert", run, "reverted")


# --- export -----------------------------------------------------------------------
async def export(guild: int, name: str | None = None) -> bytes | str:
    """The zip /skills export gives (of one skill with `name`), or why not."""
    if name is None:
        names = await _names(guild)
        if names is None:
            return "The server's list of skills cannot be read."
        wanted, more, _ = names
        if more:
            return "There are too many skills for one download. Export them one at a time."
    else:
        wanted = [name]
    if wanted and await _size([ss._key(guild, each) for each in wanted]) > EXPORT_MAX:
        return ("This skill is too large to download here." if name else
                "These skills are too large for one download. Export them one at a time.")
    try:
        return await _store().export(guild, only=name)
    except (ResponseError, ValueError, RecursionError) as exc:
        log.warning("skills of server %s could not be exported: %s", guild, type(exc).__name__)
        return "A stored skill cannot be read, so nothing was exported."
