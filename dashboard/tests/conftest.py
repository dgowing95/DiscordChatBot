"""Puts the repository root on sys.path, so the tests import the service as
the one package it is, `dashboard.X`, and core's modules as `classes.X`
(pyproject.toml's pythonpath).

APPENDED, for the reason diffusionservice/tests/conftest.py gives: nothing
at the root may come before core's modules.

The fixtures every dashboard test uses:
    clock       unix time that only moves when told: clock.advance(seconds)
    fake_redis  FakeRedis on that clock (fake_redis.py)
    settings    the dashboard's Config (replace it with dataclasses.replace and
                dashboard.config.use)
    web         the app, on the fake
    make_web    make_web(env={...changes}, http=...) -> another app
    browser     browser(app) -> a signed-out TestClient for it
    anon        a TestClient that is signed out
    admin_id    the id in the admin list
    client      a TestClient signed in as the admin ADMIN_ID, with the CSRF
                token and Origin headers set, so a POST just works
    sign_in     sign_in(test_client, user_id=..., name=...) -> Session
No client follows redirects: a test sees the 303 itself. Do not `import
conftest`: core/tests has one too, so take what you need from fixtures.
"""
import asyncio
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pytest
from fastapi.testclient import TestClient

from classes import runtime_settings
from dashboard import auth, config, redis_store
from dashboard.app import create_app

from fake_redis import FakeRedis

ADMIN_ID = "123456789012345678"
OTHER_ID = "987654321098765432"
BASE_URL = "https://bot-admin.example.com"
ENV = {
    "DASHBOARD_BASE_URL": BASE_URL,
    "DASHBOARD_ADMINS": ADMIN_ID,
    "DASHBOARD_DISCORD_CLIENT_ID": "111111111111111111",
    "DASHBOARD_DISCORD_CLIENT_SECRET": "a-test-secret",
    "WORKSPACE_INSTANCE": "test",
}


class Clock:
    def __init__(self, start=1_800_000_000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def fake_redis(clock):
    return FakeRedis(clock=clock)


@pytest.fixture
def settings():
    return config.load(ENV)


@pytest.fixture
def make_web(fake_redis, clock):
    """make_web(env={...changes}, http=...) -> an app on the fake."""
    def make(env=None, **kwargs):
        return create_app(config.load({**ENV, **(env or {})}), redis=fake_redis, clock=clock, **kwargs)
    return make


@pytest.fixture
def web(settings, fake_redis, clock):
    return create_app(settings, redis=fake_redis, clock=clock)


@pytest.fixture(autouse=True)
def _forget_dashboard_state():
    # A test that loads stored settings leaves them process-wide.
    runtime_settings.reset()
    yield
    runtime_settings.reset()
    config.use(None)
    redis_store.use(None)


@pytest.fixture
def browser():
    """browser(app, **TestClient arguments) -> a signed-out TestClient whose
    address is the app's base URL, so that its Secure cookie is sent back.

    Each client is entered, so it keeps one event loop for all its requests.
    Without that every request starts a loop, on Windows each loop makes a
    loopback socket pair, and after thousands of them one accept() can wait for
    ever, which hangs the run."""
    opened = []

    def open_client(app, **kwargs):
        kwargs.setdefault("follow_redirects", False)
        client = TestClient(app, base_url=config.current().base_url, **kwargs)
        client.__enter__()
        opened.append(client)
        return client

    yield open_client
    for client in reversed(opened):
        client.__exit__(None, None, None)


@pytest.fixture
def admin_id():
    return ADMIN_ID


@pytest.fixture
def anon(web, browser):
    return browser(web)


@pytest.fixture
def sign_in():
    def sign(client, user_id=ADMIN_ID, name="Test Admin"):
        session = asyncio.run(auth.create_session(auth.User(user_id, name, "")))
        client.cookies.set(config.current().cookie_name, session.token)
        client.headers["X-CSRF-Token"] = session.csrf
        client.headers["Origin"] = config.current().origin
        return session
    return sign


@pytest.fixture
def client(web, browser, sign_in):
    signed = browser(web)
    sign_in(signed)
    return signed
