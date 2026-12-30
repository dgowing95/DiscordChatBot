"""Sending a command to core and waiting for its answer (dashboard/commands.py).

Run from the repo root: pytest dashboard/tests/dashboard_commands_tests.py
"""
import asyncio
import json

import pytest

from classes import admin_protocol

from dashboard import commands

STREAM = "dcb:admin:v1:test:commands"
USER = "987654321098765432"


@pytest.fixture
def waits(web, monkeypatch):
    """Time that passes only while send() sleeps."""
    state = {"now": 0.0, "sleeps": 0, "answer": None}

    async def sleep(seconds):
        state["now"] += seconds
        state["sleeps"] += 1
        if state["answer"] and state["sleeps"] == 2:
            state["answer"]()

    monkeypatch.setattr(commands, "clock", lambda: state["now"])
    monkeypatch.setattr(commands, "sleep", sleep)
    return state


def _answer(fake_redis, text):
    def answer():
        [(_, entry)] = fake_redis.data[STREAM].entries
        fake_redis.data[f"dcb:admin:v1:test:result:{entry['id']}"] = text
    return answer


def test_an_answer(waits, fake_redis, admin_id):
    waits["answer"] = _answer(fake_redis, admin_protocol.result(True, "Someone", {"id": USER}))
    result = asyncio.run(commands.send("user.lookup", {"user_id": USER}, admin_id))
    assert result == {"ok": True, "text": "Someone", "data": {"id": USER}}
    [(_, fields)] = asyncio.run(fake_redis.xrange(STREAM))
    command_id, kind, args, by = admin_protocol.parse_command(fields)
    assert (kind, args, by) == ("user.lookup", {"user_id": USER}, admin_id)


def test_no_answer_until_the_command_can_no_longer_run(waits, admin_id):
    """Core may pick it up at the age limit and then run its handler."""
    result = asyncio.run(commands.send("user.lookup", {"user_id": USER}, admin_id))
    assert result == {"ok": False, "text": "The bot did not answer", "data": {}}
    latest = admin_protocol.COMMAND_MAX_AGE_SECONDS + admin_protocol.HANDLER_TIMEOUT_SECONDS
    assert waits["now"] == pytest.approx(latest + 1)


def test_an_answer_written_late_is_still_seen(waits, fake_redis, admin_id, monkeypatch):
    answer = _answer(fake_redis, admin_protocol.result(True, "Someone"))
    real = commands.sleep

    async def sleep(seconds):
        await real(seconds)
        if waits["now"] == 23.5:
            answer()

    monkeypatch.setattr(commands, "sleep", sleep)
    assert asyncio.run(commands.send("user.lookup", {"user_id": USER}, admin_id))["ok"]


@pytest.mark.parametrize("stored", ["not json", json.dumps([1]), ""])
def test_an_answer_that_cannot_be_read_counts_as_none(waits, fake_redis, admin_id, stored):
    waits["answer"] = _answer(fake_redis, stored)
    assert asyncio.run(commands.send("user.lookup", {"user_id": USER}, admin_id))["ok"] is False


@pytest.mark.parametrize("kind, args", [("user.lookup", {"user_id": "alice"}), ("core.stop", {})])
def test_an_invalid_command_is_never_sent(waits, fake_redis, admin_id, kind, args):
    result = asyncio.run(commands.send(kind, args, admin_id))
    assert result["ok"] is False and result["text"]
    assert STREAM not in fake_redis.data
