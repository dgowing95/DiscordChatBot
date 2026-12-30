"""A slot limiter whose size can change while the bot runs (classes/brain.py
uses it for BRAIN_MAX_CONCURRENT).

An asyncio.Semaphore fixes its size when it is built, so a changed setting
only applied after a restart. Here the limit is a callable, read every time a
decision is made, and there is no "resize" call that could be forgotten:

- A raised limit is noticed by the waiting calls themselves: each looks again
  at least every `recheck` seconds, with no release needed.
- A lowered limit never stops a running call. No new one starts until fewer
  than the new limit are running.
- Waiters are served first come, first served. A slot is counted when it is
  given to a waiter, not when the waiter wakes, so one that is cancelled in
  between hands it straight to the next.

A limit below 1 counts as 1. For one event loop only: no function here awaits
between a check and its update.

Pure: stdlib only.
"""
import asyncio
from collections import deque
from collections.abc import Callable

RECHECK_SECONDS = 1.0


class SlotLimiter:
    def __init__(self, limit: Callable[[], int], recheck: float = RECHECK_SECONDS):
        self._limit = limit
        self._recheck = recheck
        self._in_use = 0
        self._waiters: deque[asyncio.Future] = deque()

    @property
    def limit(self) -> int:
        return max(1, int(self._limit()))

    @property
    def in_use(self) -> int:
        """Slots held now; above `limit` for a while after it is lowered."""
        return self._in_use

    def _grant(self) -> None:
        """Gives free slots to the longest-waiting calls."""
        while self._waiters and self._in_use < self.limit:
            waiter = self._waiters.popleft()
            if not waiter.done():
                self._in_use += 1
                waiter.set_result(None)

    async def acquire(self, timeout: float) -> bool:
        """Waits up to `timeout` seconds for a slot: True when one is now
        held (give it back with release()), False when none came free."""
        # A new call queues behind those already waiting.
        self._grant()
        if not self._waiters and self._in_use < self.limit:
            self._in_use += 1
            return True
        loop = asyncio.get_running_loop()
        # Before the waiter is queued: if this raised afterwards (a timeout
        # that is not a number), the waiter would be granted a slot nobody
        # ever gives back.
        deadline = loop.time() + timeout
        waiter = loop.create_future()
        self._waiters.append(waiter)
        try:
            # asyncio.wait, unlike wait_for, never cancels what it waits on:
            # whether the slot was given is always `waiter.done()`.
            while not waiter.done():
                left = deadline - loop.time()
                if left <= 0:
                    break
                await asyncio.wait({waiter}, timeout=min(self._recheck, left))
                self._grant()
        except BaseException:
            if waiter.done() and not waiter.cancelled():
                self.release()    # given to a call that will never use it
            else:
                self._leave(waiter)
            raise
        if waiter.done():
            return True
        self._leave(waiter)
        return False

    def _leave(self, waiter: asyncio.Future) -> None:
        if waiter in self._waiters:
            self._waiters.remove(waiter)
        self._grant()

    def release(self) -> None:
        """Gives a slot back. Like a BoundedSemaphore, one release too many
        raises ValueError rather than letting an extra call in later."""
        if self._in_use <= 0:
            raise ValueError("release() without a slot held")
        self._in_use -= 1
        self._grant()
