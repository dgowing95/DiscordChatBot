"""The arguments the shared Redis clients are built with, with and without a
password."""
from unittest.mock import MagicMock

import pytest

from classes import redis_client

TEXT = {"host": "redis.test", "port": 6379, "db": 0, "encoding": "utf-8", "decode_responses": True}
BINARY = {"host": "redis.test", "port": 6379, "db": 0}


@pytest.fixture
def built(monkeypatch):
    constructor = MagicMock()
    monkeypatch.setattr("redis.asyncio.Redis", constructor)
    monkeypatch.setenv("REDIS_HOST", "redis.test")
    redis_client.reset_clients()
    yield constructor
    redis_client.reset_clients()


@pytest.mark.parametrize("password", [None, ""])
def test_without_a_password_nothing_changes(monkeypatch, built, password):
    if password is None:
        monkeypatch.delenv("REDIS_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("REDIS_PASSWORD", password)
    redis_client.text_client()
    redis_client.binary_client()
    assert [call.kwargs for call in built.call_args_list] == [TEXT, BINARY]
    assert not any(call.args for call in built.call_args_list)


def test_both_clients_send_the_password(monkeypatch, built):
    monkeypatch.setenv("REDIS_PASSWORD", "example-password")
    redis_client.text_client()
    redis_client.binary_client()
    assert [call.kwargs for call in built.call_args_list] == [
        {**TEXT, "password": "example-password"}, {**BINARY, "password": "example-password"}]
