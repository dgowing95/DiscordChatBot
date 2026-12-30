"""Asks core to do something and waits for its answer
(docs/admin-plan.md, section 8).

Core drops a command older than the same 15 seconds this waits, so "did not
answer" always means the command was not and will not be carried out. The
caller records the command and its result in the audit log: this module has no
request to take the user and address from.
"""
import asyncio
import time

from classes import admin_protocol

from dashboard import redis_store

WAIT_SECONDS = admin_protocol.COMMAND_MAX_AGE_SECONDS
POLL_SECONDS = 0.25
NO_ANSWER = "The bot did not answer"

# A test replaces these two, so that waiting takes no time.
clock = time.monotonic
sleep = asyncio.sleep


async def send(kind: str, args: dict, by: str) -> dict:
    """{"ok": bool, "text": str, "data": dict}. `by` is the user's id."""
    try:
        fields = admin_protocol.command_fields(kind, args, by)
    except ValueError as exc:
        return {"ok": False, "text": str(exc), "data": {}}
    client = redis_store.redis()
    await client.xadd(redis_store.key(admin_protocol.COMMANDS), fields,
                      maxlen=admin_protocol.COMMANDS_MAXLEN, approximate=True)
    answer_key = admin_protocol.result_key(redis_store.instance(), fields["id"])
    deadline = clock() + WAIT_SECONDS
    while True:
        answer = await redis_store.get_json(answer_key)
        if answer is not None:
            data = answer.get("data")
            return {"ok": answer.get("ok") is True, "text": str(answer.get("text", "")),
                    "data": data if isinstance(data, dict) else {}}
        if clock() >= deadline:
            return {"ok": False, "text": NO_ANSWER, "data": {}}
        await sleep(POLL_SECONDS)
