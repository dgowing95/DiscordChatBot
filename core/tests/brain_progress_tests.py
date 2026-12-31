"""classes/brain_progress.py: the brain's card (one closed row holding the
request, every step and the result), the hooks that feed it, and the status
line on it."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from card_rows_tests import _message, _raw
from classes import brain_status, card, card_kit as K, tool_cards, work_log
from classes.brain_progress import BrainProgress, parse_exec_result
from classes.tool_cards import BRAIN_DONE, BRAIN_NOT_FINISHED, BRAIN_STOPPED, BRAIN_WORKING


# ---------------------- parse_exec_result ----------------------

def test_parse_exec_result_exited():
    result = (
        "Chunk ID: ab12cd\n"
        "Wall time: 0.1234 seconds\n"
        "Process exited with code 0\n"
        "Output:\n"
        "hello world"
    )
    assert parse_exec_result(result) == {
        "output": "hello world", "exit_code": 0, "process_id": None,
    }


def test_parse_exec_result_still_running():
    result = (
        "Chunk ID: ef56ab\n"
        "Wall time: 10.0001 seconds\n"
        "Process running with session ID 7\n"
        "Output:\n"
        "partial\n"
        "more"
    )
    assert parse_exec_result(result) == {
        "output": "partial\nmore", "exit_code": None, "process_id": 7,
    }


def test_parse_exec_result_nonzero_exit_and_truncation():
    result = (
        "Chunk ID: aa00bb\n"
        "Wall time: 1.0000 seconds\n"
        "Process exited with code 2\n"
        "Original token count: 999\n"
        "Output:\n"
        "boom"
    )
    parsed = parse_exec_result(result)
    assert parsed["output"] == "boom"
    assert parsed["exit_code"] == 2
    assert parsed["process_id"] is None


def test_parse_exec_result_without_output_header():
    parsed = parse_exec_result("Command timed out after 10.000 seconds.")
    assert parsed == {
        "output": "Command timed out after 10.000 seconds.",
        "exit_code": None,
        "process_id": None,
    }


def test_parse_exec_result_empty_output():
    parsed = parse_exec_result("Chunk ID: x\nWall time: 0.1 s\nOutput:\n")
    assert parsed["output"] == ""


def test_parse_exec_result_non_string():
    parsed = parse_exec_result(object())
    assert parsed["exit_code"] is None
    assert parsed["process_id"] is None
    assert isinstance(parsed["output"], str)


# ---------------------- helpers ----------------------

def _tool(name: str):
    tool = MagicMock()
    tool.name = name
    return tool


def _ctx(args=None, call_id=None):
    ctx = MagicMock()
    ctx.tool_arguments = args if isinstance(args, str) else json.dumps(args or {})
    ctx.tool_call_id = call_id
    return ctx


def _channel():
    message = MagicMock()
    message.edit = AsyncMock()
    channel = MagicMock()
    channel.send = AsyncMock(return_value=message)
    return channel, message


def _progress(channel, request="t", **kwargs):
    kwargs.setdefault("edit_interval", 0)
    return BrainProgress(channel, request, **kwargs)


async def _settle(progress):
    """Waits for the background edit, if one is due."""
    if progress._editor._task is not None:
        await progress._editor._task


async def _start(progress, name, args=None, call_id=None):
    await progress.on_tool_start(_ctx(args, call_id), None, _tool(name))
    await _settle(progress)


async def _end(progress, name, result, args=None, call_id=None):
    await progress.on_tool_end(_ctx(args, call_id), None, _tool(name), result)
    await _settle(progress)


async def _run(progress, cmd, output="ok", code=0, call_id=None):
    await _start(progress, "exec_command", {"cmd": cmd}, call_id)
    await _end(progress, "exec_command", f"Process exited with code {code}\nOutput:\n{output}",
               {"cmd": cmd}, call_id)


def _row(view):
    [rows] = view.blocks
    [row] = rows.rows
    return row


def _inside(view) -> str:
    return "\n".join(b.content for b in _row(view).blocks if isinstance(b, K.Text))


def _last(message):
    """The view of the most recent edit."""
    return message.edit.await_args_list[-1].kwargs["view"]


def _shown(channel, message):
    """The card as it looks now."""
    return _last(message) if message.edit.await_count else channel.send.await_args.kwargs["view"]


# ---------------------- when the card opens ----------------------

@pytest.mark.asyncio
async def test_a_call_that_only_makes_a_poll_posts_no_card():
    channel, _ = _channel()
    progress = _progress(channel, "poll us")
    await progress.on_llm_start(None, None, "sys", [])
    await _start(progress, "create_poll")
    await _end(progress, "create_poll", "posted")
    keep = AsyncMock()
    await progress.finalize(ok=True, result="Posted a poll.", keep_log=keep)
    channel.send.assert_not_awaited()
    assert progress.started is False and progress.log.counts() == "1 step"


@pytest.mark.asyncio
@pytest.mark.parametrize("spec, line", [
    (tool_cards.web_search_card("oslo"), "🔎 Searched **oslo**"),
    (tool_cards.page_card("https://example.com/a"), "🌐 Read [example.com › a]"),
    (tool_cards.message_search_card(tool_cards.SEARCHING_MESSAGES, "**“trip”** in this server"),
     "🔍 Searched messages: **“trip”**"),
    (tool_cards.skill_card(tool_cards.SKILL_USED, "weekly-digest"),
     "📖 Used the skill **weekly-digest**"),
])
async def test_a_lookup_opens_the_card_once(spec, line):
    channel, message = _channel()
    progress = _progress(channel)
    ctx = {"channel": channel, card.STEPS: progress}
    await card.step_notice(ctx, spec)
    channel.send.assert_awaited_once()
    assert line in _inside(channel.send.await_args.kwargs["view"])
    await card.step_notice(ctx, spec)
    await _settle(progress)
    channel.send.assert_awaited_once()
    assert _inside(_last(message)).count(line) == 2
    await progress.finalize()


@pytest.mark.asyncio
@pytest.mark.parametrize("name, args", [("exec_command", {"cmd": "ls"}),
                                        ("attach_file", {"path": "out/a.png"})])
async def test_the_first_command_or_file_opens_the_card_once(name, args):
    channel, _ = _channel()
    progress = _progress(channel, "print 42")
    await _start(progress, name, args)
    await _start(progress, name, args)
    channel.send.assert_awaited_once()
    kwargs = channel.send.await_args.kwargs
    assert "content" not in kwargs and "embeds" not in kwargs
    assert kwargs["view"].kind == K.NOTICE and kwargs["view"].colour == K.WORKING
    assert progress.started is True
    await progress.finalize()


@pytest.mark.asyncio
async def test_two_lookups_at_once_post_one_card():
    async def send(**kwargs):
        await asyncio.sleep(0.01)  # the post takes a while
        return MagicMock(edit=AsyncMock())

    channel = MagicMock()
    channel.send = AsyncMock(side_effect=send)
    progress = _progress(channel)
    ctx = {card.STEPS: progress}
    await asyncio.gather(card.step_notice(ctx, tool_cards.web_search_card("one")),
                         card.step_notice(ctx, tool_cards.web_search_card("two")))
    await _settle(progress)
    channel.send.assert_awaited_once()
    assert "**two**" in _inside(progress.card.message.edit.await_args.kwargs["view"])
    await progress.finalize()


@pytest.mark.asyncio
async def test_a_lookups_step_says_how_it_ended():
    channel, message = _channel()
    progress = _progress(channel)
    ctx = {card.STEPS: progress}
    live = await card.step_notice(ctx, tool_cards.web_search_card("oslo"))
    live.show_soon(tool_cards.web_search_card("oslo", [("Yr", "https://yr.no/x")]))
    await _settle(progress)
    assert "Read 1 page · [yr.no](https://yr.no/x)" in _inside(_last(message))
    assert len(progress.log) == 1
    await progress.finalize()


@pytest.mark.asyncio
async def test_the_card_is_one_row_saying_what_it_is_doing_and_how_far_it_is():
    channel, message = _channel()
    progress = _progress(channel, "print   42\nplease", files=["a.csv"])
    await _run(progress, "python a.py")
    view = _shown(channel, message)
    row = _row(view)
    assert row.label == f"{BRAIN_WORKING} · Running a Python script"
    assert row.description == "1 step · 1 command"
    assert row.blocks[0] == K.Text("**Request:** print 42 please\n-# 📎 a.csv", keep=True)
    assert "💻 Ran a Python script · ✅\n```sh\npython a.py\n```\n```\nok\n```" in _inside(view)
    await progress.finalize()


# ---------------------- commands ----------------------

@pytest.mark.asyncio
async def test_two_commands_at_once_get_their_own_output():
    channel, message = _channel()
    progress = _progress(channel)
    await _start(progress, "exec_command", {"cmd": "echo one"}, "a")
    await _start(progress, "exec_command", {"cmd": "echo two"}, "b")
    await _end(progress, "exec_command", "Process exited with code 2\nOutput:\nONE",
               {"cmd": "echo one"}, "a")
    one, two = progress.log.steps
    assert (one.output, one.state, two.output, two.state) == (
        "ONE", work_log.FAILED, "", work_log.RUNNING)
    text = _inside(_last(message))
    assert text.index("echo one") < text.index("ONE") < text.index("echo two")
    await progress.finalize()


@pytest.mark.asyncio
async def test_what_is_typed_and_polled_goes_to_the_command_with_that_session():
    channel, _ = _channel()
    progress = _progress(channel)
    for name, session in (("python a.py", 3), ("python b.py", 4)):
        await _start(progress, "exec_command", {"cmd": name}, name)
        await _end(progress, "exec_command",
                   f"Process running with session ID {session}\nOutput:\n", {"cmd": name}, name)
    await _start(progress, "write_stdin", {"session_id": 3, "chars": "yes\n"})
    await _end(progress, "write_stdin", "Process exited with code 0\nOutput:\nbye",
               {"session_id": 3})
    first, second = progress.log.steps
    assert (first.stdin, first.output, first.state) == ("yes", "bye", work_log.OK)
    assert first.text == "💻 Ran a Python script"
    assert (second.stdin, second.output, second.state) == ("", "", work_log.RUNNING)
    await progress.finalize()


@pytest.mark.asyncio
async def test_a_poll_with_nothing_new_changes_nothing():
    channel, message = _channel()
    progress = _progress(channel)
    await _start(progress, "exec_command", {"cmd": "sleep 5"}, "a")
    edits = message.edit.await_count
    with patch.object(progress, "changed") as changed:
        await _end(progress, "write_stdin", "Process running with session ID 3\nOutput:\n",
                   {"session_id": 3})
        changed.assert_not_called()
    assert message.edit.await_count == edits and len(progress.log) == 1
    await progress.finalize()


# ---------------------- edits and the end ----------------------

@pytest.mark.asyncio
async def test_edits_wait_for_their_interval_and_the_end_is_always_written():
    channel, message = _channel()
    progress = _progress(channel, edit_interval=3600)
    await progress.on_tool_start(_ctx({"cmd": "echo a"}), None, _tool("exec_command"))
    await progress.on_tool_start(_ctx({"cmd": "echo b"}), None, _tool("exec_command"))
    await asyncio.sleep(0.01)
    message.edit.assert_not_awaited()
    await progress.finalize()
    message.edit.assert_awaited_once()
    assert "echo b" in _inside(_last(message))


@pytest.mark.asyncio
async def test_nothing_lands_on_the_card_after_it_ended():
    channel, message = _channel()
    progress = _progress(channel, edit_interval=0.05)
    await progress.on_tool_start(_ctx({"cmd": "echo a"}), None, _tool("exec_command"))
    await progress.on_tool_start(_ctx({"cmd": "echo b"}), None, _tool("exec_command"))
    await progress.finalize()  # with an edit still waiting
    await progress.on_tool_start(_ctx({"cmd": "echo late"}), None, _tool("exec_command"))
    await asyncio.sleep(0.1)
    message.edit.assert_awaited_once()
    assert _row(_last(message)).label.startswith(BRAIN_DONE)


@pytest.mark.asyncio
async def test_finalize_is_idempotent():
    channel, message = _channel()
    progress = _progress(channel)
    await _start(progress, "attach_file", {"path": "a"})
    await progress.finalize()
    await progress.finalize(ok=False)
    assert message.edit.await_count == 1
    assert _row(_last(message)).label.startswith(BRAIN_DONE)


@pytest.mark.asyncio
@pytest.mark.parametrize("ok, stopped, label, colour", [
    (True, False, f"{BRAIN_DONE} in 2 min", K.OK),
    (False, True, BRAIN_STOPPED, K.FAIL),
    (False, False, BRAIN_NOT_FINISHED, K.WARN),
])
async def test_the_end_says_how_it_went(ok, stopped, label, colour):
    channel, message = _channel()
    times = iter([1000, 1130])
    progress = _progress(channel, clock=lambda: next(times))
    await _start(progress, "exec_command", {"cmd": "sleep 9"})
    await progress.finalize(ok=ok, stopped=stopped, note="⚠️ A note.", result="Made a.png.")
    view = _last(message)
    assert _row(view).label == label and view.colour == colour
    assert K.Text("**Result:** ⚠️ A note.\nMade a.png.", keep=True) in _row(view).blocks
    assert "⏳" not in _inside(view)


@pytest.mark.asyncio
async def test_the_full_log_is_attached_only_when_something_was_left_out():
    for output, attached in (("ok", False), ("x" * 2000, True)):
        channel, message = _channel()
        progress = _progress(channel)
        await _run(progress, "python a.py", output=output)
        keep = AsyncMock()
        await progress.finalize(keep_log=keep)
        kwargs = message.edit.await_args.kwargs
        assert ("attachments" in kwargs) is attached
        assert (K.FileRef(work_log.LOG_NAME) in _row(kwargs["view"]).blocks) is attached
        if attached:
            [file] = kwargs["attachments"]
            assert file.filename == work_log.LOG_NAME and output.encode() in file.fp.read()
        # the job's folder gets it either way
        keep.assert_awaited_once()
        assert "python a.py" in keep.await_args.args[0] and output in keep.await_args.args[0]


@pytest.mark.asyncio
async def test_a_long_request_alone_attaches_the_log():
    channel, message = _channel()
    progress = _progress(channel, "word " * 1000)
    await _start(progress, "attach_file", {"path": "a"})
    await progress.finalize()
    assert work_log.LOG_NAME in progress._attached


@pytest.mark.asyncio
async def test_steps_left_out_of_the_card_always_come_with_the_log():
    # Long file names take room in the card too.
    for count in range(30, 70):
        channel, _ = _channel()
        progress = _progress(channel, files=["n" * 60 + ".csv"] * 10, edit_interval=3600)
        await progress.on_tool_start(_ctx({"path": "a"}), None, _tool("attach_file"))
        for _ in range(count):
            progress.log.add(work_log.OTHER, "📊 " + "s" * 60)
        await progress.finalize()
        shown = "\n".join(b.content for b in progress.spec().body[0].rows[0].blocks
                          if isinstance(b, K.Text))
        if "earlier step" in shown:
            assert work_log.LOG_NAME in progress._attached, f"{count} steps"


@pytest.mark.asyncio
async def test_a_log_that_cannot_be_kept_does_not_fail_the_end():
    channel, message = _channel()
    progress = _progress(channel)
    await _start(progress, "attach_file", {"path": "a"})
    keep = AsyncMock(side_effect=OSError("disk full"))
    await progress.finalize(keep_log=keep)
    keep.assert_awaited_once()
    assert _row(_last(message)).label.startswith(BRAIN_DONE)


@pytest.mark.asyncio
async def test_a_failed_send_never_breaks_the_run():
    channel = MagicMock()
    channel.send = AsyncMock(side_effect=Exception("no permissions"))
    progress = _progress(channel)
    await progress.on_tool_start(_ctx({"cmd": "echo a"}), None, _tool("exec_command"))
    await progress.on_tool_start(_ctx({"cmd": "echo b"}), None, _tool("exec_command"))
    await progress.finalize()


@pytest.mark.asyncio
async def test_a_failed_edit_never_breaks_the_run():
    channel, message = _channel()
    message.edit = AsyncMock(side_effect=Exception("rate limited"))
    progress = _progress(channel)
    await progress.on_tool_start(_ctx({"cmd": "echo a"}), None, _tool("exec_command"))
    await progress.on_tool_start(_ctx({"cmd": "echo b"}), None, _tool("exec_command"))
    await asyncio.sleep(0.01)  # the edit fails, then backs off
    await progress.finalize()
    assert message.edit.await_count >= 2


@pytest.mark.asyncio
async def test_a_deleted_card_is_sent_again_at_the_end():
    channel, message = _channel()
    message.edit = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "deleted"))
    progress = _progress(channel, edit_interval=3600)
    await progress.on_tool_start(_ctx({"cmd": "echo a"}), None, _tool("exec_command"))
    await progress.finalize(result="done")
    assert channel.send.await_count == 2
    assert "echo a" in _inside(channel.send.await_args.kwargs["view"])


@pytest.mark.asyncio
async def test_hooks_never_raise_on_garbage():
    channel, _ = _channel()
    progress = _progress(channel)
    await _start(progress, "exec_command", "not json")
    await _start(progress, "exec_command", "[1]")
    await _start(progress, "exec_command")  # no cmd
    await _end(progress, "exec_command", 12345)
    await _end(progress, "write_stdin", object())
    await progress.on_tool_start(None, None, None)
    await progress.on_tool_end(None, None, None, None)
    await progress.on_llm_start(None, None, "sys", [])
    assert await progress.step(None) is None
    progress.changed()
    await progress.finalize(note="done")
    channel.send.assert_not_awaited()


# ---------------------- size and reading back ----------------------

@pytest.mark.asyncio
async def test_the_card_always_fits_one_message():
    channel, _ = _channel()
    progress = _progress(channel, "# 😀 word\n" * 600, files=["a" * 80 + ".csv"] * 10,
                         edit_interval=3600)
    await progress.on_tool_start(_ctx({"path": "a"}), None, _tool("attach_file"))
    for i in range(200):
        step = progress.log.add(work_log.COMMAND, "💻 Ran a Python script", cmd="```" + "c" * 900)
        step.add_output("```\n😀 out\n" * 200)

    def check():
        spec = progress.spec()
        assert len(card.views(spec)) == 1 and K.measure(spec)[0] <= K.MAX_TEXT

    check()
    await progress.finalize(note="# " * 400, result="😀" * 900)
    check()


@pytest.mark.asyncio
async def test_while_it_works_the_bot_reads_back_the_same_however_far_it_is():
    channel, _ = _channel()
    progress = _progress(channel, "chart it", edit_interval=3600)
    await progress.on_tool_start(_ctx({"cmd": "echo 0"}), None, _tool("exec_command"))

    def read():
        return card.texts_of(_message(_raw(progress.spec())))

    first = read()
    assert first == ["**Request:** chart it", K.STILL_WORKING]
    for i in range(50):
        await progress.on_tool_start(_ctx({"cmd": f"echo {i}"}), None, _tool("exec_command"))
    assert read() == first
    await progress.finalize(result="Made a.png.")
    text = "\n".join(read())
    assert "chart it" in text and "Made a.png." in text and "echo" not in text


# ---------------------- the status line ----------------------

def _cmd(cmd: str):
    return {"cmd": cmd}


async def _line(progress):
    await progress._status_task
    await _settle(progress)


@pytest.mark.asyncio
async def test_the_first_post_already_says_what_it_is_doing_in_words():
    channel, _ = _channel()
    progress = _progress(channel, "make a gif")
    await _start(progress, "exec_command", _cmd("pip install pillow"))
    label = _row(channel.send.await_args.kwargs["view"]).label
    assert label == f"{BRAIN_WORKING} · Running pip"
    await progress.finalize()


@pytest.mark.asyncio
async def test_the_status_line_is_written_in_plain_words_and_goes_at_the_end():
    channel, message = _channel()
    progress = _progress(channel, "make a gif of a bee")
    progress.status_interval = 0
    complete = AsyncMock(return_value="installing python libraries.")
    with patch.object(brain_status._llm, "complete", complete):
        await _start(progress, "exec_command", _cmd("pip install pillow"))
        await _line(progress)
    assert _row(_last(message)).label == f"{BRAIN_WORKING} · Installing python libraries"
    asked = complete.await_args.args[0][1]["content"]
    assert "make a gif of a bee" in asked and "ran: pip install pillow" in asked
    await progress.finalize()
    assert "Installing" not in _row(_last(message)).label


@pytest.mark.asyncio
async def test_the_line_waits_out_its_interval_and_a_finished_call_writes_no_more():
    channel, _ = _channel()
    progress = _progress(channel)
    complete = AsyncMock(return_value="Creating the script")
    with patch.object(brain_status._llm, "complete", complete):
        await _start(progress, "exec_command", _cmd("cat > a.py << 'EOF'"))
        await _line(progress)  # the first line comes at once
        await _start(progress, "exec_command", _cmd("python a.py"))
        await _start(progress, "exec_command", _cmd("python a.py"))
        await progress.finalize()  # within the 30 s: the next line never comes
    assert complete.await_count == 1
    assert progress._status_task is None


@pytest.mark.asyncio
async def test_a_line_held_by_the_edit_throttle_still_reaches_the_card():
    # The card's first post has just used the edit budget; the written line
    # must wait for it, not be dropped (one long command brings no other edit).
    channel, message = _channel()
    progress = _progress(channel, "make a gif", edit_interval=0.2)
    progress.status_interval = 0
    with patch.object(brain_status._llm, "complete", AsyncMock(return_value="Rendering the frames")):
        await progress.on_tool_start(_ctx(_cmd("python render.py")), None, _tool("exec_command"))
        await _line(progress)
    assert "Rendering the frames" in _row(_last(message)).label
    await progress.finalize()


@pytest.mark.asyncio
async def test_while_the_side_call_fails_the_rule_written_line_follows_each_step():
    # The side call keeps failing (conftest): the card never keeps an old step.
    channel, message = _channel()
    progress = _progress(channel)
    progress.status_interval = 0
    await _start(progress, "attach_file", {"path": "in/a.csv"})
    await _line(progress)
    assert "Attaching" in _row(channel.send.await_args.kwargs["view"]).label
    await _start(progress, "exec_command", _cmd("python a.py"))
    await _line(progress)
    assert _row(_last(message)).label == f"{BRAIN_WORKING} · Running a Python script"
    await progress.finalize()


@pytest.mark.asyncio
async def test_once_the_side_call_wrote_a_line_a_rule_written_one_never_replaces_it():
    channel, _ = _channel()
    progress = _progress(channel)
    progress.status_interval = 0
    with patch.object(brain_status._llm, "complete", AsyncMock(return_value="Creating the script")):
        await _start(progress, "exec_command", _cmd("cat > a.py"))
        await _line(progress)
    await _start(progress, "exec_command", _cmd("python a.py"))
    await _line(progress)  # this one fails (conftest)
    assert progress.status == "Creating the script"
    await progress.finalize()


@pytest.mark.asyncio
async def test_the_first_line_comes_at_once_on_a_freshly_started_host(monkeypatch):
    # time.monotonic() may be under the interval just after a boot.
    from classes import brain_progress
    monkeypatch.setattr(brain_progress.time, "monotonic", lambda: 5.0)
    channel, _ = _channel()
    progress = _progress(channel)
    complete = AsyncMock(return_value="Creating the script")
    with patch.object(brain_status._llm, "complete", complete):
        await progress.on_tool_start(_ctx(_cmd("cat > a.py")), None, _tool("exec_command"))
        await progress._status_task
    complete.assert_awaited_once()
    await progress.finalize()


def test_the_status_prompt_stays_small_and_shows_the_shape():
    assert len(brain_status.PROMPT) <= 300, len(brain_status.PROMPT)
    assert "Installing python libraries" in brain_status.PROMPT


@pytest.mark.parametrize("raw, line", [
    ("Creating the script", "Creating the script"),
    ('"drawing the frames."', "Drawing the frames"),
    ("<think>hmm</think>\n- Building the GIF\n", "Building the GIF"),
    ("", None),
    ("I am now going to carefully install every single library this job needs", None),
    ("**Pinging <@123> about it**", "Pinging 123 about it"),
    ("Writing `make_gif.py`", "Writing make_gif.py"),
    ("__Rendering__ frames", "Rendering frames"),
])
def test_only_a_short_line_is_a_status(raw, line):
    assert brain_status.clean_status(raw) == line


def test_steps_read_as_what_was_done_and_polls_say_nothing():
    assert brain_status.step_text("exec_command", {"cmd": "pip install pillow"}) == \
        "ran: pip install pillow"
    assert brain_status.step_text("attach_file", {"path": "out/bee.gif"}) == \
        "sent the user the file out/bee.gif"
    assert brain_status.step_text("write_stdin", {"chars": ""}) is None
    assert brain_status.step_text("report", {}) is None
    assert len(brain_status.step_text("exec_command", {"cmd": "x" * 5000})) == brain_status.STEP_CHARS


def test_the_line_is_the_brains_work_on_the_background_lane(monkeypatch):
    monkeypatch.setenv("BRAIN_LLM_HOST", "https://brain.example")
    assert brain_status._config().host.startswith("https://brain.example")
    assert brain_status._llm.lane == "background"


@pytest.mark.asyncio
async def test_a_refused_log_file_never_leaves_the_card_working():
    channel, message = _channel()

    async def _edit(**kwargs):
        if kwargs.get("attachments"):
            raise RuntimeError("Missing Permissions")
    message.edit.side_effect = _edit
    progress = _progress(channel, "word " * 1000)  # long, so the log goes with it
    await _start(progress, "attach_file", {"path": "a"})
    keep = AsyncMock()
    await progress.finalize(keep_log=keep)
    row = _row(_last(message))
    assert row.label.startswith("🧠 Done") and K.FileRef(work_log.LOG_NAME) not in row.blocks
    keep.assert_awaited_once()


@pytest.mark.asyncio
async def test_half_an_emoji_never_breaks_the_end_of_a_run():
    channel, message = _channel()
    progress = _progress(channel, "a \ud83d chart")
    await _run(progress, "echo \ud83d", output="\ud83d", call_id="c")
    keep = AsyncMock()
    await progress.finalize(result="made \ud83d", keep_log=keep)
    view = _last(message)
    assert _row(view).label.startswith("🧠 Done")
    json.dumps(view.to_components(), ensure_ascii=False).encode("utf-8")  # what is sent
    keep.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_closed_card_says_why_the_run_stopped():
    channel, message = _channel()
    progress = _progress(channel)
    await _run(progress, "ls", call_id="c")
    await progress.finalize(ok=False, note="⚠️ It ran out of time and was stopped.")
    assert _row(_last(message)).description.startswith("⚠️ It ran out of time and was stopped · 1 step")


@pytest.mark.asyncio
async def test_a_run_cancelled_during_the_first_send_has_one_card():
    channel, message = _channel()
    sending, go = asyncio.Event(), asyncio.Event()

    async def _send(*args, **kwargs):
        sending.set()
        await go.wait()
        return message
    channel.send.side_effect = _send
    progress = _progress(channel)
    run = asyncio.create_task(_start(progress, "attach_file", {"path": "a"}))
    await sending.wait()
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    ending = asyncio.create_task(progress.finalize(ok=False))
    await asyncio.sleep(0)
    go.set()
    await ending
    assert channel.send.await_count == 1
    assert _row(_last(message)).label.startswith("🧠 Stopped")


@pytest.mark.asyncio
async def test_a_command_that_timed_out_is_not_shown_as_one_that_worked():
    channel, _ = _channel()
    progress = _progress(channel)
    await _start(progress, "exec_command", {"cmd": "sleep 99"}, "c")
    await _end(progress, "exec_command", "Command timed out after 10.000 seconds.", call_id="c")
    assert progress.log.steps[-1].line().endswith("❌")
    await progress.finalize()


@pytest.mark.asyncio
@pytest.mark.parametrize("session, answer", [
    (7, "Process exited with code 1\nOutput:\nwrite_stdin failed: PTY session not found: 7"),
    (5, "Process exited with code 1\nOutput:\nstdin is not available for this process. Start it with tty."),
    (None, "Tool call rejected: bad arguments")])
async def test_typing_that_failed_says_nothing_about_a_command(session, answer):
    channel, _ = _channel()
    progress = _progress(channel)
    await _start(progress, "exec_command", {"cmd": "python3 a.py"}, "c")
    await _end(progress, "exec_command", "Process running with session ID 5\nOutput:\n", call_id="c")
    await _run(progress, "ls", call_id="d")
    args = {"session_id": session, "chars": "x"}
    await _start(progress, "write_stdin", args)
    await _end(progress, "write_stdin", answer, args)
    running, done = progress.log.steps
    assert running.state == work_log.RUNNING and running.process_id == 5
    assert done.state == work_log.OK
    await progress.finalize()
