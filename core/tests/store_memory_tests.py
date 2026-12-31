"""store_memory's once-per-reply guard: only a memory that was stored counts."""
import asyncio
import json
from unittest.mock import AsyncMock

from agents.tool_context import ToolContext

from classes import tool_functions
from classes.user_memory import UserMemory


def call(context):
    arguments = json.dumps({"data": "prefers metric units"})
    return tool_functions.store_memory.on_invoke_tool(
        ToolContext(context=context, tool_name="store_memory", tool_call_id="1",
                    tool_arguments=arguments), arguments)


def test_a_store_that_failed_can_be_tried_again(monkeypatch):
    append = AsyncMock(side_effect=[RuntimeError("Memories are busy right now, please try again"), None])
    monkeypatch.setattr(UserMemory, "append", append)
    monkeypatch.setattr(tool_functions, "add_emoji_to_message", AsyncMock())
    monkeypatch.setattr(tool_functions.card, "notice", AsyncMock())
    context = {"redis_save_tool_calls": 0, "user_id": 1, "guild_id": 2}

    async def go():
        return [await call(context) for _ in range(3)]

    failed, stored, again = asyncio.run(go())
    assert "busy" in failed and stored == "Data stored successfully." and "skipped" in again
    assert append.await_count == 2


def test_a_store_that_may_have_been_applied_is_not_tried_again(monkeypatch):
    async def lost(self, data):
        self.answer_lost = True
        raise ConnectionError("down")

    monkeypatch.setattr(UserMemory, "append", lost)
    context = {"redis_save_tool_calls": 0, "user_id": 1, "guild_id": 2}

    async def go():
        return [await call(context) for _ in range(2)]

    first, second = asyncio.run(go())
    assert "may have been stored" in first and "skipped" in second
