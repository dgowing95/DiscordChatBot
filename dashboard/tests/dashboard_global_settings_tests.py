"""The Global settings page: the rows, the filters, saving, the content guard's
confirmation, the chart changes panel, and export and import.

Run from the repo root: pytest dashboard/tests/dashboard_global_settings_tests.py
"""
import asyncio
import json
import pathlib
import re

import pytest

import settings_script
from classes import settings_registry as registry

PREFIX = "dcb:settings:v1:test:"
HX = {"HX-Request": "true"}


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture
def redis(fake_redis):
    return settings_script.register(fake_redis)


def put(redis, part, **values):
    run(redis.hset(PREFIX + part, mapping=values))


CHART = {"BRAIN_TIMEOUT": "1800", "SHOW_THINKING": "0", "MSG_HISTORY_MODE": "sliding",
         "CONTENT_GUARD_ENABLED": "1", "BLOCKED_USER_IDS": "111111111111111111,222222222222222222"}


@pytest.fixture
def started(redis):
    """What core's first start with the dashboard on leaves behind."""
    put(redis, "chart", **CHART)
    put(redis, "global", **CHART)
    put(redis, "origin", **{name: json.dumps({"source": "chart", "by": "", "at": "2026-01-01T00:00:00+00:00",
                                              "chart": text}) for name, text in CHART.items()})
    return redis


def values(redis):
    return run(redis.hgetall(PREFIX + "global"))


def actions(redis):
    return [fields["action"] for _, fields in run(redis.xrange("dcb:admin:v1:test:audit"))]


def post(client, name, value=None, expected=None, path="", **kwargs):
    data = {"had_value": "0" if expected is None else "1", "expected": expected or ""}
    if value is not None:
        data["value"] = value
    data.update(kwargs.pop("extra", {}))
    return client.post(f"/settings/{name}{path}", data=data, **kwargs)


def row_of(page: str, name: str) -> str:
    start = page.index(f'<div class="setting" id="{name}">')
    end = page.find('<div class="setting" id="', start + 10)
    return page[start:end if end > 0 else None]


def names_on(page: str) -> list:
    return re.findall(r'<div class="setting" id="(\w+)">', page)


def test_the_page_with_an_empty_redis(client, redis):
    page = client.get("/settings")
    assert page.status_code == 200
    assert sorted(names_on(page.text)) == sorted(registry.MANAGED)
    assert "Start the bot with the dashboard on" in page.text
    assert "<script>" not in page.text and " style=" not in page.text


def test_a_row_says_where_its_value_comes_from(client, started):
    put(started, "global", BRAIN_MAX_TURNS="lots", MSG_HISTORY_LIMIT="9")
    page = client.get("/settings").text
    assert "From the chart" in row_of(page, "BRAIN_TIMEOUT")
    assert "applies to new work" in row_of(page, "BRAIN_TIMEOUT")
    assert "Set by hand in Redis (origin unknown)" in row_of(page, "MSG_HISTORY_LIMIT")
    assert "invalid: BRAIN_MAX_TURNS" in row_of(page, "BRAIN_MAX_TURNS")
    assert "Default" in row_of(page, "BRAIN_QUEUE_WAIT")
    assert "2 users blocked" in row_of(page, "BLOCKED_USER_IDS")
    assert "<form" not in row_of(page, "BLOCKED_USER_IDS")

    post(client, "BRAIN_TIMEOUT", "60", "1800")
    assert "Set here by Test Admin on" in row_of(client.get("/settings").text, "BRAIN_TIMEOUT")


def test_what_redis_holds_is_shown_as_text(client, started):
    put(started, "global", AUTOMATIONS_TIMEZONE="<script>x</script>")
    put(started, "chart", BRAIN_TIMEOUT="<script>y</script>")
    page = client.get("/settings").text
    assert "<script>x" not in page and "<script>y" not in page and "&lt;script&gt;x" in page


def test_the_core_status_marks_restart_and_missing_features(client, started):
    core = {"version": "v3.12", "at": 1_800_000_000,
            "restart_pending": {"QUEUE_MAX_SIZE": {"running": "10", "saved": "20"}},
            "chart_features": {"VOICE_ENABLED": False, "IMAGE_GEN_ENABLED": True}}
    run(started.set("dcb:admin:v1:test:core", json.dumps(core)))
    page = client.get("/settings").text
    assert "needs restart" in row_of(page, "QUEUE_MAX_SIZE") and "Running now: 10" in page
    voice = row_of(page, "VOICE_ENABLED")
    assert "The chart did not install this" in voice and "disabled" in voice and "Save</button>" not in voice
    assert "The chart did not install this" not in row_of(page, "IMAGE_GEN_ENABLED")
    assert names_on(client.get("/settings?filter=restart").text) == ["QUEUE_MAX_SIZE"]


def test_the_filters(client, started):
    put(started, "global", MSG_HISTORY_LIMIT="9")
    post(client, "BRAIN_TIMEOUT", "60", "1800")
    put(started, "chart", SHOW_THINKING="1")

    assert names_on(client.get("/settings?filter=changed").text) == ["MSG_HISTORY_LIMIT", "BRAIN_TIMEOUT"]
    assert names_on(client.get("/settings?filter=differs").text) == [
        "MSG_HISTORY_LIMIT", "SHOW_THINKING", "BRAIN_TIMEOUT"]
    assert names_on(client.get("/settings?filter=chart").text) == ["SHOW_THINKING"]
    assert names_on(client.get("/settings?q=seconds+per+call").text) == ["BRAIN_TIMEOUT"]
    assert names_on(client.get("/settings?q=brain_time").text) == ["BRAIN_TIMEOUT"]
    assert "No setting matches" in client.get("/settings?q=zzz").text


@pytest.mark.parametrize("name, value, before, after", [
    ("BRAIN_TIMEOUT", "60", "1800", "60"),
    ("SHOW_THINKING", "1", "0", "1"),
    ("MSG_HISTORY_MODE", "anchored", "sliding", "anchored"),
])
def test_a_save(client, started, name, value, before, after):
    reply = post(client, name, value, before, headers=HX)
    assert reply.status_code == 200
    assert reply.text.lstrip().startswith(f'<div class="setting" id="{name}">')
    assert 'id="chart-changes" hx-swap-oob="true"' in reply.text and "Sign out" not in reply.text
    assert values(started)[name] == after
    assert actions(started) == ["settings.save"]


def test_a_plain_post_goes_back_to_the_row(client, started):
    reply = post(client, "BRAIN_TIMEOUT", "60", "1800")
    assert reply.status_code == 303 and reply.headers["location"] == "/settings#BRAIN_TIMEOUT"
    assert values(started)["BRAIN_TIMEOUT"] == "60"


@pytest.mark.parametrize("headers", [HX, {}])
def test_a_refused_value(client, started, headers):
    reply = post(client, "BRAIN_TIMEOUT", "0", "1800", headers=headers)
    assert reply.status_code == 422
    row = row_of(reply.text, "BRAIN_TIMEOUT")
    assert "below 1" in row and 'value="0"' in row and 'aria-invalid="true"' in row
    assert values(started)["BRAIN_TIMEOUT"] == "1800" and not actions(started)


def test_no_value_at_all(client, started):
    reply = post(client, "SHOW_THINKING", None, "0", headers=HX)
    assert reply.status_code == 422 and "Choose on or off." in reply.text


def test_a_conflict_redraws_the_row(client, started):
    put(started, "global", BRAIN_TIMEOUT="900")
    reply = post(client, "BRAIN_TIMEOUT", "60", "1800", headers=HX)
    assert reply.status_code == 409
    assert "Someone else changed this" in reply.text and 'name="expected" value="900"' in reply.text
    assert 'value="60"' not in reply.text


@pytest.mark.parametrize("name", ["DISCORD_TOKEN", "BLOCKED_USER_IDS"])
def test_what_this_page_does_not_save(client, started, name):
    assert post(client, name, "1").status_code == 404


def test_turning_the_guard_off_needs_a_confirmation(client, started):
    row = row_of(client.get("/settings").text, "CONTENT_GUARD_ENABLED")
    assert "<details" in row and 'name="confirm" value="1"' in row

    reply = post(client, "CONTENT_GUARD_ENABLED", "0", "1", headers=HX)
    assert reply.status_code == 422 and "needs confirming" in reply.text
    assert values(started)["CONTENT_GUARD_ENABLED"] == "1"

    reply = post(client, "CONTENT_GUARD_ENABLED", "0", "1", headers=HX, extra={"confirm": "1"})
    assert reply.status_code == 200 and "The content guard is off" in reply.text
    assert values(started)["CONTENT_GUARD_ENABLED"] == "0"
    assert "The content guard is off" in client.get("/settings").text


def test_the_charts_value_cannot_turn_the_guard_off_unconfirmed(client, started):
    put(started, "chart", CONTENT_GUARD_ENABLED="0")
    assert post(client, "CONTENT_GUARD_ENABLED", expected="1", path="/chart").status_code == 422
    panel = client.post("/settings/chart-changes", data={"action": "apply", "all": "1"})
    assert panel.status_code == 422
    assert values(started)["CONTENT_GUARD_ENABLED"] == "1"
    reply = client.post("/settings/chart-changes", data={"action": "apply", "all": "1", "confirm": "1"})
    assert reply.status_code == 303 and values(started)["CONTENT_GUARD_ENABLED"] == "0"


def test_use_chart_value(client, started):
    post(client, "BRAIN_TIMEOUT", "60", "1800")
    row = row_of(client.get("/settings").text, "BRAIN_TIMEOUT")
    assert "differs from chart" in row and "Use chart value" in row
    reply = post(client, "BRAIN_TIMEOUT", expected="60", path="/chart", headers=HX)
    assert reply.status_code == 200 and "differs from chart" not in reply.text
    assert values(started)["BRAIN_TIMEOUT"] == "1800"
    assert actions(started) == ["settings.save", "settings.use_chart"]


def test_the_chart_changes_panel(client, started):
    assert "Chart changes" not in client.get("/settings").text
    put(started, "chart", BRAIN_TIMEOUT="900", SHOW_THINKING="1")
    page = client.get("/settings").text
    assert "Chart changes" in page and 'name="names" value="BRAIN_TIMEOUT"' in page

    assert client.post("/settings/chart-changes", data={"action": "apply"}).status_code == 422
    assert client.post("/settings/chart-changes", data={"action": "other"}).status_code == 400

    reply = client.post("/settings/chart-changes", data={
        "action": "apply", "names": ["BRAIN_TIMEOUT"], "had_BRAIN_TIMEOUT": "1",
        "expected_BRAIN_TIMEOUT": "1800"})
    assert reply.status_code == 303 and values(started)["BRAIN_TIMEOUT"] == "900"

    assert client.post("/settings/chart-changes", data={"action": "keep", "all": "1"}).status_code == 303
    assert values(started)["SHOW_THINKING"] == "0"
    assert "Chart changes" not in client.get("/settings").text
    assert actions(started) == ["settings.apply_chart", "settings.keep_mine"]


def test_the_export(client, started):
    reply = client.get("/settings/export")
    assert reply.status_code == 200
    assert reply.headers["content-disposition"] == 'attachment; filename="settings-test.json"'
    data = reply.json()
    assert set(data) == {"version", "instance", "exported_at", "global"}
    assert data["version"] == 1 and data["global"]["BRAIN_TIMEOUT"] == "1800"


def _document(**values):
    return json.dumps({"version": 1, "global": values})


def test_an_import_is_shown_first_and_applied_on_the_second_post(client, started):
    text = _document(BRAIN_TIMEOUT="60", SHOW_THINKING="0", NOT_A_SETTING="<script>", MSG_HISTORY_LIMIT="0")
    preview = client.post("/settings/import", files={"file": ("s.json", text, "application/json")},
                          data={"data": ""})
    assert preview.status_code == 200
    assert "Apply these changes" in preview.text and "Seconds per call" in preview.text
    assert "Refused: NOT_A_SETTING" in preview.text and "Refused: MSG_HISTORY_LIMIT" in preview.text
    assert "<script>\"" not in preview.text
    assert values(started)["BRAIN_TIMEOUT"] == "1800" and not actions(started)

    done = client.post("/settings/import", data={"data": text, "confirm": "1", "had_BRAIN_TIMEOUT": "1",
                                                 "expected_BRAIN_TIMEOUT": "1800"})
    assert done.status_code == 200 and "1 setting changed." in done.text
    assert values(started)["BRAIN_TIMEOUT"] == "60" and "MSG_HISTORY_LIMIT" not in values(started)
    assert actions(started) == ["settings.import"]


def test_an_import_over_a_later_change_is_refused(client, started):
    put(started, "global", BRAIN_TIMEOUT="900")
    done = client.post("/settings/import", data={
        "data": _document(BRAIN_TIMEOUT="60"), "confirm": "1", "had_BRAIN_TIMEOUT": "1",
        "expected_BRAIN_TIMEOUT": "1800"})
    assert "Someone else changed this" in done.text and values(started)["BRAIN_TIMEOUT"] == "900"


@pytest.mark.parametrize("text, status, message", [
    ("not json", 422, "That is not JSON"),
    ("", 422, "not a settings export"),
    ('{"version": 1}', 422, "not a settings export"),
    ("x" * (256 * 1024 + 1), 413, "too large"),
    # Under the app's own cap on a body, which answers before this page does.
    ("x" * (900 * 1024), 413, "too large"),
    ("x" * (1536 * 1024), 413, "too large"),
], ids=["not json", "empty", "no global", "over the limit", "far over the limit", "by its length"])
def test_what_an_import_refuses(client, started, text, status, message):
    reply = client.post("/settings/import", files={"file": ("s.json", text, "application/json")})
    assert reply.status_code == status and message in reply.text
    if status == 413:
        assert "256 KB" in reply.text    # this page's answer, not the app's own 413
    assert not actions(started)


def test_an_import_needs_something_stored(client, redis):
    reply = client.post("/settings/import", data={"data": _document(BRAIN_TIMEOUT="60"), "confirm": "1"})
    assert "Start the bot with the dashboard on" in reply.text and values(redis) == {}


def test_changing_routes_need_the_csrf_token(client, started):
    del client.headers["X-CSRF-Token"]
    assert post(client, "BRAIN_TIMEOUT", "60", "1800").status_code == 403
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/settings").text).group(1)
    assert post(client, "BRAIN_TIMEOUT", "60", "1800", extra={"csrf": token}).status_code == 303


def test_a_charts_off_shows_the_guard_off(client, redis):
    put(redis, "global", BRAIN_TIMEOUT="100")
    put(redis, "chart", CONTENT_GUARD_ENABLED="off")
    page = client.get("/settings").text
    row = row_of(page, "CONTENT_GUARD_ENABLED")
    assert ">Off</strong>" in row and "In use: Off" in row and "Chart: Off" in row
    assert "Turn on</button>" in row and "&ldquo;off&rdquo; is not one the dashboard can store" in row
    assert "The content guard is off: web searches" in page
    assert "The content guard is off" in client.get("/").text


def test_a_chart_number_the_registry_refuses(client, redis):
    put(redis, "global", MSG_HISTORY_LIMIT="5")
    put(redis, "chart", BRAIN_REPEAT_LIMIT="1", SHOW_THINKING="maybe", BRAIN_TIMEOUT="")
    page = client.get("/settings").text
    row = row_of(page, "BRAIN_REPEAT_LIMIT")
    assert "In use: 1" in row and "&ldquo;1&rdquo; is not one the dashboard can store" in row
    assert 'name="value" value=""' in row and "From the chart" in row
    switch = row_of(page, "SHOW_THINKING")
    assert "In use: Off" in switch and 'value="0" checked' in switch
    empty = row_of(page, "BRAIN_TIMEOUT")
    assert "Chart: empty" in empty and "In use: Default" in empty and "dashboard can store" not in empty


def test_no_template_of_these_pages_turns_escaping_off():
    folder = pathlib.Path(__file__).resolve().parents[1] / "templates"
    names = ["overview.html", "settings.html", "settings_import.html", "blocked.html"]
    paths = [folder / name for name in names]
    for pattern in ("overview_*.html", "setting_*.html", "chart_changes.html", "blocked_*.html"):
        paths += (folder / "partials").glob(pattern)
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for banned in ("|safe", "| safe", "style=", "<script"):
            assert banned not in text, f"{path.name}: {banned}"
