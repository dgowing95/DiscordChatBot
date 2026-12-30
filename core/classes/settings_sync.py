"""Loads the stored settings from Redis into runtime_settings, and keeps them
current (docs/admin-plan.md, 4.4, 4.5 and 4.8). Only used with the dashboard on.

Readers of settings are synchronous (the block list runs on the first line of
on_message), so Redis is never asked at read time: this module loads the hashes
into memory and runtime_settings resolves from there.

**Start.** `start()` first imports the chart (`import_from_chart`): the `chart`
hash is replaced with what the environment says now, and every managed setting
that is set there and has no global value yet is copied in (HSETNX, so a value
an operator changed is never overwritten; safe to repeat on every start). Then
the first load. Redis down is retried and then raises StartupFailed: core must
not start with the wrong block list or limits.

**While running** (`run_forever`) it reloads on a message on the `changed`
channel, and every 15 seconds when the `rev` counter moved, because pub/sub
messages are lost while a connection is down. A Redis error is logged and core
keeps the last values it loaded.

**Hooks.** A few settings need more than a new value. The registry names a hook,
`on_change` registers what it does, and a reload that changed such a setting
runs it (never the first load: startup reads the values anyway).

**Changing a setting by hand**, while there is no dashboard:

    HSET    dcb:settings:v1:<instance>:global BRAIN_MAX_TURNS 60
    PUBLISH dcb:settings:v1:<instance>:changed x

or `INCR dcb:settings:v1:<instance>:rev` in place of the PUBLISH (picked up
within 15 seconds). `<instance>` is WORKSPACE_INSTANCE (default dcb-dev). A
server's override goes in `dcb:settings:v1:<instance>:guild:<guild id>`, and
`HDEL` goes back to the value below it (global, then the env var).
"""
import asyncio
import inspect
import json
import logging
import os
from datetime import datetime, timezone

from classes import runtime_settings, settings_registry as registry, workspace_lifecycle
from classes.redis_client import text_client

logger = logging.getLogger(__name__)

POLL_SECONDS = 15.0
RETRY_SECONDS = 5.0
START_ATTEMPTS = 5
START_DELAY_SECONDS = 1.0    # doubled after each failed attempt
REDIS_TIMEOUT_SECONDS = 10.0  # for one whole load: a silent network must not hang core


class StartupFailed(RuntimeError):
    """The settings could not be loaded at startup. Core must not start."""


_hooks: dict[str, list] = {}
_current = None


def on_change(hook_name: str, callback) -> None:
    """Runs `callback()` (sync or async) after a reload that changed a setting
    whose registry entry names `hook_name`. Works before any SettingsSync
    exists: main.py registers at startup."""
    _hooks.setdefault(hook_name, []).append(callback)


def current() -> "SettingsSync | None":
    """The process's instance, once `start` has run."""
    return _current


async def start(redis=None) -> "SettingsSync":
    global _current
    sync = SettingsSync(redis)
    await sync.start()
    _current = sync
    return sync


def reset() -> None:
    """Forgets the instance and the hooks. For tests."""
    global _current
    _current = None
    _hooks.clear()


def _number(raw) -> int:
    try:
        return int(raw or 0)
    except ValueError:
        return 0


async def _run_hooks(changed) -> None:
    hooks = {setting.hook for setting in map(registry.get, changed) if setting is not None and setting.hook}
    for hook in sorted(hooks):
        for callback in list(_hooks.get(hook, ())):
            try:
                result = callback()
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception(f"The {hook!r} settings hook failed")


class SettingsSync:
    def __init__(self, redis=None, *, instance=None, environ=None):
        self.redis = redis or text_client()
        self.environ = os.environ if environ is None else environ
        self.instance = instance or workspace_lifecycle.instance(self.environ)
        self._lock = asyncio.Lock()   # an older read must never be loaded over a newer one
        self._warned = {}             # (guild id or None, name) -> the refused text
        self._unknown = set()

    def _key(self, part: str) -> str:
        return runtime_settings.key(self.instance, part)

    async def import_from_chart(self) -> None:
        """Takes over from the chart (plan 4.5). Safe to repeat: it never
        overwrites a global value and never touches a server's hash."""
        chart = {name: self.environ[name].strip() for name in registry.MANAGED if name in self.environ}
        chart_key = self._key(runtime_settings.CHART)
        if chart:
            await self.redis.hset(chart_key, mapping=chart)
        # Written first and pruned after, so a reader never sees it empty.
        stale = [name for name in await self.redis.hgetall(chart_key) if name not in chart]
        if stale:
            await self.redis.hdel(chart_key, *stale)

        now = datetime.now(timezone.utc).isoformat()
        imported = 0
        for name, text in chart.items():
            try:
                registry.canonical(name, text)
            except registry.Invalid as exc:
                # An empty value is how the chart says "not set" for many settings.
                log = logger.warning if text else logger.debug
                log(f"Not copying {name} from the environment into the stored settings: {exc}")
                continue
            if await self.redis.hsetnx(self._key(runtime_settings.GLOBAL), name, text):
                origin = {"source": "chart", "by": "", "at": now, "chart": text}
                await self.redis.hset(self._key(runtime_settings.ORIGIN), name, json.dumps(origin))
                imported += 1
        if imported:
            logger.info(f"Copied {imported} setting(s) from the environment into the stored settings")

    async def reload(self) -> runtime_settings.Report:
        """Reads everything stored and makes it what core runs with. Raises
        runtime_settings.Unsafe at the first load only."""
        async with self._lock:
            # Read before the hashes: a change made meanwhile is then seen as
            # a newer rev and read again.
            rev = _number(await self.redis.get(self._key(runtime_settings.REV)))
            global_values = await self.redis.hgetall(self._key(runtime_settings.GLOBAL))
            guilds = {}
            async for redis_key in self.redis.scan_iter(match=runtime_settings.guild_key_pattern(self.instance)):
                guild_id = runtime_settings.guild_of_key(redis_key)
                if guild_id is not None:
                    guilds[guild_id] = await self.redis.hgetall(redis_key)
            first = not runtime_settings.active()
            report = runtime_settings.load(
                global_values, guilds, rev=rev,
                base=None if self.environ is os.environ else self.environ,
            )
            self._warn(report, global_values, guilds)
        if not first:
            if report.changed:
                logger.info(f"Settings changed: {', '.join(sorted(report.changed))}")
            await _run_hooks(report.changed)
        return report

    def _warn(self, report, global_values, guilds) -> None:
        """Logs a refused or unknown stored value once, and again only when it
        changes: the poll must not repeat a warning forever."""
        refused = {}
        for (guild_id, name), why in report.invalid.items():
            values = global_values if guild_id is None else guilds.get(guild_id, {})
            refused[(guild_id, name)] = values.get(name)
            if (guild_id, name) not in self._warned or self._warned[(guild_id, name)] != values.get(name):
                where = "global" if guild_id is None else f"server {guild_id}"
                logger.warning(f"Stored setting ignored ({where}): {why}")
        self._warned = refused
        for name in sorted(report.unknown - self._unknown):
            logger.warning(f"Stored setting ignored: {name} is not managed by this release")
        self._unknown = set(report.unknown)

    async def start(self, *, attempts: int = START_ATTEMPTS, delay: float = START_DELAY_SECONDS,
                    timeout: float = REDIS_TIMEOUT_SECONDS) -> None:
        """The import and the first load. Raises StartupFailed."""
        for attempt in range(1, attempts + 1):
            try:
                await asyncio.wait_for(self.import_from_chart(), timeout)
                await asyncio.wait_for(self.reload(), timeout)
                return
            except runtime_settings.Unsafe as exc:
                raise StartupFailed(str(exc)) from exc    # retrying cannot fix a stored value
            except Exception as exc:
                if attempt >= attempts:
                    raise StartupFailed(f"Could not load the stored settings from Redis: {exc!r}") from exc
                logger.warning(f"Could not load the stored settings (attempt {attempt} of {attempts}): {exc!r}")
                await asyncio.sleep(delay * 2 ** (attempt - 1))

    async def run_forever(self, *, poll: float = POLL_SECONDS, retry: float = RETRY_SECONDS,
                          timeout: float = REDIS_TIMEOUT_SECONDS) -> None:
        """Keeps the loaded settings current until cancelled. No Redis error
        ends it."""
        loop = asyncio.get_running_loop()
        pubsub = None
        next_check = loop.time() + poll
        failing = False

        def failed(exc):
            nonlocal failing
            # Once per outage, not every few seconds while Redis is away.
            log = logger.debug if failing else logger.warning
            log(f"Cannot read the stored settings, keeping the last ones loaded: {exc!r}")
            failing = True

        try:
            while True:
                try:
                    # On its own, so a broken subscription never stops the check.
                    if loop.time() >= next_check:
                        next_check = loop.time() + poll
                        raw = await asyncio.wait_for(self.redis.get(self._key(runtime_settings.REV)), timeout)
                        if _number(raw) != runtime_settings.rev():
                            await asyncio.wait_for(self.reload(), timeout)
                        if failing:
                            logger.info("Reading the stored settings again")
                            failing = False
                    if pubsub is None:
                        pubsub = self.redis.pubsub()
                        await asyncio.wait_for(pubsub.subscribe(self._key(runtime_settings.CHANGED)), timeout)
                        # Whatever was published while not subscribed is lost.
                        await asyncio.wait_for(self.reload(), timeout)
                    wait = max(0.0, next_check - loop.time())
                    if await pubsub.get_message(ignore_subscribe_messages=True, timeout=wait):
                        await asyncio.wait_for(self.reload(), timeout)
                except Exception as exc:
                    failed(exc)
                    pubsub = await _close(pubsub)
                    await asyncio.sleep(retry)
        finally:
            await _close(pubsub)


async def _close(pubsub) -> None:
    if pubsub is not None:
        try:
            await pubsub.aclose()
        except Exception:
            logger.debug("Closing the settings subscription failed", exc_info=True)
    return None
