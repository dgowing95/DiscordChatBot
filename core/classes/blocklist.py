"""Users the bot ignores completely (BLOCKED_USER_IDS; chart: blockedUserIds).

A blocked user cannot reach the bot in any way, and is never told so: no
reply, card, reaction or "busy" notice. Their messages are dropped at the top
of on_message (before anything can react to them), every interaction they make
(slash commands, autocomplete, buttons, modals) is dropped before discord.py
sees it (gate_interactions), their speech in a call is not heard, schedules and
rules they last edited are suspended quietly, and their messages, files and
poll votes are left out of what the bot reads for others (history, chat files,
message search). In a call the sidecar is told to ignore them, and they do not
count as someone the bot stays in the call for.

History filtering keeps the anchored policy honest: window_decision still sees
a blocked user's messages (so a burst of them refreshes the window rather than
freezing it), only the kept window leaves them out, and a sliding read looks
up to BLOCKED_SCAN_EXTRA messages further back so they cannot empty it.

Discord itself shows a blocked user "the application did not respond" for an
interaction left unanswered; that is Discord's message, not the bot's. Slash
commands cannot be hidden from one user with a bot token.

The list is read from the environment on every check (a short string, so this
is cheap), which is what lets tests use monkeypatch. Pure: stdlib only.
"""
import logging
import os

logger = logging.getLogger(__name__)


class InvalidBlocklist(ValueError):
    """An entry of BLOCKED_USER_IDS is not a Discord user id."""


def parse(raw: str | None) -> frozenset[int]:
    """Comma- or whitespace-separated Discord ids. A typo raises, never skips:
    a skipped entry would leave someone meant to be blocked unblocked."""
    ids = set()
    for part in (raw or "").replace(",", " ").split():
        # The shape the voice sidecar accepts (5-25 digits), with no leading
        # zero, which int() would drop and leave too short for it.
        if not (part.isascii() and part.isdigit() and 5 <= len(part) <= 25 and part[0] != "0"):
            raise InvalidBlocklist(f"BLOCKED_USER_IDS: {part!r} is not a Discord user id")
        ids.add(int(part))
    return frozenset(ids)


def blocked_ids() -> frozenset[int]:
    return parse(os.environ.get("BLOCKED_USER_IDS"))


def check() -> str | None:
    """The startup check: an error message for an invalid list, else None."""
    try:
        count = len(blocked_ids())
    except InvalidBlocklist as exc:
        return str(exc)
    if count:
        logger.info(f"Blocking {count} user(s) (BLOCKED_USER_IDS)")
    return None


def is_blocked(user_id) -> bool:
    if user_id is None:
        return False
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return False
    # An invalid list raises here rather than blocking nobody (startup
    # checks it first, so only a bypassed check gets this far).
    return user_id in blocked_ids()


def author_blocked(message) -> bool:
    """Whether a Discord message (or anything with .author.id) is a blocked user's."""
    return is_blocked(getattr(getattr(message, "author", None), "id", None))


def raw_author_blocked(message) -> bool:
    """Whether a raw Discord API message dict is a blocked user's."""
    author = message.get("author") if isinstance(message, dict) else None
    return is_blocked(author.get("id")) if isinstance(author, dict) else False


def interaction_user_id(data):
    """The user of a raw INTERACTION_CREATE payload: `member.user` in a
    server, `user` elsewhere. None when the payload has neither."""
    if not isinstance(data, dict):
        return None
    member = data.get("member")
    user = member.get("user") if isinstance(member, dict) else None
    if not isinstance(user, dict):
        user = data.get("user")
    return user.get("id") if isinstance(user, dict) else None


def gate_interactions(parsers: dict) -> None:
    """Wraps discord.py's INTERACTION_CREATE parser so a blocked user's
    interactions are dropped before any command, view or modal sees them.

    The one place every interaction passes (discord.py has no public hook
    ahead of its views), so a button added later is covered too. The parser
    dict is discord.py's ConnectionState.parsers, shared with the gateway;
    blocklist_tests.py pins it against the installed discord.py, so an
    upgrade that moves it fails a test rather than unblocking anyone."""
    original = parsers["INTERACTION_CREATE"]
    if getattr(original, "_blocklist_gate", False):
        return

    def gated(data):
        if is_blocked(interaction_user_id(data)):
            logger.debug("Ignored an interaction from a blocked user")
            return None
        return original(data)

    gated._blocklist_gate = True
    parsers["INTERACTION_CREATE"] = gated
