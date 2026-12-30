"""What Guard does to every request (dashboard/app.py): headers, CSRF and
Origin, rate limits, the trusted-proxy address rule and the error pages.

Run from the repo root: pytest dashboard/tests/dashboard_security_tests.py
"""
import asyncio

import pytest
from fastapi import APIRouter, Depends, Form, Request

from dashboard import auth, config
from dashboard.app import CSP
from dashboard.auth import require


def _probe(web):
    """Routes that stand in for a page lane's: a form post and a crash."""
    router = APIRouter()

    @router.post("/probe")
    async def probe(value: str = Form(...), user=Depends(require("settings.write"))):
        return {"value": value}

    @router.get("/crash")
    async def crash(user=Depends(require("settings.read"))):
        raise RuntimeError("a-secret-in-a-traceback")

    @router.get("/server/{guild_id}")
    async def server(request: Request, user=Depends(require("settings.read", guild=True))):
        return {"ok": True}

    web.include_router(router)
    return web


@pytest.fixture
def web(web):
    return _probe(web)


@pytest.mark.parametrize("path", ["/", "/login", "/missing"])
def test_security_headers(client, path):
    headers = client.get(path).headers
    assert headers["content-security-policy"] == CSP
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["x-frame-options"] == "DENY"
    assert headers["strict-transport-security"].startswith("max-age=")
    assert headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", ["/healthz", "/static/app.css", "/static/htmx.min.js"])
def test_the_public_files_may_be_cached(anon, fake_redis, path):
    reply = anon.get(path)
    assert reply.status_code == 200 and "cache-control" not in reply.headers
    assert reply.headers["content-security-policy"] == CSP


def test_no_hsts_on_localhost(make_web, browser, admin_id):
    web = make_web({"DASHBOARD_BASE_URL": "http://localhost:8080", "DASHBOARD_DEV_LOGIN": admin_id})
    assert "strict-transport-security" not in browser(web).get("/healthz").headers


def test_healthz_needs_no_redis(anon, fake_redis, monkeypatch):
    async def down(*args, **kwargs):
        raise ConnectionError("Redis is down")
    monkeypatch.setattr(fake_redis, "get", down)
    anon.cookies.set("__Host-dcb_session", "a" * 43)
    assert anon.get("/healthz").json() == {"ok": True}


def test_the_token_in_the_header_or_the_form(client):
    assert client.post("/probe", data={"value": "x"}).json() == {"value": "x"}
    token = client.headers.pop("X-CSRF-Token")
    assert client.post("/probe", data={"value": "y", "csrf": token}).json() == {"value": "y"}
    reply = client.post("/probe", data={"value": "z", "csrf": token}, files={"file": ("a.json", b"{}")})
    assert reply.json() == {"value": "z"}


def test_a_missing_or_wrong_token(client):
    del client.headers["X-CSRF-Token"]
    assert client.post("/probe", data={"value": "x"}).status_code == 403
    assert client.post("/probe", data={"value": "x", "csrf": "wrong"}).status_code == 403
    for wrong in ("wrong", "wr\xf6ng".encode("latin-1")):
        assert client.post("/probe", data={"value": "x"}, headers={"X-CSRF-Token": wrong}).status_code == 403
    assert client.post("/logout").status_code == 403


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example.com"},
    {"Origin": "http://bot-admin.example.com"},
    {"Origin": "null"},
    {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
    {"Origin": ""},
])
def test_a_wrong_origin(client, headers):
    assert client.post("/probe", data={"value": "x"}, headers=headers).status_code == 403


def test_a_plain_form_post_sends_origin_null(client):
    """Referrer-Policy: no-referrer does that; Sec-Fetch-Site says it is ours."""
    reply = client.post("/probe", data={"value": "x"},
                        headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"})
    assert reply.status_code == 200


def test_an_htmx_error_is_swapped_into_the_flash(client):
    reply = client.post("/probe", data={"value": "x"},
                        headers={"X-CSRF-Token": "wrong", "HX-Request": "true"})
    assert reply.status_code == 403
    assert reply.headers["hx-retarget"] == "#flash"
    assert "notice-error" in reply.text and "<html" not in reply.text


def test_the_page_gives_htmx_the_token_and_no_inline_script(client):
    text = client.get("/").text
    token = client.headers["X-CSRF-Token"]
    assert f'hx-headers=\'{{"X-CSRF-Token": "{token}"}}\'' in text
    assert '"allowEval":false' in text and '"includeIndicatorStyles":false' in text
    assert "<script>" not in text and "<style" not in text and "style=" not in text


def test_a_crash_shows_no_traceback(client, browser, web, sign_in):
    reply = client.get("/crash")
    assert reply.status_code == 500 and "Something went wrong" in reply.text
    assert "a-secret-in-a-traceback" not in reply.text and "Traceback" not in reply.text
    assert reply.headers["cache-control"] == "no-store"
    assert reply.headers["content-security-policy"] == CSP


def test_not_found_and_a_bad_server_id(client):
    assert "Page not found" in client.get("/nothing").text
    assert client.get("/server/123456789012345678").json() == {"ok": True}
    assert client.get("/server/abc").status_code == 404


def _hammer(client, times, **headers):
    return [client.get("/auth/callback", headers=headers).status_code for _ in range(times)]


def test_one_high_limit_without_trusted_proxies(anon, monkeypatch, clock):
    monkeypatch.setattr(auth, "RATE_OVERALL", 3)
    # A forwarded address cannot get a visitor a limit of its own.
    assert _hammer(anon, 2, **{"X-Forwarded-For": "1.1.1.1"}) == [400, 400]
    assert _hammer(anon, 2, **{"X-Forwarded-For": "2.2.2.2"}) == [400, 429]
    assert anon.get("/login").status_code == 429
    clock.advance(auth.RATE_WINDOW_SECONDS)
    assert anon.get("/login").status_code == 303


def test_a_limit_per_address_behind_a_trusted_proxy(make_web, browser, monkeypatch, fake_redis):
    monkeypatch.setattr(auth, "RATE_PER_ADDRESS", 2)
    client = browser(make_web({"DASHBOARD_TRUSTED_PROXIES": "10.0.0.0/8"}), client=("10.0.0.1", 1234))
    assert _hammer(client, 3, **{"X-Forwarded-For": "203.0.113.5"}) == [400, 400, 429]
    assert _hammer(client, 1, **{"X-Forwarded-For": "203.0.113.6"}) == [400]
    # every counter has an expiry
    assert all(key in fake_redis.expires for key in fake_redis.data if ":rate:" in key)


def test_a_limit_per_discord_id(make_web, browser, monkeypatch, admin_id):
    monkeypatch.setattr(auth, "RATE_PER_ID", 0)

    async def who(*args):
        return auth.User(admin_id, "Operator", "")
    monkeypatch.setattr(auth, "discord_user", who)
    client = browser(make_web())
    state = client.get("/login").headers["location"].split("state=")[1].split("&")[0]
    assert client.get(f"/auth/callback?code=c&state={state}").status_code == 429


class _Peer:
    def __init__(self, host, forwarded):
        self.client = type("C", (), {"host": host})()
        self.headers = type("H", (), {"getlist": lambda _, name: forwarded})()


@pytest.mark.parametrize("peer, forwarded, expected", [
    ("198.51.100.7", ["203.0.113.5"], "198.51.100.7"),          # an untrusted peer says nothing
    ("10.0.0.1", ["203.0.113.5"], "203.0.113.5"),
    ("10.0.0.1", ["6.6.6.6, 203.0.113.5, 10.0.0.2"], "203.0.113.5"),   # from the right
    ("10.0.0.1", ["6.6.6.6", "203.0.113.5"], "203.0.113.5"),    # two headers
    ("::ffff:10.0.0.1", ["203.0.113.5"], "203.0.113.5"),
    ("10.0.0.1", [], "10.0.0.1"),
    ("10.0.0.1", ["nonsense"], "10.0.0.1"),
    ("10.0.0.1", ["10.0.0.3, 10.0.0.2"], "10.0.0.3"),
    ("testclient", ["203.0.113.5"], "testclient"),
])
def test_the_client_address(make_web, peer, forwarded, expected):
    make_web({"DASHBOARD_TRUSTED_PROXIES": "10.0.0.0/8"})
    assert auth.client_ip(_Peer(peer, forwarded)) == expected


def test_the_callback_code_stays_out_of_the_access_log():
    import logging

    from dashboard.app import _HideCallbackQuery
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:1", "GET", "/auth/callback?code=secret&state=s", "1.1", 303),
                               None)
    assert _HideCallbackQuery().filter(record)
    assert "secret" not in record.getMessage()
