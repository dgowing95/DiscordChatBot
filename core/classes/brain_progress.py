"""What a run is doing, as it goes: the brain's card, and the hooks that feed it.

The brain's card ("🧠 Working on it") is ONE LINE in the channel, closed until
someone opens it (card_kit.Rows): what it is doing now, and how many steps it
has taken. Inside: the request, then every step (a search, a page, a command
with its output), and once it is over, what came of it. Nothing a tool does on
the way posts a card of its own, except what the person asked for or has to
act on: a picture, a file, a poll, an event, a memory, a question.

It is posted at the first step worth opening a card for (OPENING_KINDS): a call
that only makes a poll shows only the poll.

How it hooks in:
  The OpenAI Agents SDK fires on_tool_start / on_tool_end for every
  function-tool call, the Shell capability's exec_command and write_stdin
  included (they are FunctionTools underneath). StepHooks writes them into a
  WorkLog (classes/work_log.py): the start carries the arguments (the
  command), the end the result (its output, formatted by the SDK). The Docker
  workspace runs with a PTY, so long commands are polled with write_stdin,
  each poll returning fresh output. The LOOKUPS (a search, a page, messages, a
  skill) say themselves what they found, through card.step_notice: the run
  context's card.STEPS is this object.
  A workflow helper uses StepHooks too, on its own row of the workflow's board
  (classes/workflow_board.py).

The words on the card's line: a side call (classes/brain_status.py) writes
them from the newest tool calls, at most every STATUS_INTERVAL_SECONDS. Until
the first one answers (or when it fails) they are tool_cards.helper_line's.

Discord takes 5 edits a minute per channel, so after the first post the card
is edited in the background at most every EDIT_INTERVAL_SECONDS
(card.Editor), plus once when the call ends. Every network failure is
swallowed: progress must never break the run.

What the bot reads back of it later (card.texts_of): while it works only the
request, since a card that reads differently after every step would break the
LLM server's cached prompt; then how it went, the request and the result.
"""
import asyncio
import json
import logging
import re
import time

from agents import RunHooks

from classes import card, card_kit as K, tool_cards, work_log
from classes.brain_status import plain_words
from classes.card_kit import CardSpec, Divider, FileRef, Text
from classes.tool_cards import BRAIN_DONE, BRAIN_NOT_FINISHED, BRAIN_STOPPED, BRAIN_WORKING
from classes.work_log import LOG_NAME, WorkLog

logger = logging.getLogger(__name__)

EDIT_INTERVAL_SECONDS = 15.0    # Discord allows 5 edits/minute per channel
STATUS_INTERVAL_SECONDS = 30.0  # between status lines
STATUS_STEPS = 3                # newest tool calls the status line is written from
STATUS_CHARS = 80               # of it on the card (a row's label is 100)
REQUEST_CHARS = 700             # of the request in the card: the log has it all
RESULT_CHARS = 900
MARGIN = 60                     # for the notes between the parts

_EXIT_RE = re.compile(r"Process exited with code (-?\d+)")
_RUNNING_RE = re.compile(r"Process running with session ID (\d+)")
_OUTPUT_HEADER = "Output:"
# How the SDK answers a write_stdin it could not do, with an exit code of 1
# that is not the command's (agents/sandbox/capabilities/tools/shell_tool.py).
STDIN_ERRORS = ("write_stdin failed", "stdin is not available", "Tool call rejected")


def parse_exec_result(result) -> dict:
    """Parse one exec_command / write_stdin result from the SDK into
    {'output': str, 'exit_code': int | None, 'process_id': int | None}.

    The SDK formats results as:
        Chunk ID: …
        Wall time: …
        Process exited with code N     (or: Process running with session ID N)
        [Original token count: N]
        Output:
        <stdout/stderr>
    Anything that does not match is returned verbatim as 'output'.
    """
    text = result if isinstance(result, str) else str(result)
    exit_code = None
    process_id = None
    m = _EXIT_RE.search(text)
    if m:
        exit_code = int(m.group(1))
    m = _RUNNING_RE.search(text)
    if m:
        process_id = int(m.group(1))
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if line == _OUTPUT_HEADER:
            text = "\n".join(lines[i + 1:])
            break
    return {"output": text.strip("\n"), "exit_code": exit_code, "process_id": process_id}


def _tool_args(context) -> dict:
    """The raw JSON tool_arguments of a ToolContext, as a dict ({} on
    anything unexpected — the hooks must never raise)."""
    raw = getattr(context, "tool_arguments", None)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# Tools that list themselves as a step, with what they found (card.step_notice).
LOOKUPS = frozenset({"web_search", "fetch_url", "search_messages", "read_messages_around",
                     "save_messages_to_file", "use_skill"})
# Tools that are no step: the run's own end, and a poll of a command.
SILENT = frozenset({"report", "write_stdin", "start_workflow", "submit_verdict"})
_LOOKUP_KINDS = {"🔎": work_log.SEARCH, "🌐": work_log.PAGE, "📖": work_log.SKILL}
OPENING_KINDS = frozenset({work_log.SEARCH, work_log.PAGE, work_log.MESSAGES, work_log.COMMAND,
                           work_log.FILE, work_log.SKILL})


class _Listed:
    """A lookup's step, updated like a card (card.LiveCard.show_soon)."""

    def __init__(self, hooks: "StepHooks", step: work_log.Step):
        self.hooks = hooks
        self.step = step

    def show_soon(self, spec: CardSpec) -> None:
        try:
            self.step.text = work_log.short_line(tool_cards.step_line(spec))
        except Exception as e:  # the lookup worked: its line must not fail it
            logger.warning(f"Progress: ignoring an error: {e!r}")
            return
        self.hooks.changed()


class StepHooks(RunHooks):
    """A run's tool calls as steps of `log`. A subclass, or `on_change`, shows
    them: it is called, without waiting, after every change. Never raises."""

    def __init__(self, on_change=None):
        self.log = WorkLog()
        self.turn = 0
        self.max_turns: int | None = None  # set by workflows._agent_run
        self.status = ""                   # what it is doing now, in words
        self._on_change = on_change
        # One response's tool calls run side by side, so a result is matched
        # to its command by the call's id, a poll's by the command's process.
        self._commands: dict[str, work_log.Step] = {}

    # -- for a subclass --------------------------------------------------------

    def changed(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception as e:  # a progress error must never kill the run
                logger.warning(f"Progress: ignoring an error: {e!r}")

    async def _opened(self) -> None:
        """After a step that is worth a card (OPENING_KINDS)."""

    def _called(self, name: str, args: dict) -> None:
        """Before each tool call."""
        line = tool_cards.helper_line(name, args)
        if line:
            # helper_line starts with an emoji: the card has its own.
            self.status = plain_words(line.split(" ", 1)[-1])[:STATUS_CHARS]

    # -- steps -------------------------------------------------------------------

    async def _add(self, kind: str, text: str, **kwargs) -> work_log.Step:
        step = self.log.add(kind, text, **kwargs)
        self.changed()
        if kind in OPENING_KINDS:
            await self._opened()
        return step

    async def step(self, spec: CardSpec):
        """card.step_notice: a lookup as a step of this run."""
        try:
            line = tool_cards.step_line(spec)
            kind = _LOOKUP_KINDS.get(line.split(" ", 1)[0], work_log.MESSAGES)
            return _Listed(self, await self._add(kind, line))
        except Exception as e:
            logger.warning(f"Progress: ignoring a step: {e!r}")
            return None

    # -- SDK hooks ------------------------------------------------------------------

    async def on_llm_start(self, context, agent, system_prompt, input_items) -> None:
        self.turn += 1

    async def on_tool_start(self, context, agent, tool) -> None:
        try:
            await self._tool_started(context, getattr(tool, "name", None))
        except Exception as e:
            logger.warning(f"Progress: ignoring an error: {e!r}")

    async def _tool_started(self, context, name) -> None:
        if not isinstance(name, str):
            return
        args = _tool_args(context)
        self._called(name, args)
        if name == "write_stdin":
            command = self._command_of(args)
            if command is not None:
                command.add_input(str(args.get("chars") or ""))
            return
        if name in SILENT or name in LOOKUPS:
            return
        if name == "exec_command":
            cmd = str(args.get("cmd") or "")
            if not cmd.strip():
                return
            step = self.log.add(work_log.COMMAND, tool_cards.command_line(cmd),
                                state=work_log.RUNNING, cmd=cmd)
            call_id = getattr(context, "tool_call_id", None)
            if isinstance(call_id, str) and call_id:
                self._commands[call_id] = step
            self.changed()
            await self._opened()
        elif name == "attach_file":
            await self._add(work_log.FILE, f"📎 Attaching {K.safe(plain_words(args.get('path')))}")
        else:
            await self._add(work_log.OTHER, tool_cards.tool_step(name))

    async def on_tool_end(self, context, agent, tool, result) -> None:
        try:
            self._tool_ended(context, getattr(tool, "name", None), result)
        except Exception as e:
            logger.warning(f"Progress: ignoring an error: {e!r}")

    def _tool_ended(self, context, name, result) -> None:
        if name not in ("exec_command", "write_stdin"):
            return
        parsed = parse_exec_result(result)
        if name == "exec_command":
            call_id = getattr(context, "tool_call_id", None)
            step = self._commands.pop(call_id, None) if isinstance(call_id, str) else None
            # Without the call's id: the newest command that has no answer yet.
            step = step or next((s for s in reversed(self.log.steps) if s.kind == work_log.COMMAND
                                 and s.state == work_log.RUNNING and s.process_id is None), None)
        else:
            step = self._command_of(_tool_args(context))
        # What could not be typed says nothing about the command, which runs on.
        if name == "write_stdin" and parsed["output"].startswith(STDIN_ERRORS):
            return
        # A poll with no fresh output and no exit adds nothing (one can come
        # every 250 ms).
        if step is None or (name == "write_stdin" and not parsed["output"]
                            and parsed["exit_code"] is None):
            return
        step.add_output(parsed["output"])
        step.ended(parsed["exit_code"], parsed["process_id"])
        if step.state != work_log.RUNNING:
            step.text = tool_cards.command_line(step.cmd, over=True)
        self.changed()

    def _command_of(self, args: dict) -> work_log.Step | None:
        """The running command a write_stdin is about. None for a session that
        has ended or never was: its answer is about no command here."""
        session = args.get("session_id")
        return next((s for s in reversed(self.log.steps) if s.kind == work_log.COMMAND
                     and s.process_id is not None and s.process_id == session), None)


class BrainProgress(StepHooks):
    """A brain call's card. finalize() must be called when the call ends."""

    def __init__(self, channel, request: str, files=(), *,
                 edit_interval: float = EDIT_INTERVAL_SECONDS, clock=time.time):
        super().__init__()
        self.channel = channel
        self.request = " ".join((request or "").split())
        self.files = list(files or ())
        self.clock = clock
        self.card = card.LiveCard(channel)
        self.result = ""
        self._why = ""              # what stopped it
        self._attached: dict = {}
        self._final: tuple | None = None   # (label, colour, seconds taken)
        self._editor = card.Editor(self._show, interval=edit_interval)
        self._started = False
        self._started_at = 0.0
        self._finalized = False
        # The status line: the newest tool calls, whether one came since the
        # last line, and the task that writes it.
        self.status_interval = STATUS_INTERVAL_SECONDS
        self._calls: list[str] = []
        self._status_wanted = False
        self._status_task: asyncio.Task | None = None
        self._last_status = float("-inf")  # no line yet: the first comes at once
        # Whether the line is the side call's: until then each tool call
        # brings a fresh rule-written one, so a failing side call never
        # leaves an old step on the card.
        self._model_line = False

    @property
    def started(self) -> bool:
        """Whether the card went out."""
        return self._started

    # -- the card ----------------------------------------------------------------

    def _inside(self) -> tuple[list, str, bool]:
        """The request and the result, the steps that fit under them, and
        whether any were left out."""
        asked = "**Request:** " + K.safe(tool_cards.trim(self.request, REQUEST_CHARS))
        if self.files:
            asked += "\n" + K.small("📎 " + tool_cards.trim(", ".join(self.files), 200))
        blocks = [Text(asked, keep=True)]
        if self.result:
            blocks.append(Text(f"**Result:** {self.result}", keep=True))
        room = K.TEXT_BUDGET - sum(K.units(b.content) for b in blocks) - MARGIN
        return blocks, *self.log.text(room, logged=bool(self._attached))

    def spec(self) -> CardSpec:
        over = self._final is not None
        if over:
            label, colour, seconds = self._final
            label = f"{label} in {work_log.took(seconds)}" if label == BRAIN_DONE else label
        else:
            label = f"{BRAIN_WORKING} · {self.status}" if self.status else BRAIN_WORKING
            colour = K.WORKING
        blocks, steps, _cut = self._inside()
        if steps:
            blocks += [Divider(), Text(steps)]
        blocks += [FileRef(name) for name in self._attached]
        # Why it stopped is worth more than the counts: the row is closed.
        about = " · ".join(filter(None, [self._why, self.log.counts()]))
        return CardSpec(body=[K.Rows((K.row(label, blocks, about),))], colour=colour)

    async def _show(self) -> bool:
        return await self.card.show(self.spec(), files=self._attached)

    async def _opened(self) -> None:
        if not self._started and not self._finalized and self.channel is not None:
            self._started = True
            self._started_at = self.clock()
            await self._editor.now()
        self._want_status()

    def changed(self) -> None:
        if self._started and not self._finalized:
            self._editor.soon()

    async def finalize(self, ok: bool = True, note: str | None = None, stopped: bool = True,
                       result: str = "", keep_log=None) -> None:
        """The card once the call is over, if it went out at all.
        `stopped` False: nothing stopped it, it only reported that it did not
        finish. `keep_log(text)`: saves the full log in the job's folder."""
        if self._finalized:
            return
        self._finalized = True
        await self._stop_status()
        await self._editor.close()
        try:
            await self._finish(ok, note, stopped, result, keep_log)
        except Exception as e:  # the work is done: its card must not undo it
            logger.warning(f"Brain progress: could not finish the card: {e!r}")

    async def _finish(self, ok, note, stopped, result, keep_log) -> None:
        self.log.close()
        self.result = "\n".join(filter(None, [note, result]))[:RESULT_CHARS]
        text = work_log.log_text(self.request, self.result, self.log)
        if self._started:
            label, colour = ((BRAIN_DONE, K.OK) if ok else (BRAIN_STOPPED, K.FAIL) if stopped
                             else (BRAIN_NOT_FINISHED, K.WARN))
            self._final = (label, colour, self.clock() - self._started_at)
            self._why = "" if ok else (note or "").rstrip(".")
            if self._inside()[2] or len(self.request) > REQUEST_CHARS:
                self._attached = {LOG_NAME: work_log.log_bytes(text)}
            if not await self._editor.now():
                # The file may be what Discord refused (no Attach Files
                # permission): without it, or the card says "Working" for ever.
                self._attached = {}
                await self._editor.now()
        # Without a card too: later jobs look for it (brain.build_task).
        if keep_log is not None:
            try:
                await keep_log(text)
            except Exception as e:
                logger.info(f"Brain progress: could not keep the log: {e!r}")

    # -- the status line -----------------------------------------------------------

    def _called(self, name: str, args: dict) -> None:
        from classes.brain_status import step_text
        call = step_text(name, args)
        if call is None:
            return
        self._calls = (self._calls + [call])[-STATUS_STEPS:]
        self._status_wanted = True
        if not self._model_line:
            super()._called(name, args)
        self._want_status()

    def _want_status(self) -> None:
        """Starts the task that writes the status line, unless it runs."""
        if (self._finalized or not self._started or not self._status_wanted
                or (self._status_task is not None and not self._status_task.done())):
            return
        self._status_task = asyncio.get_running_loop().create_task(self._status_loop())

    async def _status_loop(self) -> None:
        """While new tool calls come: wait out the interval, write a line from
        the newest ones. Never raises (but is cancellable)."""
        try:
            from classes import brain_status
            while self._status_wanted and not self._finalized:
                wait = self._last_status + self.status_interval - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                self._status_wanted = False
                self._last_status = time.monotonic()
                line = await brain_status.describe(self.request, list(self._calls))
                if line and not self._finalized:
                    self._model_line = True
                    self.status = plain_words(line)[:STATUS_CHARS]
                    self.changed()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Brain progress: status line failed: {e!r}")

    async def _stop_status(self) -> None:
        """Ends the status task, so its line never lands on the final card."""
        task, self._status_task = self._status_task, None
        if task is None:
            return
        if not task.done():
            task.cancel()
        # Its own end only: a cancel of finalize itself still propagates.
        await asyncio.gather(task, return_exceptions=True)
