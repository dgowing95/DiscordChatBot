"""classes/work_log.py: a run's steps, how they fit a card, and the full log."""
import re

import pytest

from classes import card_kit as K, work_log as W

ROOMS = (0, 1, 30, 100, 400, 2000, 20_000)
_MASKED = re.compile(r"\[[^\]\n]*\]\([^)\s]*\)")


def _command(log, n=0, output="done", cmd=None, code=0):
    step = log.add(W.COMMAND, f"💻 Ran a Python script {n}", state=W.RUNNING,
                   cmd=cmd or f"python step_{n}.py")
    step.add_output(output)
    step.ended(code, None)
    return step


def _log(count=6, **kwargs):
    log = W.WorkLog()
    for n in range(count):
        _command(log, n, **kwargs)
    return log


def test_the_counts_name_each_kind_and_say_one_in_the_singular():
    log = W.WorkLog()
    assert log.counts() == ""
    log.add(W.SEARCH, "🔎 Searched")
    assert log.counts() == "1 step · 1 search"
    for kind in (W.SEARCH, W.PAGE, W.PAGE, W.MESSAGES, W.COMMAND, W.FILE, W.SKILL, W.OTHER):
        log.add(kind, "x")
    assert log.counts() == ("9 steps · 2 searches, 2 pages, 1 message lookup, 1 command, "
                            "1 file, 1 skill")
    other = W.WorkLog()
    other.add(W.OTHER, "📊 Posted a poll")
    assert other.counts() == "1 step"


def test_with_room_enough_every_command_shows_its_text_and_output():
    log = _log(2)
    text, cut = log.text(4000)
    assert "```sh\npython step_0.py\n```\n```\ndone\n```" in text
    assert text.index("step_0.py") < text.index("step_1.py") and not cut


def test_with_less_room_the_lines_alone_are_kept():
    log = _log(5, output="o" * 300)
    text, cut = log.text(400)
    assert "```" not in text and cut
    assert text.split("\n") == [f"💻 Ran a Python script {n} · ✅" for n in range(5)]


def test_with_no_room_for_every_line_the_newest_stay_and_the_earlier_are_counted():
    log = _log(40)
    text, cut = log.text(200)
    lines = text.split("\n")
    assert cut and lines[-1].startswith("💻 Ran a Python script 39")
    assert lines[0] == f"-# {40 - (len(lines) - 1)} earlier steps"
    assert log.text(200, logged=True)[0].split("\n")[0].endswith("earlier steps in the full log")


def test_steps_dropped_from_memory_are_counted_as_earlier_ones(monkeypatch):
    monkeypatch.setattr(W, "MAX_STEPS", 3)
    log = _log(5)
    assert len(log.steps) == 3 and len(log) == 5 and log.dropped == 2
    assert log.counts().startswith("5 steps")
    text, cut = log.text(4000)
    assert text.startswith("-# 2 earlier steps\n💻 Ran a Python script 2") and cut
    assert "(2 earlier steps were not kept)" in W.log_text("q", "r", log)


@pytest.mark.parametrize("room", ROOMS)
def test_the_steps_never_take_more_than_their_room(room):
    log = W.WorkLog()
    for n in range(12):
        _command(log, n, output="```\n😀 out\n```\n" * 30, cmd="echo '```' 😀\n" * 30)
        log.add(W.SEARCH, f"🔎 Searched **{'😀' * 40}**")
    for logged in (False, True):
        text, _cut = log.text(room, logged)
        assert K.units(text) <= max(room, 0)
        assert text.count("```") % 2 == 0


def test_one_step_wider_than_the_room_is_trimmed_or_left_out():
    log = W.WorkLog()
    log.add(W.OTHER, "😀" * 150 + " end")
    for room in (1, 30, 100):
        text, cut = log.text(room)
        assert K.units(text) <= room and cut


def test_a_long_line_with_links_never_leaves_half_a_link():
    log = W.WorkLog()
    links = " · ".join(f"[site{n}](https://example.com/{'a' * 90})" for n in range(10))
    step = log.add(W.SEARCH, "🔎 Searched **x** " + links)
    assert K.units(step.text) <= W.LINE_CHARS and "](" not in step.text
    # a lookup updated while it runs replaces the line without add()
    step.text = "🔎 Searched **x** " + links
    for room in (30, 100, 400, 1200, 2000):
        text, _cut = log.text(room)
        assert text.count("](") == len(_MASKED.findall(text))
        assert K.units(text) <= room


@pytest.mark.parametrize("kwargs, cut", [
    ({}, False),
    ({"cmd": "x" * (W.SHOWN_CMD_CHARS + 1)}, True),
    ({"output": "x" * (W.SHOWN_OUTPUT_CHARS + 1)}, True),
])
def test_what_the_card_leaves_out_of_a_command_is_flagged(kwargs, cut):
    assert _log(1, **kwargs).text(4000)[1] is cut


def test_typed_input_is_only_in_the_log_so_it_is_flagged():
    log = _log(1)
    log.steps[0].add_input("y\n")
    assert log.text(4000)[1] and "typed in: y" in W.log_text("q", "r", log)


def test_output_keeps_its_newest_part_and_a_fence_in_it_stays_shut():
    log = _log(1, output="old " * 500 + "```NEWEST")
    text, _cut = log.text(4000)
    assert "ˋˋˋNEWEST" in text and text.count("old ") < 500 and text.count("```") == 4


def test_closing_ends_whatever_still_runs():
    log = W.WorkLog()
    command = log.add(W.COMMAND, "💻 Running sleep", state=W.RUNNING, cmd="sleep 9")
    other = log.add(W.OTHER, "📊 Posted a poll", state=W.RUNNING)
    assert command.line().endswith("⏳")
    log.close()
    assert command.state == W.FAILED and other.state == W.OK


def test_the_log_has_everything_the_card_may_leave_out():
    log = W.WorkLog()
    log.add(W.PAGE, "🌐 Read [a page](https://example.com/a)")
    step = _command(log, 1, output="boom\n" + "x" * 3000 + "\nlast", cmd="python a.py\n# " + "y" * 900,
                    code=2)
    step.add_input("yes please")
    request = "chart it " * 200
    text = W.log_text(request, "Made chart.png.", log, title="A job")
    assert text.startswith("A job\n\nREQUEST\n" + request.strip())
    assert "RESULT\nMade chart.png." in text
    assert "a page <https://example.com/a>" in text and "**" not in text
    assert "$ python a.py\n# " + "y" * 900 in text
    assert "typed in: yes please" in text and "x" * 3000 + "\nlast" in text and "(exit 2)" in text
    empty = W.log_text("", "", W.WorkLog())
    assert "RESULT\n(none)" in empty and "STEPS\n(none)" in empty


def test_the_log_file_is_capped_and_keeps_its_end():
    data = W.log_bytes("a" * W.LOG_BYTES + "THE END")
    assert data.endswith(b"THE END") and data.startswith(b"(the start was cut)")
    assert len(data) <= W.LOG_BYTES + 100
    assert W.log_bytes("short") == b"short"


def test_a_cut_log_file_is_still_text():
    W.log_bytes("€" * W.LOG_BYTES).decode("utf-8")


def test_the_result_names_the_files_and_what_was_posted_before_the_facts():
    text = W.result_text(["Sales rose.", "  Twice\nover. "], ["a.png", "b.csv", "c.txt"], ["a poll"],
                         "Note.")
    assert text == ("Made a.png, b.csv and c.txt. Posted a poll. Note.\n- Sales rose.\n"
                    "- Twice over.")
    assert W.result_text() == ""


def test_the_result_stays_within_its_limit():
    text = W.result_text(["first fact"] + ["x" * 100] * 30, ["a.png"], limit=200)
    assert K.units(text) <= 200 and text.startswith("Made a.png.\n- first fact")
    for long in (W.result_text(["😀 word " * 400], limit=200),
                 W.result_text([], ["name " * 20 + ".png"] * 20, limit=200)):
        assert long and K.units(long) <= 200
