"""Per-guild settings in Redis, one key each: `dcb:<guild id>:<setting>`.

The bot writes them from its slash commands (and `change_personality`); the
admin dashboard reads and writes them through this class too, so this module
stays pure: it may import nothing that needs the bot's runtime. What each
value may be lives here as well, for the dashboard. The slash commands keep
their own checks, which are looser for the temperature and the personality
(no limit in their code).
"""
import math
import re

from redis.exceptions import WatchError

from classes.redis_client import text_client

# The settings, by their name in the key.
SYSTEM = "system"                       # the personality
TEMPERATURE = "temperature"
RESPONSE_CHANCE = "response_chance"
VOICE_NAME = "voice_name"
VOICE_SPEED = "voice_speed"
VOICE_WAKE_WORD = "voice_wake_word"     # "" = the default phrase
WORKSPACE_PROGRESS = "workspace_progress"
OLD_WORKSPACE_PROGRESS = "sandbox_progress_updates"    # read while the new one is unset

SYSTEM_MAX_CHARS = 6000                 # the longest text a Discord slash option takes
TEMPERATURE_MIN, TEMPERATURE_MAX = 0.0, 2.0
RESPONSE_CHANCE_MIN, RESPONSE_CHANCE_MAX, RESPONSE_CHANCE_DEFAULT = 0, 50, 5
SPEED_MIN, SPEED_MAX, SPEED_DEFAULT = 0.5, 2.0, 1.0
VOICE_BLEND_MAX = 4
VOICE_NAME_MAX_CHARS = 200

# The speech service's shape of one voice in a blend (speech_params.py). Which
# voices exist only that service knows.
_VOICE_PART = re.compile(r"[a-z]{2}_[a-z0-9]+(?::([0-9]+(?:\.[0-9]+)?|\.[0-9]+))?")


def switch_is_on(raw) -> bool:
    """A stored on/off setting as a bool: unset (None/False) is off."""
    if raw in (None, False):
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def voice_name_text(text: str) -> str:
    """A voice or blend as it is stored. Raises ValueError with a sentence to
    show. Only the shape is checked, not that the voices exist."""
    value = text.strip().lower()
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if len(parts) > VOICE_BLEND_MAX:
        raise ValueError("A blend can mix at most four voices.")
    if not parts or len(value) > VOICE_NAME_MAX_CHARS:
        raise ValueError("Enter a voice such as af_heart, or a blend such as af_bella:0.6,am_adam:0.4.")
    for part in parts:
        name, colon, weight = (piece.strip() for piece in part.partition(":"))
        match = _VOICE_PART.fullmatch(f"{name}{colon}{weight}")
        if not match or (match[1] is not None and not 0 < float(match[1]) < math.inf):
            raise ValueError("Enter a voice such as af_heart, or a blend such as af_bella:0.6,am_adam:0.4.")
    return value


class configManager:
    """Per-guild settings in Redis under the `dcb` namespace."""

    def __init__(self, client=None):
        self.namespace = "dcb"
        self._client = client

    @property
    def redis(self):
        # Shared, lazily-built client (classes/redis_client.py). configManager
        # is constructed per message and per tool call, so building a pool per
        # instance opened a new connection each time and never closed it.
        return text_client() if self._client is None else self._client

    def key(self, setting, guild_id) -> str:
        return f"{self.namespace}:{guild_id}:{setting}"

    async def get_setting(self, setting, guild_id):
        return await self.redis.get(self.key(setting, guild_id)) or False

    async def update_setting(self, setting, value, guild_id):
        await self.redis.set(self.key(setting, guild_id), value)

    async def delete_setting(self, setting, guild_id):
        await self.redis.delete(self.key(setting, guild_id))

    async def stored_setting(self, setting, guild_id) -> str | None:
        """The stored text, None when there is none ("" is a stored value,
        which get_setting cannot tell apart)."""
        return await self.redis.get(self.key(setting, guild_id))

    async def replace_setting(self, setting, expected: str | None, value: str | None, guild_id) -> bool:
        """Writes `value` (None removes) only while the stored text is still
        `expected` (None = nothing stored). False when somebody else changed
        it, and nothing is written."""
        key = self.key(setting, guild_id)
        async with self.redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                if await pipe.get(key) != expected:
                    return False
                pipe.multi()
                if value is None:
                    pipe.delete(key)
                else:
                    pipe.set(key, value)
                await pipe.execute()
            except WatchError:
                return False
        return True
