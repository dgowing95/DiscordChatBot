"""Keeps the one command tree in step with the feature switches
(docs/admin-plan.md, 4.7): a feature's slash commands exist while it is on
in any server the bot is in. main._command_groups says when each is wanted
(/voice is the exception: it stays while the chart has voice).

The tree changes only right before a sync. A removed command is off the tree
while Discord still lists it (until the sync gets through, which can take
long); feature_commands.refusal_check answers those by name. Syncs are
batched, at most one a minute, since Discord limits how often commands may be
created: a change that arrives while one is waiting or running is picked up by
the same task. A failed sync is tried again a minute later, a few times, then
waits for the next change.

Pure: the tree and the clock are given.
"""
import asyncio
import logging
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

SYNC_INTERVAL_SECONDS = 60
MAX_FAILURES = 5


@dataclass(frozen=True)
class CommandGroup:
    names: tuple        # the root commands `add` puts on the tree
    wanted: object      # () -> bool: whether they should exist now
    add: object         # (tree) -> None


class CommandSync:
    def __init__(self, tree, groups, *, clock=time.monotonic, sleep=asyncio.sleep):
        self.tree = tree
        self.groups = tuple(groups)
        self.clock = clock
        self.sleep = sleep
        self.task = None
        self._present = set()       # indexes of the groups on the tree
        self._synced = None         # the ones Discord was last told; None = unknown
        self._last = None           # when the last sync was tried

    def _wanted(self) -> set:
        return {i for i, group in enumerate(self.groups) if group.wanted()}

    def apply(self) -> None:
        """Adds and removes commands on the tree to match the switches."""
        wanted = self._wanted()
        for i in sorted(self._present - wanted):
            for name in self.groups[i].names:
                self.tree.remove_command(name)
            self._present.discard(i)
        for i in sorted(wanted - self._present):
            self.groups[i].add(self.tree)
            self._present.add(i)

    async def sync(self) -> list:
        """Applies the switches and tells Discord now; the first sync, at
        startup. Raises what the sync raises."""
        before = set(self._present)
        self.apply()
        present = set(self._present)
        self._last = self.clock()
        self._synced = None
        try:
            synced = await self.tree.sync()
        except Exception:
            # Discord still lists what was removed: it goes back on the tree
            # until a sync gets through.
            for i in sorted(before - self._present):
                self.groups[i].add(self.tree)
                self._present.add(i)
            raise
        self._synced = present
        return synced

    def request(self) -> None:
        """A switch may have changed: syncs in the background when it did."""
        if self.task is not None and not self.task.done():
            return      # it looks again after its sync
        if self._wanted() == self._synced:
            return
        self.task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        failures = 0
        while failures < MAX_FAILURES and self._wanted() != self._synced:
            if self._last is not None:
                wait = self._last + SYNC_INTERVAL_SECONDS - self.clock()
                if wait > 0:
                    await self.sleep(wait)
                    continue    # the switches may have changed back
            try:
                await self.sync()
                failures = 0
                logger.info("Slash commands synced after a settings change")
            except Exception:
                failures += 1
                logger.exception("Could not sync the slash commands")
