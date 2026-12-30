"""classes/config_manager.py: the keys, the compare-and-set the dashboard
saves with, and the value checks."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from redis.exceptions import WatchError

from classes import config_manager
from classes.config_manager import configManager


def run(coroutine):
    return asyncio.run(coroutine)


def client(stored):
    """A Redis client whose one key holds `stored`; .pipe is its pipeline."""
    redis = MagicMock()
    pipe = MagicMock()
    pipe.__aenter__.return_value = pipe
    pipe.watch = AsyncMock()
    pipe.get = AsyncMock(return_value=stored)
    pipe.execute = AsyncMock()
    redis.pipeline.return_value = pipe
    redis.get = AsyncMock(return_value=stored)
    redis.pipe = pipe
    return redis


def test_the_key_and_a_client_of_the_callers():
    redis = client("")
    config = configManager(redis)
    assert run(config.get_setting("system", 5)) is False
    assert run(config.stored_setting("system", 5)) == ""
    redis.get.assert_awaited_with("dcb:5:system")


@pytest.mark.parametrize("value", ["new", None])
def test_replace_writes_while_the_value_is_the_one_expected(value):
    redis = client("old")
    assert run(configManager(redis).replace_setting("system", "old", value, 5)) is True
    redis.pipe.watch.assert_awaited_once_with("dcb:5:system")
    if value is None:
        redis.pipe.delete.assert_called_once_with("dcb:5:system")
    else:
        redis.pipe.set.assert_called_once_with("dcb:5:system", "new")


@pytest.mark.parametrize("expected", ["older", None])
def test_replace_refuses_a_value_changed_since(expected):
    redis = client("old")
    assert run(configManager(redis).replace_setting("system", expected, "new", 5)) is False
    redis.pipe.execute.assert_not_awaited()


def test_replace_refuses_a_write_made_in_between():
    redis = client("old")
    redis.pipe.execute.side_effect = WatchError()
    assert run(configManager(redis).replace_setting("system", "old", "new", 5)) is False


@pytest.mark.parametrize("given, stored", [
    (" AF_Heart ", "af_heart"),
    ("af_bella:0.6,am_adam:0.4", "af_bella:0.6,am_adam:0.4"),
    ("af_bella : .5, am_adam", "af_bella : .5, am_adam"),
])
def test_a_voice_name(given, stored):
    assert config_manager.voice_name_text(given) == stored


@pytest.mark.parametrize("given", [
    "", " , ", "heart", "af_heart;x", "af_heart:0", "af_heart:-1", "af_heart:nan", "af_heart:" + "9" * 400,
    "af_a,af_b,af_c,af_d,af_e", "af_" + "a" * 300,
])
def test_a_refused_voice_name(given):
    with pytest.raises(ValueError):
        config_manager.voice_name_text(given)


@pytest.mark.parametrize("raw, on", [("True", True), ("on", True), ("False", False), ("", False),
                                     (None, False), (False, False)])
def test_a_stored_switch(raw, on):
    assert config_manager.switch_is_on(raw) is on
