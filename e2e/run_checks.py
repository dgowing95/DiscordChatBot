"""End-to-end checks: the PR's bot, answering real Discord messages.

e2e/start_stack.sh starts the bot (core) from the checked-out source, with
its voice sidecar, speech service and (in CI) its own CPU image service,
against a real LLM, plus the admin dashboard.
This script then talks to it the way a person would -- through a webhook in
a private test server -- and checks what comes back through Discord's REST
API. It is what lets a dependency bump be merged without trying it by hand.

What is checked is STRUCTURE, never wording: the model may phrase a reply
however it likes, but a reply must arrive, a remembered fact must be in
Redis, a picture must be a PNG attachment, a poll must be a poll, a code
task must hand back its file from the server workspace (a container on the
runner's own Docker), the call must be joined and spoken in. Each case reads the bot's own Prometheus
metrics to know when the message has been fully handled, and how it ended
(reply_latency is counted once per message, by outcome), so no case waits
on a guess.

Every run gets its own thread, so runs never read each other's replies and
history from an earlier run never reaches the prompt. A failed reply is the
❌ reaction the bot puts on the trigger (message_handler.py).

Environment:
  E2E_DISCORD_TOKEN     the TEST bot's token (the same one core runs with)
  E2E_WEBHOOK_URL       webhook in the test server's text channel; its guild
                        and channel are read from the webhook itself
  E2E_VOICE_CHANNEL_ID  voice channel in the test server; empty skips voice
  E2E_LOG_DIR           where start_stack.sh writes the logs (e2e/logs)
  REDIS_PASSWORD        used only when start_stack.sh left no password of its
                        own in .e2e/redis-password
  E2E_METRICS_URL       core's /metrics (default http://127.0.0.1:9464/metrics)
  E2E_SPEECH_URL        the speech service (default http://127.0.0.1:8002)
  E2E_DASHBOARD_URL     the admin dashboard, as its DASHBOARD_BASE_URL has it
                        (default http://127.0.0.1:8010)
  E2E_RUN_NAME          name for the run's thread (default: a timestamp)

Exits 1 if any case fails, after writing a table to $GITHUB_STEP_SUMMARY.
"""
import array
import asyncio
import inspect
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import redis.asyncio as redis

API = "https://discord.com/api/v10"
WAKE_PHRASE = "hey tester"
# Generous: the LLM is a shared API, and an image is a prompt rewrite plus a
# CPU generation (plus a vision check of it, against a real image service).
REPLY_TIMEOUT = 300
IMAGE_TIMEOUT = 420
# A workspace task: the container may start cold (and its image be pulled),
# then a brain run of a few model calls.
WORKSPACE_TIMEOUT = 420
# A whole Tier 3 workflow: plan (approved at once by `!workflow`), its steps and
# the reply. start_stack.sh caps it with WORKFLOW_TIMEOUT.
WORKFLOW_TIMEOUT = 1200
# `!workflow` starts one at once, so anything longer means it never started.
WORKFLOW_START_TIMEOUT = 60
READY_TIMEOUT = 600

LOG_DIR = Path(os.environ.get("E2E_LOG_DIR", Path(__file__).parent / "logs"))
METRICS_URL = os.environ.get("E2E_METRICS_URL", "http://127.0.0.1:9464/metrics")
SPEECH_URL = os.environ.get("E2E_SPEECH_URL", "http://127.0.0.1:8002").rstrip("/")
DASHBOARD_URL = os.environ.get("E2E_DASHBOARD_URL", "http://127.0.0.1:8010").rstrip("/")
# "e2e" is core's and the dashboard's WORKSPACE_INSTANCE in start_stack.sh.
SETTINGS_KEY = "dcb:settings:v1:e2e:global"
# Core's state for the dashboard: written every 10 s, gone after 30 s without.
STATUS_KEY = "dcb:admin:v1:e2e:core"
# restart_core.sh writes this line to core.log before it starts core again.
RESTART_MARKER = "=== core restarted with the dashboard off ==="
RESTART_SCRIPT = Path(__file__).parent / "restart_core.sh"


# What a card is, from its container's id (core/classes/card_kit.py KIND_IDS).
CARD_KINDS = {0x0DCB0001: "notice", 0x0DCB0002: "announce", 0x0DCB0003: "card"}


def redis_password() -> str | None:
    """The one start_stack.sh made for this run, which wins over whatever the
    caller's shell has for some other Redis."""
    try:
        return (Path(__file__).parent.parent / ".e2e" / "redis-password").read_text().strip()
    except FileNotFoundError:
        return os.environ.get("REDIS_PASSWORD") or None


def card_kind(message: dict) -> str:
    return next((CARD_KINDS[c["id"]] for c in message.get("components") or []
                 if c.get("id") in CARD_KINDS), "")


def card_label(message: dict) -> str:
    """A card's small first line ("🧵 Big job · finished"), without its "-# "."""
    return next((line.removeprefix("-# ") for line in card_text(message).splitlines()
                 if line.strip()), "")


def card_text(message: dict) -> str:
    """The text of a card (core/classes/card.py), which has no content or embeds."""
    lines = []

    def walk(items) -> None:
        for item in items:
            lines.append(item.get("content") or "")
            walk(item.get("components") or [])

    walk(message.get("components") or [])
    return "\n".join(lines)


def message_files(message: dict) -> list[dict]:
    """A message's files as {filename, content_type, size}: its attachments,
    and those inside a card, which Discord lists in no attachments (a File
    component has its name and size, a gallery picture its URL and width)."""
    found = [{"filename": a["filename"], "content_type": a.get("content_type", ""),
              "size": a.get("size", 0)} for a in message.get("attachments", [])]

    def walk(items) -> None:
        for item in items:
            file = item.get("file") or {}
            if item.get("type") == 13 and file.get("attachment_id"):
                found.append({"filename": item.get("name", ""),
                              "content_type": file.get("content_type", ""),
                              "size": item.get("size", 0)})
            for entry in item.get("items") or []:
                media = entry.get("media") or {}
                if media.get("attachment_id"):
                    found.append({"filename": urlsplit(media.get("url", "")).path.rsplit("/", 1)[-1],
                                  "content_type": media.get("content_type", ""),
                                  "size": media.get("width", 0)})  # a picture with pixels
            walk(item.get("components") or [])

    walk(message.get("components") or [])
    return found


class CheckFailed(Exception):
    pass


# --------------------------------------------------------------- Discord REST


class Discord:
    """The few REST calls the checks need, with 429 handling."""

    def __init__(self, session: aiohttp.ClientSession, token: str):
        self.session = session
        self.headers = {"Authorization": f"Bot {token}"}

    async def request(self, method: str, url: str, *, auth: bool = True, ok_404: bool = False, **kwargs):
        if not url.startswith("http"):
            url = API + url
        for _ in range(10):
            async with self.session.request(method, url, headers=self.headers if auth else None,
                                            **kwargs) as response:
                if response.status == 429:
                    body = await response.json()
                    await asyncio.sleep(float(body.get("retry_after", 1)) + 0.1)
                    continue
                if response.status == 404 and ok_404:
                    return None
                if response.status >= 400:
                    # Never echo the URL: a webhook URL is its own credential.
                    raise CheckFailed(f"Discord {method} returned {response.status}: "
                                      f"{(await response.text())[:300]}")
                if response.status == 204:
                    return None
                return await response.json()
        raise CheckFailed(f"Discord {method} still rate limited after 10 tries")


# -------------------------------------------------------------------- metrics


_SAMPLE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)')
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


async def read_metrics(session) -> list[tuple[str, dict, float]]:
    async with session.get(METRICS_URL) as response:
        text = await response.text()
    samples = []
    for line in text.splitlines():
        match = _SAMPLE.match(line)
        if match and not line.startswith("#"):
            name, labels, value = match.groups()
            samples.append((name, dict(_LABEL.findall(labels or "")), float(value)))
    return samples


async def metric(session, name: str, **labels) -> float:
    """The sum of every sample of `name` whose labels include `labels`."""
    return sum(value for sample, have, value in await read_metrics(session)
               if sample == name and all(have.get(k) == v for k, v in labels.items()))


async def wait_until(predicate, timeout: float, what: str, interval: float = 2.0):
    """Polls `predicate` (plain or async) until it returns something truthy."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return result
        await asyncio.sleep(interval)
    raise CheckFailed(f"timed out after {timeout:.0f}s waiting for {what}")


def core_log() -> str:
    try:
        return (LOG_DIR / "core.log").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


# ----------------------------------------------------------------------- run


class Run:
    def __init__(self, session, discord: Discord, webhook_url: str, voice_channel_id: str):
        self.session = session
        self.discord = discord
        self.webhook_url = webhook_url
        self.voice_channel_id = voice_channel_id
        self.results: list[tuple[str, bool, str]] = []
        self.bot_id = ""
        self.guild_id = ""
        self.channel_id = ""
        self.webhook_id = ""
        self.thread_id = ""
        self.last_trigger_id = ""
        self.redis = redis.Redis(host="127.0.0.1", password=redis_password(),
                                 decode_responses=True)

    async def setup(self) -> None:
        def logged_in() -> bool:
            log = core_log()
            if "Logged in as" in log:
                return True
            if "Traceback (most recent call last)" in log:  # e.g. a rejected token
                raise CheckFailed("core crashed before logging in:\n" + log[-1500:])
            return False
        await wait_until(logged_in, READY_TIMEOUT, "core to log in to Discord")
        me = await self.discord.request("GET", "/users/@me")
        self.bot_id = me["id"]
        hook = await self.discord.request("GET", self.webhook_url, auth=False)
        self.webhook_id, self.guild_id, self.channel_id = hook["id"], hook["guild_id"], hook["channel_id"]
        # A fixed wake phrase, so the voice case does not depend on the
        # test bot's display name.
        await self.redis.set(f"dcb:{self.guild_id}:voice_wake_word", WAKE_PHRASE)
        name = os.environ.get("E2E_RUN_NAME") or time.strftime("%Y%m%d-%H%M%S")
        thread = await self.discord.request("POST", f"/channels/{self.channel_id}/threads", json={
            "name": f"e2e {name}"[:100], "type": 11, "auto_archive_duration": 60})
        self.thread_id = thread["id"]
        print(f"Bot {self.bot_id}; testing in thread {self.thread_id}")

    async def teardown(self) -> None:
        if self.thread_id:
            try:
                await self.discord.request("PATCH", f"/channels/{self.thread_id}", json={"archived": True})
            except CheckFailed as e:
                print(f"Could not archive the thread: {e}")
        await self.redis.aclose()

    async def post(self, content: str) -> dict:
        return await self.discord.request(
            "POST", self.webhook_url, auth=False,
            params={"wait": "true", "thread_id": self.thread_id},
            json={"content": content, "username": "e2e"})

    async def ask(self, content: str, timeout: float = REPLY_TIMEOUT) -> list[dict]:
        """Mention the bot, wait until it has handled the message, and return
        its messages that came after the trigger (oldest first)."""
        # reply_latency is observed once per handled message whatever the
        # outcome ("replied", "llm_error", "exception"), unlike
        # messages_processed, which a raised handler never reaches.
        async def outcomes() -> dict:
            return {have.get("outcome"): value for name, have, value in await read_metrics(self.session)
                    if name == "discord_bot_reply_latency_seconds_count"
                    and have.get("guild_id") == self.guild_id}
        before = await outcomes()
        trigger = await self.post(f"<@{self.bot_id}> {content}")
        self.last_trigger_id = trigger["id"]

        async def handled():
            now = await outcomes()
            return {k: v - before.get(k, 0) for k, v in now.items() if v > before.get(k, 0)}
        changed = await wait_until(handled, timeout, "the bot to handle the message")
        if "replied" not in changed:
            raise CheckFailed(f"the reply failed (outcome: {', '.join(changed)}; see core.log)")
        message = await self.discord.request("GET", f"/channels/{self.thread_id}/messages/{trigger['id']}")
        if any(r["emoji"].get("name") == "❌" for r in message.get("reactions", [])):
            raise CheckFailed("the bot marked the message ❌ (the reply failed; see core.log)")
        messages = await self.discord.request(
            "GET", f"/channels/{self.thread_id}/messages", params={"after": trigger["id"], "limit": 50})
        mine = [m for m in messages if m["author"]["id"] == self.bot_id]
        mine.sort(key=lambda m: int(m["id"]))
        if not mine:
            raise CheckFailed("the bot handled the message but posted nothing")
        return mine

    async def messages_after(self, message_id: str) -> list[dict]:
        """Every message after an id, oldest first: a workflow can post more
        than one page of them."""
        found = []
        while True:
            page = await self.discord.request(
                "GET", f"/channels/{self.thread_id}/messages",
                params={"after": message_id, "limit": 100})
            found.extend(page)
            if len(page) < 100:
                return sorted(found, key=lambda m: int(m["id"]))
            message_id = max(page, key=lambda m: int(m["id"]))["id"]

    async def case(self, name: str, check) -> None:
        started = time.monotonic()
        try:
            detail = await check() or ""
            self.results.append((name, True, detail))
            print(f"PASS {name} ({time.monotonic() - started:.0f}s) {detail}")
        except Exception as e:  # one broken case must not hide the others
            self.results.append((name, False, str(e)))
            print(f"FAIL {name} ({time.monotonic() - started:.0f}s) {e}")

    # -- cases ----------------------------------------------------------------

    async def chat(self):
        messages = await self.ask("This is an automated test. Reply with one short friendly sentence.")
        text = " ".join(m["content"] for m in messages).strip()
        if not text:
            raise CheckFailed("the reply has no text")
        return _quote(text)

    async def chat_after_restart(self):
        # The picture is in the thread by now, and the E2E LLM may be a
        # text-only model: start the history after it.
        await self.post("!reset_history")
        return await self.chat()

    async def memory(self):
        await self.ask("Please remember this about me for later: my favourite colour is teal.")
        stored = await self.redis.get(f"guild:{self.guild_id}:user:{self.webhook_id}")
        facts = json.loads(stored) if stored else []
        if not any("teal" in str(fact).lower() for fact in facts):
            raise CheckFailed(f"no stored memory mentions teal (stored: {facts})")
        return f"stored: {facts}"

    async def recall(self):
        """The saved memory is in the persona's prompt now, so asking about it
        needs no brain call."""
        # Hide the "remember ... teal" message from the history first, so the
        # answer can only come from the saved-memories block.
        await self.post("!reset_history")
        calls = lambda: metric(self.session, "discord_bot_brain_calls_total")
        before = await calls()
        messages = await self.ask("What is my favourite colour? Answer in one short sentence.")
        text = " ".join(m["content"] for m in messages)
        if "teal" not in text.lower():
            raise CheckFailed(f"the reply does not mention teal: {_quote(text)}")
        if await calls() > before:
            raise CheckFailed("the bot asked the brain to recall a saved memory")
        return _quote(text)

    async def image(self):
        messages = await self.ask("Generate an image of a red apple on a wooden table.", IMAGE_TIMEOUT)
        for message in messages:
            for file in message_files(message):
                if (file["filename"] == "generated-image.png"
                        and file["content_type"].startswith("image/png") and file["size"] > 0):
                    return "generated-image.png in its card"
        raise CheckFailed("no generated-image.png attachment in the reply")

    async def poll(self):
        messages = await self.ask("Create a poll asking 'Tea or coffee?' with the answers Tea and Coffee.")
        polls = [m["poll"] for m in messages if m.get("poll")]
        if not polls:
            raise CheckFailed("the bot posted no poll")
        answers = [a["poll_media"].get("text", "") for a in polls[0].get("answers", [])]
        if len(answers) < 2:
            raise CheckFailed(f"the poll has fewer than two answers: {answers}")
        return f"{polls[0]['question'].get('text', '')!r} {answers}"

    async def workspace(self):
        """A code task through the brain, in the server workspace: the file
        must come back in the channel."""
        calls = lambda: metric(self.session, "discord_bot_brain_calls_total")
        before = await calls()
        messages = await self.ask(
            "Write a CSV file named squares.csv with the numbers 1 to 5 and their "
            "squares, and send me the file.", WORKSPACE_TIMEOUT)
        if await calls() <= before:
            raise CheckFailed("the brain was never asked (no ask_brain call)")
        for message in messages:
            for file in message_files(message):
                if file["filename"].endswith(".csv") and file["size"] > 0:
                    return f"{file['filename']}, {file['size']} bytes"
        raise CheckFailed("no .csv attachment in the reply")

    async def workflow(self):
        """A Tier 3 workflow, by structure only: `!workflow` starts it (the
        brain's own hand-off is the model's choice, so a check through it
        fails at random), the plan is posted already approved (a webhook
        cannot press Approve, and an unanswered plan is cancelled), and the
        end and the persona's reply are posted."""
        ended = lambda: metric(self.session, "discord_bot_workflows_total")
        running = lambda: metric(self.session, "discord_bot_workflows_running")
        before = await ended()
        trigger = await self.post(
            "!workflow Research the diameters of Jupiter's four largest moons from two sources "
            "each, then write a moons.md report with a table.")
        self.last_trigger_id = trigger["id"]

        async def _started():
            return await running() > 0 or await ended() > before
        await wait_until(_started, WORKFLOW_START_TIMEOUT, "the workflow to start")
        await wait_until(lambda: _gt(ended(), before), WORKFLOW_TIMEOUT, "the workflow to end")
        # `after` is exclusive.
        posted = await self.messages_after(self.last_trigger_id)
        mine = [m for m in posted if m["author"]["id"] == self.bot_id]
        labels = [card_label(m) for m in mine if card_kind(m)]
        if not any(card_kind(m) == "card" and card_label(m).startswith("🧵 Plan") for m in mine):
            raise CheckFailed(f"no plan card was posted (cards: {labels})")
        closing = [m for m in mine
                   if card_kind(m) == "notice" and card_label(m).startswith("🧵 Big job")]
        if not closing:
            raise CheckFailed(f"no closing card was posted (cards: {labels})")

        async def _reply():
            later = [m for m in await self.messages_after(closing[-1]["id"])
                     if m["author"]["id"] == self.bot_id and m["content"]]
            return later[-1]["content"] if later else ""
        reply = await wait_until(_reply, REPLY_TIMEOUT, "the reply after the closing card")
        return f"{card_label(closing[-1])}; reply: {_quote(reply, 80)}"

    async def slash_commands(self):
        # From this run's log, not GET /applications/.../commands: the
        # registered set outlives the process, so an earlier run's sync
        # would hide this one failing.
        synced = await wait_until(
            lambda: set(re.findall(r"Command '([^']+)' synced", after_restart() or core_log())),
            120, "the slash commands to sync")
        expected = {"help", "whats_new", "system", "generate_image", "workspace", "task"}
        if not after_restart():
            expected.add("features")  # only with the dashboard on
        if self.voice_channel_id:
            expected.add("voice")
        missing = expected - synced
        if missing:
            raise CheckFailed(f"not synced: {sorted(missing)} (synced: {sorted(synced)})")
        if "features" in synced - expected:
            raise CheckFailed("/features was synced with the dashboard off")
        return f"{len(synced)} synced"

    async def speech_roundtrip(self):
        """The speech service on its own: say a sentence, hear it back."""
        async with self.session.post(f"{SPEECH_URL}/speak", json={
                "text": "The quick brown fox jumps over the lazy dog."}) as response:
            if response.status != 200:
                raise CheckFailed(f"/speak returned {response.status}")
            stereo = array.array("h", await response.read())
        # /speak answers 48 kHz stereo; /transcribe takes 48 kHz mono.
        mono = array.array("h", ((stereo[i] + stereo[i + 1]) // 2 for i in range(0, len(stereo) - 1, 2)))
        async with self.session.post(f"{SPEECH_URL}/transcribe", data=mono.tobytes()) as response:
            if response.status != 200:
                raise CheckFailed(f"/transcribe returned {response.status}")
            text = (await response.json()).get("text", "")
        if not {"fox", "dog"} & set(re.findall(r"[a-z]+", text.lower())):
            raise CheckFailed(f"transcript does not match what was said: {text!r}")
        return _quote(text)

    async def voice(self):
        """Join, greet, answer one spoken request, leave -- driven from text
        by VOICE_DEV_INJECT (`!voice_join` / `!voice_say`), so no one has to
        speak. After the chat checks: while the bot is in a call it does not
        answer text."""
        tts = lambda: metric(self.session, "discord_bot_voice_speech_seconds_count", kind="tts")
        active = lambda: metric(self.session, "discord_bot_voice_sessions_active")
        state = lambda: self.discord.request(
            "GET", f"/guilds/{self.guild_id}/voice-states/{self.bot_id}", ok_404=True)
        spoken = await tts()

        await self.post(f"!voice_join {self.voice_channel_id}")
        await wait_until(lambda: _gt(active(), 0), 60, "the call to start")
        await wait_until(lambda: _in_channel(state(), self.voice_channel_id), 60,
                         "Discord to show the bot in the voice channel")
        # The greeting is two lines: the model's hello and the wake hint.
        await wait_until(lambda: _gt(tts(), spoken + 1), 180, "the greeting to be spoken")

        answered = await metric(self.session, "discord_bot_voice_turns_total", outcome="answered")
        spoken = await tts()
        await self.post(f"!voice_say {WAKE_PHRASE}, what is two plus two?")
        await wait_until(lambda: _gt(metric(self.session, "discord_bot_voice_turns_total",
                                            outcome="answered"), answered),
                         REPLY_TIMEOUT, "the spoken request to be answered")
        await wait_until(lambda: _gt(tts(), spoken), 60, "the answer to be spoken")

        await self.post(f"!voice_say {WAKE_PHRASE}, leave")
        await wait_until(lambda: _eq(active(), 0), 60, "the call to end")
        await wait_until(lambda: _not_in_voice(state()), 60, "Discord to show the bot has left")
        if "Voice: speech failed" in core_log():
            raise CheckFailed("core logged 'Voice: speech failed'")
        return f"{await tts():.0f} sentences spoken"

    async def dashboard_health(self):
        async with self.session.get(f"{DASHBOARD_URL}/healthz") as response:
            if response.status != 200:
                raise CheckFailed(f"/healthz returned {response.status}")
        return ""

    async def dashboard_signed_out(self):
        async with self.session.get(f"{DASHBOARD_URL}/settings", allow_redirects=False) as response:
            target = response.headers.get("Location", "")
            if response.status != 303 or not target.startswith("/login"):
                raise CheckFailed(f"signed out, /settings answered {response.status} {target!r}")
        return f"redirects to {target}"

    async def stored_settings(self):
        """Core runs with the dashboard on: its settings are in Redis and it
        reports its state there. Without this check, a core started with the
        dashboard off would pass most of the others."""
        stored = await self.redis.hlen(SETTINGS_KEY)
        if not stored:
            raise CheckFailed("core stored no settings in Redis")
        await wait_until(lambda: self.redis.exists(STATUS_KEY), 30, "core to report its state")
        return f"{stored} stored"

    async def restart_without_dashboard(self):
        """Every check before this ran with the dashboard on. The checks after
        it run with it off, which is how a bot runs unless the chart switches
        it on."""
        process = await asyncio.create_subprocess_exec(
            "bash", str(RESTART_SCRIPT), stdin=asyncio.subprocess.DEVNULL)
        try:
            code = await asyncio.wait_for(process.wait(), 240)
        except asyncio.TimeoutError:
            process.kill()
            raise CheckFailed("restart_core.sh did not finish in 240 s")
        if code:
            raise CheckFailed(f"restart_core.sh exited {code}")

        def logged_in() -> bool:
            log = after_restart()
            if "Logged in as" in log:
                return True
            if "Traceback (most recent call last)" in log:
                raise CheckFailed("core crashed after the restart:\n" + log[-1500:])
            return False
        await wait_until(logged_in, READY_TIMEOUT, "core to log in again")
        await wait_until(lambda: _eq(self.redis.exists(STATUS_KEY), 0), 60,
                         "core to stop reporting to the dashboard")
        return "core runs without DASHBOARD_ENABLED"

    async def dashboard_save(self):
        """Sign in with the dev login, save a setting through the page and see
        core load it. After the checks that need one reply per message: it
        turns double replies on (until core restarts with the dashboard off)."""
        name = "DOUBLE_REPLY_CHANCE"
        async with self.session.get(f"{DASHBOARD_URL}/login", allow_redirects=False) as response:
            morsel = response.cookies.get("dcb_session")
            if response.status != 303 or morsel is None:
                raise CheckFailed(f"the dev login answered {response.status} with no session")
        # Sent by hand: aiohttp's cookie jar keeps none from an IP address.
        headers = {"Cookie": f"dcb_session={morsel.value}"}
        async with self.session.get(f"{DASHBOARD_URL}/settings", headers=headers,
                                    allow_redirects=False) as response:
            page = await response.text()
            found = re.search(r'name="csrf" value="([^"]+)"', page)
            if response.status != 200 or not found:
                raise CheckFailed(f"the settings page answered {response.status} without a CSRF token")
        current = await self.redis.hget(SETTINGS_KEY, name)
        value = "0.12" if current == "0.11" else "0.11"
        form = {"value": value, "had_value": "0" if current is None else "1",
                "expected": current or "", "csrf": found[1]}
        headers.update({"Origin": DASHBOARD_URL, "X-CSRF-Token": found[1]})
        logged = len(core_log())
        async with self.session.post(f"{DASHBOARD_URL}/settings/{name}", data=form, headers=headers,
                                     allow_redirects=False) as response:
            if response.status not in (200, 303):
                raise CheckFailed(f"the save answered {response.status}")
        stored = await self.redis.hget(SETTINGS_KEY, name)
        if stored != value:
            raise CheckFailed(f"Redis holds {stored!r} after saving {value!r}")
        await wait_until(lambda: re.search(rf"Settings changed: .*{name}", core_log()[logged:]),
                         20, "core to load the saved setting", interval=1.0)
        return f"{name} {current!r} -> {value!r}"

    async def clean_log(self):
        return _no_traceback(core_log().split(RESTART_MARKER)[0])

    async def clean_log_after_restart(self):
        """From the restart on: what core logs while it shuts down for the
        restart is in neither check, since a task cancelled there may log one."""
        if RESTART_MARKER not in core_log():
            raise CheckFailed("core was not restarted, so there is no log to check")
        return _no_traceback(after_restart())


def after_restart() -> str:
    """core.log from the restart on; empty before it."""
    parts = core_log().split(RESTART_MARKER)
    return parts[-1] if len(parts) > 1 else ""


def _no_traceback(log: str) -> str:
    if "Traceback (most recent call last)" in log:
        start = log.index("Traceback (most recent call last)")
        raise CheckFailed("core.log has a traceback:\n" + log[max(0, start - 300):start + 1200])
    return ""


async def _gt(value, than) -> bool:
    return (await value) > than


async def _eq(value, to) -> bool:
    return (await value) == to


async def _in_channel(state, channel_id) -> bool:
    state = await state
    return bool(state) and state.get("channel_id") == channel_id


async def _not_in_voice(state) -> bool:
    state = await state
    return not state or not state.get("channel_id")


def _quote(text: str, limit: int = 120) -> str:
    text = " ".join(text.split())
    return repr(text if len(text) <= limit else text[:limit] + "...")


def write_summary(results) -> None:
    lines = ["## End-to-end checks", "", "| Check | Result | Detail |", "|---|---|---|"]
    for name, ok, detail in results:
        cell = detail.replace("|", "\\|").replace("\n", " ")[:300]
        lines.append(f"| {name} | {'✅' if ok else '❌'} | {cell} |")
    lines += ["", "Logs are attached to the run as the `e2e-logs` artifact."]
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


async def main() -> int:
    token = os.environ.get("E2E_DISCORD_TOKEN", "")
    webhook_url = os.environ.get("E2E_WEBHOOK_URL", "")
    voice_channel_id = os.environ.get("E2E_VOICE_CHANNEL_ID", "").strip()
    if not token or not webhook_url:
        print("E2E_DISCORD_TOKEN and E2E_WEBHOOK_URL are required", file=sys.stderr)
        return 1
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        run = Run(session, Discord(session, token), webhook_url, voice_channel_id)
        try:
            await run.setup()
        except Exception as e:
            run.results.append(("setup", False, str(e)))
            print(f"FAIL setup: {e}")
        else:
            await run.case("speech service", run.speech_roundtrip)
            await run.case("dashboard up", run.dashboard_health)
            await run.case("dashboard signed out", run.dashboard_signed_out)
            await run.case("stored settings", run.stored_settings)
            await run.case("slash commands", run.slash_commands)
            await run.case("chat reply", run.chat)
            await run.case("memory tool", run.memory)
            await run.case("memory recall", run.recall)
            # The poll before the image: once the picture is in the thread,
            # every later reply sends it to the LLM as part of the history,
            # and the E2E LLM may be a text-only model. (Voice turns use no
            # channel history.)
            await run.case("poll", run.poll)
            await run.case("workspace task", run.workspace)
            await run.case("workflow", run.workflow)
            await run.case("image", run.image)
            if voice_channel_id:
                await run.case("voice call", run.voice)
            await run.case("dashboard setting", run.dashboard_save)
            await run.case("no tracebacks", run.clean_log)
            # Everything above ran with the dashboard on. From here it is off.
            await run.case("restart with the dashboard off", run.restart_without_dashboard)
            await run.case("slash commands, dashboard off", run.slash_commands)
            await run.case("chat reply, dashboard off", run.chat_after_restart)
            await run.case("no tracebacks after the restart", run.clean_log_after_restart)
        finally:
            await run.teardown()
    write_summary(run.results)
    return 0 if all(ok for _, ok, _ in run.results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
