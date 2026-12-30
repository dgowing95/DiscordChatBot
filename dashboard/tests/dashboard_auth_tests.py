"""Sign-in, sessions and the dev login (dashboard/auth.py and the routes in
app.py). Discord is a MockTransport: nothing here touches the network.

Run from the repo root: pytest dashboard/tests/dashboard_auth_tests.py
"""
import asyncio
import base64
import dataclasses
import hashlib
import json
from urllib.parse import parse_qs, quote, urlsplit

import httpx2
import pytest

from dashboard import auth, config

OTHER = "987654321098765432"
AVATAR = "0123456789abcdef0123456789abcdef"


class Discord:
    """What the two endpoints answer, and what they were asked."""

    def __init__(self, user):
        self.user = user
        self.token_status = 200
        self.token_extra = {}    # more arguments of the token answer
        self.user_status = 200
        self.user_extra = {}
        self.token_form = None
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if str(request.url) == auth.TOKEN_URL:
            self.token_form = dict(parse_qs(request.content.decode()))
            extra = self.token_extra or {"json": {"access_token": "the-token"}}
            return httpx2.Response(self.token_status, **extra)
        assert str(request.url) == auth.ME_URL
        assert request.headers["authorization"] == "Bearer the-token"
        return httpx2.Response(self.user_status, **(self.user_extra or {"json": self.user}))


@pytest.fixture
def discord(admin_id):
    return Discord({"id": admin_id, "username": "operator", "global_name": "The Operator",
                    "avatar": AVATAR})


@pytest.fixture
def web(make_web, discord):
    return make_web(http=httpx2.AsyncClient(transport=httpx2.MockTransport(discord)))


def _start(client, **params):
    """GET /login; returns Discord's query as a flat dict."""
    reply = client.get("/login", params=params)
    assert reply.status_code == 303
    target = urlsplit(reply.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == auth.AUTHORIZE_URL
    return {name: values[0] for name, values in parse_qs(target.query).items()}


def _finish(client, state, code="a-code"):
    return client.get("/auth/callback", params={"code": code, "state": state})


def _audit(fake_redis):
    return [fields for _, fields in asyncio.run(fake_redis.xrange("dcb:admin:v1:test:audit"))]


def _sessions(fake_redis):
    return [key for key in fake_redis.data if ":session:" in key]


def test_a_full_sign_in(anon, discord, fake_redis, admin_id, settings):
    query = _start(anon, next="/settings?only=changed")
    assert query["scope"] == "identify"
    assert query["redirect_uri"] == "https://bot-admin.example.com/auth/callback"
    assert query["code_challenge_method"] == "S256"

    reply = _finish(anon, query["state"])
    assert reply.status_code == 303
    assert reply.headers["location"] == "/settings?only=changed"

    # PKCE: the verifier sent to the token endpoint is the challenge's.
    verifier = discord.token_form["code_verifier"][0]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert challenge.decode() == query["code_challenge"]
    assert discord.token_form["redirect_uri"] == [query["redirect_uri"]]

    cookie = anon.cookies["__Host-dcb_session"]
    [key] = _sessions(fake_redis)
    assert key.endswith(hashlib.sha256(cookie.encode()).hexdigest())
    assert cookie not in fake_redis.data[key] and "the-token" not in fake_redis.data[key]
    assert json.loads(fake_redis.data[key])["user"] == {
        "id": admin_id, "name": "The Operator",
        "avatar": f"https://cdn.discordapp.com/avatars/{admin_id}/{AVATAR}.png?size=64"}

    page = anon.get("/settings")
    assert page.status_code == 200 and "The Operator" in page.text
    [entry] = _audit(fake_redis)
    assert (entry["action"], entry["by"], entry["name"]) == ("sign-in", admin_id, "The Operator")


def test_an_avatar_that_is_not_a_hash_is_dropped(anon, discord, fake_redis):
    discord.user["avatar"] = '"><img src=x>'
    _finish(anon, _start(anon)["state"])
    [key] = _sessions(fake_redis)
    assert json.loads(fake_redis.data[key])["user"]["avatar"] == ""


def test_cookie_flags_on_https(anon):
    reply = _finish(anon, _start(anon)["state"])
    cookie = next(c for c in reply.headers.get_list("set-cookie") if c.startswith("__Host-dcb_session="))
    lowered = cookie.lower()
    for flag in ("secure", "httponly", "samesite=lax", "path=/"):
        assert flag in lowered
    assert "domain" not in lowered


def test_dev_login_and_cookie_flags_on_localhost(make_web, browser, fake_redis, admin_id):
    web = make_web({"DASHBOARD_BASE_URL": "http://localhost:8080", "DASHBOARD_DEV_LOGIN": admin_id})
    client = browser(web)
    reply = client.get("/login?next=/blocked")
    assert reply.status_code == 303 and reply.headers["location"] == "/blocked"
    cookie = next(c for c in reply.headers.get_list("set-cookie") if c.startswith("dcb_session=")).lower()
    assert "httponly" in cookie and "secure" not in cookie
    assert "Dev login" in client.get("/blocked").text
    assert _audit(fake_redis)[0]["name"] == "Dev login"


def test_dev_login_is_refused_under_another_host_name(make_web, browser, fake_redis, admin_id):
    web = make_web({"DASHBOARD_BASE_URL": "http://localhost:8080", "DASHBOARD_DEV_LOGIN": admin_id})
    reply = browser(web).get("/login", headers={"Host": "rebound.example.com"})
    assert reply.status_code == 403 and not _sessions(fake_redis)


def test_state_missing_wrong_reused_expired_and_from_another_browser(anon, web, browser, clock,
                                                                    discord, fake_redis):
    state = _start(anon)["state"]
    assert anon.get("/auth/callback?code=a-code").status_code == 400
    assert _finish(anon, "x" * 43).status_code == 400
    # another browser, without the state cookie: refused, and the state survives
    assert _finish(browser(web), state).status_code == 400
    assert discord.requests == []

    assert _finish(anon, state).status_code == 303
    anon.cookies.set("__Host-dcb_state", state)
    assert _finish(anon, state).status_code == 400    # used once

    state = _start(anon)["state"]
    clock.advance(601)
    assert _finish(anon, state).status_code == 400


def test_an_unknown_account_gets_no_session(anon, discord, fake_redis):
    discord.user = {"id": OTHER, "username": "<b>stranger</b>"}
    pages = []
    for _ in range(5):
        reply = _finish(anon, _start(anon)["state"])
        assert reply.status_code == 403
        pages.append(reply.text)
    assert len(set(pages)) == 1 and "stranger" not in pages[0]
    assert not _sessions(fake_redis) and _audit(fake_redis) == []
    refused = [json.loads(item) for item in fake_redis.data["dcb:admin:v1:test:refused"]]
    assert len(refused) == 3     # limited per Discord id
    assert refused[0]["id"] == OTHER and refused[0]["name"] == "<b>stranger</b>"


def test_discord_failing_is_a_plain_page(anon, discord, fake_redis):
    discord.token_status = 400
    reply = _finish(anon, _start(anon)["state"])
    assert reply.status_code == 502 and "Discord did not answer" in reply.text
    assert not _sessions(fake_redis)


def test_someone_removed_from_the_list_loses_access_at_once(client, settings, fake_redis):
    assert client.get("/").status_code == 200
    config.use(dataclasses.replace(settings, admins=frozenset({OTHER})))
    reply = client.get("/")
    assert reply.status_code == 303 and reply.headers["location"].startswith("/login")
    assert not _sessions(fake_redis)


def test_the_idle_limit(client, clock):
    clock.advance(11 * 3600)
    assert client.get("/").status_code == 200      # and counts as use
    clock.advance(11 * 3600)
    assert client.get("/").status_code == 200
    clock.advance(12 * 3600)
    assert client.get("/").status_code == 303


def test_polling_does_not_keep_a_session_alive(client, clock):
    for _ in range(2):
        clock.advance(5 * 3600)
        assert client.get("/bot-state").status_code == 200
    clock.advance(2 * 3600)
    assert client.get("/").status_code == 303


def test_the_hard_limit(client, clock):
    for _ in range(15):
        clock.advance(11 * 3600)
        assert client.get("/").status_code == 200
    clock.advance(11 * 3600)     # 176 hours after signing in
    assert client.get("/").status_code == 303


def test_sign_out(client, fake_redis):
    token = client.cookies["__Host-dcb_session"]
    reply = client.post("/logout")
    assert reply.status_code == 200 and "signed out" in reply.text
    assert not _sessions(fake_redis)
    assert [e["action"] for e in _audit(fake_redis)] == ["sign-out"]
    client.cookies.set("__Host-dcb_session", token)
    assert client.get("/").status_code == 303


@pytest.mark.parametrize("value", [
    None, "", "settings", "//evil.example.com", "/\\evil.example.com", "/\\\\evil",
    "\\\\evil", "https://evil.example.com", "https:/evil.example.com", "javascript:alert(1)",
    "/\t/evil.example.com", "/\n/evil", "/settings\r\nSet-Cookie: a=b", "/ /evil", "/é",
    "/" + "a" * 2000,
])
def test_next_that_is_not_a_local_path(value):
    assert auth.safe_next(value) == "/"


@pytest.mark.parametrize("value", ["/", "/settings", "/blocked?page=2", "/a%2F%2Fb"])
def test_next_that_is_a_local_path(value):
    assert auth.safe_next(value) == value


def test_a_bad_next_is_not_followed(anon):
    reply = _finish(anon, _start(anon, next="//evil.example.com")["state"])
    assert reply.headers["location"] == "/"


def test_signed_out_pages_go_to_login_and_back(anon):
    reply = anon.get("/settings?only=changed")
    assert reply.status_code == 303
    assert reply.headers["location"] == "/login?next=" + quote("/settings?only=changed", safe="/")


def test_a_signed_out_htmx_request(anon):
    reply = anon.get("/bot-state", headers={
        "HX-Request": "true", "HX-Current-URL": "https://bot-admin.example.com/blocked"})
    assert reply.status_code == 401
    assert reply.headers["hx-redirect"] == "/login?next=/blocked"


@pytest.mark.parametrize("current", ["http://[", "https://[::1", "http://a]b/", "http://host:x/\u00ff"])
def test_a_malformed_hx_current_url(anon, current):
    reply = anon.get("/bot-state", headers={"HX-Request": "true",
                                            "HX-Current-URL": current.encode("latin-1")})
    assert reply.status_code == 401 and reply.headers["hx-redirect"].startswith("/login?next=/")


def _broken(path, answer):
    """Discord with one of the two endpoints answering badly."""
    def handler(request):
        if str(request.url) == path:
            if isinstance(answer, Exception):
                raise answer
            return answer
        if str(request.url) == auth.TOKEN_URL:
            return httpx2.Response(200, json={"access_token": "the-token"})
        return httpx2.Response(200, json={"id": "123456789012345678"})
    return handler


@pytest.mark.parametrize("path, answer", [
    (auth.ME_URL, httpx2.Response(500, json={})),
    (auth.ME_URL, httpx2.Response(200, json={"username": "operator"})),
    (auth.ME_URL, httpx2.Response(200, json={"id": "\u0661\u0662\u0663\u0664\u0665\u0666"})),
    (auth.ME_URL, httpx2.Response(200, text="<html>")),
    (auth.TOKEN_URL, httpx2.Response(200, text="not json")),
    (auth.TOKEN_URL, httpx2.Response(200, json=["a list"])),
    (auth.TOKEN_URL, httpx2.Response(200, json={})),
    (auth.TOKEN_URL, httpx2.ConnectError("no network")),
    (auth.ME_URL, httpx2.ReadTimeout("slow")),
])
def test_discord_answering_badly_is_a_plain_page(make_web, browser, fake_redis, path, answer):
    transport = httpx2.MockTransport(_broken(path, answer))
    client = browser(make_web(http=httpx2.AsyncClient(transport=transport)))
    reply = _finish(client, _start(client)["state"])
    assert reply.status_code == 502 and "Discord did not answer" in reply.text
    assert not _sessions(fake_redis)


def _sign_in_try(client):
    return _finish(client, _start(client)["state"])


@pytest.mark.parametrize("answer, seconds", [
    ({"headers": {"Retry-After": "90"}}, 90),
    ({"headers": {"Retry-After": "90"}, "json": {"retry_after": 5}}, 90),
    ({"json": {"retry_after": 64.57}}, 65),
    ({"headers": {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, "json": {"retry_after": 30}}, 30),
    ({"headers": {"Retry-After": "inf"}, "text": "<html>blocked</html>"}, 60),
    ({"json": {}}, 60),
    ({"json": ["a list"]}, 60),
    ({"json": {"retry_after": True}}, 60),
    ({"text": '{"retry_after": NaN}'}, 60),
    ({"text": '{"retry_after": %s}' % ("9" * 400)}, 60),
    ({"headers": {"Retry-After": "999999999"}}, 600),
    ({"headers": {"Retry-After": "0"}}, 1),
    ({"json": {"retry_after": -5}}, 1),
])
def test_a_429_from_the_token_endpoint_pauses_token_requests(anon, discord, clock, fake_redis, answer,
                                                            seconds):
    discord.token_status = 429
    discord.token_extra = answer
    reply = _sign_in_try(anon)
    assert reply.status_code == 429 and "Too many tries" in reply.text
    assert fake_redis.expires["dcb:admin:v1:test:token-pause"] == clock() + seconds

    discord.token_status = discord.user_status = 200
    discord.token_extra = discord.user_extra = {}
    asked = len(discord.requests)
    clock.advance(seconds - 0.5)
    assert _sign_in_try(anon).status_code == 429
    assert len(discord.requests) == asked and not _sessions(fake_redis)
    # a paused attempt is not an exchange
    assert fake_redis.data.get("dcb:admin:v1:test:rate:token:all", "1") == "1"
    clock.advance(0.5)
    assert _sign_in_try(anon).status_code == 303


def test_a_429_from_the_user_endpoint_pauses_nobody(anon, discord, fake_redis):
    """That limit is on one visitor's own token."""
    discord.user_status = 429
    discord.user_extra = {"headers": {"Retry-After": "600"}, "json": {}}
    reply = _sign_in_try(anon)
    assert reply.status_code == 429 and "Too many tries" in reply.text
    assert "dcb:admin:v1:test:token-pause" not in fake_redis.data and not _sessions(fake_redis)
    # It still counts against the visitor's own limits.
    assert fake_redis.data["dcb:admin:v1:test:rate:callback:all"] == "1"

    discord.user_status, discord.user_extra = 200, {}
    assert _sign_in_try(anon).status_code == 303


def test_a_shorter_429_does_not_cut_a_longer_pause(fake_redis, clock, make_web):
    make_web()
    asyncio.run(auth.pause_token_requests(300))
    asyncio.run(auth.pause_token_requests(5))
    assert fake_redis.expires["dcb:admin:v1:test:token-pause"] == clock() + 300


def test_a_longer_429_lengthens_a_pause(fake_redis, clock, make_web):
    make_web()
    asyncio.run(auth.pause_token_requests(5))
    asyncio.run(auth.pause_token_requests(300))
    assert fake_redis.expires["dcb:admin:v1:test:token-pause"] == clock() + 300


def test_no_token_request_past_the_cap(anon, discord, monkeypatch):
    monkeypatch.setattr(auth, "RATE_TOKENS", 1)
    assert _sign_in_try(anon).status_code == 303
    asked = len(discord.requests)
    assert _sign_in_try(anon).status_code == 429
    assert len(discord.requests) == asked


def test_sessions_keep_working_during_a_pause(client, make_web):
    asyncio.run(auth.pause_token_requests(600))
    assert client.get("/").status_code == 200
