"""Checks the Helm chart renders what core and the dashboard can work with.

`helm lint` only proves the templates parse. This renders the chart and checks
that every setting the dashboard manages reaches core in a form the settings
registry accepts, that each render check fails with its message, that the
dashboard adds nothing while it is off, and that its pod holds none of core's
credentials.

Run from the repo root with `helm` on PATH: python .github/scripts/check_chart.py
Stdlib only, so CI needs no install step for it. There is no YAML parser in
the standard library, so rendered manifests are read line by line, which is
enough for the simple shapes the chart writes.
"""
import json
import re
import subprocess
import sys
import tempfile
import zoneinfo
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "charts" / "dis-ai-bot"
sys.path.insert(0, str(ROOT / "core"))

from classes import settings_registry  # noqa: E402

ADMIN = "123456789012345678"
# Recognisable values, to find where each one ends up.
REDIS_PASSWORD = "redis-password-for-check"
CORE_CREDENTIALS = {
    "discordToken": "core-credential-discord",
    "llm": {"apiKey": "core-credential-llm"},
    "brain": {"apiKey": "core-credential-brain"},
    "persona": {"apiKey": "core-credential-persona"},
    "subagents": {"apiKey": "core-credential-subagents"},
    "research": {"apiKey": "core-credential-research"},
    "contentGuard": {"apiKey": "core-credential-guard"},
}
# The only environment the dashboard pod may have.
DASHBOARD_ENV = {
    "REDIS_HOST", "REDIS_PASSWORD", "WORKSPACE_INSTANCE", "DASHBOARD_BASE_URL", "DASHBOARD_ADMINS",
    "DASHBOARD_DISCORD_CLIENT_ID", "DASHBOARD_DISCORD_CLIENT_SECRET", "DASHBOARD_SESSION_IDLE_MINUTES",
    "DASHBOARD_SESSION_MAX_HOURS", "DASHBOARD_TRUSTED_PROXIES",
}


# --- rendering ----------------------------------------------------------------

def merge(*layers: dict) -> dict:
    out: dict = {}
    for layer in layers:
        for key, value in layer.items():
            if isinstance(value, dict) and isinstance(out.get(key), dict):
                out[key] = merge(out[key], value)
            else:
                out[key] = value
    return out


def dashboard(**over) -> dict:
    """A valid set of values with the dashboard on, `over` replacing keys of
    the dashboard block."""
    block = {"enabled": True, "baseUrl": "https://bot-admin.example.com", "admins": [ADMIN],
             "discord": {"clientId": ADMIN, "clientSecret": "client-secret-for-check"}}
    return {"dashboard": merge(block, over)}


def helm(values: dict | None = None, release: str = "dchatbot", namespace: str = "dchatbot"):
    """`helm template`; returns (exit code, stdout, stderr). Values go in a
    file (JSON is YAML), so a number stays a number and a string a string."""
    with tempfile.TemporaryDirectory() as folder:
        command = ["helm", "template", release, str(CHART), "--namespace", namespace]
        if values:
            path = Path(folder) / "values.json"
            path.write_text(json.dumps(values), encoding="utf-8")
            command += ["--values", str(path)]
        done = subprocess.run(command, capture_output=True, encoding="utf-8")
    return done.returncode, done.stdout, done.stderr


def render(values: dict | None = None, **kwargs) -> str:
    code, out, err = helm(values, **kwargs)
    assert code == 0, f"the render failed: {err.strip()}"
    return out


# --- reading a render ---------------------------------------------------------

def documents(text: str) -> dict[tuple[str, str], str]:
    """(kind, name) -> the document's text."""
    found = {}
    for doc in re.split(r"(?m)^---\s*$", text):
        kind = re.search(r"(?m)^kind: (\S+)", doc)
        name = re.search(r"(?m)^metadata:\s*\n(?:\s*#.*\n)*  name: (\S+)", doc)
        if kind and name:
            found[(kind.group(1), name.group(1))] = doc
    return found


def scalar(text: str) -> str:
    text = text.strip()
    return json.loads(text) if text.startswith('"') else text


def config_map(text: str, release: str = "dchatbot") -> dict[str, str]:
    doc = documents(text)[("ConfigMap", f"{release}-configmap")]
    return {key: scalar(value) for key, value in re.findall(r"(?m)^  ([A-Z][A-Z0-9_]*):(.*?)\r?$", doc)}


def pod_env(doc: str) -> dict[str, str | None]:
    """A container's `env` list: name -> its literal value, None for a
    reference."""
    env = {}
    for name, value in re.findall(r"(?m)^\s*- name: ([A-Z][A-Z0-9_]*)[ \t]*\r?\n(?:\s*value: (.*?)\r?$)?", doc):
        env[name] = scalar(value) if value else None
    return env


# --- the checks ---------------------------------------------------------------

def unaccepted(data: dict[str, str]) -> list[str]:
    # Windows has none of its own, and every timezone would then look wrong.
    assert zoneinfo.available_timezones(), "this Python has no timezone database: pip install tzdata"
    bad = []
    for setting in settings_registry.SETTINGS:
        if setting.name not in data:
            bad.append(f"{setting.name} ({setting.values_key}): not in core's ConfigMap")
            continue
        try:
            settings_registry.parse(setting.name, data[setting.name])
        except settings_registry.Invalid as exc:
            bad.append(f"{setting.values_key}: {exc}")
    return bad


def check_defaults_pass_the_registry():
    bad = unaccepted(config_map(render()))
    assert not bad, "\n".join(bad)


def check_dashboard_values_pass_the_registry():
    data = config_map(render(dashboard()))
    assert data.get("DASHBOARD_ENABLED") == "1", "core's ConfigMap has no DASHBOARD_ENABLED: \"1\""
    bad = unaccepted(data)
    assert not bad, "\n".join(bad)


def fails_with(values: dict, message: str):
    def check():
        code, _, err = helm(values)
        assert code != 0, "the render succeeded"
        assert message in err, f"expected {message!r} in: {err.strip()}"
    return check


def renders(values: dict):
    def check():
        render(values)
    return check


RENDER_CHECKS = {
    "no base URL": (dashboard(baseUrl=""), "dashboard.baseUrl is empty"),
    "plain http base URL": (dashboard(baseUrl="http://bot-admin.example.com"),
                            "dashboard.baseUrl must start with https://"),
    "a host that only begins with localhost": (dashboard(baseUrl="http://localhost.example.com"),
                                               "dashboard.baseUrl must start with https://"),
    "a base URL with a path": (dashboard(baseUrl="https://bot-admin.example.com/admin"),
                               "only the scheme, host and port"),
    "a localhost base URL with a path": (dashboard(baseUrl="http://localhost/admin"), "only the scheme, host and port"),
    "a base URL with a login": (dashboard(baseUrl="https://someone@bot-admin.example.com"),
                                "only the scheme, host and port"),
    "no admins": (dashboard(admins=[]), "dashboard.admins is empty"),
    "admins not a list": (dashboard(admins=ADMIN), "dashboard.admins must be a list of quoted ids"),
    "an unquoted admin id": (dashboard(admins=[int(ADMIN)]), "dashboard.admins: quote every id"),
    "an admin that is not an id": (dashboard(admins=["someone"]), "is not a Discord user id"),
    "an admin id too short": (dashboard(admins=["123"]), "is not a Discord user id"),
    "an admin id with a leading zero": (dashboard(admins=["0123456"]), "is not a Discord user id"),
    "no idle minutes": (dashboard(session={"idleMinutes": 0}), "dashboard.session.idleMinutes must be a positive"),
    "no session hours": (dashboard(session={"maxHours": 0}), "dashboard.session.maxHours must be a positive"),
    "no client id": (dashboard(discord={"clientId": ""}), "dashboard.discord.clientId is empty"),
    "an unquoted client id": (dashboard(discord={"clientId": int(ADMIN)}), "dashboard.discord.clientId: quote the id"),
    "no client secret": (dashboard(discord={"clientSecret": ""}),
                         "needs dashboard.discord.clientSecret or dashboard.existingSecret"),
    "an unquoted blocked id": ({"blockedUserIds": [int(ADMIN)]}, "blockedUserIds: quote every id"),
    "blocked ids not a list": ({"blockedUserIds": ADMIN}, "blockedUserIds must be a list of quoted ids"),
    "an unknown LLM engine": ({"llm": {"engine": "something"}}, "llm.engine must be llamacpp, strata or none"),
    "no LLM server at all": ({"llm": {"engine": "none"}}, "llm.engine none runs no LLM server"),
}

ACCEPTED = {
    "http on localhost": dashboard(baseUrl="http://localhost:8000"),
    "http on 127.0.0.1": dashboard(baseUrl="http://127.0.0.1"),
    "a port and a final slash": dashboard(baseUrl="https://bot-admin.example.com:8443/"),
    "a client secret of your own": dashboard(discord={"clientSecret": ""}, existingSecret="my-secret"),
}


def check_off_adds_nothing():
    text = render()
    found = [word for word in ("dashboard", "DASHBOARD_", "REDIS_PASSWORD", "requirepass") if word in text]
    assert not found, f"the render with the dashboard off contains: {', '.join(found)}"
    policies = sorted(name for kind, name in documents(text) if kind == "NetworkPolicy")
    assert policies == ["dchatbot-browser-policy"], f"NetworkPolicies with the dashboard off: {policies}"


def check_redis_host():
    host = config_map(render())["REDIS_HOST"]
    assert host == "dchatbot-redis-service.dchatbot.svc.cluster.local", f"default release: {host}"
    host = config_map(render(release="other", namespace="elsewhere"), "other")["REDIS_HOST"]
    assert host == "other-redis-service.elsewhere.svc.cluster.local", f"another release: {host}"
    host = config_map(render({"redisHost": "redis.example.com"}))["REDIS_HOST"]
    assert host == "redis.example.com", f"an explicit redisHost did not win: {host}"


def check_dashboard_env():
    values = merge(CORE_CREDENTIALS, dashboard(), {"redis": {"password": REDIS_PASSWORD}})
    docs = documents(render(values))
    doc = docs[("Deployment", "dchatbot-dashboard-deployment")]
    env = set(pod_env(doc))
    assert env == DASHBOARD_ENV, f"extra: {sorted(env - DASHBOARD_ENV)}, missing: {sorted(DASHBOARD_ENV - env)}"
    assert "envFrom" not in doc, "the dashboard pod uses envFrom"
    assert "DASHBOARD_DEV_LOGIN" not in doc, "the chart sets the dev login"
    for name in ("core-credential", "dchatbot-secret", "dchatbot-configmap", "docker.sock"):
        assert name not in doc, f"the dashboard pod mentions {name}"
    for key in (("Secret", "dchatbot-dashboard-secret"), ("Secret", "dchatbot-redis-secret")):
        assert "core-credential" not in docs[key], f"{key[1]} holds one of core's credentials"


def check_dashboard_and_core_agree():
    for release, namespace in (("dchatbot", "dchatbot"), ("other", "elsewhere")):
        text = render(dashboard(), release=release, namespace=namespace)
        core = config_map(text, release)
        env = pod_env(documents(text)[("Deployment", f"{release}-dashboard-deployment")])
        for name in ("WORKSPACE_INSTANCE", "REDIS_HOST"):
            assert env.get(name) == core[name], f"{name}: core has {core[name]!r}, dashboard {env.get(name)!r}"


def check_redis_password():
    text = render(merge(dashboard(), {"redis": {"password": REDIS_PASSWORD}}))
    docs = documents(text)
    holders = [name for (_, name), doc in docs.items() if REDIS_PASSWORD in doc]
    assert holders == ["dchatbot-redis-secret"], f"the password is written in: {holders}"
    redis = docs[("Deployment", "dchatbot-redis-deployment")]
    assert '"--requirepass", "$(REDIS_PASSWORD)"' in redis, "Redis does not start with --requirepass"
    for part in ("redis", "core", "dashboard"):
        env = pod_env(docs[("Deployment", f"dchatbot-{part}-deployment")])
        assert "REDIS_PASSWORD" in env, f"{part} does not get REDIS_PASSWORD"


def check_redis_policy():
    docs = documents(render(dashboard()))
    doc = docs.get(("NetworkPolicy", "dchatbot-redis-policy"))
    assert doc, "no NetworkPolicy for Redis with the dashboard on"
    allowed = re.findall(r"app: (\S+)", doc)
    assert sorted(allowed) == ["dchatbot-core", "dchatbot-dashboard", "dchatbot-redis"], allowed
    off = documents(render(merge(dashboard(), {"redis": {"networkPolicy": {"enabled": False}}})))
    assert ("NetworkPolicy", "dchatbot-redis-policy") not in off, "redis.networkPolicy.enabled false was ignored"


def main() -> int:
    checks = [
        ("chart defaults pass the settings registry", check_defaults_pass_the_registry),
        ("values with the dashboard on pass the settings registry", check_dashboard_values_pass_the_registry),
        *((f"render fails: {name}", fails_with(*case)) for name, case in RENDER_CHECKS.items()),
        *((f"render accepts: {name}", renders(values)) for name, values in ACCEPTED.items()),
        ("the dashboard off adds nothing", check_off_adds_nothing),
        ("REDIS_HOST follows the release", check_redis_host),
        ("the dashboard pod has only its own environment", check_dashboard_env),
        ("core and the dashboard use the same Redis and instance", check_dashboard_and_core_agree),
        ("the Redis password reaches the three pods through a Secret", check_redis_password),
        ("only core and the dashboard may reach Redis", check_redis_policy),
    ]
    failed = []
    for name, check in checks:
        try:
            check()
        except (AssertionError, KeyError) as exc:
            failed.append(name)
            print(f"FAIL  {name}")
            for line in str(exc).splitlines():
                print(f"        {line}")
        else:
            print(f"PASS  {name}")
    print(f"\n{len(checks) - len(failed)} passed, {len(failed)} failed")
    if failed:
        print("Failed: " + "; ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
