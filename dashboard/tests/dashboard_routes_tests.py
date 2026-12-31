"""Every route of the app refuses a signed-out request (plan, 5.4 and the
phase's tests), and the pages and the top bar render.

Run from the repo root: pytest dashboard/tests/dashboard_routes_tests.py
"""
import asyncio
import json
import re

import pytest
from fastapi import APIRouter, Form
from fastapi.routing import iter_route_contexts
from starlette.routing import Mount

from dashboard import app as dashboard_app, auth

PUBLIC = {"/healthz", "/login", "/auth/callback", "/logout", "/static"}
USER_ID = "123456789012345678"


def _routes(app):
    """(path, method) of every route, the included routers' too."""
    for route in iter_route_contexts(app.routes):
        if isinstance(route.original_route, Mount):
            assert route.path in PUBLIC, f"an unexpected mount: {route.path}"
            continue
        assert route.methods, f"{route.path} is a kind of route this walk cannot drive"
        for method in route.methods:
            yield route.path, method


def _unguarded(web, browser, origin):
    """What a signed-out request reaches without being sent to the login."""
    anon = browser(web, raise_server_exceptions=False)
    found = []
    for path, method in _routes(web):
        if path in PUBLIC:
            continue
        url = re.sub(r"\{[^}]*\}", USER_ID, path)
        reply = anon.request(method, url, headers={"Origin": origin})
        if not (reply.status_code == 303 and reply.headers["location"].startswith("/login?next=")):
            found.append(f"{method} {path} -> {reply.status_code}")
    return found


def test_every_route_refuses_a_signed_out_request(web, browser, settings, fake_redis):
    walked = list(_routes(web))
    assert ("/", "GET") in walked and ("/bot-state", "GET") in walked
    offenders = _unguarded(web, browser, settings.origin)
    assert not offenders, f"these routes need require(): {offenders}"
    assert not fake_redis.data, "a signed-out request wrote to Redis"


def test_the_walk_finds_a_route_without_require(web, browser, settings):
    router = APIRouter()

    @router.get("/open/{guild_id}")
    async def open_page(guild_id: str):
        return {}

    @router.post("/open-form")
    async def open_form(value: str = Form(...)):
        return {}

    web.include_router(router)
    # Guard refuses every signed-out POST, so the signed-in walk below is what
    # catches a POST route that asks nobody.
    assert _unguarded(web, browser, settings.origin) == ["GET /open/{guild_id} -> 200"]


def _ungated(web, client):
    """What a signed-in user reaches when `can` says no to everything."""
    found = []
    for path, method in _routes(web):
        if path in PUBLIC:
            continue
        reply = client.request(method, re.sub(r"\{[^}]*\}", USER_ID, path))
        if reply.status_code != 403:
            found.append(f"{method} {path} -> {reply.status_code}")
    return found


def test_every_route_asks_can(web, client, monkeypatch):
    monkeypatch.setattr(auth, "can", lambda *args: False)
    assert _ungated(web, client) == []

    router = APIRouter()

    @router.post("/open-form")
    async def open_form(value: str = Form(...)):
        return {}

    web.include_router(router)
    assert _ungated(web, client) == ["POST /open-form -> 400"]


def test_the_docs_pages_are_off(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


@pytest.mark.parametrize("path, title", [("/", "Overview"), ("/settings", "Global settings"),
                                         ("/blocked", "Blocked users"), ("/servers", "Servers"),
                                         ("/requests", "Requests"), ("/running", "Running work"),
                                         ("/schedules", "Schedules"), ("/audit", "Audit log"),
                                         ("/usage", "Usage")])
def test_the_menu_pages(client, path, title):
    page = client.get(path)
    assert page.status_code == 200
    assert f'<a href="{path}" aria-current="page">{title}</a>' in page.text
    assert "Sign out" in page.text and "Test Admin" in page.text


def test_the_menu_order():
    assert [path for path, _ in dashboard_app.MENU] == [
        "/", "/running", "/servers", "/settings", "/blocked", "/requests", "/schedules", "/audit",
        "/usage"]


def test_the_bot_state(client, fake_redis, clock):
    assert "The bot has not reported in. Changes are saved" in client.get("/").text

    core = json.dumps({"version": "v3.12", "at": clock.now - 4})
    asyncio.run(fake_redis.set("dcb:admin:v1:test:core", core, ex=30))
    fragment = client.get("/bot-state").text
    assert "Online" in fragment and "v3.12" in fragment and "last heard from 4s ago" in fragment
    assert 'hx-trigger="every 10s"' in fragment

    clock.advance(200)
    assert "The bot has not reported in for 3 minutes." in client.get("/bot-state").text


def test_what_the_bot_wrote_is_shown_as_text(client, fake_redis, clock):
    core = json.dumps({"version": "<script>x</script>", "at": clock.now})
    asyncio.run(fake_redis.set("dcb:admin:v1:test:core", core))
    page = client.get("/").text
    assert "<script>x</script>" not in page and "&lt;script&gt;" in page


@pytest.mark.parametrize("core", [
    '{"at": NaN}', '{"at": Infinity}', '{"at": 1e999}', '{"at": -1e999}', '{"at": %s}' % ("9" * 400),
    '{"at": %s}' % ("9" * 5000), '{"at": "never"}', '{"at": "12"}', '{"at": true}', '{"at": null}',
    '{}', '[1]', '"text"', '7', pytest.param('[' * 100000, id="deep-list"),
    pytest.param('{"a": ' * 100000, id="deep-object"),
    '{"at": 1800000000, "version": "\\ud800"}', '{"at": 1800000000, "lanes": [{"host": "\\udfff"}]}',
])
def test_a_bad_core_value_reads_as_not_reporting(client, fake_redis, core):
    asyncio.run(fake_redis.set("dcb:admin:v1:test:core", core))
    for path in ("/", "/blocked", "/bot-state", "/running"):
        reply = client.get(path)
        assert reply.status_code == 200 and "The bot has not reported in." in reply.text


@pytest.mark.parametrize("version", ['{"a": 1}', '[1]', '""'])
def test_a_bad_version_is_not_an_error(client, fake_redis, clock, version):
    asyncio.run(fake_redis.set("dcb:admin:v1:test:core", '{"at": %f, "version": %s}' % (clock.now, version)))
    reply = client.get("/bot-state")
    assert reply.status_code == 200 and "Online" in reply.text


def test_a_page_asks_for_its_static_files_by_version(client):
    """So an upgrade's pages never get the stylesheet a browser kept from before."""
    html = client.get("/").text
    assert 'href="/static/app.css?v=dev"' in html and 'src="/static/htmx.min.js?v=dev"' in html
    assert client.get("/static/app.css?v=anything").status_code == 200


# What each Servers and Requests route asks `can`, written out by hand.
SERVER_ID = "222222222222222222"
ASKS = {
    ("GET", "/servers"): ("servers.read", None),
    ("GET", "/servers/{guild_id}"): ("settings.read", SERVER_ID),
    ("POST", "/servers/{guild_id}/settings/{name}"): ("settings.write", SERVER_ID),
    ("POST", "/servers/{guild_id}/settings/{name}/global"): ("settings.write", SERVER_ID),
    ("GET", "/servers/{guild_id}/chat"): ("chat.read", SERVER_ID),
    ("POST", "/servers/{guild_id}/chat/{name}"): ("chat.write", SERVER_ID),
    ("GET", "/servers/{guild_id}/skills"): ("skills.read", SERVER_ID),
    ("GET", "/servers/{guild_id}/skills-export"): ("skills.export", SERVER_ID),
    ("GET", "/servers/{guild_id}/skills/{name}"): ("skills.read", SERVER_ID),
    ("GET", "/servers/{guild_id}/skills/{name}/export"): ("skills.export", SERVER_ID),
    ("POST", "/servers/{guild_id}/skills/{name}/delete"): ("skills.write", SERVER_ID),
    ("POST", "/servers/{guild_id}/skills/{name}/restore"): ("skills.write", SERVER_ID),
    ("POST", "/servers/{guild_id}/skills/{name}/revert"): ("skills.write", SERVER_ID),
    ("GET", "/servers/{guild_id}/memories"): ("memories.read", SERVER_ID),
    ("GET", "/servers/{guild_id}/memories/{user_id}"): ("memories.read", SERVER_ID),
    ("POST", "/servers/{guild_id}/memories/{user_id}/delete"): ("memories.write", SERVER_ID),
    ("POST", "/servers/{guild_id}/memories/{user_id}/delete-all"): ("memories.write", SERVER_ID),
    ("GET", "/servers/{guild_id}/workflows"): ("workflows.read", SERVER_ID),
    ("GET", "/servers/{guild_id}/workflows/live"): ("workflows.read", SERVER_ID),
    ("POST", "/servers/{guild_id}/workflows/{run_id}/cancel"): ("runs.cancel", SERVER_ID),
    ("GET", "/servers/{guild_id}/workspace"): ("workspace.read", SERVER_ID),
    ("GET", "/servers/{guild_id}/workspace/live"): ("workspace.read", SERVER_ID),
    ("POST", "/servers/{guild_id}/workspace/reset"): ("workspace.reset", SERVER_ID),
    ("GET", "/requests"): ("requests.read", None),
    ("POST", "/requests/{guild_id}/{feature}/approve"): ("requests.write", SERVER_ID),
    ("POST", "/requests/{guild_id}/{feature}/refuse"): ("requests.write", SERVER_ID),
    ("GET", "/servers/{guild_id}/schedules"): ("schedules.read", SERVER_ID),
    ("POST", "/servers/{guild_id}/schedules/{ident}/{verb}"): ("schedules.write", SERVER_ID),
}


def test_the_servers_and_requests_routes_ask_for_the_right_thing(web, client, monkeypatch):
    walked = {(method, path) for path, method in _routes(web) if path.startswith(("/servers", "/requests"))}
    assert walked == set(ASKS)
    asked = []

    def can(user, action, guild_id=None):
        asked.append((action, guild_id))
        return False

    monkeypatch.setattr(auth, "can", can)
    for (method, path), expected in ASKS.items():
        asked.clear()
        url = path.replace("{guild_id}", SERVER_ID).replace("{name}", "system").replace("{feature}", "skills")
        url = url.replace("{ident}", "0" * 10).replace("{verb}", "pause")
        url = url.replace("{user_id}", USER_ID)
        url = url.replace("{run_id}", "a" * 10)
        assert client.request(method, url).status_code == 403
        assert asked == [expected], f"{method} {path}"
