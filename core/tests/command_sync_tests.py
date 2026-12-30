"""The batching of slash command syncs (core/classes/command_sync.py), on a
clock the test moves.

Run from the repo root:
    pytest core/tests/command_sync_tests.py
"""
import asyncio

import pytest

from classes.command_sync import MAX_FAILURES, CommandGroup, CommandSync


class Tree:
    def __init__(self, clock):
        self.clock = clock
        self.names = set()
        self.synced = []        # (when, names)
        self.fail = 0

    def remove_command(self, name):
        self.names.remove(name)

    async def sync(self):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("Discord said no")
        self.synced.append((self.clock(), sorted(self.names)))
        return []


class Rig:
    def __init__(self):
        self.now = 1000.0
        self.slept = []
        self.during_sleep = None
        self.on = {"a": False, "b": False}
        self.tree = Tree(lambda: self.now)
        groups = [CommandGroup((key,), lambda key=key: self.on[key],
                               lambda tree, key=key: tree.names.add(key)) for key in self.on]
        self.sync = CommandSync(self.tree, groups, clock=lambda: self.now, sleep=self.sleep)

    async def sleep(self, seconds):
        self.slept.append(seconds)
        if self.during_sleep:
            self.during_sleep()
            self.during_sleep = None
        self.now += seconds

    async def change(self, **on):
        self.on.update(on)
        self.sync.request()
        if self.sync.task is not None:
            await self.sync.task


@pytest.mark.asyncio
async def test_nothing_changed_means_no_sync():
    rig = Rig()
    await rig.sync.sync()
    await rig.change()
    assert rig.sync.task is None and len(rig.tree.synced) == 1


@pytest.mark.asyncio
async def test_syncs_are_a_minute_apart_and_a_waiting_one_takes_later_changes():
    rig = Rig()
    await rig.sync.sync()
    rig.now += 10
    rig.during_sleep = lambda: rig.on.update(b=True)
    await rig.change(a=True)
    assert rig.slept == [50]
    assert rig.tree.synced[1:] == [(1060.0, ["a", "b"])]
    rig.now += 61
    await rig.change(a=False)
    assert rig.slept == [50] and rig.tree.synced[-1][1] == ["b"]


@pytest.mark.asyncio
async def test_a_change_taken_back_while_waiting_is_not_synced():
    rig = Rig()
    await rig.sync.sync()
    rig.during_sleep = lambda: rig.on.update(a=False)
    await rig.change(a=True)
    assert len(rig.tree.synced) == 1 and rig.tree.names == set()


@pytest.mark.asyncio
async def test_a_command_stays_on_the_tree_until_the_sync_that_removes_it():
    rig = Rig()
    rig.on["a"] = True
    await rig.sync.sync()
    seen = []
    rig.during_sleep = lambda: seen.append(set(rig.tree.names))
    await rig.change(a=False)
    assert seen == [{"a"}] and rig.tree.names == set()


@pytest.mark.asyncio
async def test_only_one_task_runs_at_a_time():
    rig = Rig()
    await rig.sync.sync()
    rig.on["a"] = True
    rig.sync.request()
    first = rig.sync.task
    rig.on["b"] = True
    rig.sync.request()
    assert rig.sync.task is first
    await first
    assert rig.tree.synced[-1][1] == ["a", "b"] and len(rig.tree.synced) == 2


@pytest.mark.asyncio
async def test_a_failed_sync_is_tried_again_a_minute_later_and_gives_up_in_the_end():
    rig = Rig()
    await rig.sync.sync()
    rig.tree.fail = 1
    await rig.change(a=True)
    assert rig.slept == [60, 60] and rig.tree.synced[-1][1] == ["a"]

    rig.tree.fail = MAX_FAILURES
    await rig.change(b=True)
    assert rig.tree.fail == 0 and rig.tree.synced[-1][1] == ["a"]
    await rig.change()      # the next change (or reload) tries again
    assert rig.tree.synced[-1][1] == ["a", "b"]


@pytest.mark.asyncio
async def test_a_failed_first_sync_raises_and_a_later_request_retries():
    rig = Rig()
    rig.tree.fail = 1
    with pytest.raises(RuntimeError):
        await rig.sync.sync()
    await rig.change()
    assert len(rig.tree.synced) == 1


@pytest.mark.asyncio
async def test_a_command_whose_removal_failed_to_sync_goes_back_on_the_tree():
    rig = Rig()
    rig.on["a"] = True
    await rig.sync.sync()
    rig.tree.fail = MAX_FAILURES
    await rig.change(a=False)
    assert rig.tree.names == {"a"}
    await rig.change()
    assert rig.tree.names == set() and rig.tree.synced[-1][1] == []
