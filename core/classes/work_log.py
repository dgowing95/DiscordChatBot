"""PURE (stdlib-only) what a run did, step by step, and how it reads in a card.

A brain call (classes/brain_progress.py) and each helper of a workflow
(classes/workflow_board.py) keep one WorkLog: a Step per tool call worth
showing. The card shows them inside a row that is closed until someone opens
it; steps_text() fits them to the room there is, in this order:

  1. each step on its line, a command with its text and its output;
  2. the lines alone;
  3. the newest lines, and how many came before them.

What did not fit is in the full log (log_text), a text file attached to the
finished card and kept in the job's folder in the workspace, where a later
brain call can read it.
"""
import re
from dataclasses import dataclass, field

from classes import card_kit as K, tool_cards

RUNNING = "running"
OK = "ok"
FAILED = "failed"

# What a step is, for the counts on the card: (one, more).
SEARCH, PAGE, MESSAGES, COMMAND, FILE, SKILL, OTHER = (
    "search", "page", "messages", "command", "file", "skill", "other")
_NOUNS = ((SEARCH, "search", "searches"), (PAGE, "page", "pages"),
          (MESSAGES, "message lookup", "message lookups"), (COMMAND, "command", "commands"),
          (FILE, "file", "files"), (SKILL, "skill", "skills"))

LOG_NAME = "full-log.txt"
MAX_STEPS = 400            # a run has a turn limit; this only bounds memory
CMD_CHARS = 20_000         # of one command, and of its output, in the log
SHOWN_CMD_CHARS = 400      # of one command in the card
SHOWN_OUTPUT_CHARS = 500   # the newest of its output in the card
LINE_CHARS = 400           # of one step's line
LOG_BYTES = 2_000_000


@dataclass(eq=False)
class Step:
    kind: str
    text: str            # what it is, one line of markdown
    state: str = OK
    cmd: str = ""
    stdin: str = ""
    output: str = ""
    exit_code: int | None = None
    process_id: int | None = None

    def add_output(self, output: str) -> None:
        output = (output or "").strip("\n")
        if output:
            self.output = _tail(f"{self.output}\n{output}".strip("\n"), CMD_CHARS)

    def add_input(self, chars: str) -> None:
        chars = (chars or "").strip("\n")
        if chars:
            self.stdin = _head(f"{self.stdin}\n{chars}".strip("\n"), CMD_CHARS)

    def ended(self, exit_code: int | None, process_id: int | None) -> None:
        self.exit_code, self.process_id = exit_code, process_id
        if exit_code is not None:
            self.state = OK if exit_code == 0 else FAILED
        elif process_id is None:  # neither ended nor running: it timed out or failed to start
            self.state = FAILED

    def line(self) -> str:
        if self.kind != COMMAND:
            return self.text + (" · ❌" if self.state == FAILED else "")
        return self.text + {RUNNING: " · ⏳", OK: " · ✅", FAILED: " · ❌"}[self.state]

    def whole(self) -> str:
        parts = [self.line()]
        if self.cmd:
            parts.append(fence(_head(self.cmd, SHOWN_CMD_CHARS), "sh"))
        if self.output:
            parts.append(fence(_tail(self.output, SHOWN_OUTPUT_CHARS)))
        return "\n".join(parts)

    @property
    def cut(self) -> bool:
        """Whether whole() leaves something out."""
        return (len(self.cmd) > SHOWN_CMD_CHARS or len(self.output) > SHOWN_OUTPUT_CHARS
                or bool(self.stdin))


def fence(text: str, lang: str = "") -> str:
    # A ``` inside would end the block early.
    return f"```{lang}\n{text.replace('```', 'ˋˋˋ')}\n```"


def _tail(text: str, cap: int) -> str:
    return text if len(text) <= cap else "… " + text[-(cap - 2):]


def _head(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[: cap - 2] + " …"


def took(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{max(1, round(seconds))} s" if minutes < 1 else f"{minutes} min"


@dataclass
class WorkLog:
    steps: list = field(default_factory=list)
    dropped: int = 0

    def add(self, kind: str, text: str, *, state: str = OK, cmd: str = "") -> Step:
        text = " ".join(str(text or "").split())
        text = short_line(text)
        step = Step(kind=kind, text=text, state=state, cmd=_head(cmd.strip("\n"), CMD_CHARS))
        self.steps.append(step)
        if len(self.steps) > MAX_STEPS:
            self.steps.pop(0)
            self.dropped += 1
        return step

    def close(self) -> None:
        """The run is over: nothing is still running."""
        for step in self.steps:
            if step.state == RUNNING:
                step.state = OK if step.kind != COMMAND else FAILED

    def __len__(self) -> int:
        return len(self.steps) + self.dropped

    def counts(self) -> str:
        """"7 steps · 2 searches, 2 pages, 2 commands" ('' with none)."""
        total = len(self)
        if not total:
            return ""
        kinds = [step.kind for step in self.steps]
        named = [f"{n} {one if n == 1 else more}"
                 for kind, one, more in _NOUNS if (n := kinds.count(kind))]
        head = "1 step" if total == 1 else f"{total} steps"
        return head + (" · " + ", ".join(named) if named else "")

    def text(self, room: int, logged: bool = False) -> tuple[str, bool]:
        """The steps in at most `room` characters, and whether anything was
        left out. `logged`: the card has the full log, so say where the rest
        is."""
        return steps_text(self.steps, room, logged, self.dropped)


def steps_text(steps, room: int, logged: bool = False, before: int = 0) -> tuple[str, bool]:
    if not steps or room <= 0:
        return "", bool(steps)
    if not before:
        text = "\n".join(step.whole() for step in steps)
        if K.units(text) <= room:
            return text, any(step.cut for step in steps)
    lines = [step.line() for step in steps]
    detail = any(step.cmd or step.output for step in steps)
    earlier, text = before, _with_earlier(lines, before, logged)
    while K.units(text) > room and len(lines) > 1:
        lines.pop(0)
        earlier += 1
        text = _with_earlier(lines, earlier, logged)
    if K.units(text) > room:
        text = lines[-1] if K.units(lines[-1]) <= room else (
            tool_cards.trim(K.unlinked(lines[-1]), max(2, room // 2)))
        if K.units(text) > room:
            text = ""
        earlier += 1
    return text, bool(detail or earlier)


def _with_earlier(lines: list, earlier: int, logged: bool) -> str:
    if not earlier:
        return "\n".join(lines)
    first = f"{earlier} earlier step{'s' if earlier != 1 else ''}"
    return "\n".join([K.small(first + (" in the full log" if logged else ""))] + lines)


_MASKED_LINK = re.compile(r"\[([^\]\n]*)\]\(([^)\s]*)\)")


def _plain(text: str) -> str:
    """A step's line for the log file: no markdown, a link with its address."""
    return _MASKED_LINK.sub(r"\1 <\2>", text).replace("**", "")


def log_text(request: str, result: str, log: WorkLog, title: str = "") -> str:
    """The whole run as plain text: what was asked, what came of it, every
    step with its command and output."""
    parts = [title] if title else []
    parts += [f"REQUEST\n{(request or '').strip()}", f"RESULT\n{(result or '').strip() or '(none)'}"]
    steps = [f"({log.dropped} earlier steps were not kept)"] if log.dropped else []
    for number, step in enumerate(log.steps, log.dropped + 1):
        lines = [f"{number}. {_plain(step.line())}"]
        if step.cmd:
            lines.append("$ " + step.cmd)
        if step.stdin:
            lines.append("typed in: " + step.stdin)
        if step.output:
            lines.append(step.output)
        if step.exit_code:
            lines.append(f"(exit {step.exit_code})")
        steps.append("\n".join(lines))
    parts.append("STEPS\n" + ("\n\n".join(steps) or "(none)"))
    return "\n\n".join(parts) + "\n"


def short_line(text: str) -> str:
    """A step's line in at most LINE_CHARS."""
    if K.units(text) > LINE_CHARS:  # its links first: a cut one shows as typed
        text = tool_cards.trim(K.unlinked(text), LINE_CHARS // 2)
    return text


def log_bytes(text: str) -> bytes:
    data = text.encode("utf-8", errors="replace")
    if len(data) <= LOG_BYTES:
        return data
    note = b"(the start was cut)\n"
    # A character cut in two is dropped: the file must stay text.
    return note + data[len(note) - LOG_BYTES:].decode("utf-8", errors="ignore").encode("utf-8")


def trim_block(text: str, limit: int) -> str:
    """Several lines in at most `limit`: whole lines, the last one cut when not
    even the first fits. '' when there is no room for anything readable."""
    text = str(text or "").strip()
    if K.units(text) <= limit:
        return text
    if limit < 20:
        return ""
    kept = []
    for line in text.split("\n"):
        if K.units("\n".join(kept + [line, "…"])) > limit:
            break
        kept.append(line)
    if kept:
        return "\n".join(kept + ["…"])
    return tool_cards.trim(K.unlinked(text.split("\n")[0]), limit // 2)


# --- what a finished job reads as ---------------------------------------------

def _joined(items) -> str:
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def result_text(facts=(), files=(), posted=(), note: str = "", limit: int = 900) -> str:
    """What came of a run, for the card and for the bot's own reading back: the
    files it made, what it posted, then what it found, within `limit`."""
    parts = []
    if files:
        parts.append(f"Made {_joined(files)}.")
    if posted:
        parts.append(f"Posted {_joined(posted)}.")
    if note:
        parts.append(note)
    text = " ".join(parts)
    for fact in facts:
        fact = " ".join(str(fact or "").split())
        more = f"{text}\n- {fact}" if text else f"- {fact}"
        if K.units(more) > limit:
            break
        text = more
    if not text and facts:
        text = tool_cards.trim(str(facts[0]), limit // 2)
    return K.safe(text) if K.units(text) <= limit else tool_cards.trim(text, limit // 2)
