"""admin_protocol.py: the names and shapes core and the dashboard share."""
import json

import pytest

from classes import admin_protocol as ap


def test_keys_are_per_instance():
    assert ap.key("a-b", ap.CORE) == "dcb:admin:v1:a-b:core"
    assert ap.result_key("i", "abc") == "dcb:admin:v1:i:result:abc"
    assert ap.key("one", ap.AUDIT) != ap.key("two", ap.AUDIT)


def test_a_command_round_trips():
    fields = ap.command_fields("user.lookup", {"user_id": 123456789012345678, "extra": "dropped"}, "1000000", now=100.0)
    command_id, kind, args, by = ap.parse_command(fields, now=105.0)
    assert (command_id, kind, args, by) == (fields["id"], "user.lookup", {"user_id": "123456789012345678"}, "1000000")


def test_a_command_older_than_fifteen_seconds_is_dropped():
    fields = ap.command_fields("user.lookup", {"user_id": "123456789012345678"}, "1000000", now=100.0)
    assert ap.parse_command(fields, now=100.0 + ap.COMMAND_MAX_AGE_SECONDS + 0.1) is None


@pytest.mark.parametrize("kind, args", [
    ("workspace.reset", {}),                       # not in this phase's list
    ("user.lookup", {"user_id": "abc"}),
    ("user.lookup", {"user_id": "0123456789"}),
    ("user.lookup", {}),
    ("user.lookup", ["123456789012345678"]),
])
def test_an_unknown_command_or_bad_arguments_are_refused(kind, args):
    with pytest.raises(ValueError):
        ap.validate(kind, args)


@pytest.mark.parametrize("change", [{"id": "nope"}, {"at": "soon"}, {"at": "nan"}, {"at": "1e12"},
                                    {"args": "{not json"}, {"args": "[" * 100000}, {"type": "x.y"}])
def test_a_stream_entry_that_does_not_validate_raises(change):
    fields = ap.command_fields("user.lookup", {"user_id": "123456789012345678"}, "1000000", now=100.0)
    with pytest.raises(ValueError):
        ap.parse_command({**fields, **change}, now=101.0)


def test_stored_json_is_never_trusted_to_parse():
    assert ap.load(None, {}) == {}
    assert ap.load("{broken", {}) == {}
    assert ap.load("[1, 2]") is None
    # half a surrogate pair is valid JSON and cannot be sent in a page
    assert ap.load('{"name": "\\ud800"}') is None
    assert ap.load("[" * 100000) is None
    assert ap.load('{"at": %s}' % ("9" * 400)) is None
    assert ap.load(ap.guild_entry("A server", None, None)) == {"name": "A server", "icon": "", "members": 0}
    assert json.loads(ap.result(True, "ok"))["data"] == {}


def test_an_audit_entry_has_every_field_as_cut_text():
    entry = ap.audit_fields(by="1", name="n", ip="::1", action="settings.save", new="x" * 5000, now=1.0)
    assert tuple(entry) == ap.AUDIT_FIELDS
    assert len(entry["new"]) == ap.AUDIT_VALUE_MAX and entry["guild"] == ""


def test_an_id_is_ascii_digits_and_nothing_after():
    assert not ap.is_command_id("a" * 32 + "\n")
    for user_id in ("123456789012345678\n", "1\u0662\u0663\u0664\u0665\u0666", "123456789012345678 "):
        with pytest.raises(ValueError):
            ap.validate("user.lookup", {"user_id": user_id})


@pytest.mark.parametrize("by", [pytest.param("x" * 1_000_000, id="1MB"), "1000000\n", "me", "1\u0662\u0663\u0664\u0665"])
def test_who_asked_is_a_discord_id_or_nothing(by):
    fields = ap.command_fields("user.lookup", {"user_id": "123456789012345678"}, "1000000", now=100.0)
    with pytest.raises(ValueError) as refused:
        ap.parse_command({**fields, "by": by}, now=101.0)
    assert len(str(refused.value)) < 80
    with pytest.raises(ValueError):
        ap.command_fields("user.lookup", {"user_id": "123456789012345678"}, by)


def test_nobody_may_have_asked():
    fields = ap.command_fields("user.lookup", {"user_id": "123456789012345678"}, "", now=100.0)
    assert ap.parse_command(fields, now=101.0)[3] == ""


@pytest.mark.parametrize("kind, good", [("brain.cancel", "a" * 32), ("workflow.cancel", "a" * 10)])
def test_a_cancels_id_is_checked_strictly(kind, good):
    assert ap.validate(kind, {"run": good, "extra": 1}) == {"run": good}
    for bad in (good[:-1], good + "a", good.upper(), good + "\n", "", None, 5):
        with pytest.raises(ValueError):
            ap.validate(kind, {"run": bad})


def _run_entry():
    return json.loads(ap.run_entry(id="a" * 32, kind="chat", guild=1, channel=2, user=None,
                                   request="x", started=1.0, state="running"))


def test_a_run_entry_round_trips_and_long_text_is_cut():
    entry = _run_entry()
    assert (entry["guild"], entry["channel"], entry["user"]) == ("1", "2", "")
    assert ap.parse_run(json.dumps(entry)) == entry
    assert len(ap.parse_run(json.dumps({**entry, "status": "x" * 999}))["status"]) == 200
    assert ap.parse_run("[1]") is None and ap.parse_run(None) is None


@pytest.mark.parametrize("change", [
    {"id": "nope"}, {"kind": "other"}, {"state": "odd"}, {"guild": 5}, {"guild": "x"},
    {"request": None}, {"started": "now"}, {"started": float("nan")}, {"turns": -1},
    {"tokens": True},
])
def test_a_run_entry_of_the_wrong_shape_is_not_parsed(change):
    assert ap.parse_run(json.dumps({**_run_entry(), **change})) is None


@pytest.mark.parametrize("run_id, kind, fits", [
    ("a" * 32, "chat", True), ("a" * 32, "automatic", True), ("a" * 32, "voice", True),
    ("b" * 10, "workflow", True), ("a" * 32, "workflow", False), ("b" * 10, "chat", False),
    ("b" * 10, "automatic", False), ("b" * 10, "voice", False),
])
def test_a_runs_kind_fits_its_id(run_id, kind, fits):
    entry = {**_run_entry(), "id": run_id, "kind": kind}
    assert (ap.parse_run(json.dumps(entry)) is not None) is fits
