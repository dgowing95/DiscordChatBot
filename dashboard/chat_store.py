"""A server's "Personality and chat" values (docs/admin-plan.md, 4.2 and 6.3):
the ones the bot's slash commands write, under the bot's own keys
(`dcb:<guild id>:<setting>`, not per instance). Read and written through
classes.config_manager, and written nowhere else in the dashboard.

A save is compare-and-set: the form carries a digest of the stored text it was
drawn with (`drawn`), since a browser would change a personality's line breaks
if the text itself came back. A changed field is one audit entry. Nothing is
posted in Discord.

What is stored is what the bot's own command stores, and an empty value removes
the key, which is the bot's default again.
"""
import hashlib
import math
import re
from dataclasses import dataclass

from fastapi import Request
from redis.exceptions import ResponseError

from classes import config_manager as cm
from classes.llm_roles import parse_temperature
from classes.voice_policy import MAX_WAKE_PHRASE_CHARS, validate_wake_phrase

from dashboard import audit, redis_store

NOTHING_DRAWN = "none"
CONFLICT = "Someone else changed this since the page was drawn. Check the value now and try again."
AUDIT_PERSONALITY_CHARS = 200     # of the old and of the new text
UNREADABLE = "The key in Redis holds something else than text, so it cannot be read or changed here."
_PLAIN_NUMBER = re.compile(r"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_WHOLE_NUMBER = re.compile(r"[0-9]{1,3}")


@dataclass(frozen=True)
class Field:
    name: str          # the setting in the key, the path and the audit entry
    label: str
    kind: str          # "textarea", "number", "text" or "switch"
    help: str
    applies: str       # when core picks a change up
    min: float | None = None
    max: float | None = None
    step: str = ""
    max_chars: int | None = None


NEXT_REPLY = "applies to the next reply"
NEXT_CALL = "applies to the next voice call, or when someone uses a /voice command during one"

FIELDS = (
    Field(cm.SYSTEM, "Personality", "textarea",
          "Who the bot is in this server, what /system sets. Empty means the default, "
          "\"An AI Story Teller\".", NEXT_REPLY, max_chars=cm.SYSTEM_MAX_CHARS),
    Field(cm.TEMPERATURE, "Temperature", "number",
          "How random replies are: 0 is predictable, 2 is very random.", NEXT_REPLY,
          min=cm.TEMPERATURE_MIN, max=cm.TEMPERATURE_MAX, step="any"),
    Field(cm.RESPONSE_CHANCE, "Reply chance", "number",
          "Percent chance of replying to a message that does not mention the bot.",
          "applies to the next message", min=cm.RESPONSE_CHANCE_MIN, max=cm.RESPONSE_CHANCE_MAX, step="1"),
    Field(cm.VOICE_NAME, "Voice", "text",
          "A voice such as af_heart, or a blend of up to four such as af_bella:0.6,am_adam:0.4. "
          "Only the shape is checked here, not that the voice exists.", NEXT_CALL,
          max_chars=cm.VOICE_NAME_MAX_CHARS),
    Field(cm.VOICE_SPEED, "Speaking speed", "number", "0.5 is slow, 2 is fast.", NEXT_CALL,
          min=cm.SPEED_MIN, max=cm.SPEED_MAX, step="any"),
    Field(cm.VOICE_WAKE_WORD, "Wake phrase", "text",
          "What gets the bot's attention in a call. Empty means \"hey\" and the bot's name.", NEXT_CALL,
          max_chars=MAX_WAKE_PHRASE_CHARS),
    Field(cm.WORKSPACE_PROGRESS, "Live progress", "switch",
          "A task's status card shows its commands and their output while it runs.",
          "applies to the next task"),
)
BY_NAME = {field.name: field for field in FIELDS}


@dataclass(frozen=True)
class Value:
    field: Field
    stored: str | None     # the stored text, None = nothing stored
    legacy: str | None     # live progress only: the old key, used while the new one is unset
    unreadable: bool = False


def _config() -> cm.configManager:
    return cm.configManager(redis_store.redis())


def digest(stored: str | None) -> str:
    return NOTHING_DRAWN if stored is None else hashlib.sha256(stored.encode()).hexdigest()


async def read(guild_id: int, name: str) -> Value:
    field, config = BY_NAME[name], _config()
    try:
        stored = await config.stored_setting(name, guild_id)
        legacy = None
        if name == cm.WORKSPACE_PROGRESS and stored is None:
            legacy = await config.stored_setting(cm.OLD_WORKSPACE_PROGRESS, guild_id)
    except (ResponseError, UnicodeDecodeError):
        return Value(field, None, None, unreadable=True)
    return Value(field, stored, legacy)


def _number(text: str) -> float | None:
    if not _PLAIN_NUMBER.fullmatch(text):
        return None
    number = float(text)
    return number if math.isfinite(number) else None


def in_force(value: Value) -> str:
    """What the bot does with what is stored, in the page's words. A value its
    command would never have stored is read the way the bot reads it."""
    name, stored = value.field.name, value.stored
    if value.unreadable:
        return "unknown"
    if name == cm.SYSTEM:
        return "this server's own" if stored else "the default"
    if name == cm.TEMPERATURE:
        return f"{parse_temperature(stored):g}" if stored else "1 (the default)"
    if name == cm.RESPONSE_CHANCE:
        if not stored:
            return f"{cm.RESPONSE_CHANCE_DEFAULT}% (the default)"
        try:
            chance = min(max(float(stored), cm.RESPONSE_CHANCE_MIN), cm.RESPONSE_CHANCE_MAX)
        except ValueError:
            chance = cm.RESPONSE_CHANCE_DEFAULT
        return f"{chance:g}%"
    if name == cm.VOICE_NAME:
        return stored or "the bot's default voice"
    if name == cm.VOICE_SPEED:
        if not stored:
            return "1 (the default)"
        try:
            return f"{float(stored):g}"
        except ValueError:
            return "1 (the default)"
    if name == cm.VOICE_WAKE_WORD:
        return stored or "\"hey\" and the bot's name (the default)"
    return "On" if cm.switch_is_on(value.legacy if stored is None else stored) else "Off"


def _lines(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


def _parse(name: str, text: str) -> str | None:
    """The text to store for what was typed, None to remove the key. Raises
    ValueError with a sentence for the page."""
    text = _lines(text)
    if name == cm.WORKSPACE_PROGRESS:
        if text not in ("0", "1"):
            raise ValueError("Choose on or off.")
        return str(text == "1")
    if name == cm.VOICE_WAKE_WORD:
        # The command stores "" for the default, and so does this.
        return "" if not text or text.lower() == "default" else validate_wake_phrase(text)
    if not text:
        return None
    if name == cm.SYSTEM:
        if len(text) > cm.SYSTEM_MAX_CHARS:
            raise ValueError(f"Keep the personality to {cm.SYSTEM_MAX_CHARS} characters; this is {len(text)}.")
        return text
    if name == cm.VOICE_NAME:
        return cm.voice_name_text(text)
    if name == cm.RESPONSE_CHANCE:
        if not _WHOLE_NUMBER.fullmatch(text) or not cm.RESPONSE_CHANCE_MIN <= int(text) <= cm.RESPONSE_CHANCE_MAX:
            raise ValueError(f"Enter a whole number from {cm.RESPONSE_CHANCE_MIN} to {cm.RESPONSE_CHANCE_MAX}.")
        return str(int(text))
    field, number = BY_NAME[name], _number(text)
    if number is None or not field.min <= number <= field.max:
        raise ValueError(f"Enter a number from {field.min:g} to {field.max:g}.")
    return str(number)


@dataclass(frozen=True)
class Saved:
    ok: bool
    error: str = ""
    conflict: bool = False


def _unchanged(value: Value, new: str | None, typed: str) -> bool:
    """Whether saving would change nothing the bot does, so that pressing Save
    on an untouched field writes and audits nothing."""
    if _lines(typed) and value.stored is not None and _lines(typed) == _lines(value.stored):
        return True
    if value.field.name == cm.WORKSPACE_PROGRESS:
        now = value.legacy if value.stored is None else value.stored
        return cm.switch_is_on(now) == cm.switch_is_on(new)
    return new == value.stored or (new == "" and value.stored is None)


def _audit_cut(text: str) -> str:
    if len(text) <= AUDIT_PERSONALITY_CHARS:
        return text
    return f"{text[:AUDIT_PERSONALITY_CHARS]}... (cut, {len(text)} characters in all)"


async def save(request: Request, guild_id: int, name: str, typed: str, *, drawn: str | None) -> Saved:
    value = await read(guild_id, name)
    if value.unreadable:
        return Saved(False, UNREADABLE)
    if drawn != digest(value.stored):
        return Saved(False, CONFLICT, conflict=True)
    # Before the checks: a longer personality than the page takes, which the
    # bot may have written itself, is left alone by an untouched Save. Blank
    # text is empty, so it goes on and removes a stored value that is blank.
    if _lines(typed) and value.stored and _lines(typed) == _lines(value.stored):
        return Saved(True)
    try:
        new = _parse(name, typed)
    except ValueError as exc:
        return Saved(False, str(exc))
    if _unchanged(value, new, typed):
        return Saved(True)
    if not await _config().replace_setting(name, value.stored, new, guild_id):
        return Saved(False, CONFLICT, conflict=True)
    old, kept = value.stored or "", new or ""
    if name == cm.SYSTEM:     # the audit stream and the log need not hold all of it
        old, kept = _audit_cut(old), _audit_cut(kept)
    await audit.record(request, "chat.save", target=name, old=old, new=kept,
                       guild=str(guild_id), detail="" if new else "back to the default")
    return Saved(True)
