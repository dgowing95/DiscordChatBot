"""Message queue sizing, worker count, per-channel locks and the in-flight
task registry (used by main.py / message_handler.py).

Pure module (stdlib only), following the response_filter.py / metrics.py
pattern: main.py wires these into the discord client and the queue workers,
but the sizing/locking/registry logic lives here so it can be unit tested
without the discord/agents SDKs.

Concurrency model (see process_messages() / on_message() in main.py and
MessageHandler.handle_message() in message_handler.py):
  - N worker tasks (queue_workers(), QUEUE_WORKERS env, default 2) share one
    bounded asyncio.Queue (queue_max_size(), QUEUE_MAX_SIZE env, default 10).
    A message stuck in a slow tool (the brain / image generation) therefore
    pins only ONE worker; the others keep handling other channels.
  - one asyncio.Lock per channel id (get_channel_lock) guards only the two
    FAST phases of a handle: prompt building (build_messages) and the
    chunked send. This keeps same-channel chunk sends from interleaving and
    keeps every channel.history() snapshot free of half-sent replies, while
    the slow middle phase (LLM run + tool calls) runs UNLOCKED — so a free
    worker can answer a second message in the same channel while the first
    is stuck in a 10-minute brain call. The lock is never held across an LLM
    or tool await, so no deadlock is possible.
  - the in-flight task registry (register_task_run / in_flight_hint) lets a
    newer message's prompt know that an older one is still being processed:
    MessageHandler appends the hint line to the prompt it builds. Slow tools
    register via ToolMetricsHooks in text_llm_handler.py.
  - when the queue is full, on_message() DROPS the message (counted in
    metrics; a mention gets a short "busy" reply) — the queue stays bounded
    so stale messages are never answered against stale history while a slow
    tool holds the bot up.
"""

import asyncio
import time

from classes import runtime_settings

DEFAULT_QUEUE_WORKERS = 2
DEFAULT_QUEUE_MAX_SIZE = 10

# The tools that can pin a worker for a long time. Since v3 the persona has
# one tool, ask_brain, and every slow tool (the workspace, images) runs inside
# it, so it is the one tracked. Names must match the FunctionTool names. The
# registry is generic (register/unregister work for any label); this set only
# drives which tools the metrics hooks track automatically.
SLOW_TOOL_NAMES = frozenset({"ask_brain"})

# Human-facing labels for the hint (emoji + short name).
TOOL_DISPLAY = {
    "ask_brain": "🧠 brain",
}

# Most brain calls are one quick tool (a search, a memory save). A hint for
# those would only be noise, so a run shows as running once it is this old.
HINT_AFTER_SECONDS = 10.0

# Source text (the tool's argument: brain request / image prompt) kept per
# in-flight run and shown in the hint, truncated.
MAX_SOURCE_CHARS = 120

# Only RUNNING calls are listed, never finished ones. Finished entries
# (kept 5 minutes until v3) date from v2's code runs that posted into a
# thread, outside the channel history. Since v3 the brain's files and the
# persona's reply land in the channel within seconds, so the history shows
# what finished; and a finished entry, which cannot say whether the call
# worked, made the persona claim work was done that it never asked for, or
# that had failed ("Done! I've set a reminder" after a failed call; live on
# the dev stack, 2026-11-03).


def _env_positive_int(name: str, default: int, env=None) -> int:
    """Setting `name` as an int >= 1; `default` when unset/empty/invalid."""
    env = runtime_settings.env() if env is None else env
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def queue_workers(env=None) -> int:
    """Queue worker tasks to run (QUEUE_WORKERS, default 2, min 1).

    Each worker handles one message at a time, so a message stuck in a slow
    tool (the brain / image generation) no longer blocks messages from other
    channels. Same-channel chunk sends stay ordered via get_channel_lock().
    """
    env = runtime_settings.env() if env is None else env
    return _env_positive_int("QUEUE_WORKERS", DEFAULT_QUEUE_WORKERS, env)


def queue_max_size(env=None) -> int:
    """Max messages waiting on the bounded queue (QUEUE_MAX_SIZE, default 10,
    min 1). Once full, on_message() drops new messages instead of letting
    the queue grow unbounded."""
    env = runtime_settings.env() if env is None else env
    return _env_positive_int("QUEUE_MAX_SIZE", DEFAULT_QUEUE_MAX_SIZE, env)


def make_message_queue() -> asyncio.Queue:
    """The bounded message queue shared by all worker tasks."""
    return asyncio.Queue(maxsize=queue_max_size())


# ---------------------------------------------------------------------------
# Enqueue timestamps (queue-wait and receipt-to-reply metrics)
# ---------------------------------------------------------------------------
#
# Kept beside the queue rather than in it so the queue still carries plain
# discord.Message objects. Entries are popped when a worker picks the message
# up; the cap only matters if something enqueues without ever dequeuing.
MAX_ENQUEUED_TRACKED = 1024
_enqueued_at: dict[int, float] = {}


def mark_enqueued(message_id: int, now: float | None = None) -> None:
    """Record when `message_id` went onto the queue."""
    _enqueued_at[message_id] = time.monotonic() if now is None else now
    while len(_enqueued_at) > MAX_ENQUEUED_TRACKED:
        # dicts keep insertion order: drop the oldest
        del _enqueued_at[next(iter(_enqueued_at))]


def pop_enqueued(message_id: int) -> float | None:
    """The enqueue time of `message_id` (monotonic), or None if unknown."""
    return _enqueued_at.pop(message_id, None)


# Replies the bot was not asked for (the random reply chance let them in,
# no mention): MessageHandler pops the flag, and the persona then only talks,
# with no brain (TextLLMHandler).
_unprompted: dict[int, None] = {}


def mark_unprompted(message_id: int) -> None:
    """Record that `message_id` was let in by the reply chance."""
    _unprompted[message_id] = None
    while len(_unprompted) > MAX_ENQUEUED_TRACKED:
        del _unprompted[next(iter(_unprompted))]


def pop_unprompted(message_id: int) -> bool:
    """Whether `message_id` was an unprompted reply (and forget it)."""
    if message_id in _unprompted:
        del _unprompted[message_id]
        return True
    return False


# ---------------------------------------------------------------------------
# Elastic worker pool (D9)
# ---------------------------------------------------------------------------
#
# A brain call can hold its queue worker for minutes. So that chat keeps
# QUEUE_WORKERS free workers meanwhile, each brain call running on a queue
# worker (chat replies and automatic runs; not voice turns, which have their
# own task) starts a spare: target = QUEUE_WORKERS + brain calls on workers,
# at most BRAIN_MAX_CONCURRENT of them (the brain's slots). Nothing is ever
# cancelled: when the pool is above target, the next worker to come back for
# an item exits instead. main.py owns the tasks; this owns the counts. No
# function here awaits, so each check-and-update is atomic.
_pool = {"workers": 0, "brain_calls": 0}
_spawner = None


def set_spawner(spawn) -> None:
    """The callable that starts one more worker task (main.py); it calls
    worker_started() itself."""
    global _spawner
    _spawner = spawn


def pool_workers() -> int:
    return _pool["workers"]


def target_workers() -> int:
    return queue_workers() + _pool["brain_calls"]


def worker_started() -> None:
    """Count a worker in. Called by whoever creates the task, as it is
    created, not from inside it: two brain calls starting back to back must
    both see the first one's spare, or both would start one."""
    _pool["workers"] += 1


def worker_stopped() -> None:
    _pool["workers"] = max(0, _pool["workers"] - 1)


def claim_exit() -> bool:
    """Called by a worker before it takes the next item: True (and the
    worker is counted out) when the pool is above target."""
    if _pool["workers"] > target_workers():
        _pool["workers"] -= 1
        return True
    return False


def brain_call_started() -> bool:
    """A brain call took a slot on a queue worker. Starts a spare when the
    pool is short; returns whether it did."""
    _pool["brain_calls"] += 1
    if _spawner is not None and _pool["workers"] < target_workers():
        _spawner()
        return True
    return False


def brain_call_finished() -> None:
    _pool["brain_calls"] = max(0, _pool["brain_calls"] - 1)


def reset_pool() -> None:
    """Forget the counts and the spawner (tests)."""
    global _spawner
    _pool.update(workers=0, brain_calls=0)
    _spawner = None


# One lock per channel id. Creating a lock needs no guard: the event loop is
# single-threaded and there is no await between the get and the set.
_channel_locks: dict[int, asyncio.Lock] = {}


def get_channel_lock(channel_id: int) -> asyncio.Lock:
    """The lock for one channel; the same id always gets the same lock.

    SCOPED lock (see module docstring): held only for the two fast phases
    of a handle (build_messages and the chunked send), never across the
    LLM run or tool calls. That serializes chunk sends (no interleaved
    replies, gentle on Discord rate limits) and keeps history snapshots
    consistent, while other workers can still answer the same channel while
    the LLM is busy on another message.
    """
    lock = _channel_locks.get(channel_id)
    if lock is None:
        lock = asyncio.Lock()
        _channel_locks[channel_id] = lock
    return lock


# ---------------------------------------------------------------------------
# In-flight task registry (long tools running in a channel)
# ---------------------------------------------------------------------------
#
# Because the LLM/tool phase of a handle is not channel-locked, a newer
# message in the same channel can build its prompt while an older message's
# slow tool is still running. The registry tracks those runs so the newer
# prompt can say "a previous request is still being processed (which tool,
# how long, what it was)", and follow-ups seconds after a finish know the
# result was already posted. All mutations happen on the single event loop
# with no await between read and write, so no lock of their own is needed.

# channel_id -> {run_key: {"label", "source", "started"}}
_in_flight: dict[int, dict[str, dict]] = {}
# channel_id -> [run_key, ...] in registration order (stable hint order)
_in_flight_order: dict[int, list[str]] = {}


def _truncate(text: str, limit: int = MAX_SOURCE_CHARS) -> str:
    text = (text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _format_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def register_task_run(
    channel_id: int,
    label: str,
    source: str,
    run_key: str | None = None,
    started: float | None = None,
) -> bool:
    """Record one long tool run as in-flight in `channel_id`.

    `source` is the tool's argument (brain request text / image prompt),
    truncated to MAX_SOURCE_CHARS for prompt use. `run_key` (the SDK's
    tool_call_id) distinguishes concurrent runs of the same tool; without
    one, the truncated source is the key, so a duplicate register of the
    same run is a no-op. Returns True when a NEW entry was recorded
    (False: that run is already tracked).
    """
    key = run_key or _truncate(source) or "task"
    runs = _in_flight.get(channel_id)
    if runs is None:
        runs = {}
        _in_flight[channel_id] = runs
        _in_flight_order[channel_id] = []
    if key in runs:
        return False
    runs[key] = {
        "label": label,
        "source": _truncate(source),
        "started": started if started is not None else time.monotonic(),
    }
    _in_flight_order[channel_id].append(key)
    return True


def unregister_task_run(channel_id: int, run_key: str | None = None) -> bool:
    """Remove an in-flight run from `channel_id`.

    `run_key` must match the one used in register_task_run (the hooks pass
    the same key to both). If no key is given, or the key is unknown, this
    is a no-op rather than a guess — removing the wrong run would clear
    someone else's hint. Returns True when an entry was removed.
    """
    runs = _in_flight.get(channel_id)
    if not runs or run_key is None or run_key not in runs:
        return False
    runs.pop(run_key)
    order = _in_flight_order.get(channel_id, [])
    if run_key in order:
        order.remove(run_key)
    if not runs:
        del _in_flight[channel_id]
        _in_flight_order.pop(channel_id, None)
    return True


def in_flight_hint(channel_id: int, now: float | None = None) -> str:
    """Prompt hint for a message being built in `channel_id`, or "".

    Lists tools still running, with how long they've been running and
    the request they were given (truncated). Finished runs are never listed
    (why: the comment after MAX_SOURCE_CHARS). Called from
    MessageHandler.build_messages(); it only READS the registry, so it is
    safe to call either inside or outside the per-channel lock.
    """
    now = time.monotonic() if now is None else now
    running: list[str] = []
    runs = _in_flight.get(channel_id)
    if runs:
        for key in _in_flight_order.get(channel_id, []):
            entry = runs.get(key)
            if entry is None or now - entry["started"] < HINT_AFTER_SECONDS:
                continue
            if not entry["source"]:
                continue  # nothing to say WHICH request: it would read as this one
            running.append(
                f"- {entry['label']} running for {_format_elapsed(now - entry['started'])}"
                f" — {entry['source']}"
            )
    if not running:
        return ""

    # Always opens with "Note:" — it is injected as a user-role turn (the
    # chat template rejects a late system message), so it has to announce
    # itself as a status note rather than something the user said.
    parts = ["Note: this is an automatic status note about this channel, not"
             " a message from the user.",
             "Earlier request(s) still being processed right now:"]
    parts.extend(running)
    return "\n".join(parts)
