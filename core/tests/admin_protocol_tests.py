"""admin_protocol.py: the names and shapes core and the dashboard share."""
import json

import pytest

from classes import admin_protocol as ap


def test_keys_are_per_instance():
    assert ap.key("a-b", ap.CORE) == "dcb:admin:v1:a-b:core"
    assert ap.result_key("i", "abc") == "dcb:admin:v1:i:result:abc"
    assert ap.key("one", ap.AUDIT) != ap.key("two", ap.AUDIT)


def test_a_command_round_trips():
    fields = ap.command_fields("user.lookup", {"user_id": 123456789012345678, "extra": "dropped"}, "42", now=100.0)
    command_id, kind, args, by = ap.parse_command(fields, now=105.0)
    assert (command_id, kind, args, by) == (fields["id"], "user.lookup", {"user_id": "123456789012345678"}, "42")


def test_a_command_older_than_fifteen_seconds_is_dropped():
    fields = ap.command_fields("user.lookup", {"user_id": "123456789012345678"}, "42", now=100.0)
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
    fields = ap.command_fields("user.lookup", {"user_id": "123456789012345678"}, "42", now=100.0)
    with pytest.raises(ValueError):
        ap.parse_command({**fields, **change}, now=101.0)


def test_stored_json_is_never_trusted_to_parse():
    assert ap.load(None, {}) == {}
    assert ap.load("{broken", {}) == {}
    assert ap.load("[1, 2]") is None
    assert ap.load(ap.guild_entry("A server", None, None)) == {"name": "A server", "icon": "", "members": 0}
    assert json.loads(ap.result(True, "ok"))["data"] == {}


def test_an_audit_entry_has_every_field_as_cut_text():
    entry = ap.audit_fields(by="1", name="n", ip="::1", action="settings.save", new="x" * 5000, now=1.0)
    assert tuple(entry) == ap.AUDIT_FIELDS
    assert len(entry["new"]) == ap.AUDIT_VALUE_MAX and entry["guild"] == ""
