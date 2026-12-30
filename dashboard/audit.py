"""The audit log's writing side (docs/admin-plan.md, section 12): who did what,
when and from where.

Each entry goes to a Redis stream and, as one line, to the pod's log, so a copy
exists where whoever can write to Redis cannot edit it. The log line is written
first: a Redis that is down must not lose it. The line is JSON, so a value with
a newline in it cannot fake a second entry.

Refused sign-ins go to their own short list, limited per Discord id, so someone
trying over and over cannot push real changes out of the log.
"""
import json
import logging

from fastapi import Request

from classes import admin_protocol

from dashboard import auth, redis_store

log = logging.getLogger("dashboard.audit")

REFUSED_PER_HOUR = 3


async def record(request: Request, action: str, target: str = "", old: str = "", new: str = "",
                 guild: str = "", detail: str = "") -> None:
    """One entry, by the request's signed-in user."""
    session = getattr(request.state, "session", None)
    entry = admin_protocol.audit_fields(
        by=session.user.id if session else "", name=session.user.name if session else "",
        ip=auth.client_ip(request), action=action, guild=str(guild), target=target,
        old=old, new=new, detail=detail, now=redis_store.now())
    log.info("audit %s", json.dumps(entry))
    await redis_store.redis().xadd(redis_store.key(admin_protocol.AUDIT), entry,
                                   maxlen=admin_protocol.AUDIT_MAXLEN, approximate=True)


async def refused(request: Request, user: auth.User) -> None:
    """A sign-in by an account that is not in the admin list."""
    if not await auth.within_limit("refused", user.id, REFUSED_PER_HOUR, 3600):
        return
    entry = json.dumps({"at": redis_store.now(), "id": user.id, "name": user.name,
                        "ip": auth.client_ip(request)})
    log.warning("refused sign-in %s", entry)
    async with redis_store.redis().pipeline(transaction=True) as pipe:
        pipe.lpush(redis_store.key(admin_protocol.REFUSED), entry)
        pipe.ltrim(redis_store.key(admin_protocol.REFUSED), 0, admin_protocol.REFUSED_MAX - 1)
        await pipe.execute()
