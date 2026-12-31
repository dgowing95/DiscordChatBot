"""Core's shutdown: a cancelled loop ends even when its cancel comes out as
another error, and no loop can keep the workspaces from being saved.

A cancel that lands in a watched pipeline while Redis is silent leaves redis-py's
UNWATCH clean-up as TimeoutError, which a broad except catches."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from classes import message_queue as mq
from classes import skill_curator, usage_counters

import main as m


class Converting:
    """An await that turns the first cancel of its task into TimeoutError."""

    def __init__(self):
        self.entered = asyncio.Event()

    async def __call__(self, *args, **kwargs):
        if self.entered.is_set():
            await asyncio.sleep(3600)
        self.entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise TimeoutError("Redis is silent") from None


async def _assert_one_cancel_ends(loop, entered):
    task = asyncio.create_task(loop)
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=1)
    if not done:
        task.cancel()      # only the first is turned into another error
        await asyncio.wait({task})
    assert done and task.cancelled()


@pytest.mark.asyncio
async def test_the_usage_loop_ends(monkeypatch):
    monkeypatch.setattr(usage_counters, "FLUSH_SECONDS", 0)
    counters = usage_counters.UsageCounters(SimpleNamespace())
    counters.flush = silent = Converting()
    await _assert_one_cancel_ends(counters.run_forever(), silent.entered)


@pytest.mark.asyncio
async def test_the_schedule_loop_ends(monkeypatch):
    silent = Converting()
    monkeypatch.setattr(m.automation_runner, "poll_schedules", silent)
    await _assert_one_cancel_ends(m.schedule_forever(), silent.entered)


@pytest.mark.asyncio
async def test_a_queue_worker_ends_though_the_item_swallowed_its_cancel(monkeypatch):
    silent = Converting()

    async def item(message):
        try:
            await silent()
        except Exception:
            pass       # as an automation run does
        finally:
            m.message_queue.task_done()

    mq.reset_pool()
    queue = asyncio.Queue()
    queue.put_nowait(SimpleNamespace(guild=None))
    monkeypatch.setattr(m, "message_queue", queue)
    monkeypatch.setattr(m, "_process_item", item)
    monkeypatch.setattr(m.client, "stopping", True, raising=False)      # as _shut_down does
    await _assert_one_cancel_ends(m._process_messages(), silent.entered)


@pytest.mark.asyncio
async def test_a_cancel_an_item_kept_to_itself_does_not_end_a_healthy_worker(monkeypatch):
    """A library that cancels its own task and forgets uncancel() leaves the
    count above zero for good."""
    handled = []

    async def item(message):
        try:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            pass
        handled.append(message)
        queue.task_done()

    mq.reset_pool()
    queue = asyncio.Queue()
    for name in ("first", "second"):
        queue.put_nowait(SimpleNamespace(guild=None, name=name))
    monkeypatch.setattr(m, "message_queue", queue)
    monkeypatch.setattr(m, "_process_item", item)
    worker = asyncio.create_task(m._process_messages())
    try:
        await asyncio.wait_for(queue.join(), 1)
        assert [message.name for message in handled] == ["first", "second"] and not worker.done()
    finally:
        worker.cancel()
        await asyncio.wait({worker})


@pytest.mark.asyncio
async def test_a_workflow_that_will_not_stop_is_left_behind(monkeypatch, caplog):
    from classes import workflows
    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass

    task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    monkeypatch.setattr(workflows, "_RUNNING", {"1": SimpleNamespace(task=task)})
    try:
        with caplog.at_level(logging.ERROR):
            await asyncio.wait_for(workflows.shutdown(0.05), 2)
        assert "1 workflow(s) did not stop" in caplog.text
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_the_skills_tidy_up_ends_though_the_pass_swallowed_its_cancel(monkeypatch):
    silent = Converting()

    async def curate(guild):
        try:
            await silent()
        except Exception:
            pass       # as one change of a pass does

    monkeypatch.setattr(skill_curator, "FIRST_TICK_SECONDS", (0, 0))
    curator = skill_curator.Curator.__new__(skill_curator.Curator)
    curator.curate = curate
    curator.store = SimpleNamespace(count_live=AsyncMock(return_value=0))
    await _assert_one_cancel_ends(curator.run_forever(lambda: [111]), silent.entered)


@pytest.mark.asyncio
async def test_a_loop_that_will_not_stop_does_not_keep_the_workspaces_from_being_saved(monkeypatch, caplog):
    from classes import workflows, workspace_manager
    saved = AsyncMock()
    monkeypatch.setattr(workflows, "shutdown", AsyncMock())
    monkeypatch.setattr(workspace_manager, "workspaces", lambda: SimpleNamespace(shutdown=saved))
    monkeypatch.setattr(m, "close_http_session", AsyncMock())
    monkeypatch.setattr(m, "TASK_STOP_SECONDS", 0.05)
    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass

    task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    bot = m.Bot(intents=discord.Intents.default())
    bot.background_tasks = [task]
    try:
        with caplog.at_level(logging.ERROR):
            await asyncio.wait_for(bot._shut_down(), 2)
        assert bot.stopping      # what ends a queue worker whose item kept its cancel
        saved.assert_awaited_once()
        # The loops used all the time: the workflows still get their minimum.
        workflows.shutdown.assert_awaited_once_with(m.WORKFLOW_STOP_MIN_SECONDS)
        assert "stubborn did not stop" in caplog.text
    finally:
        release.set()
        await task
