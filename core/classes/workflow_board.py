"""A workflow's board: ONE card in its thread, with a row per helper.

Each row is one line anyone can read ("✅ 1. Find the prices", under it
"Research · Found 6 facts · 12 turns"), closed until someone opens it. Inside:
what the helper found, what it was asked, and its steps (classes/work_log.py).
It replaced a card per step, scout and check, each edited on its own: they
buried the thread, and shared its 5 edits a minute between them.

- The plan's card turns into the board when it is approved, so there is one
  card to look at (workflows._start_board). Scouts run before there is a plan,
  so they have a small board of their own (workflow_planning).
- Rows never move and are never taken out: Discord remembers which one a
  person has open by its place (card_kit). A step a revision took out stays, as
  skipped; a new one goes at the end; one run again uses its row again.
- The whole board shares one message's text and components, hidden or not, so
  fit() gives each row its part: what was found first, then the running
  helpers' steps, then the rest. The full log, attached at the end, has it all.
- Edited in the background at most every EDIT_INTERVAL_SECONDS (card.Editor).

A row is also its helper's run hooks (brain_progress.StepHooks), and the run
context's card.STEPS.
"""
from dataclasses import dataclass, field

from classes import card, card_kit as K, tool_cards, work_log
from classes.brain_progress import StepHooks
from classes.card_kit import CardSpec, Divider, FileRef, Text

EDIT_INTERVAL_SECONDS = 15.0

WAITING, RUNNING, DONE, PARTIAL, FAILED, CANCELLED, SKIPPED = (
    "pending", "running", "done", "partial", "failed", "cancelled", "skipped")
ICONS = {WAITING: "▫️", RUNNING: "⏳", DONE: "✅", PARTIAL: "🟡", FAILED: "❌",
         CANCELLED: "⏹️", SKIPPED: "⏭️"}
_STATE_WORDS = {WAITING: "Waiting", PARTIAL: "Partly done", FAILED: "Failed", CANCELLED: "Stopped",
                SKIPPED: "Skipped"}

RESULT_CHARS = 600         # of one row's result
BRIEF_CHARS = 250          # of what one helper was asked
RUNNING_CHARS = 900        # of one running helper's steps, while others wait
ROW_SPARE = 40             # kept for each row, for a line in place of what did not fit
IN_THE_LOG = "The rest is in the full log"
LOG_ROW = "📄 Full log"


class Row(StepHooks):
    """One helper's line on the board, and its run's hooks. `role` says what
    kind of work it is ("Research"); the rest changes as it runs."""

    def __init__(self, board: "Board", title: str, role: str = "", brief: str = "",
                 number: int | None = None):
        super().__init__(on_change=board.changed)
        self.title = title
        self.role = role
        self.brief = " ".join((brief or "").split())
        self.number = number
        self.state = WAITING
        self.summary = ""   # once it is over: "Found 6 facts"
        self.result = ""

    def start(self) -> None:
        """Its helper starts, or starts again."""
        self.state, self.summary, self.result = RUNNING, "", ""
        self.changed()

    def end(self, state: str, summary: str = "", result: str = "") -> None:
        self.log.close()
        self.state, self.summary = state, summary
        self.result = result
        self.changed()

    def stop(self, note: str) -> None:
        """It was cancelled or broke. Nothing when it had ended already."""
        if self.state == RUNNING:
            self.end(FAILED, note)

    def label(self) -> str:
        number = f"{self.number}. " if self.number else ""
        return f"{ICONS.get(self.state, ICONS[WAITING])} {number}{self.title}"

    def description(self) -> str:
        if self.state == RUNNING:
            turn = f"turn {self.turn} of {self.max_turns}" if self.max_turns and self.turn else ""
            parts = [self.role, self.status or "Starting", turn]
        else:
            turns = f"{self.turn} turn{'' if self.turn == 1 else 's'}" if self.turn else ""
            parts = [self.role, (self.summary or _STATE_WORDS.get(self.state, "")).rstrip("."), turns]
        return " · ".join(p for p in parts if p)


def found(count: int) -> str:
    return f"Found {count} fact{'' if count == 1 else 's'}"


def summary_of(report) -> str:
    """A finished step's few words, from its report."""
    files = report.files_posted
    if files:
        names = [name.rsplit("/", 1)[-1] for name in files]
        return "Made " + (names[0] if len(names) == 1 else f"{names[0]} and {len(names) - 1} more")
    return found(len(report.facts)) if report.facts else ""


# --- giving each row its part (pure) -----------------------------------------------

def share_out(wants: list[int], room: int) -> list[int]:
    """`room` shared so that small wants are met whole and the rest get an
    equal part each."""
    grants = [0] * len(wants)
    left, open_ = max(0, room), [i for i, want in enumerate(wants) if want > 0]
    while open_ and left > 0:
        part = left // len(open_)
        small = [i for i in open_ if wants[i] <= part]
        if not small:
            for i in open_:
                grants[i] = part
            break
        for i in small:
            grants[i] = wants[i]
            left -= wants[i]
        open_ = [i for i in open_ if i not in small]
    return grants


def _brief(row: Row, limit: int) -> str:
    return K.small(K.safe(tool_cards.trim(row.brief, limit))) if row.brief and limit >= 20 else ""


def _body(row: Row, room: int, logged: bool) -> str:
    """What the helper was asked, then its steps, in at most `room`. When they
    do not both fit, the brief gets a third of it at most."""
    brief = _brief(row, BRIEF_CHARS)
    steps, cut = row.log.text(room - K.units(brief) - bool(brief), logged)
    if brief and (cut or K.units(brief) > room):
        short = _brief(row, min(BRIEF_CHARS, room // 3))
        if K.units(short) < K.units(brief):
            brief = short if K.units(short) <= room else ""
            steps, _cut = row.log.text(room - K.units(brief) - bool(brief), logged)
    return "\n".join(t for t in (brief, steps) if t)


def fit(rows: list, room: int, components: int, logged: bool = False,
        over: bool = False) -> list[K.Row]:
    """The rows as card rows, all their text within `room` and all their blocks
    within `components`. Past one block a row there are too many rows: the
    last ones are counted instead. `over`: the job has ended, so what each
    found is kept for the bot to read back; before that the card would read
    differently after every step."""
    if len(rows) > components:
        if components <= 0:
            return []
        shown = fit(rows[:max(0, components - 1)], room - ROW_SPARE, components - 1, logged,
                    over)
        more = len(rows) - len(shown)
        return shown + [K.row(f"… and {more} more", [Text(K.small(IN_THE_LOG if logged else "No room for them here"))])]
    running = any(row.state == RUNNING for row in rows)
    room -= ROW_SPARE * len(rows)
    results = [K.units(work_log.trim_block(row.result, RESULT_CHARS)) for row in rows]
    given = share_out(results, room * 2 // 3)
    room -= sum(given)
    wants = [K.units(_body(row, K.TEXT_BUDGET, logged)) for row in rows]
    first = [min(want, RUNNING_CHARS) if row.state == RUNNING else 0 for row, want in zip(rows, wants)]
    bodies = share_out(first, room)
    if not running or sum(bodies) < room:
        rest = share_out([0 if row.state == RUNNING else want for row, want in zip(rows, wants)],
                         room - sum(bodies))
        bodies = [a + b for a, b in zip(bodies, rest)]
    spare = components - len(rows)   # rows that may have two blocks
    out = []
    for row, for_result, for_body in zip(rows, given, bodies):
        blocks = []
        result = work_log.trim_block(row.result, for_result)
        if result:
            blocks.append(Text(result, keep=over))
        body = _body(row, for_body, logged)
        if body and (not blocks or spare > 0):
            if blocks:
                spare -= 1
            blocks.append(Text(body))
        if not blocks:
            blocks.append(Text(K.small(
                IN_THE_LOG if logged and len(row.log) else
                tool_cards.trim(row.log.counts(), ROW_SPARE - 5) if len(row.log) else "Nothing yet")))
        out.append(K.row(row.label(), blocks, row.description()))
    return out


# --- the board ----------------------------------------------------------------------

@dataclass
class Head:
    """What is above and under the rows. How many texts there are must not
    change while it runs (Rows keep their place in the card)."""
    label: str = ""
    title: str = ""
    lead: str = ""
    colour: int = K.WORKING
    about: tuple = ()          # (label, text, description): a first row, e.g. the plan
    buttons: tuple = ()


class Board:
    """`head()` gives the Head as it is now. `live` is the LiveCard to edit
    (the plan's), or a new one."""

    def __init__(self, live: card.LiveCard, head, *, interval: float | None = None):
        self.live = live
        self.head = head
        self.rows: dict[str, Row] = {}
        self._files: dict = {}
        self._over = False
        self._editor = card.Editor(self._show, interval=EDIT_INTERVAL_SECONDS if interval is None
                                   else interval)

    @property
    def over(self) -> bool:
        return self._over

    def row(self, key: str, title: str = "", role: str = "", brief: str = "",
            number: int | None = None) -> Row:
        """The row named `key`: the one there is, else a new one at the end."""
        if key not in self.rows:
            self.rows[key] = Row(self, title, role, brief, number)
        return self.rows[key]

    def spec(self) -> CardSpec:
        head = self.head()
        logged = bool(self._files)
        about = []
        if head.about:
            label, text, description = head.about
            about = [K.row(label, [Text(work_log.trim_block(text, RESULT_CHARS), keep=True)],
                           description)]
        after = [Divider(), K.Buttons(tuple(head.buttons))] if head.buttons else []
        ending = [K.row(LOG_ROW, [FileRef(name) for name in self._files])] if logged else []
        lead = [Text(head.lead)] if head.lead else []
        fixed = CardSpec(label=head.label, title=head.title, heading=2, colour=head.colour,
                         body=lead + [K.Rows(tuple(about + ending))] + after)
        chars, count = K.measure(fixed)
        # One more component for each further Rows a long list needs.
        lists = (len(self.rows) + len(about) + len(ending) - 1) // K.MAX_ROWS
        rows = fit(list(self.rows.values()), K.TEXT_BUDGET - chars,
                   K.MAX_COMPONENTS - 1 - count - lists, logged, self._over)
        fixed.body = lead + K.in_rows(about + rows + ending) + after
        return fixed

    async def _show(self) -> bool:
        return await self.live.show(self.spec(), files=self._files)

    async def now(self) -> bool:
        return await self._editor.now()

    def changed(self) -> None:
        if not self._over:
            self._editor.soon()

    def log_text(self, request: str, result: str, title: str = "") -> str:
        """The whole job as plain text: what was asked, what came of it, then
        each helper's own log."""
        return "\n\n".join(
            [f"{title}\n\nREQUEST\n{request.strip()}\n\nRESULT\n{result.strip() or '(none)'}\n"]
            + [work_log.log_text(row.brief or row.title, row.result, row.log,
                                 f"=== {row.label()} · {row.description()} ===")
               for row in self.rows.values()])

    def settle(self) -> None:
        """The job is over: no row says it runs, or waits its turn."""
        for row in self.rows.values():
            row.stop("Stopped")
            if row.state == WAITING:
                row.state = SKIPPED

    async def close(self, log: str = "") -> None:
        """The last edit: nothing changes it after this."""
        if self._over:
            return
        await self._editor.close()
        self.settle()
        self._over = True
        for row in self.rows.values():
            row.log.close()
        if log and any(len(row.log) for row in self.rows.values()):
            self._files = {work_log.LOG_NAME: work_log.log_bytes(log)}
        if not await self._editor.now():
            # The file may be what Discord refused (no Attach Files
            # permission): without it, or the board looks like it still runs.
            self._files = {}
            await self._editor.now()

