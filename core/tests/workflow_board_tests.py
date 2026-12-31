"""A workflow's board (classes/workflow_board.py): one card with a row per
helper, that always fits one message and never moves its rows."""
import asyncio
from types import SimpleNamespace

import discord
import pytest

from classes import card, card_kit as K, tool_cards, workflow_board as wb
from classes.common import QuietChannel


class Message:
    def __init__(self):
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


class Channel:
    id = 500

    def __init__(self):
        self.sent = []

    async def send(self, *args, **kwargs):
        message = Message()
        message.args, message.kwargs = args, kwargs
        self.sent.append(message)
        return message


def _call(args="{}"):
    return SimpleNamespace(tool_arguments=args)


def _tool(name):
    return SimpleNamespace(name=name)


@pytest.mark.parametrize("tool,args,expected", [
    ("web_search", {"search_request": "ORR tables"}, "🔎 Searching: ORR tables"),
    ("fetch_url", {"url": "https://www.example.com/a/very/long/path?x=1"}, "🌐 Reading example.com"),
    ("fetch_url", {"url": "example.com/page"}, "🌐 Reading example.com"),
    ("exec_command", {"cmd": "head sales.csv\nwc -l sales.csv"}, "💻 Running head"),
    ("exec_command", {}, "💻 Running a command"),
    ("read_messages_around", {}, "📜 Reading messages"),
    ("something_new", {}, "🔧 something new"),
    ("report", {"facts": ["x"]}, None),
    ("write_stdin", {"chars": ""}, None),
])
def test_a_helper_line_says_what_it_started(tool, args, expected):
    assert tool_cards.helper_line(tool, args) == expected


def test_a_helper_line_is_short_whatever_it_is_given():
    line = tool_cards.helper_line("web_search", {"search_request": "word " * 500})
    assert len(line) <= tool_cards.HELPER_LINE_CHARS and line.endswith("…")


def test_a_helper_line_cannot_format_the_card():
    line = tool_cards.helper_line("web_search", {"search_request": "`date` **x**"})
    assert "`" not in line and "*" not in line


def _board(rows=3, *, head=None, channel=None, interval=0):
    board = wb.Board(card.LiveCard(channel or Channel()), head or (lambda: HEAD), interval=interval)
    for n in range(1, rows + 1):
        board.row(f"s{n}", f"Step {n}", "Research", f"Do part {n}", n)
    return board


HEAD = wb.Head(label="🧵 Plan · 1 of 3 steps done", title="Printers", lead="✅ Approved",
               about=("📋 The plan", "Compare printers", "comparison.md"),
               buttons=(discord.ui.Button(label="Cancel", custom_id="workflow:a:cancel"),))


def _rows(spec):
    return [row for block in spec.body if isinstance(block, K.Rows) for row in block.rows]


def _text(row):
    return "\n".join(b.content for b in row.blocks if isinstance(b, K.Text))


async def _busy(row, steps=60, output=3000):
    """A helper that searched, read and ran a lot."""
    row.start()
    for n in range(steps):
        await row.step(tool_cards.web_search_card(f"🖨️ printer {n}", [("t", "https://example.com/" + "p" * 60)]))
    call = SimpleNamespace(tool_arguments='{"cmd": "python3 a.py"}', tool_call_id="c")
    await row.on_tool_start(call, None, _tool("exec_command"))
    await row.on_tool_end(call, None, _tool("exec_command"),
                          "Process exited with code 0\nOutput:\n" + "x" * output)


@pytest.mark.asyncio
async def test_the_board_says_where_each_helper_is():
    board = _board()
    first, second, third = board.rows.values()
    await _busy(first, steps=2)
    first.turn = 12
    first.end(wb.DONE, "Found 6 facts", "- The cheapest is $199")
    second.max_turns = 40
    second.start()
    await second.on_llm_start(None, None, None, [])
    await second.on_tool_start(_call('{"url": "https://a.com"}'), None, _tool("fetch_url"))
    plan, *rows = _rows(board.spec())
    assert plan.label == "📋 The plan"
    assert [(r.label, r.description) for r in rows] == [
        ("✅ 1. Step 1", "Research · Found 6 facts · 12 turns"),
        ("⏳ 2. Step 2", "Research · Reading a.com · turn 1 of 40"),
        ("▫️ 3. Step 3", "Research · Waiting")]
    assert "The cheapest is $199" in _text(rows[0]) and "Do part 1" in _text(rows[0])
    assert "Ran a Python script · ✅" in _text(rows[0])
    await board.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 4, 8, 12, 20, 30, 60])
@pytest.mark.parametrize("over", [False, True])
async def test_the_biggest_job_fits_one_message(count, over):
    # Hidden text counts too, and a board over two messages would move its
    # rows, which opens another one than the person opened.
    board = _board(count)
    for n, row in enumerate(board.rows.values()):
        row.brief = "word " * 400
        await _busy(row, steps=8)
        if over or n % 3:
            row.end(wb.DONE, "Found 6 facts", "- a fact of some length 🖨️\n" * 40)
    if over:
        await board.close(log="everything")
    [view] = card.views(board.spec())
    assert view.content_length() <= K.MAX_TEXT
    chars, components = K.measure(board.spec())
    assert chars <= K.TEXT_BUDGET and components < K.MAX_COMPONENTS
    assert all(1 <= len(b.rows) <= K.MAX_ROWS for b in board.spec().body if isinstance(b, K.Rows))
    if not over:
        await board.close()


@pytest.mark.asyncio
async def test_rows_never_move_and_a_new_step_goes_at_the_end():
    board = _board(3)
    before = [row.label.split(" ", 1)[1] for row in _rows(board.spec())]
    board.rows["s2"].state = wb.SKIPPED
    board.row("s4", "Step 4", "Build", "", 3)
    board.row("s1", "Another title")  # there already: its row again
    after = [row.label.split(" ", 1)[1] for row in _rows(board.spec())]
    assert after[:len(before)] == before and after[-1] == "3. Step 4"
    where = [i for i, b in enumerate(board.spec().body) if isinstance(b, K.Rows)]
    board.head = lambda: wb.Head(**{**HEAD.__dict__, "label": "🧵 Plan · 3 of 3 steps done"})
    assert [i for i, b in enumerate(board.spec().body) if isinstance(b, K.Rows)] == where
    await board.close()


@pytest.mark.asyncio
async def test_the_bot_reads_the_same_however_far_the_job_is_then_what_each_step_found():
    from card_rows_tests import _message, _raw
    head = wb.Head(**HEAD.__dict__)
    board = _board(3, head=lambda: head)

    def read():
        return card.texts_of(_message(_raw(board.spec())))
    start = read()
    assert "Compare printers" in start and "Step 1" not in "\n".join(start)
    await _busy(board.rows["s1"])
    board.rows["s1"].end(wb.DONE, "Found 1 fact", "- It is $199")
    head.label = "🧵 Plan · 2 of 3 steps done"
    assert read() == start
    head.label, head.colour = "🧵 Plan · finished", K.OK
    await board.close(log="log")
    text = "\n".join(read())
    assert "✅ 1. Step 1 · Research · Found 1 fact" in text and "It is $199" in text
    assert "Searched" not in text and "Ran a Python" not in text


@pytest.mark.asyncio
async def test_updates_are_edits_of_one_message_held_to_the_limit():
    channel = Channel()
    board = _board(2, channel=channel, interval=3600)
    await board.now()
    for row in board.rows.values():
        await _busy(row, steps=5)
    await asyncio.sleep(0.02)
    assert len(channel.sent) == 1 and channel.sent[0].edits == []
    await board.close(log="the log")
    board.changed()
    board.rows["s1"].end(wb.DONE)
    await board.close(log="again")
    await asyncio.sleep(0.02)
    [last] = channel.sent[0].edits  # never held back, and nothing after it
    assert [f.filename for f in last["attachments"]] == ["full-log.txt"]
    assert _rows(board.spec())[-1].label == wb.LOG_ROW


@pytest.mark.asyncio
async def test_a_failed_update_never_reaches_the_run():
    class Broken:
        async def send(self, *args, **kwargs):
            raise RuntimeError("no")

    board = _board(1, channel=Broken())
    await board.now()
    row = board.rows["s1"]
    row.start()
    await row.on_tool_start(_call("not json"), None, _tool("exec_command"))
    await row.on_tool_end(None, None, None, None)
    row.stop("Stopped")
    row.stop("Stopped again")
    assert row.summary == "Stopped"
    await board.close(log="x")


def test_the_log_has_every_helper_whole():
    board = _board(2)
    board.rows["s1"].log.add("page", "🌐 Read [a page](https://example.com/a)")
    text = board.log_text("Compare printers", "It is $199", "Printers")
    assert text.startswith("Printers\n\nREQUEST\nCompare printers\n\nRESULT\nIt is $199")
    assert "Do part 1" in text and "https://example.com/a" in text and "Step 2" in text


@pytest.mark.parametrize("brief", ["", "Do it", "word " * 45])
def test_what_fits_is_never_cut(brief):
    board = _board(1)
    row = board.rows["s1"]
    row.brief = brief
    row.log.add("other", "🔧 Noisy")
    full = wb._body(row, 3000, False)
    assert wb._body(row, K.units(full), False) == full and "🔧 Noisy" in full
    assert all(K.units(wb._body(row, room, False)) <= room for room in range(300))


@pytest.mark.parametrize("wants, room, grants", [
    ([10, 10], 100, [10, 10]), ([10, 500, 500], 210, [10, 100, 100]),
    ([0, 50], 20, [0, 20]), ([5, 5], 0, [0, 0]), ([], 10, []), ([5], -3, [0])])
def test_room_is_shared_small_wants_first(wants, room, grants):
    assert wb.share_out(wants, room) == grants


@pytest.mark.asyncio
async def test_the_quiet_channel_drops_a_tool_notice_and_nothing_else():
    channel = Channel()
    quiet = QuietChannel(channel)
    live = await card.notice(quiet, K.info("🔎 Searching the web", "text"))
    await live.show(K.info("🔎 Searched the web", "more"))
    assert channel.sent == [] and quiet.id == 500 and live.dropped
    await quiet.send("plain text")
    await quiet.send(view=card.views(K.info("x"))[0], files=["a.png"])
    assert len(channel.sent) == 2


class _NoFiles(Channel):
    """A channel the bot may not attach files in."""

    async def send(self, *args, **kwargs):
        message = await super().send(*args, **kwargs)
        edit = message.edit

        async def _edit(**kw):
            if kw.get("attachments"):
                raise RuntimeError("Missing Permissions")
            await edit(**kw)
        message.edit = _edit
        return message


@pytest.mark.asyncio
async def test_a_refused_log_file_never_leaves_the_board_running():
    channel = _NoFiles()
    head = wb.Head(**HEAD.__dict__)
    board = _board(2, head=lambda: head, channel=channel, interval=3600)
    await board.now()
    await _busy(board.rows["s1"], steps=2)
    head.label = "🧵 Plan · finished"
    await board.close(log="the log")
    [last] = channel.sent[0].edits
    assert not last.get("attachments")
    from card_checks import rows_of
    lines = rows_of(last["view"])
    assert [line for line, *_ in lines] == ["📋 The plan", "❌ 1. Step 1", "⏭️ 2. Step 2"]
    assert [about for _, about, _ in lines][1:] == ["Research · Stopped", "Research · Skipped"]


@pytest.mark.asyncio
async def test_a_second_list_of_rows_does_not_change_what_the_bot_reads():
    from card_rows_tests import _message, _raw
    board = _board(9)
    before = card.texts_of(_message(_raw(board.spec())))
    board.row("s10", "Step 10")
    assert sum(isinstance(b, K.Rows) for b in board.spec().body) == 2
    assert card.texts_of(_message(_raw(board.spec()))) == before
    assert K.raw_texts(_raw(board.spec())) == before
    await board.close()


@pytest.mark.asyncio
async def test_no_room_at_all_is_no_rows_and_never_an_endless_loop():
    board = _board(3)
    rows = list(board.rows.values())
    assert wb.fit(rows, 100, 0) == [] and wb.fit(rows, 100, -2) == []
    [more] = wb.fit(rows, 100, 1)
    assert more.label == "… and 3 more" and wb.IN_THE_LOG not in _text(more)
    await board.close()
