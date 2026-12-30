"""What Guard does to every request (dashboard/app.py): headers, CSRF and
Origin, rate limits, the trusted-proxy address rule and the error pages.

Run from the repo root: pytest dashboard/tests/dashboard_security_tests.py
"""
import asyncio
import re

import pytest
from fastapi import APIRouter, Depends, Form, Request
from fastapi.routing import iter_route_contexts

from dashboard import auth, config
from dashboard.app import BODY_MAX, CSP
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
    assert headers["referrer-policy"] == "same-origin"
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
    {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
    {"Origin": ""},
])
def test_a_wrong_origin(client, headers):
    assert client.post("/probe", data={"value": "x"}, headers=headers).status_code == 403


def test_a_form_that_cannot_be_read_is_an_error_page(client):
    """Guard reads the form for its token, so it answers for the parser too."""
    del client.headers["X-CSRF-Token"]
    reply = client.post("/probe", content=b"x", headers={"Content-Type": "multipart/form-data"})
    assert reply.status_code == 400 and "did not make sense" in reply.text
    assert reply.headers["content-security-policy"] == CSP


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


def _hammer(client, times, path="/login", **headers):
    return [client.get(path, headers=headers).status_code for _ in range(times)]


def _rate_keys(fake_redis):
    return [key for key in fake_redis.data if ":rate:" in key]


def _state_of(reply):
    return reply.headers["location"].split("state=")[1].split("&")[0]


def test_one_high_limit_without_trusted_proxies(anon, monkeypatch, clock):
    assert auth.RATE_OVERALL == 6000
    monkeypatch.setattr(auth, "RATE_OVERALL", 3)
    # A forwarded address cannot get a visitor a limit of its own.
    assert _hammer(anon, 2, **{"X-Forwarded-For": "1.1.1.1"}) == [303, 303]
    assert _hammer(anon, 2, **{"X-Forwarded-For": "2.2.2.2"}) == [303, 429]
    clock.advance(auth.RATE_WINDOW_SECONDS)
    assert anon.get("/login").status_code == 303


def test_junk_callbacks_do_not_block_the_sign_in(anon, fake_redis):
    assert set(_hammer(anon, 650, "/auth/callback?code=c&state=junk")) == {400}
    # one that passes the cookie check costs a read and counts nothing
    anon.cookies.set("__Host-dcb_state", "x" * 43)
    assert set(_hammer(anon, 40, "/auth/callback?code=c&state=" + "x" * 43)) == {400}
    assert not _rate_keys(fake_redis)
    assert anon.get("/login").status_code == 303


def test_a_real_callback_has_a_counter_of_its_own(anon, monkeypatch, fake_redis):
    async def who(*args):
        raise auth.DiscordError("down")
    monkeypatch.setattr(auth, "discord_user", who)
    monkeypatch.setattr(auth, "RATE_OVERALL", 2)
    states = [_state_of(anon.get("/login")) for _ in range(2)]
    anon.cookies.clear()
    for state, expected in zip(states, (502, 502)):
        anon.cookies.set("__Host-dcb_state", state)
        assert anon.get(f"/auth/callback?code=c&state={state}").status_code == expected
    assert sorted(key.split(":rate:")[1] for key in _rate_keys(fake_redis)) == ["callback:all", "login:all", "token:all"]


@pytest.fixture
def proxied(make_web, browser):
    """A visitor's requests as the ingress at 10.0.0.1 passes them on."""
    return browser(make_web({"DASHBOARD_TRUSTED_PROXIES": "10.0.0.0/8"}), client=("10.0.0.1", 1234))


def test_a_limit_per_address_behind_a_trusted_proxy(proxied, monkeypatch, fake_redis):
    monkeypatch.setattr(auth, "RATE_PER_ADDRESS", 2)
    assert _hammer(proxied, 3, **{"X-Forwarded-For": "1.1.1.1"}) == [303, 303, 429]
    assert _hammer(proxied, 1, **{"X-Forwarded-For": "2.2.2.2"}) == [303]
    # every counter has an expiry
    assert all(key in fake_redis.expires for key in _rate_keys(fake_redis))


@pytest.mark.parametrize("forwarded", [None, "1.1.1.1:4711", "192.168.1.20", "100.64.0.9",
                                       "nonsense", "10.0.0.2"])
def test_without_a_usable_address_one_visitor_cannot_lock_everyone_out(proxied, fake_redis, forwarded):
    headers = {"X-Forwarded-For": forwarded} if forwarded else {}
    assert set(_hammer(proxied, auth.RATE_PER_ADDRESS + 5, **headers)) == {303}
    assert [key.split(":rate:")[1] for key in _rate_keys(fake_redis)] == ["login:all"]


def test_ipv6_is_counted_by_its_64(proxied, fake_redis):
    codes = [proxied.get("/login", headers={"X-Forwarded-For": f"2606:4700:1:2::{n:x}%{'z' * 500}"}).status_code
             for n in range(1, 201)]
    assert codes.count(303) == auth.RATE_PER_ADDRESS
    [key] = _rate_keys(fake_redis)
    assert key.endswith("rate:login:2606:4700:1:2::/64")


def test_a_limit_per_discord_id(make_web, browser, monkeypatch, admin_id):
    monkeypatch.setattr(auth, "RATE_PER_ID", 0)

    async def who(*args):
        return auth.User(admin_id, "Operator", "")
    monkeypatch.setattr(auth, "discord_user", who)
    client = browser(make_web())
    state = client.get("/login").headers["location"].split("state=")[1].split("&")[0]
    assert client.get(f"/auth/callback?code=c&state={state}").status_code == 429


def test_token_exchanges_have_an_overall_cap(make_web, browser, monkeypatch, clock):
    """Each one is a request to Discord, which blocks an address for too many
    refused ones. Visitors with a counter of their own count too."""
    # As high as the shared sign-in limit: a low cap is a cheap way to lock operators out.
    assert auth.RATE_TOKENS == auth.RATE_OVERALL
    monkeypatch.setattr(auth, "RATE_TOKENS", 2)
    asked = []

    async def who(code, *args):
        asked.append(code)
        raise auth.DiscordError("invalid_grant")
    monkeypatch.setattr(auth, "discord_user", who)
    client = browser(make_web({"DASHBOARD_TRUSTED_PROXIES": "10.0.0.0/8"}), client=("10.0.0.1", 1234))

    def attempt(forwarded):
        headers = {"X-Forwarded-For": forwarded} if forwarded else {}
        state = _state_of(client.get("/login", headers=headers))
        return client.get(f"/auth/callback?code=junk&state={state}", headers=headers)

    assert [attempt(address).status_code for address in ("1.1.1.1", None)] == [502, 502]
    for address in ("2.2.2.2", None):
        reply = attempt(address)
        assert reply.status_code == 429 and "Too many tries" in reply.text
    assert len(asked) == 2
    assert client.get("/login").status_code == 303
    clock.advance(auth.RATE_WINDOW_SECONDS)
    assert attempt("2.2.2.2").status_code == 502


def test_a_visitor_over_their_own_limit_uses_none_of_the_token_cap(proxied, monkeypatch, fake_redis):
    async def who(*args):
        raise auth.DiscordError("invalid_grant")
    monkeypatch.setattr(auth, "discord_user", who)
    monkeypatch.setattr(auth, "RATE_PER_ADDRESS", 1)
    headers = {"X-Forwarded-For": "1.1.1.1"}
    state = _state_of(proxied.get("/login", headers=headers))
    assert proxied.get(f"/auth/callback?code=c&state={state}", headers=headers).status_code == 502
    fake_redis.data.pop("dcb:admin:v1:test:rate:login:1.1.1.1")
    state = _state_of(proxied.get("/login", headers=headers))
    assert proxied.get(f"/auth/callback?code=c&state={state}", headers=headers).status_code == 429
    assert fake_redis.data["dcb:admin:v1:test:rate:token:all"] == "1"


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
    ("10.0.0.1", ["2606:4700::1%eth0"], "2606:4700::1"),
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


# --- the slash redirect ---------------------------------------------------------
def test_no_redirect_is_built_from_the_request(client, anon, web):
    paths = {route.path for route in iter_route_contexts(web.routes) if route.path != "/"}
    assert "/settings" in paths
    urls = [re.sub(r"\{[^}]*\}", "123456789012345678", p).rstrip("/") + "/" for p in paths]
    for who in (client, anon):
        for path in urls + ["/static"]:
            reply = who.get(path, headers={"Host": "evil.example.net"})
            assert "evil.example.net" not in reply.headers.get("location", ""), path
            assert reply.status_code == 404, path


# --- the signed-out and the oversized -------------------------------------------
def _asgi(web, headers, chunks=1, size=65536, path="/settings/import"):
    """Drives the app by hand: (status, how often it asked for the body). A
    TestClient hands the body over as one message and cannot show this."""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "scheme": "https", "path": path, "raw_path": path.encode(), "query_string": b"",
             "root_path": "", "client": ("198.51.100.7", 1), "server": ("bot-admin.example.com", 443),
             "headers": [(k.lower().encode(), v.encode()) for k, v in
                         {"host": "bot-admin.example.com", **headers}.items()]}
    asked, sent = 0, []
    first = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.json"\r\n\r\n'

    async def receive():
        nonlocal asked
        asked += 1
        return {"type": "http.request", "body": first if asked == 1 else b"x" * size,
                "more_body": asked < chunks}

    async def send(message):
        sent.append(message)

    asyncio.run(web(scope, receive, send))
    start = sent[0]
    assert dict(start["headers"])[b"content-security-policy"] == CSP.encode()
    return start["status"], asked


MULTIPART = {"content-type": "multipart/form-data; boundary=b"}


def _signed_in_headers(sign_in, client):
    session = sign_in(client)
    return {**MULTIPART, "origin": config.current().origin, "x-csrf-token": session.csrf,
            "cookie": f"{config.current().cookie_name}={session.token}"}


def test_a_signed_out_post_is_refused_before_its_body_is_read(web):
    origin = {"origin": config.current().origin}
    assert _asgi(web, {**MULTIPART, **origin}, chunks=100) == (303, 0)
    assert _asgi(web, {**MULTIPART, **origin, "content-length": str(5_000_000)}, chunks=80) == (413, 0)


def test_signing_out_still_works_signed_out(anon, settings):
    reply = anon.post("/logout", headers={"Origin": settings.origin})
    assert reply.status_code == 200 and "signed out" in reply.text


def test_a_content_length_over_the_cap(web, client, sign_in):
    headers = {**_signed_in_headers(sign_in, client), "content-length": str(BODY_MAX + 1)}
    assert _asgi(web, headers, chunks=50, path="/probe") == (413, 0)


@pytest.mark.parametrize("token", [True, False])
def test_a_chunked_body_is_stopped_at_the_cap(web, client, sign_in, token):
    """With the token in the header the route reads the body, without it Guard."""
    headers = _signed_in_headers(sign_in, client)
    if not token:
        del headers["x-csrf-token"]
    status, asked = _asgi(web, headers, chunks=500)
    assert status == 413 and asked <= BODY_MAX // 65536 + 3


def test_an_oversized_htmx_post_says_so_in_the_flash(client):
    reply = client.post("/probe", data={"value": "x" * (BODY_MAX + 1)}, headers={"HX-Request": "true"})
    assert reply.status_code == 413 and reply.headers["hx-retarget"] == "#flash"
