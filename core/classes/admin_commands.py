"""Carries out what the dashboard asks core to do (docs/admin-plan.md,
section 8). Only used with the dashboard on.

The dashboard adds an entry to the `commands` stream; this reads it and
answers in the result key the entry's id names, which the page polls.

- Only entries added after core started are read: the stream's last id is
  taken first ("0-0" for an empty stream, where everything that comes is new).
- One command at a time, in order. Its age is checked when its turn comes, so
  one that waited behind a slow command past the limit is dropped, not carried
  out late.
- The dashboard is not trusted with more than the fixed list
  (admin_protocol.COMMANDS_ALLOWED). No command, handler or Redis error ends
  the loop.

The handlers are registered by main.py, so this module knows no discord.
"""
import asyncio
import logging
import re
import time

from classes import admin_protocol as protocol

logger = logging.getLogger(__name__)

# Well under redis-py's own 5 second socket timeout, which also counts while a
# blocking read waits.
BLOCK_MILLISECONDS = 2000
BATCH = 10
RETRY_SECONDS = 5.0
HANDLER_TIMEOUT_SECONDS = 10.0
FAILED = "The bot could not do that"

_ID_RE = re.compile(r"[0-9a-f]{32}")


class CommandReader:
    def __init__(self, redis, instance: str, *, handler_timeout: float = HANDLER_TIMEOUT_SECONDS,
                 now=time.time):
        self.redis = redis
        self.instance = instance
        self.handler_timeout = handler_timeout
        self._now = now
        self._handlers = {}

    def register(self, kind: str, handler) -> None:
        """`await handler(args, by)` returns the result text
        (admin_protocol.result). `args` are already checked."""
        self._handlers[kind] = handler

    async def _answer(self, command_id: str, result: str) -> None:
        await self.redis.set(protocol.result_key(self.instance, command_id), result,
                             ex=protocol.RESULT_TTL_SECONDS)

    async def handle(self, fields: dict) -> None:
        """One stream entry. Raises only when the answer cannot be written."""
        try:
            parsed = protocol.parse_command(fields, now=self._now())
        except Exception as exc:
            # Anything a hostile entry can raise, not only ValueError.
            command_id = str(fields.get("id", ""))
            logger.warning(f"Dashboard command refused: {exc}")
            if _ID_RE.fullmatch(command_id):
                await self._answer(command_id, protocol.result(False, str(exc)))
            return
        if parsed is None:
            logger.debug("Dropped a dashboard command that was too old")
            return
        command_id, kind, args, by = parsed
        await self._answer(command_id, await self._run(kind, args, by))

    async def _run(self, kind: str, args: dict, by: str) -> str:
        handler = self._handlers.get(kind)
        if handler is None:
            logger.warning(f"No handler for the dashboard command {kind!r}")
            return protocol.result(False, FAILED)
        try:
            result = await asyncio.wait_for(handler(args, by), self.handler_timeout)
            logger.info(f"Dashboard command {kind} from {by!r} done")
            return result
        except asyncio.TimeoutError:
            logger.error(f"The dashboard command {kind} took over {self.handler_timeout:g}s and was stopped")
        except asyncio.CancelledError:
            # Ours (core is shutting down) goes on up. A handler that awaited
            # something cancelled elsewhere only failed.
            if asyncio.current_task().cancelling():
                raise
            logger.error(f"The dashboard command {kind} was cancelled")
        except Exception:
            logger.exception(f"The dashboard command {kind} failed")
        return protocol.result(False, FAILED)

    async def run_forever(self, *, block: int = BLOCK_MILLISECONDS, retry: float = RETRY_SECONDS) -> None:
        stream = protocol.key(self.instance, protocol.COMMANDS)
        last = None
        failing = False
        while True:
            try:
                if last is None:
                    newest = await self.redis.xrevrange(stream, count=1)
                    last = newest[0][0] if newest else "0-0"
                reply = await self.redis.xread({stream: last}, count=BATCH, block=block)
                if failing:
                    logger.info("Reading the dashboard's commands again")
                    failing = False
                for _, entries in reply or []:
                    for entry_id, fields in entries:
                        # Moved on first: a command is never carried out twice.
                        last = entry_id
                        await self.handle(fields or {})
            except Exception as exc:
                # Once per outage, not every few seconds while Redis is away.
                log = logger.debug if failing else logger.warning
                log(f"Cannot read the dashboard's commands: {exc!r}")
                failing = True
                await asyncio.sleep(retry)
