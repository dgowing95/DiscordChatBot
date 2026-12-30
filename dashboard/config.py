"""The ONE reader of the dashboard's environment variables.

The dashboard has its own environment, not core's: it is another pod with
another configmap. Every other module asks `current()`, so there is one place
to see what the service needs and one place that refuses a bad value.

`load()` never raises. It notes what is wrong, and `check()` (called when the
app starts) raises the first of it as a plain sentence. So a test or a tool can
import the service without any environment at all.

The session cookie: `__Host-dcb_session` with `Secure` when the base URL is
https. On a plain http localhost address a browser would not keep a `Secure`
cookie, and a `__Host-` name requires it, so there it is `dcb_session` without
`Secure`. `check()` allows http for localhost only.
"""
import ipaddress
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from classes import settings_registry, workspace_lifecycle

LOCAL_HOSTS = ("localhost", "127.0.0.1")
DEFAULT_IDLE_MINUTES = 720
DEFAULT_MAX_HOURS = 168
DEFAULT_PORTS = {"http": 80, "https": 443}


class ConfigError(RuntimeError):
    """The dashboard must not start; the message says why in plain words."""


@dataclass(frozen=True)
class Config:
    base_url: str = ""          # without a trailing slash
    admins: frozenset = frozenset()   # Discord user ids, as text
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    idle_seconds: int = DEFAULT_IDLE_MINUTES * 60
    max_seconds: int = DEFAULT_MAX_HOURS * 3600
    trusted_proxies: tuple = ()
    dev_login: str = ""
    version: str = "dev"
    instance: str = ""
    redis_host: str = ""
    redis_has_password: bool = False  # the Overview warns when there is none
    problems: tuple = ()        # what load() could not read

    @property
    def scheme(self) -> str:
        return urlsplit(self.base_url).scheme

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).hostname or ""

    @property
    def secure(self) -> bool:
        return self.scheme == "https"

    @property
    def origin(self) -> str:
        """What a browser sends as `Origin` for a page of this dashboard."""
        port = urlsplit(self.base_url).port
        tail = "" if port is None or port == DEFAULT_PORTS.get(self.scheme) else f":{port}"
        return f"{self.scheme}://{self.host}{tail}"

    @property
    def redirect_uri(self) -> str:
        return f"{self.base_url}/auth/callback"

    @property
    def cookie_name(self) -> str:
        return "__Host-dcb_session" if self.secure else "dcb_session"

    @property
    def state_cookie_name(self) -> str:
        return "__Host-dcb_state" if self.secure else "dcb_state"


def _text(env, name: str) -> str:
    return env.get(name, "").strip()


def _number(env, name: str, default: int, problems: list) -> int:
    raw = _text(env, name)
    if not raw:
        return default
    if raw.isascii() and raw.isdigit() and 0 < int(raw) <= settings_registry.MAX_NUMBER:
        return int(raw)
    problems.append(f"{name} must be a whole number above 0.")
    return default


def load(env=None) -> Config:
    """The settings in `env` (os.environ when None). The variable stays named
    `env` and goes to the helpers first, which is how settings_docs_tests.py
    finds each setting's name."""
    env = os.environ if env is None else env
    problems = []

    try:
        admins = frozenset(str(i) for i in settings_registry.parse_id_list(_text(env, "DASHBOARD_ADMINS")))
    except settings_registry.Invalid as exc:
        admins = frozenset()
        problems.append(f"DASHBOARD_ADMINS: {exc}.")

    proxies = []
    for entry in _text(env, "DASHBOARD_TRUSTED_PROXIES").replace(",", " ").split():
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            problems.append(f"DASHBOARD_TRUSTED_PROXIES: {entry!r} is not a network like 10.0.0.0/8.")
            continue
        # With every address trusted, a visitor picks their own.
        if network.prefixlen == 0:
            problems.append(f"DASHBOARD_TRUSTED_PROXIES: {entry!r} trusts every address. "
                            "Name only the network your proxy is in.")
        proxies.append(network)

    return Config(
        base_url=_text(env, "DASHBOARD_BASE_URL").rstrip("/"),
        admins=admins,
        client_id=_text(env, "DASHBOARD_DISCORD_CLIENT_ID"),
        client_secret=_text(env, "DASHBOARD_DISCORD_CLIENT_SECRET"),
        idle_seconds=_number(env, "DASHBOARD_SESSION_IDLE_MINUTES", DEFAULT_IDLE_MINUTES, problems) * 60,
        max_seconds=_number(env, "DASHBOARD_SESSION_MAX_HOURS", DEFAULT_MAX_HOURS, problems) * 3600,
        trusted_proxies=tuple(proxies),
        dev_login=_text(env, "DASHBOARD_DEV_LOGIN"),
        version=_text(env, "APP_VERSION") or "dev",
        instance=workspace_lifecycle.instance(env),
        redis_host=_text(env, "REDIS_HOST"),
        # Not stripped: the same rule as classes.redis_client, which sends it.
        redis_has_password=bool(env.get("REDIS_PASSWORD")),
        problems=tuple(problems),
    )


def check(config: Config) -> None:
    """Raises ConfigError for anything the dashboard must not start with."""
    if config.problems:
        raise ConfigError(config.problems[0])
    if not config.base_url:
        raise ConfigError("Set DASHBOARD_BASE_URL to the address the browser uses for the dashboard.")
    try:
        parts = urlsplit(config.base_url)
        parts.port  # raises for a port that is not a number
    except ValueError:
        raise ConfigError("DASHBOARD_BASE_URL is not an address.") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError("DASHBOARD_BASE_URL must look like https://bot-admin.example.com.")
    if parts.path or parts.query or parts.fragment or "@" in parts.netloc:
        raise ConfigError("DASHBOARD_BASE_URL must be only the scheme, host and port: no path or login.")
    # A browser writes these differently in `Origin` ([::1], xn--...), so every
    # change would be refused.
    if ":" in parts.hostname:
        raise ConfigError("DASHBOARD_BASE_URL cannot be an IPv6 address. Use a host name.")
    if not parts.netloc.isascii():
        raise ConfigError("DASHBOARD_BASE_URL must be in plain letters: write the host in its xn-- form.")
    local = parts.hostname in LOCAL_HOSTS
    if parts.scheme != "https" and not local:
        raise ConfigError("DASHBOARD_BASE_URL must use https, unless it is a localhost address.")
    if not config.admins:
        raise ConfigError("Set DASHBOARD_ADMINS to the Discord user ids that may sign in.")
    if config.dev_login:
        if not local:
            raise ConfigError("DASHBOARD_DEV_LOGIN is for local testing: the base URL must be localhost.")
        if config.dev_login not in config.admins:
            raise ConfigError("DASHBOARD_DEV_LOGIN must be one of the ids in DASHBOARD_ADMINS.")
    elif not (config.client_id and config.client_secret):
        raise ConfigError("Set DASHBOARD_DISCORD_CLIENT_ID and DASHBOARD_DISCORD_CLIENT_SECRET.")


_current: Config | None = None


def use(config: Config | None) -> None:
    """Makes `config` the one `current()` gives; None forgets it."""
    global _current
    _current = config


def current() -> Config:
    global _current
    if _current is None:
        _current = load()
    return _current
