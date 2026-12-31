"""Rows (Discord's Collapsible) in the bot's cards: sent, counted, and read
back by discord.py, which does not know them yet (classes/card.py,
_teach_rows). When the first test here fails after a discord.py upgrade, it
knows them: remove that patch."""
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from classes import card, card_kit as K, message_search_format as msf


def _spec(working=False, label="🧠 Working on it · Making the chart"):
    return K.CardSpec(colour=K.WORKING if working else K.OK, label="step 3 of 4" if working else "",
                      body=[K.Text("The goal"), K.Rows((
                          K.row(label, [K.Text("**Request:** a chart", keep=True), K.Divider(),
                                        K.Text("🔎 Searched **x**"), K.FileRef("full-log.txt")],
                                "3 steps · 1 search"),
                          K.row("Second", [K.Text("not kept")])))])


def _raw(spec) -> list:
    """The card as Discord gives it back: what was sent, ids kept, a file
    with its address."""
    [view] = card.views(spec)
    raw = copy.deepcopy(view.to_components())

    def walk(items):
        for item in items:
            if item["type"] == 13:
                item.update(name="full-log.txt", size=7, file={
                    "url": "https://cdn.example/attachments/1/3/full-log.txt?ex=1", "attachment_id": "3",
                    "content_type": "text/plain"})
            walk(item.get("components") or [])
            for row in item.get("items") or []:
                walk(row.get("components") or [])
    walk(raw)
    return raw


def _message(raw):
    return SimpleNamespace(content="", attachments=[], _state=MagicMock(), components=[
        discord.components._component_factory(c, MagicMock()) for c in raw])


def test_discord_py_still_does_not_know_rows_itself():
    assert K.COLLAPSIBLE not in {t.value for t in discord.ComponentType}


def test_rows_are_sent_as_discord_wants_them():
    [view] = card.views(_spec())
    rows = view.to_components()[0]["components"][1]
    assert rows["type"] == 24
    first = rows["items"][0]
    assert first["label"] == "🧠 Working on it · Making the chart"
    assert first["description"] == "3 steps · 1 search"
    assert [c["type"] for c in first["components"]] == [10, 14, 10, 13]
    assert "description" not in rows["items"][1] and "expanded" not in first
    assert view.file_names() == {"full-log.txt"}


def test_a_finished_card_reads_back_its_rows_lines_and_what_they_keep():
    raw = _raw(_spec())
    message = _message(raw)
    want = ["The goal", "🧠 Working on it · Making the chart · 3 steps · 1 search",
            "**Request:** a chart", "Second"]
    assert card.texts_of(message) == want
    assert K.raw_texts(raw) == want  # the message search reads the same
    assert card.kind_of(message) == K.NOTICE


def test_a_running_card_reads_the_same_however_far_it_is():
    one = card.texts_of(_message(_raw(_spec(working=True))))
    spec = _spec(working=True, label="🧠 Working on it · Something else")
    spec.label = "step 4 of 4"
    spec.body[1] = K.Rows(spec.body[1].rows[:1])
    assert card.texts_of(_message(_raw(spec))) == one == [
        "The goal", "**Request:** a chart", K.STILL_WORKING]
    assert K.raw_texts(_raw(spec)) == one


def test_a_file_in_a_row_is_found():
    raw = _raw(_spec())
    assert [f.filename for f in card.files_of(_message(raw))] == ["full-log.txt"]
    assert msf._file_names({"components": raw}) == ["full-log.txt"]


def test_a_button_under_rows_still_works_when_discord_py_rebuilds_the_card():
    # A press on a DynamicItem rebuilds the view from the message; an unknown
    # item above the button used to end the press with nothing done.
    spec = _spec()
    spec.body.append(K.Buttons((discord.ui.Button(label="Cancel", custom_id="workflow:a:cancel"),)))
    message = _message(_raw(spec))
    view = discord.ui.LayoutView.from_message(message, timeout=None)
    assert [i.custom_id for i in view.walk_children() if isinstance(i, discord.ui.Button)] == [
        "workflow:a:cancel"]
    assert view.to_components()[0]["components"][1]["type"] == 24
    repr(message.components), repr(view.children)


@pytest.mark.parametrize("text, want", [
    ("**Bold** `code`\nnext", "Bold code next"), ("### Shout", "Shout"),
    ("snake_case and __init__", "snake_case and init"), ("3 * 4", "3 * 4"),
    ("[a page](https://a.example)", "a page")])
def test_a_rows_line_is_plain_text(text, want):
    assert K.row_text(text) == want


def test_a_rows_line_and_an_empty_row_fit_discord():
    assert K.units(K.row_text("🧠 " * 80)) <= K.MAX_ROW_LABEL
    row = K.row("", [K.Text("  ")])
    assert row.label and row.blocks


def test_what_is_in_rows_counts_and_the_rows_do_not():
    rows = K.Rows((K.row("a", [K.Text("12345"), K.Divider()]), K.row("b", [K.Text("678")])))
    assert K._chars(rows) == 8 and K._components(rows) == 4
    assert [len(b.rows) for b in K.in_rows([K.row(str(i), [K.Text("x")]) for i in range(23)])] == [10, 10, 3]


# --- what the persona and the brain are told of earlier work -------------------------

def _history(spec) -> list:
    """The card through the real prompt code: posted, fetched, formatted."""
    from classes.message_handler import MessageHandler
    handler = MessageHandler.__new__(MessageHandler)
    handler.client = SimpleNamespace(user=SimpleNamespace(id=42))
    message = _message(_raw(spec))
    message.author = SimpleNamespace(id=42, name="Bot")
    message.embeds, message.poll, message.type = [], None, discord.MessageType.default
    return handler._format_group(message, [])


@pytest.mark.asyncio
async def test_a_follow_up_finds_the_request_and_the_result_of_a_finished_job():
    from classes import brain
    from classes.brain_progress import BrainProgress
    progress = BrainProgress(MagicMock(send=AsyncMock(return_value=MagicMock(edit=AsyncMock()))),
                             "Chart the sales " + "in detail " * 80)  # a long request
    tool = SimpleNamespace(name="attach_file")
    await progress.on_tool_start(SimpleNamespace(tool_arguments='{"path": "a.png"}'), None, tool)
    await progress.finalize(result="Made sales.png.\n- Sales doubled in May.")
    [entry] = _history(progress.spec())
    for seen in (entry["content"], brain.history_text([entry])):
        assert "Chart the sales" in seen and "Sales doubled in May." in seen
        assert "Attaching" not in seen  # never the steps


@pytest.mark.asyncio
async def test_a_follow_up_finds_what_each_step_of_a_workflow_found():
    from classes import brain, workflow_board as wb
    board = wb.Board(card.LiveCard(None), lambda: wb.Head(label="🧵 Plan · finished", colour=K.OK),
                     interval=3600)
    board.row("s1", "Prices", "Research").end(wb.DONE, "Found 1 fact", "- It costs $199")
    board._over = True
    [entry] = _history(board.spec())
    for seen in (entry["content"], brain.history_text([entry])):
        assert "✅ Prices" in seen and "It costs $199" in seen
