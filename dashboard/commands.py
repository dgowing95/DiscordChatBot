"""Asks core to do something and waits for its answer
(docs/admin-plan.md, section 8).

Core drops a command older than COMMAND_MAX_AGE_SECONDS and stops one that runs
for HANDLER_TIMEOUT_SECONDS, so a command picked up at the last moment still
answers within the two together. This waits that long and a second more: after
it, "the bot did not answer" is true, and the command can no longer run. (The
two machines' clocks are taken to agree.) The
caller records the command and its result in the audit log: this module has no
request to take the user and address from.
"""
import asyncio
import time

from classes import admin_protocol

from dashboard import redis_store

WAIT_SECONDS = admin_protocol.COMMAND_MAX_AGE_SECONDS + admin_protocol.HANDLER_TIMEOUT_SECONDS + 1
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
