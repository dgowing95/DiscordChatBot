"""/features: which features are on in this server, and asking for one that is
off for the whole bot (docs/admin-plan.md, 4.7).

Both exist only with the dashboard on (DASHBOARD_ENABLED): without it there is
nobody to approve a request and no stored switches, so /features is not
registered, and a Request button left from before says so.

Every reply is private; nothing is posted in the server. Asking needs Manage
Server, checked again on the press. The button is a DynamicItem registered in
main.on_ready, so it works after a restart. The store is
classes/feature_requests.py.

`refusal_check` is the other half of a per-server switch: the command tree's
check that answers a switched-off feature's command.
"""
import asyncio
import logging
import os
import re
import time

import discord

from classes import card, card_kit as K, feature_requests as fr, runtime_settings, workspace_lifecycle
from classes.redis_client import text_client

logger = logging.getLogger(__name__)

FEATURES_LABEL = "🧩 Features on this server"
SWITCHED_OFF_LABEL = "🔌 Switched off"
SWITCHED_OFF = "This is switched off on this server."
NEEDS_MANAGE = "You need the Manage Server permission."
TEMPLATE = r"feature:request:(?P<key>[a-z_]{1,30})"
# /voice leave ends a call that is already running, whatever the switch says.
ALWAYS_ALLOWED = frozenset({"voice leave"})
# Discord allows 3 seconds for an answer, and redis-py retries for longer than
# that when Redis is down: give up in time to say so.
REDIS_TIMEOUT_SECONDS = 2.0
# How long an approved request shows as waiting to be switched on. Approving
# stores the switch first and the bot loads it within seconds, so a feature
# still off after this was switched off again: it reads as off and can be asked
# for again.
APPROVED_WAIT_SECONDS = 300


def _can_manage(interaction) -> bool:
    perms = getattr(interaction, "permissions", None)
    return bool(perms is not None and perms.manage_guild)


def _awaiting_switch_on(request) -> bool:
    """Approved lately; the caller has checked the feature is not on yet."""
    return (request is not None and request.state == fr.APPROVED and request.decided_at is not None
            and time.time() < request.decided_at + APPROVED_WAIT_SECONDS)


def feature_state(feature: fr.Feature, guild_id, request) -> str:
    """The line under a feature's name."""
    if fr.is_on(feature.key, guild_id):
        return "🟢 On"
    if not runtime_settings.installed(feature.switch):
        return "⚪ Off (not set up on this bot)"
    if not fr.can_request(feature.key, guild_id):
        return "⚪ Off (switched off for this server)"
    if request is not None and request.state == fr.OPEN:
        return "🟡 Requested, waiting for the bot's operator"
    if _awaiting_switch_on(request):
        return "🟡 Approved, waiting to be switched on"
    if request is not None and request.state == fr.REFUSED and time.time() < request.refused_until():
        return f"🔴 Refused. You can ask again <t:{int(request.refused_until())}:R>"
    return "⚪ Off"


def _askable(key: str, guild_id, request) -> bool:
    if not fr.can_request(key, guild_id):
        return False
    if request is None or request.state == fr.APPROVED:
        return not _awaiting_switch_on(request)
    return request.state == fr.REFUSED and time.time() >= request.refused_until()


def features_card(guild_id, requests: dict, manage: bool) -> K.CardSpec:
    """Every feature with its state here; `requests` is key -> Request."""
    body = []
    for key, feature in fr.FEATURES.items():
        request = requests.get(key)
        text = f"**{feature.label}** · {feature_state(feature, guild_id, request)}\n-# {feature.about}"
        if manage and _askable(key, guild_id, request):
            body.append(K.Section((text,), RequestButton(key)))
        else:
            body.append(K.Text(text))
    footer = ("A request goes to the bot's operator" if manage
              else "Someone with Manage Server can ask for a feature that is off")
    return K.CardSpec(label=FEATURES_LABEL, body=body, footer=footer)


async def _requests(guild_id) -> dict:
    redis, instance = text_client(), workspace_lifecycle.instance(os.environ)
    found = {key: await fr.get(redis, instance, guild_id, key) for key in fr.FEATURES}
    return {key: request for key, request in found.items() if request is not None}


async def _panel(interaction) -> K.CardSpec:
    return features_card(interaction.guild_id, await _requests(interaction.guild_id),
                         _can_manage(interaction))


class RequestButton(discord.ui.DynamicItem[discord.ui.Button], template=TEMPLATE):
    def __init__(self, key: str):
        super().__init__(discord.ui.Button(label="Request", emoji="🙋",
                                           custom_id=f"feature:request:{key}",
                                           style=discord.ButtonStyle.primary))
        self.key = key

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(match["key"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if not runtime_settings.dashboard_enabled():
            await card.reply(interaction, K.error("Feature requests are not available on this bot."))
            return
        if interaction.guild_id is None or not _can_manage(interaction):
            await card.reply(interaction, K.error(NEEDS_MANAGE, "🔒 Not allowed"))
            return
        if not fr.can_request(self.key, interaction.guild_id):
            await card.reply(interaction, K.heads_up(
                "🧩 Nothing to ask for", "That feature can't be requested any more. "
                "Run /features to see where it stands."))
            return
        try:
            outcome, spec = await asyncio.wait_for(self._record(interaction), REDIS_TIMEOUT_SECONDS)
        except Exception as e:
            logger.warning(f"/features: could not record a request: {e!r}")
            await card.reply(interaction, K.error("I couldn't save that. Try again in a minute."))
            return
        logger.info(f"Feature request for {self.key} in guild {interaction.guild_id}: {outcome}")
        await interaction.response.edit_message(view=card.views(spec)[0],
                                                allowed_mentions=card.NO_MENTIONS)

    async def _record(self, interaction) -> tuple:
        """Stores the request; returns (outcome, the card as it stands now)."""
        redis, instance = text_client(), workspace_lifecycle.instance(os.environ)
        # A card drawn before the approval still has its button: pressing it
        # must not replace the approval with a new request.
        if _awaiting_switch_on(await fr.get(redis, instance, interaction.guild_id, self.key)):
            outcome = fr.APPROVED
        else:
            outcome = await fr.request(
                redis, instance, guild_id=interaction.guild_id, feature=self.key,
                user_id=interaction.user.id, user_name=interaction.user.display_name,
                now=time.time())
        # The card redrawn says how it stands, whatever the outcome was.
        return outcome, await _panel(interaction)


def register_feature_commands(tree) -> None:
    @tree.command(name="features", description="See which features are on in this server, and ask for more")
    async def features(interaction: discord.Interaction):
        try:
            spec = await asyncio.wait_for(_panel(interaction), REDIS_TIMEOUT_SECONDS)
        except Exception as e:
            logger.warning(f"/features: {e!r}")
            await card.reply(interaction, K.error("I couldn't read the features. Try again in a minute."))
            return
        await card.reply(interaction, spec)


# Root command -> the feature that has it.
_FEATURE_OF = {name: key for key, feature in fr.FEATURES.items() for name in feature.commands}


async def refusal_check(interaction: discord.Interaction) -> bool:
    """CommandTree.interaction_check: a command of a feature that is off in
    this server answers privately that it is, and does not run. It also runs
    for autocomplete, which gets no choices instead.

    A command already off the tree that Discord still lists (the sync has not
    got through yet, classes/command_sync.py) has no `interaction.command`:
    it is known by its name, and answered the same way."""
    command = interaction.command
    if command is None:
        data = interaction.data     # from Discord: check before trusting it
        name = data.get("name") if isinstance(data, dict) else None
        if not isinstance(name, str) or name not in _FEATURE_OF:
            return True
    else:
        key = _FEATURE_OF.get((command.root_parent or command).name)
        if key is None or command.qualified_name in ALWAYS_ALLOWED or fr.is_on(key, interaction.guild_id):
            return True
    if interaction.type is discord.InteractionType.autocomplete:
        await interaction.response.autocomplete([])
    else:
        await card.reply(interaction, K.heads_up(SWITCHED_OFF_LABEL, SWITCHED_OFF))
    return False
