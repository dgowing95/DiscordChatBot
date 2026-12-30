"""The settings registry stays complete, documented and no looser than the parsers.

- Every env var core reads is in exactly one of MANAGED / CHART_ONLY, so a new
  setting fails until someone decides where it belongs.
- The tables in docs/admin-settings.md match the registry, and every chart key
  is a real one.
- A value the registry accepts is read by the setting's own parser as that value.

Run from the repo root: pytest core/tests/settings_registry_tests.py
"""
import importlib
import inspect
import re
from zoneinfo import available_timezones

import pytest

from classes import runtime_settings
from classes import settings_registry as registry
from settings_docs_tests import ROOT, env_names_read_by_core, values_key_paths

HOOKS = {registry.HOOK_BLOCKLIST, registry.HOOK_LANES, registry.HOOK_QUEUE_WORKERS, registry.HOOK_COMMANDS}


# --- completeness ------------------------------------------------------------

def test_no_setting_is_both_managed_and_chart_only():
    assert len(registry.MANAGED) == len(registry.SETTINGS), "a setting is listed twice"
    assert not set(registry.MANAGED) & set(registry.CHART_ONLY)


def test_every_env_var_core_reads_is_placed():
    missing = env_names_read_by_core() - set(registry.MANAGED) - set(registry.CHART_ONLY)
    assert not missing, f"add to MANAGED or CHART_ONLY in settings_registry.py: {sorted(missing)}"


def test_the_registry_names_only_what_core_reads():
    stale = (set(registry.MANAGED) | set(registry.CHART_ONLY)) - env_names_read_by_core()
    assert not stale, f"in settings_registry.py but core no longer reads them: {sorted(stale)}"


def test_every_chart_only_setting_has_a_reason():
    assert all(reason.strip() for reason in registry.CHART_ONLY.values())


# --- docs and chart ----------------------------------------------------------

def _doc_rows() -> list[tuple]:
    text = (ROOT / "docs" / "admin-settings.md").read_text(encoding="utf-8")
    section = text.split("## Managed in the dashboard", 1)[1].split("\n## ", 1)[0]
    rows, group = [], None
    for line in section.splitlines():
        if line.startswith("### "):
            group = line[4:].strip()
        if not line.startswith("|") or line.startswith(("| Setting", "|---")):
            continue
        label, key, name, scope, applies = (cell.strip() for cell in line.strip("|").split("|"))
        marker = " (needs chart)"
        needs_chart = label.endswith(marker)
        rows.append((name.strip("`"), group, label.removesuffix(marker), key.strip("`"),
                     scope, applies, needs_chart))
    return rows


def test_the_docs_tables_match_the_registry():
    in_registry = [(s.name, s.group, s.label, s.values_key, s.scope, s.applies, s.needs_chart)
                   for s in registry.SETTINGS]
    assert _doc_rows() == in_registry


def test_every_values_key_is_in_the_chart():
    text = (ROOT / "charts" / "dis-ai-bot" / "values.yaml").read_text(encoding="utf-8")
    keys = set(values_key_paths(text))
    unknown = [s.values_key for s in registry.SETTINGS if s.values_key not in keys]
    assert not unknown, f"not in values.yaml: {unknown}"


# --- fields ------------------------------------------------------------------

@pytest.mark.parametrize("setting", registry.SETTINGS, ids=lambda s: s.name)
def test_fields_are_consistent(setting):
    r = registry
    assert setting.kind in (r.INT, r.FLOAT, r.BOOL, r.CHOICE, r.TIMEZONE, r.ID_LIST)
    assert setting.scope in (r.GLOBAL, r.SERVER)
    assert setting.applies in (r.LIVE, r.NEW_WORK, r.NEXT_CALL, r.RESTART)
    assert setting.group and setting.label and setting.values_key
    if setting.min is not None or setting.max is not None:
        assert setting.kind in (r.INT, r.FLOAT)
    if setting.min is not None and setting.max is not None:
        assert setting.min <= setting.max
    assert bool(setting.choices) == (setting.kind == r.CHOICE)
    assert setting.default in (("1", "0") if setting.needs_chart else ("",))
    if setting.needs_chart:
        assert setting.kind == r.BOOL
    if setting.applies == r.RESTART:
        assert setting.scope == r.GLOBAL
    assert not setting.hook or setting.hook in HOOKS


def test_hooks_and_the_block_list():
    assert {s.name: s.hook for s in registry.SETTINGS if s.hook} == {
        "BLOCKED_USER_IDS": registry.HOOK_BLOCKLIST,
        "LLM_CHAT_RESERVED": registry.HOOK_LANES,
        "QUEUE_WORKERS": registry.HOOK_QUEUE_WORKERS,
        # The switches that have slash commands.
        "AUTOMATIONS_ENABLED": registry.HOOK_COMMANDS,
        "IMAGE_GEN_ENABLED": registry.HOOK_COMMANDS,
        "SKILLS_ENABLED": registry.HOOK_COMMANDS,
        "VOICE_ENABLED": registry.HOOK_COMMANDS,
        "WORKFLOW_ENABLED": registry.HOOK_COMMANDS,
    }
    assert [s.name for s in registry.SETTINGS if s.keep_on_invalid] == ["BLOCKED_USER_IDS"]


# --- parse / canonical / equal -----------------------------------------------

@pytest.mark.parametrize("name, text, value, canonical", [
    ("BRAIN_MAX_TURNS", " 007 ", 7, "7"),
    ("DOUBLE_REPLY_CHANCE", "0.50", 0.5, "0.5"),
    ("WORKFLOW_MAX_COST", "0", 0.0, "0.0"),
    ("SHOW_THINKING", "TRUE", True, "1"),
    ("SHOW_THINKING", "false", False, "0"),
    ("MSG_HISTORY_MODE", " Anchored ", "anchored", "anchored"),
    ("AUTOMATIONS_TIMEZONE", "Europe/London", "Europe/London", "Europe/London"),
    ("BLOCKED_USER_IDS", "222222, 111111", frozenset({111111, 222222}), "111111,222222"),
    ("BLOCKED_USER_IDS", "", frozenset(), ""),
])
def test_parse_and_canonical(name, text, value, canonical):
    assert registry.parse(name, text) == value
    assert registry.canonical(name, text) == canonical


@pytest.mark.parametrize("name, text", [
    ("BRAIN_MAX_TURNS", "0"),
    ("BRAIN_MAX_TURNS", "1.5"),
    ("BRAIN_MAX_TURNS", ""),
    ("BRAIN_REPEAT_LIMIT", "1"),
    ("RESEARCH_PAGES", "6"),
    ("IMAGE_REVIEW_RETRIES", "3"),
    ("DOUBLE_REPLY_CHANCE", "1.1"),
    ("WORKFLOW_MAX_COST", "nan"),
    ("WORKFLOW_MAX_COST", "inf"),
    ("SHOW_THINKING", "yes"),
    ("MSG_HISTORY_MODE", "rolling"),
    ("AUTOMATIONS_TIMEZONE", "Mars/Olympus"),
    ("AUTOMATIONS_TIMEZONE", "europe/london"),
    ("AUTOMATIONS_TIMEZONE", "../etc/passwd"),
    ("BLOCKED_USER_IDS", "123456, someone"),
    ("NOT_A_SETTING", "1"),
    ("BRAIN_MAX_TURNS", 5),
])
def test_refused(name, text):
    with pytest.raises(registry.Invalid):
        registry.parse(name, text)


@pytest.mark.parametrize("name, a, b, same", [
    ("DOUBLE_REPLY_CHANCE", "0.50", "0.5", True),
    ("SHOW_THINKING", "true", "1", True),
    ("BLOCKED_USER_IDS", "111111 222222", "222222,111111", True),
    ("BRAIN_MAX_TURNS", "5", "6", False),
    ("BRAIN_MAX_TURNS", "lots", "lots", True),
    ("BRAIN_MAX_TURNS", "lots", "5", False),
])
def test_equal(name, a, b, same):
    assert registry.equal(name, a, b) is same


def test_a_number_too_long_for_int_is_invalid_not_a_crash():
    """int() refuses thousands of digits with a plain ValueError; one such
    value in Redis must be an invalid setting, not a failed load."""
    with pytest.raises(registry.Invalid):
        registry.parse("BRAIN_MAX_TURNS", "9" * 5000)
    with pytest.raises(registry.Invalid):
        registry.parse("WORKFLOW_MAX_COST", "9" * 5000)


# --- the registry against the parsers ----------------------------------------

def _reader(module: str, function: str):
    """The real parser. Every reader of a managed setting takes `env`."""
    reader = getattr(importlib.import_module(f"classes.{module}"), function)
    assert "env" in inspect.signature(reader).parameters, f"{module}.{function} does not take env"
    return reader


@pytest.mark.parametrize("name, texts, module, function, key", [
    ("BRAIN_MAX_TURNS", ("1", "250"), "brain_policy", "brain_max_turns", None),
    ("BRAIN_REPEAT_LIMIT", ("2", "9"), "brain_policy", "repeat_limit", None),
    ("WORKFLOW_ENABLED", ("0", "1"), "workflow_policy", "enabled", None),
    ("WORKFLOW_PLAN_REVISIONS", ("1", "5"), "workflow_policy", "plan_revisions", None),
    ("WORKFLOW_MAX_TOKENS", ("0", "9000000"), "workflow_policy", "max_tokens", None),
    ("WORKFLOW_MAX_COST", ("0", "25"), "workflow_policy", "max_cost", None),
    ("SUBAGENT_MAX_OUTPUT_TOKENS", ("0", "64000"), "workflow_policy", "subagent_max_output_tokens", None),
    ("MSG_HISTORY_MODE", ("sliding", "anchored"), "history_policy", "history_mode", None),
    ("MSG_HISTORY_LIMIT", ("1", "40"), "history_policy", "history_limit", None),
    ("DOUBLE_REPLY_CHANCE", ("0", "1"), "reply_policy", "double_reply_chance", None),
    ("DOUBLE_REPLY_COOLDOWN_REPLIES", ("0", "3"), "reply_policy", "cooldown_replies", None),
    ("LLM_CHAT_RESERVED", ("0", "2"), "llm_lanes", "chat_reserved", None),
    ("QUEUE_WORKERS", ("1", "8"), "message_queue", "queue_workers", None),
    ("CONTENT_GUARD_ENABLED", ("0", "1"), "content_guard", "guard_disabled", "inverted"),
    ("WHATS_NEW_ENABLED", ("0", "1"), "whats_new", "whats_new_enabled", None),
    ("EVENTS_ENABLED", ("0", "1"), "event_format", "events_enabled", None),
    ("IMAGE_REVIEW_ENABLED", ("0", "1"), "image_review", "review_enabled", None),
    ("IMAGE_REVIEW_RETRIES", ("0", "2"), "image_review", "review_retries", None),
    ("BLOCKED_USER_IDS", ("", "222222,111111"), "blocklist", "blocked_ids", None),
    ("WORKSPACE_IDLE_SECONDS", ("1", "60"), "workspace_lifecycle", "idle_seconds", None),
    ("WORKSPACE_SNAPSHOT_INTERVAL_SECONDS", ("0", "60"), "workspace_lifecycle",
     "snapshot_interval_seconds", None),
    ("WORKSPACE_PREWARM", ("0", "1"), "workspace_lifecycle", "prewarm", None),
    ("SKILLS_ENABLED", ("0", "1"), "skill_format", "settings", "enabled"),
    ("SKILLS_MAX_VERSIONS", ("2", "90"), "skill_format", "settings", "max_versions"),
    ("SKILLS_MAX_BYTES", ("1024", "200000"), "skill_format", "settings", "max_bytes"),
    ("SKILLS_MAX_FILES", ("0", "30"), "skill_format", "settings", "max_files"),
    ("RESEARCH_BRIEF_ENABLED", ("0", "1"), "research_format", "settings", "enabled"),
    ("RESEARCH_PAGES", ("1", "5"), "research_format", "settings", "pages"),
    ("RESEARCH_FETCH_TIMEOUT", ("1", "90"), "research_format", "settings", "fetch_timeout"),
    ("WEB_FETCH_TIMEOUT", ("1", "90"), "web_policy", "settings", "timeout"),
    ("BROWSER_MIN_CHARS", ("1", "900"), "web_policy", "settings", "browser_min_chars"),
    ("SCHEDULE_MIN_INTERVAL_HOURS", ("1", "24"), "automation_policy", "settings", "min_hours"),
    ("RULE_COOLDOWN_SECONDS", ("0", "90"), "automation_policy", "settings", "cooldown"),
    ("VOICE_THINKING", ("0", "1"), "voice_policy", "settings", "thinking"),
    ("VOICE_IDLE_LEAVE_SECONDS", ("1", "90"), "voice_policy", "settings", "idle_leave_seconds"),
    ("VOICE_FOLLOWUP_SECONDS", ("0", "12.5"), "voice_policy", "settings", "followup_seconds"),
])
def test_the_parser_reads_what_the_registry_accepts(name, texts, module, function, key):
    reader = _reader(module, function)
    for text in texts:
        read = reader(env={name: registry.canonical(name, text)})
        if key == "inverted":
            read = not read
        elif key:
            read = read[key]
        assert read == registry.parse(name, text), f"{name}={text!r}"


def test_every_accepted_timezone_resolves():
    from classes.automation_policy import resolve_timezone
    wrong = [name for name in available_timezones() if resolve_timezone(name) != name]
    assert not wrong


@pytest.mark.parametrize("name, module, function, key", [
    ("IMAGE_GEN_ENABLED", "image_generation", "image_generation_enabled", None),
    ("VOICE_ENABLED", "voice_policy", "settings", "enabled"),
])
@pytest.mark.parametrize("raw", [None, "", " ", "0", "1", "false", "TRUE", "no", "off"])
def test_the_chart_switch_is_read_as_the_parser_reads_it(name, module, function, key, raw):
    reader = _reader(module, function)
    env = {} if raw is None else {name: raw}
    read = reader(env=env)
    assert (read[key] if key else read) == runtime_settings._chart_on(registry.MANAGED[name], env)


@pytest.mark.parametrize("name", ["SCHEDULE_MIN_INTERVAL_HOURS", "SKILLS_CURATOR_INTERVAL_HOURS",
                                  "SKILLS_RETIRE_DAYS", "WORKSPACE_JOB_RETENTION_HOURS",
                                  "BRAIN_TIMEOUT", "WORKFLOW_MAX_TOKENS", "WORKFLOW_MAX_COST"])
def test_no_stored_number_is_large_enough_to_overflow_a_date(name):
    """999999999999 hours in a server's override once made every schedule
    poll raise OverflowError, for every server."""
    from datetime import datetime, timedelta, timezone
    with pytest.raises(registry.Invalid):
        registry.parse(name, "999999999999")
    highest = registry.get(name).max or registry.MAX_NUMBER
    unit = "days" if name.endswith("_DAYS") else "hours" if name.endswith("_HOURS") else "seconds"
    datetime.now(timezone.utc) + timedelta(**{unit: highest})    # does not raise


def test_a_refused_value_is_cut_in_the_message():
    with pytest.raises(registry.Invalid) as error:
        registry.parse("BRAIN_MAX_TURNS", "x" * 5000)
    assert len(str(error.value)) < 200


@pytest.mark.parametrize("name, text, message", [
    ("BRAIN_MAX_TURNS", "1000000001", "1000000001 is above 1000000000"),
    ("BRAIN_MAX_TURNS", "-1234567", "-1234567 is below"),
])
def test_a_bound_message_prints_whole_numbers_in_full(name, text, message):
    with pytest.raises(registry.Invalid, match=message):
        registry.parse(name, text)


def test_a_huge_fraction_setting_stays_short():
    floats = [s.name for s in registry.SETTINGS if s.kind == registry.FLOAT]
    with pytest.raises(registry.Invalid) as refused:
        registry.parse(floats[0], "1e300")
    assert len(str(refused.value)) < 100
