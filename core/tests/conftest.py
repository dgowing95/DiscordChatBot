"""Shared fixtures for the whole suite."""
import sys

import pytest

from classes import brain_runs, llm_lanes, runtime_settings, usage_counters


@pytest.fixture(autouse=True)
def _no_lanes_between_tests():
    """A /props refresh in one test lanes a host process-wide (llm_lanes'
    registry); without this a later test's model calls would wait on it."""
    llm_lanes.reset()
    yield
    llm_lanes.reset()


@pytest.fixture(autouse=True)
def _no_brain_runs_between_tests():
    """The registry of brain calls, and its listeners, are process-wide."""
    brain_runs.reset()
    yield
    brain_runs.reset()


@pytest.fixture(autouse=True)
def _no_usage_counting_between_tests():
    """A test that starts core's admin tasks turns counting on, process-wide."""
    yield
    usage_counters.stop()


@pytest.fixture(autouse=True)
def _no_stored_settings_between_tests():
    """Settings a test loaded (runtime_settings.load), and the server or the
    pinned limits it set, are process-wide: without this a later test would
    read them in place of its own monkeypatched environment."""
    runtime_settings.reset()
    guild = runtime_settings.current_guild.set(None)
    pinned = runtime_settings._pinned.set(None)
    yield
    runtime_settings._pinned.reset(pinned)
    runtime_settings.current_guild.reset(guild)
    runtime_settings.reset()


@pytest.fixture(autouse=True)
def _no_registered_commands_between_tests():
    """main.register_commands leaves its command tree on the module's client:
    without this a later test's settings hook would sync an earlier one's. A
    test that closes that client leaves `stopping` on it, which ends workers."""
    yield
    main = sys.modules.get("main")
    if main is not None and isinstance(main.client, main.Bot):
        main.client.command_sync = None
        main.client.stopping = False


@pytest.fixture(autouse=True)
def _no_shared_workspace_manager(monkeypatch):
    """The workspace manager is built once per process and keeps the number of
    warm workspaces it started with (WORKSPACE_MAX_WARM is a restart
    setting). Each test gets its own, so one that sets the variable is not
    reading a manager an earlier test built."""
    from classes import workspace_manager
    monkeypatch.setattr(workspace_manager, "_WORKSPACES", None)


@pytest.fixture(autouse=True)
def _no_real_prewarm(monkeypatch):
    """MessageHandler pre-warms the server's workspace on every handled
    message (WORKSPACE_PREWARM is on by default). A test must never reach
    the real Docker daemon or Redis that way; the workspace manager's own
    tests pass their settings explicitly."""
    monkeypatch.setenv("WORKSPACE_PREWARM", "0")


@pytest.fixture(autouse=True)
def _no_real_status_line(monkeypatch):
    """The brain's card writes its status line with a side call
    (classes/brain_status.py). A test must never reach a real LLM that way:
    it fails at once here, so the card keeps its rule-written line. Tests of
    the line patch _llm.complete themselves."""
    from unittest.mock import AsyncMock
    from classes import brain_status
    monkeypatch.setattr(brain_status._llm, "complete",
                        AsyncMock(side_effect=RuntimeError("no LLM in tests")))
