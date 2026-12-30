"""The dashboard's environment (dashboard/config.py): what it refuses to start with.

Run from the repo root: pytest dashboard/tests/dashboard_config_tests.py
"""
import pytest

from dashboard import config
from dashboard.app import create_app

OK = {
    "DASHBOARD_BASE_URL": "https://bot-admin.example.com",
    "DASHBOARD_ADMINS": "123456789012345678, 987654321098765432",
    "DASHBOARD_DISCORD_CLIENT_ID": "111111111111111111",
    "DASHBOARD_DISCORD_CLIENT_SECRET": "a-test-secret",
}
DEV = {"DASHBOARD_BASE_URL": "http://localhost:8080", "DASHBOARD_ADMINS": "123456789012345678",
       "DASHBOARD_DEV_LOGIN": "123456789012345678"}


def test_a_good_configuration():
    settings = config.load(OK)
    config.check(settings)
    assert settings.admins == {"123456789012345678", "987654321098765432"}
    assert settings.secure and settings.cookie_name == "__Host-dcb_session"
    assert settings.redirect_uri == "https://bot-admin.example.com/auth/callback"
    assert (settings.idle_seconds, settings.max_seconds) == (720 * 60, 168 * 3600)
    assert settings.version == "dev"
    assert "a-test-secret" not in repr(settings)


@pytest.mark.parametrize("url, origin", [
    ("https://Bot-Admin.example.com/", "https://bot-admin.example.com"),
    ("https://bot-admin.example.com:443", "https://bot-admin.example.com"),
    ("https://bot-admin.example.com:8443", "https://bot-admin.example.com:8443"),
    ("http://127.0.0.1:8080", "http://127.0.0.1:8080"),
])
def test_the_origin_a_browser_sends(url, origin):
    settings = config.load({**OK, "DASHBOARD_BASE_URL": url})
    config.check(settings)
    assert settings.origin == origin


def test_the_dev_login_on_localhost_needs_no_client():
    settings = config.load(DEV)
    config.check(settings)
    assert not settings.secure and settings.cookie_name == "dcb_session"


@pytest.mark.parametrize("change, message", [
    ({"DASHBOARD_BASE_URL": ""}, "DASHBOARD_BASE_URL"),
    ({"DASHBOARD_BASE_URL": "bot-admin.example.com"}, "must look like"),
    ({"DASHBOARD_BASE_URL": "http://bot-admin.example.com"}, "https"),
    ({"DASHBOARD_BASE_URL": "http://localhost.example.com"}, "https"),
    ({"DASHBOARD_BASE_URL": "https://bot-admin.example.com/admin"}, "no path"),
    ({"DASHBOARD_BASE_URL": "https://bot-admin.example.com:port"}, "not an address"),
    ({"DASHBOARD_ADMINS": ""}, "DASHBOARD_ADMINS"),
    ({"DASHBOARD_ADMINS": "123456789012345678,alice"}, "not a Discord user id"),
    ({"DASHBOARD_DISCORD_CLIENT_ID": ""}, "CLIENT_ID"),
    ({"DASHBOARD_DISCORD_CLIENT_SECRET": ""}, "CLIENT_SECRET"),
    ({"DASHBOARD_DEV_LOGIN": "123456789012345678"}, "localhost"),
    ({"DASHBOARD_TRUSTED_PROXIES": "10.0.0.0/8, ingress"}, "not a network"),
    ({"DASHBOARD_TRUSTED_PROXIES": "0.0.0.0/0"}, "trusts every address"),
    ({"DASHBOARD_TRUSTED_PROXIES": "10.0.0.0/8, ::/0"}, "trusts every address"),
    ({"DASHBOARD_TRUSTED_PROXIES": "10.1.2.3/0"}, "trusts every address"),
    ({"DASHBOARD_BASE_URL": "https://[::1]"}, "IPv6"),
    ({"DASHBOARD_BASE_URL": "https://[2001:db8::1]:8443"}, "IPv6"),
    ({"DASHBOARD_BASE_URL": "https://b\u00f6t.example.com"}, "plain letters"),
    ({"DASHBOARD_SESSION_IDLE_MINUTES": "0"}, "DASHBOARD_SESSION_IDLE_MINUTES"),
    ({"DASHBOARD_SESSION_MAX_HOURS": "soon"}, "DASHBOARD_SESSION_MAX_HOURS"),
])
def test_refused(change, message):
    with pytest.raises(config.ConfigError, match=message):
        config.check(config.load({**OK, **change}))


def test_the_dev_login_must_be_an_admin():
    with pytest.raises(config.ConfigError, match="one of the ids"):
        config.check(config.load({**DEV, "DASHBOARD_DEV_LOGIN": "987654321098765432"}))


def test_importing_the_app_needs_no_environment(monkeypatch):
    for name in ("DASHBOARD_BASE_URL", "DASHBOARD_ADMINS", "REDIS_HOST"):
        monkeypatch.delenv(name, raising=False)
    import dashboard.app
    assert dashboard.app.app is not None
    with pytest.raises(config.ConfigError):
        create_app()


def test_without_a_redis_host_it_does_not_start(monkeypatch):
    monkeypatch.delenv("REDIS_HOST", raising=False)
    with pytest.raises(config.ConfigError, match="REDIS_HOST"):
        create_app(config.load(OK))


def test_uvicorn_is_told_the_startup_failed(monkeypatch):
    """Raised from the lifespan call, uvicorn would carry on and serve errors."""
    import asyncio

    from dashboard import app as app_module
    monkeypatch.delenv("DASHBOARD_BASE_URL", raising=False)
    sent = []

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(message):
        sent.append(message)

    asyncio.run(app_module._FromEnvironment()({"type": "lifespan"}, receive, send))
    assert sent[0]["type"] == "lifespan.startup.failed"
    assert "DASHBOARD_BASE_URL" in sent[0]["message"]


def test_whether_redis_has_a_password():
    assert not config.load(OK).redis_has_password
    assert not config.load({**OK, "REDIS_PASSWORD": ""}).redis_has_password
    # any text counts, as in classes.redis_client
    for password in ("a-test-password", " "):
        settings = config.load({**OK, "REDIS_PASSWORD": password})
        assert settings.redis_has_password
    assert "a-test-password" not in repr(config.load({**OK, "REDIS_PASSWORD": "a-test-password"}))


def test_the_fixtures_can_set_the_password(make_web):
    make_web({"REDIS_PASSWORD": "a-test-password"})
    assert config.current().redis_has_password
