"""The Global settings page: the rows, the filters, saving, the content guard's
confirmation, the chart changes panel, and export and import.

Run from the repo root: pytest dashboard/tests/dashboard_global_settings_tests.py
"""
import asyncio
import html
import json
import pathlib
import re

import pytest

import settings_script
from classes import admin_protocol, settings_registry as registry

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


def test_the_pages_guard_warning_follows_a_row_save(client, started):
    """The warning is outside the row a save redraws, so the answer carries it."""
    warning = "The content guard is off: web searches"
    page = client.get("/settings").text
    assert '<div id="guard-notice">' in page and warning not in page

    reply = post(client, "CONTENT_GUARD_ENABLED", "0", "1", headers=HX, extra={"confirm": "1"})
    notice = reply.text.split('<div id="guard-notice" hx-swap-oob="true">')[1]
    assert warning in notice

    reply = post(client, "CONTENT_GUARD_ENABLED", "1", "0", headers=HX)
    notice = reply.text.split('<div id="guard-notice" hx-swap-oob="true">')[1]
    assert reply.status_code == 200 and "The content guard is off" not in notice


def test_the_charts_value_cannot_turn_the_guard_off_unconfirmed(client, started):
    put(started, "chart", CONTENT_GUARD_ENABLED="0")
    assert post(client, "CONTENT_GUARD_ENABLED", expected="1", path="/chart").status_code == 422
    drawn = hidden(page_panel(client.get("/settings").text))
    panel = client.post("/settings/chart-changes", data={**drawn, "action": "apply", "all": "1"})
    assert panel.status_code == 422
    assert values(started)["CONTENT_GUARD_ENABLED"] == "1"
    reply = client.post("/settings/chart-changes",
                        data={**drawn, "action": "apply", "all": "1", "confirm": "1"})
    assert reply.status_code == 303 and values(started)["CONTENT_GUARD_ENABLED"] == "0"


def test_use_chart_value(client, started):
    post(client, "BRAIN_TIMEOUT", "60", "1800")
    row = row_of(client.get("/settings").text, "BRAIN_TIMEOUT")
    assert "differs from chart" in row and "Use chart value" in row
    reply = post(client, "BRAIN_TIMEOUT", expected="60", path="/chart", headers=HX,
                 extra={"had_chart": "1", "chart": "1800"})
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
        "expected_BRAIN_TIMEOUT": "1800", "had_chart_BRAIN_TIMEOUT": "1", "chart_BRAIN_TIMEOUT": "900"})
    assert reply.status_code == 303 and values(started)["BRAIN_TIMEOUT"] == "900"

    drawn = hidden(page_panel(client.get("/settings").text))
    keep = client.post("/settings/chart-changes", data={**drawn, "action": "keep", "all": "1"})
    assert keep.status_code == 303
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
    names = ["overview.html", "settings.html", "settings_import.html", "blocked.html",
             "requests.html", "servers.html", "server_settings.html", "server_chat.html", "running.html",
             "server_schedules.html", "schedules.html",
             "server_skills.html", "server_skill.html", "server_memories.html", "server_memory_person.html",
             "server_workflows.html", "server_workspace.html",
             "audit.html", "usage.html", "usage_server.html"]
    paths = [folder / name for name in names]
    for pattern in ("overview_*.html", "setting_*.html", "chart_changes.html", "blocked_*.html",
                    "requests_*.html", "server_*.html", "chat_*.html", "timezones.html", "running_*.html",
                    "schedules_*.html", "usage_*.html"):
        paths += (folder / "partials").glob(pattern)
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for banned in ("|safe", "| safe", "style=", "<script"):
            assert banned not in text, f"{path.name}: {banned}"


TEMPLATES = pathlib.Path(__file__).resolve().parents[1] / "templates"


def test_no_template_uses_hx_on():
    """htmx runs with eval off, and hx-on in any spelling is code in the page."""
    for path in TEMPLATES.rglob("*.html"):
        assert not re.search(r"hx-on", path.read_text(encoding="utf-8"), re.IGNORECASE), path.name


def test_every_post_form_carries_the_csrf_field():
    """The `client` fixture sends the header, so no other test misses the field.
    A row's forms get their method and their field from two macros."""
    found = 0
    for path in TEMPLATES.rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        forms = re.findall(r"<form\b.*?</form>", text, re.DOTALL)
        assert len(forms) == len(re.findall(r"<form\b", text)), path.name
        for form in forms:
            if 'method="get"' in form:
                continue
            found += 1
            macro = "drawn_with(" in form
            if macro:
                body = re.search(r"macro drawn_with\(.*?endmacro", text, re.DOTALL).group(0)
                assert 'name="csrf"' in body, path.name
            assert macro or 'name="csrf"' in form, f"{path.name}: {form[:200]}"
    assert found == 28


# --- confirming applies only what was shown ----------------------------------------
BLOCKED = "BLOCKED_USER_IDS"
ONE, TWO, THREE = "111111111111111111", "222222222222222222", "333333333333333333"


def hidden(page: str) -> dict:
    """The hidden fields of a page's forms, as a browser would send them."""
    found = re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', page)
    return {name: html.unescape(value) for name, value in found}


def preview_of(client, **wanted):
    page = client.post("/settings/import", data={"data": _document(**wanted)})
    assert page.status_code == 200
    return page.text


def confirm(client, page, **extra):
    return client.post("/settings/import", data={**hidden(page), **extra})


def test_a_confirmed_import_applies_only_what_the_preview_showed(client, started):
    put(started, "global", BRAIN_MAX_TURNS="100", CONTENT_GUARD_ENABLED="0")
    page = preview_of(client, BLOCKED_USER_IDS=f"{ONE},{TWO}", CONTENT_GUARD_ENABLED="0",
                      BRAIN_MAX_TURNS="100", QUEUE_WORKERS="3")
    assert "had_QUEUE_WORKERS" in page and f"had_{BLOCKED}" not in page
    # Another operator, between the preview and the confirm.
    put(started, "global", BLOCKED_USER_IDS=f"{ONE},{TWO},{THREE}", CONTENT_GUARD_ENABLED="1",
        BRAIN_MAX_TURNS="40")
    before = values(started)
    reply = confirm(client, page)
    assert reply.status_code == 409
    assert values(started) == {**before, "QUEUE_WORKERS": "3"}
    assert actions(started) == ["settings.import"]
    assert "Blocked users: Someone else changed this" in reply.text
    assert "Model turns per call: Someone else changed this" in reply.text
    assert "Queue workers: 3" in reply.text     # what was written, with its value
    # The preview is drawn again, with what would change now.
    assert "Apply these changes" in reply.text and f"had_{BLOCKED}" in reply.text
    assert "Unblocks:" in reply.text and THREE in reply.text


def test_all_on_the_panel_means_all_the_panel_showed(client, started):
    put(started, "chart", BRAIN_TIMEOUT="900")
    page = client.get("/settings").text
    put(started, "chart", BLOCKED_USER_IDS="")      # core restarted meanwhile
    reply = client.post("/settings/chart-changes",
                        data={**hidden(page_panel(page)), "action": "apply", "all": "1"})
    assert reply.status_code == 409
    assert values(started)["BRAIN_TIMEOUT"] == "900"
    assert values(started)[BLOCKED] == f"{ONE},{TWO}"
    assert "Blocked users: Someone else changed this" in reply.text
    assert "Applied: " in reply.text        # what was written is said too
    assert 'name="names" value="BLOCKED_USER_IDS"' in reply.text


def page_panel(page: str) -> str:
    start = page.index('<div id="chart-changes"')
    return page[start:page.index("</section>", start)]


@pytest.mark.parametrize("action", ["apply", "keep"])
def test_a_name_without_what_was_drawn_is_left_alone(client, started, action):
    put(started, "chart", BRAIN_TIMEOUT="900")
    before = values(started), run(started.hgetall(PREFIX + "origin"))
    reply = client.post("/settings/chart-changes", data={"action": action, "names": ["BRAIN_TIMEOUT"]})
    assert reply.status_code == 409 and "Someone else changed this" in reply.text
    assert (values(started), run(started.hgetall(PREFIX + "origin"))) == before


# --- unblocking is never silent ------------------------------------------------------
def test_apply_cannot_unblock_without_saying_so(client, started, clock):
    put(started, "chart", BLOCKED_USER_IDS=f"{ONE},{THREE}")
    run(started.hset("dcb:admin:v1:test:users", TWO, admin_protocol.user_entry("Bob Example", now=clock.now)))
    page = client.get("/settings").text
    panel = page_panel(page)
    assert f"Unblocks: Bob Example ({TWO})" in panel and f"Blocks: {THREE}" in panel
    assert f'name="confirm_unblock" value="{TWO}"' in panel
    fields = {**hidden(panel), "action": "apply", "names": [BLOCKED]}
    # The guard's tick is not this one.
    reply = client.post("/settings/chart-changes", data={**fields, "confirm": "1"})
    assert reply.status_code == 422 and "Unblocking" in reply.text
    assert values(started)[BLOCKED] == f"{ONE},{TWO}" and not actions(started)
    reply = client.post("/settings/chart-changes", data={**fields, "confirm_unblock": TWO})
    assert reply.status_code == 303 and values(started)[BLOCKED] == f"{ONE},{THREE}"


def test_apply_that_only_blocks_needs_no_tick(client, started):
    put(started, "chart", BLOCKED_USER_IDS=f"{ONE},{TWO},{THREE}")
    panel = page_panel(client.get("/settings").text)
    assert "Unblocks:" not in panel and "confirm_unblock" not in panel
    reply = client.post("/settings/chart-changes",
                        data={**hidden(panel), "action": "apply", "names": [BLOCKED]})
    assert reply.status_code == 303


@pytest.mark.parametrize("stored, shown", [(f"{ONE},{TWO}", f"Unblocks: {TWO}"),
                                           ("nobody", "who this unblocks is not known")])
def test_an_import_cannot_unblock_without_saying_so(client, started, stored, shown):
    put(started, "global", BLOCKED_USER_IDS=stored)
    page = preview_of(client, BLOCKED_USER_IDS=f"{ONE},{THREE}", QUEUE_WORKERS="3")
    assert shown in page and 'name="confirm_unblock"' in page
    reply = confirm(client, page)
    assert reply.status_code == 422 and "Unblocking" in reply.text
    assert values(started)[BLOCKED] == stored and "QUEUE_WORKERS" not in values(started)
    assert not actions(started)
    token = re.search(r'name="confirm_unblock" value="([^"]+)"', page).group(1)
    assert confirm(client, page, confirm_unblock=token).status_code == 200
    assert values(started)[BLOCKED] == f"{ONE},{THREE}"


def test_an_import_with_nothing_stored_compares_with_the_charts_list(client, redis):
    put(redis, "global", QUEUE_WORKERS="2")
    put(redis, "chart", BLOCKED_USER_IDS=f"{ONE}")
    page = preview_of(client, BLOCKED_USER_IDS="")
    assert f"Unblocks: {ONE}" in page
    put(redis, "chart", BLOCKED_USER_IDS=f"{ONE},{TWO}")    # not what the tick was for
    reply = confirm(client, page, confirm_unblock=ONE)
    assert reply.status_code == 422 and BLOCKED not in values(redis)


def test_an_invalid_block_list_is_never_stored(client, started):
    page = preview_of(client, BLOCKED_USER_IDS="11111,22222x", QUEUE_WORKERS="3")
    assert "Refused: BLOCKED_USER_IDS" in page and f"had_{BLOCKED}" not in page
    assert confirm(client, page).status_code == 200
    assert values(started)[BLOCKED] == f"{ONE},{TWO}"

    put(started, "chart", BLOCKED_USER_IDS="11111,22222x")
    panel = page_panel(client.get("/settings").text)
    reply = client.post("/settings/chart-changes",
                        data={**hidden(panel), "action": "apply", "names": [BLOCKED]})
    assert reply.status_code == 422 and values(started)[BLOCKED] == f"{ONE},{TWO}"


@pytest.mark.parametrize("path", ["", "/chart"])
def test_no_row_route_acts_on_the_block_list(client, started, path):
    put(started, "chart", BLOCKED_USER_IDS="")
    reply = post(client, BLOCKED, "", f"{ONE},{TWO}", path=path,
                 extra={"had_chart": "1", "chart": "", "confirm": "1"})
    assert reply.status_code == 404 and values(started)[BLOCKED] == f"{ONE},{TWO}"


# --- the chart value the page showed -------------------------------------------------
def test_apply_refuses_a_chart_value_the_panel_did_not_show(client, started):
    put(started, "chart", BRAIN_TIMEOUT="900")
    panel = page_panel(client.get("/settings").text)
    put(started, "chart", BRAIN_TIMEOUT="5")
    for action in ("apply", "keep"):
        reply = client.post("/settings/chart-changes",
                            data={**hidden(panel), "action": action, "names": ["BRAIN_TIMEOUT"]})
        assert reply.status_code == 409 and "chart&#39;s value changed since" in reply.text
    assert values(started)["BRAIN_TIMEOUT"] == "1800" and not actions(started)


@pytest.mark.parametrize("now", ["5", None])
def test_use_chart_value_refuses_a_chart_value_the_row_did_not_show(client, started, now):
    post(client, "BRAIN_TIMEOUT", "60", "1800")
    row = row_of(client.get("/settings").text, "BRAIN_TIMEOUT")
    form = row[row.index('action="/settings/BRAIN_TIMEOUT/chart"'):]
    if now is None:
        run(started.hdel(PREFIX + "chart", "BRAIN_TIMEOUT"))
    else:
        put(started, "chart", BRAIN_TIMEOUT=now)
    reply = client.post("/settings/BRAIN_TIMEOUT/chart", data=hidden(form), headers=HX)
    assert reply.status_code == 409 and values(started)["BRAIN_TIMEOUT"] == "60"


# --- the block list's row ------------------------------------------------------------
@pytest.mark.parametrize("stored, chart, text", [
    ("11111,22222x", "", "the bot keeps its last good list"),
    ("", ONE, "Nobody is blocked"),
    (f"{ONE},{TWO},{THREE}", "", "3 users blocked"),
    (None, ONE, "1 user blocked"),
    (None, None, "Nobody is blocked"),
    (None, "junk", "The chart&#39;s list cannot be read"),
], ids=["invalid", "stored empty", "stored", "chart's", "nothing", "chart unreadable"])
def test_the_block_lists_row_says_what_the_bot_does(client, redis, stored, chart, text):
    put(redis, "global", QUEUE_WORKERS="2")
    if stored is not None:
        put(redis, "global", BLOCKED_USER_IDS=stored)
    if chart is not None:
        put(redis, "chart", BLOCKED_USER_IDS=chart)
    row = row_of(client.get("/settings").text, BLOCKED)
    assert re.search(r'<a href="/blocked">[^<]*' + re.escape(text), row), row
    assert "In use: Default" not in row
    if "last good" in text:
        assert "users blocked" not in row


# --- odd data is never a 500 -----------------------------------------------------------
ODD = [5, 1.5, True, "text", [], [1], {}, {"a": 1}, None]


@pytest.mark.parametrize("field", ["version", "started", "at", "queue", "brain", "lanes", "guild_count",
                                   "rev", "restart_pending", "invalid", "chart_features"])
@pytest.mark.parametrize("value", ODD, ids=repr)
def test_odd_shapes_from_core(client, started, field, value):
    core = {"version": "v3.12", "at": 1_800_000_000, field: value}
    run(started.set("dcb:admin:v1:test:core", json.dumps(core)))
    for path in ("/settings", "/", "/blocked"):
        assert client.get(path).status_code == 200, path


@pytest.mark.parametrize("entry", ODD + [{"running": value, "saved": value} for value in ODD], ids=repr)
def test_an_odd_restart_entry(client, started, entry):
    core = {"restart_pending": {"VOICE_ENABLED": entry, "QUEUE_MAX_SIZE": entry}}
    run(started.set("dcb:admin:v1:test:core", json.dumps(core)))
    for path in ("/settings", "/", "/blocked"):
        assert client.get(path).status_code == 200, path
    running = entry.get("running") if isinstance(entry, dict) else 0
    if running is not None and not isinstance(running, str):
        assert "Running now: unknown" in row_of(client.get("/settings").text, "QUEUE_MAX_SIZE")


@pytest.mark.parametrize("value", ODD, ids=repr)
def test_odd_shapes_elsewhere(client, started, value):
    entry = json.dumps({"name": value, "icon": value, "members": value, "at": value, "by": value,
                        "text": value, "source": value, "chart": value})
    put(started, "origin", BRAIN_TIMEOUT=entry)
    put(started, "notes", **{f"blocked:{ONE}": entry, "BRAIN_TIMEOUT": entry})
    run(started.hset("dcb:admin:v1:test:users", mapping={ONE: entry, TWO: entry}))
    run(started.hset("dcb:admin:v1:test:guilds", mapping={ONE: entry}))
    core = {"invalid": [{"guild": value, "name": value, "reason": value}, value], "lanes": [value]}
    run(started.set("dcb:admin:v1:test:core", json.dumps(core)))
    run(started.xadd("dcb:admin:v1:test:audit", {"action": "x", "at": str(value), "by": str(value)}))
    for path in ("/settings", "/", "/blocked"):
        assert client.get(path).status_code == 200, path


SURROGATE = "\\ud800"


@pytest.mark.parametrize("content", [
    _document(AUTOMATIONS_TIMEZONE="x").replace('"x"', f'"{SURROGATE}"').encode(),
    f'{{"version": 1, "global": {{"{SURROGATE}": "1"}}}}'.encode(),
    f'{{"version": 1, "global": {{}}, "extra": ["{SURROGATE}"]}}'.encode(),
    b'{"version": 1, "global": {"BRAIN_TIMEOUT": "60"}, "by": "\xff"}',
    b"\xff\xfe\x00", b"not json", b"[1]", b'"text"', b'{"version": 1, "global": "x"}',
    b"[" * 100_000, b'{"version": ' + b"9" * 10_000 + b"}",
], ids=["surrogate value", "surrogate name", "surrogate elsewhere", "not utf-8", "bytes", "not json",
        "a list", "a string", "wrong global", "deep", "long number"])
@pytest.mark.parametrize("confirmed", [{}, {"confirm": "1"}], ids=["preview", "confirm"])
def test_a_bad_file_is_a_422(client, started, content, confirmed):
    reply = client.post("/settings/import", files={"file": ("s.json", content, "application/json")},
                        data=confirmed)
    assert reply.status_code == 422 and 'role="alert"' in reply.text
    assert not actions(started)


def test_a_long_value_from_a_file_is_cut_and_escaped(client, started):
    page = preview_of(client, AUTOMATIONS_TIMEZONE="x", **{"<b>" + "n" * 5000: "1"})
    assert "<b>n" not in page and "n" * 400 not in page


def test_all_on_the_panel_still_needs_the_unblock_tick(client, started):
    put(started, "chart", BLOCKED_USER_IDS=f"{ONE}", BRAIN_TIMEOUT="900")
    panel = page_panel(client.get("/settings").text)
    reply = client.post("/settings/chart-changes",
                        data={**hidden(panel), "action": "apply", "all": "1", "confirm": "1"})
    assert reply.status_code == 422 and "Unblocking" in reply.text
    assert values(started)[BLOCKED] == f"{ONE},{TWO}" and values(started)["BRAIN_TIMEOUT"] == "1800"
    assert not actions(started)


def _read_by_a_person(page: str) -> str:
    """The page without the fields nobody sees."""
    return re.sub(r"<input\b[^>]*>", "", page)


@pytest.mark.parametrize("source", ["import", "panel"])
def test_the_unblock_tick_covers_only_ids_the_page_shows(client, started, source):
    ids = [str(100_000_000_000_000_000 + n) for n in range(300)]
    put(started, "global", BLOCKED_USER_IDS=",".join(ids))
    if source == "import":
        page = preview_of(client, BLOCKED_USER_IDS="")
    else:
        put(started, "chart", BLOCKED_USER_IDS="")
        page = page_panel(client.get("/settings").text)
    assert re.search(r'name="confirm_unblock" value="([^"]+)"', page).group(1) == ",".join(ids)
    shown = _read_by_a_person(page)
    assert "<summary>and 200 more: show them</summary>" in shown
    missing = [user_id for user_id in ids if user_id not in shown]
    assert not missing, f"{len(missing)} ids are ticked but not shown"


@pytest.mark.parametrize("ticked", [THREE, ONE, f"{ONE},{TWO},{THREE}", ""],
                         ids=["wrong", "a subset", "a superset", "empty"])
def test_the_panels_unblock_tick_must_match_exactly(client, started, ticked):
    put(started, "chart", BLOCKED_USER_IDS=THREE)
    panel = page_panel(client.get("/settings").text)
    assert f'name="confirm_unblock" value="{ONE},{TWO}"' in panel
    before = values(started)
    reply = client.post("/settings/chart-changes", data={**hidden(panel), "action": "apply",
                                                         "names": [BLOCKED], "confirm_unblock": ticked})
    assert reply.status_code == 422 and "Unblocking" in reply.text
    assert values(started) == before and not actions(started)


# --- the guard's warning on an import ------------------------------------------------
GUARD_WARNING = "This turns the content guard off"


def test_an_import_that_turns_the_guard_off_says_so(client, started):
    assert GUARD_WARNING in preview_of(client, CONTENT_GUARD_ENABLED="0")


@pytest.mark.parametrize("stored, imported", [("0", {"CONTENT_GUARD_ENABLED": "1"}),
                                              ("1", {"QUEUE_WORKERS": "3"}),
                                              ("0", {"CONTENT_GUARD_ENABLED": "0", "QUEUE_WORKERS": "3"})],
                         ids=["turns it on", "not in the file", "already off"])
def test_an_import_that_does_not_turn_the_guard_off_does_not_warn(client, started, stored, imported):
    put(started, "global", CONTENT_GUARD_ENABLED=stored)
    page = preview_of(client, **imported)
    assert "Apply these changes" in page and GUARD_WARNING not in page


# --- a chart change somebody else settled --------------------------------------------
SETTLED = "Already settled: someone applied or kept it"


@pytest.mark.parametrize("settled", ["kept", "chart back"])
@pytest.mark.parametrize("action", ["apply", "keep"])
@pytest.mark.parametrize("every", [False, True], ids=["ticked", "all of them"])
def test_a_settled_chart_change_is_not_reported_as_done(client, started, settled, action, every):
    put(started, "chart", BRAIN_TIMEOUT="900")
    drawn = hidden(page_panel(client.get("/settings").text))
    if settled == "kept":
        other = client.post("/settings/chart-changes",
                            data={**drawn, "action": "keep", "names": ["BRAIN_TIMEOUT"]})
        assert other.status_code == 303
    else:
        put(started, "chart", BRAIN_TIMEOUT="1800")
    before = values(started), run(started.hgetall(PREFIX + "origin")), actions(started)
    picked = {"all": "1"} if every else {"names": ["BRAIN_TIMEOUT"]}
    reply = client.post("/settings/chart-changes", data={**drawn, "action": action, **picked})
    assert reply.status_code == 409 and SETTLED in reply.text
    assert (values(started), run(started.hgetall(PREFIX + "origin")), actions(started)) == before


# --- the block list's row when the stored settings are gone --------------------------
@pytest.mark.parametrize("chart", ["", ONE])
def test_the_block_lists_row_when_the_stored_settings_are_gone(client, redis, chart):
    put(redis, "chart", BLOCKED_USER_IDS=chart)
    page = client.get("/settings").text
    row = row_of(page, BLOCKED)
    assert re.search(r'<a href="/blocked">[^<]*the bot keeps the list it last loaded</a>', row), row
    assert "Nobody is blocked" not in row and "user blocked" not in row


def test_a_long_block_list_is_cut_on_the_page_and_stored_whole(client, started):
    ids = ",".join(str(100_000_000_000_000_000 + n) for n in range(500))
    page = preview_of(client, BLOCKED_USER_IDS=ids)
    assert "and 400 more" in page
    token = re.search(r'name="confirm_unblock" value="([^"]+)"', page).group(1)
    assert confirm(client, page, confirm_unblock=token).status_code == 200
    assert values(started)[BLOCKED] == ids


def test_a_record_of_changes_that_is_not_text_is_not_an_error_page(client, redis, monkeypatch):
    put(redis, "global", BRAIN_TIMEOUT="60")
    put(redis, "origin", BRAIN_TIMEOUT=json.dumps({"source": "dashboard", "by": "999999999999999999",
                                                   "at": "2026-01-01T00:00:00+00:00"}))
    asked = []

    async def undecodable(name, *args, **kwargs):
        asked.append(name)
        b"\xff".decode()

    monkeypatch.setattr(redis, "xrevrange", undecodable)
    assert client.get("/settings").status_code == 200 and asked
