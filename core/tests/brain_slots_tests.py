"""Tests for the brain's slot limiter (core/classes/brain_slots.py).

Run from the repo root:
    pytest core/tests/brain_slots_tests.py
"""
import asyncio

import pytest

from classes.brain_slots import SlotLimiter

LONG = 5  # a timeout no passing test reaches


def _limiter(limit, recheck=0.005):
    """A limiter and the dict holding its limit, so a test can change it."""
    box = {"limit": limit}
    return SlotLimiter(lambda: box["limit"], recheck=recheck), box


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def _queue(slots, count, order=None):
    """`count` calls waiting for a slot, in order."""
    async def _one(i):
        taken = await slots.acquire(LONG)
        if order is not None:
            order.append(i)
        return taken

    tasks = []
    for i in range(count):
        tasks.append(asyncio.create_task(_one(i)))
        await asyncio.sleep(0)
    return tasks


@pytest.mark.asyncio
async def test_the_limit_is_honoured_and_waiters_go_first_come_first_served():
    slots, _ = _limiter(2)
    assert await slots.acquire(LONG) and await slots.acquire(LONG)
    order = []
    tasks = await _queue(slots, 3, order)
    assert (order, slots.in_use, slots.limit) == ([], 2, 2)
    for done in range(1, 4):
        slots.release()
        await _settle()
        assert order == list(range(done))
        assert slots.in_use == 2
    assert all(await asyncio.gather(*tasks))
    slots.release()
    slots.release()
    assert slots.in_use == 0


@pytest.mark.asyncio
async def test_a_timeout_takes_no_slot():
    slots, _ = _limiter(1)
    assert await slots.acquire(LONG)
    assert not await slots.acquire(0.01)
    assert not await slots.acquire(0)
    assert slots.in_use == 1
    slots.release()
    assert slots.in_use == 0
    assert await slots.acquire(0)  # nothing left queued in front


@pytest.mark.asyncio
async def test_a_cancelled_waiter_leaks_nothing():
    slots, _ = _limiter(1)
    assert await slots.acquire(LONG)
    first, second = await _queue(slots, 2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert slots.in_use == 1
    slots.release()
    assert await second
    assert slots.in_use == 1


@pytest.mark.asyncio
async def test_a_slot_given_to_a_waiter_cancelled_at_that_moment_goes_to_the_next():
    slots, _ = _limiter(1)
    assert await slots.acquire(LONG)
    first, second = await _queue(slots, 2)
    slots.release()  # given to `first`, which has not woken yet
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await asyncio.wait_for(second, 1)
    assert slots.in_use == 1


@pytest.mark.asyncio
async def test_a_slot_that_arrives_as_the_timeout_passes_is_not_lost():
    # A long recheck: the waiter sleeps its whole timeout, and the slot is
    # given after that time is up but before it has woken to see so.
    slots, _ = _limiter(1, recheck=LONG)
    assert await slots.acquire(LONG)
    loop = asyncio.get_running_loop()
    waiting = asyncio.create_task(slots.acquire(0.01))
    await asyncio.sleep(0)
    released = loop.create_future()

    def _release():
        slots.release()
        released.set_result(None)

    loop.call_at(loop.time() + 0.01, _release)
    taken = await waiting
    await released
    assert slots.in_use == (1 if taken else 0)


@pytest.mark.asyncio
async def test_a_raised_limit_lets_a_waiter_in_with_no_release():
    slots, box = _limiter(1)
    assert await slots.acquire(LONG)
    order = []
    tasks = await _queue(slots, 2, order)
    box["limit"] = 2
    assert await asyncio.wait_for(tasks[0], 1)
    assert (order, slots.in_use) == ([0], 2)
    box["limit"] = 3
    assert await asyncio.wait_for(tasks[1], 1)
    assert slots.in_use == 3


@pytest.mark.asyncio
async def test_a_new_call_does_not_jump_the_queue_when_the_limit_rises():
    slots, box = _limiter(1, recheck=LONG)  # the waiter will not look itself
    assert await slots.acquire(LONG)
    waiting, = await _queue(slots, 1)
    box["limit"] = 2
    assert not await slots.acquire(0.01)
    assert await asyncio.wait_for(waiting, 1)
    assert slots.in_use == 2


@pytest.mark.asyncio
async def test_a_lowered_limit_waits_for_enough_calls_to_finish():
    slots, box = _limiter(3)
    for _ in range(3):
        assert await slots.acquire(LONG)
    box["limit"] = 1
    assert (slots.in_use, slots.limit) == (3, 1)  # running calls go on
    waiting, = await _queue(slots, 1)
    for in_use in (2, 1):
        slots.release()
        await asyncio.sleep(0.02)  # past a recheck
        assert not waiting.done()
        assert slots.in_use == in_use
    slots.release()
    assert await waiting
    assert slots.in_use == 1


def test_a_limit_below_one_counts_as_one():
    assert _limiter(0)[0].limit == 1
    assert _limiter(-3)[0].limit == 1


@pytest.mark.asyncio
async def test_a_release_without_a_slot_is_refused():
    slots, _ = _limiter(1)
    with pytest.raises(ValueError):
        slots.release()
    assert await slots.acquire(LONG)
    slots.release()
    with pytest.raises(ValueError):
        slots.release()
    assert slots.in_use == 0


@pytest.mark.asyncio
async def test_a_timeout_that_is_not_a_number_leaves_no_waiter_behind():
    """It raises before the waiter is queued: a waiter left behind would be
    given the next free slot, which nobody would ever give back."""
    limiter = SlotLimiter(lambda: 1)
    assert await limiter.acquire(1)
    with pytest.raises(TypeError):
        await limiter.acquire(None)
    limiter.release()
    assert limiter.in_use == 0
    assert await limiter.acquire(0.01)
