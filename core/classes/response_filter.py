"""Pure helpers for cleaning LLM output before it is sent to Discord.

A reasoning model delivers its internal thinking in one of two shapes, and
this module handles both:

  * Out of band, in the OpenAI-compatible ``reasoning_content`` field. This
    is what llama.cpp does by default (``--reasoning-format auto``) for a
    template with thinking enabled, and it is what our server actually
    returns: the visible ``content`` has no tags in it at all. The Agents
    SDK turns that field into a separate reasoning item on the run result,
    so it never reaches the final output text - see
    extract_reasoning_items, which pulls it back out.
  * Inline in the answer text, wrapped in an opening and a closing "think"
    tag (some models insert a tab after the angle bracket). This is what
    ``--reasoning-format none`` produces. strip_thinking removes those
    blocks from the visible answer and extract_thinking captures them.

Either way the captured reasoning is formatted as spoiler-hidden Discord
messages (format_thinking_for_discord) so it can still be sent, collapsed
by default.

Kept dependency-free (stdlib only) so it can be imported and tested
without the discord/agent SDKs - extract_reasoning_items duck-types the
SDK's run items rather than importing them.
"""
import re
from textwrap import wrap

from classes import runtime_settings

# Building the tag fragments as plain strings keeps this file easy to read
# and lets us match the tag with or without the tab after the bracket.
_T = "\\" + "t?"          # optional tab, as a regex escape sequence
OPEN = "<" + _T + "think>"
CLOSE = "</" + _T + "think>"

# Complete OPEN ... CLOSE blocks (possibly several, interleaved with content).
_THINKING_BLOCK_RE = re.compile(OPEN + r".*?" + CLOSE, re.DOTALL | re.IGNORECASE)
# Same, but capturing the inner reasoning text (for extract_thinking).
_THINKING_BLOCK_CAPTURE_RE = re.compile(OPEN + r"(.*?)" + CLOSE, re.DOTALL | re.IGNORECASE)
# An opening tag with no matching close tag: drop it and everything after,
# since whatever follows is (by definition) still part of the reasoning
# (typical when a response is truncated mid-thought at max_tokens).
_UNCLOSED_THINKING_RE = re.compile(OPEN + r"[\s\S]*$", re.IGNORECASE)
# Same, but capturing the trailing reasoning text (for extract_thinking).
_UNCLOSED_THINKING_CAPTURE_RE = re.compile(OPEN + r"([\s\S]*)$", re.IGNORECASE)
# A close tag with no open tag: drop just the tag.
_LONELY_CLOSE_TAG_RE = re.compile(CLOSE, re.IGNORECASE)


def show_thinking(env=None) -> bool:
    """SHOW_THINKING, the one parser of it: reasoning is only shown when this
    is on. On for 1, true, yes or on (any case); off for anything else, unset
    and blank included."""
    env = runtime_settings.env() if env is None else env
    return env.get("SHOW_THINKING", "").strip().lower() in ("1", "true", "yes", "on")


def strip_thinking(text: str) -> str:
    """Remove reasoning blocks (open/close "think" tags) from an LLM response.

    Handles the cases the old single-pass regex got wrong:
      * several reasoning blocks interleaved with real content
      * repeated open/close pairs inside one block
      * an unterminated opening tag (response cut off mid-thought)
      * a stray closing tag with no matching open tag
      * tag variants with/without the tab after the bracket
    """
    text = _THINKING_BLOCK_RE.sub("", text)
    text = _UNCLOSED_THINKING_RE.sub("", text)
    text = _LONELY_CLOSE_TAG_RE.sub("", text)
    return text.strip()


# A tool call written out as text, closed or cut off.
_TOOL_CALL_TEXT_RE = re.compile(r"<tool_call>[\s\S]*?(?:</tool_call>|$)", re.IGNORECASE)


def strip_tool_call_text(text: str) -> str:
    """Remove tool calls the model wrote as plain text.

    Only reachable when tools were sent with tool_choice "none" (the
    max-turns wrap-up): Strata then takes them out of the chat template, and
    a model that still wants one writes Qwen's <tool_call> markup into its
    answer instead (seen live), which would otherwise be posted as-is.
    """
    return _TOOL_CALL_TEXT_RE.sub("", text or "").strip()


def extract_thinking(text: str) -> str:
    """Collect the reasoning captured in open/close "think" tags, in order.

    Mirrors strip_thinking's tag handling (complete blocks, then an
    unterminated trailing open tag) but returns the captured text instead
    of discarding it, so it can still be sent to Discord (just hidden).
    """
    parts = [m.group(1) for m in _THINKING_BLOCK_CAPTURE_RE.finditer(text)]
    remainder = _THINKING_BLOCK_RE.sub("", text)
    unclosed = _UNCLOSED_THINKING_CAPTURE_RE.search(remainder)
    if unclosed:
        parts.append(unclosed.group(1))
    return "\n\n".join(p.strip() for p in parts if p.strip())


def extract_reasoning_items(items) -> str:
    """Collect reasoning text from an Agents SDK run's ``new_items``.

    When the server returns reasoning out of band (``reasoning_content``),
    the SDK's chat-completions converter drops it into its own reasoning
    item rather than into the assistant message, so it is absent from
    ``final_output`` and extract_thinking has nothing to find. This walks
    the run items and gathers it back.

    Every turn of a tool-calling run contributes its own reasoning item, so
    the result is joined in order rather than taken from the last one.

    Duck-typed on purpose (getattr, no SDK imports) to keep this module
    stdlib-only: an item is a reasoning item when its ``type`` says so, and
    its payload lives on ``raw_item`` in one of two normalized fields -
    ``content`` (per-block thinking text) or ``summary`` (where the
    converter puts ``reasoning_content``). Prefer ``content`` when both are
    populated; they are two views of the same thinking, not two halves.
    """
    parts: list = []
    for item in items or []:
        if getattr(item, "type", None) != "reasoning_item":
            continue
        raw = getattr(item, "raw_item", None)
        if raw is None:
            continue
        blocks = getattr(raw, "content", None) or getattr(raw, "summary", None) or []
        for block in blocks:
            text = getattr(block, "text", None)
            if text and text.strip():
                parts.append(text.strip())
    return "\n\n".join(parts)


# Discord spoiler markup (||...||) collapses text behind a "click to reveal"
# bar - the closest thing Discord has to a closed-by-default dropdown for a
# plain message. Wrapping it in a code block too keeps whitespace/formatting
# intact. Overhead per chunk: "||```\n" + "\n```||".
_SPOILER_CODE_PREFIX = "||```\n"
_SPOILER_CODE_SUFFIX = "\n```||"
_SPOILER_CODE_OVERHEAD = len(_SPOILER_CODE_PREFIX) + len(_SPOILER_CODE_SUFFIX)
DISCORD_CHUNK_SIZE = 2000
# A literal ``` inside the reasoning would close our code fence early; break
# it up with a zero-width space so it renders the same but can't terminate it.
_TRIPLE_BACKTICK_ESCAPE = "``​`"
# A tool-calling run reasons on every turn, so the collected thinking can be
# far longer than the single block a plain answer produces. Cap the follow-up
# messages so one long brain call cannot flood a channel; the tail is the
# part that explains the final answer, so keep that end and note the cut.
MAX_THINKING_CHUNKS = 4
_TRUNCATION_NOTE = "[... earlier reasoning truncated ...]\n"


def chunk_for_discord(text: str, limit: int = DISCORD_CHUNK_SIZE) -> list:
    """Split text into Discord-sendable pieces of at most `limit` characters.

    textwrap.wrap alone is not enough. We pass break_long_words=False so URLs,
    code and identifiers are not sliced mid-token, but that also means a
    whitespace-free run LONGER than `limit` comes back as a single oversized
    chunk: wrap("x" * 2600, 2000, break_long_words=False) returns one 2600-char
    string. channel.send() then rejects it with HTTPException, which unwinds
    past handle_message() into the worker's catch-all - so a reply containing
    one long URL or base64 blob cost the user the ENTIRE answer rather than
    just its formatting.

    Anything still over the limit after wrapping is therefore hard-split at the
    limit, and empty pieces are dropped so callers can send every element.
    """
    chunks: list = []
    for piece in wrap(text, limit, break_long_words=False, replace_whitespace=False):
        while len(piece) > limit:
            chunks.append(piece[:limit])
            piece = piece[limit:]
        if piece:
            chunks.append(piece)
    return chunks


def format_thinking_for_discord(thinking: str) -> list:
    """Wrap reasoning text into ready-to-send Discord message bodies.

    Each chunk is a spoiler-hidden code block, sized to fit Discord's
    2000-char message limit including the spoiler/code markup. At most
    MAX_THINKING_CHUNKS are returned (the last ones, with a note marking
    what was dropped). Returns [] when there is nothing to show.
    """
    thinking = thinking.strip()
    if not thinking:
        return []
    safe = thinking.replace("```", _TRIPLE_BACKTICK_ESCAPE)
    max_len = DISCORD_CHUNK_SIZE - _SPOILER_CODE_OVERHEAD
    chunks = chunk_for_discord(safe, max_len)
    if len(chunks) > MAX_THINKING_CHUNKS:
        chunks = chunks[-MAX_THINKING_CHUNKS:]
        chunks[0] = _TRUNCATION_NOTE + chunks[0][: max_len - len(_TRUNCATION_NOTE)]
    return [_SPOILER_CODE_PREFIX + chunk + _SPOILER_CODE_SUFFIX for chunk in chunks]


def filter_response(text: str, mention: str = "") -> str:
    """Clean a full LLM response before it is split into Discord-sized chunks.

    Drops mention artifacts, normalises whitespace and removes reasoning
    blocks. Pure function - safe to unit test without a live client.
    """
    if mention:
        text = text.replace("<@" + str(mention) + ">", "")
        # A leading "<@id>:" or "<@id> Name:" (one word starting with a
        # letter, not a URL scheme or a clock time). This was "^<@.*:" with
        # DOTALL, which cut a reply that opens by addressing someone up to
        # its LAST colon: a follow-up's "<@20> ... at 21:16 ... 0 votes" was
        # posted as "0".
        text = re.sub(r"^\s*<@!?\d+>\s*(?:[A-Za-z][\w.'-]{0,31}\s*)?:(?!//)", "", text)
    text = re.sub(r"\n\s*\n", "\n\n", text, flags=re.DOTALL)
    text = re.sub(r"Message from.*?:", "", text, flags=re.DOTALL)
    text = strip_thinking(text)
    return text.strip()

