"""The bot's cards in Discord: classes/card_kit.py's CardSpec as Discord's
layout components (a LayoutView: a Container of TextDisplays, Separators,
Sections, galleries and button rows), and how they are sent and edited.

The layout has rules of its own, and this is where they are kept:

- **No message content or embeds beside a card.** Everything is in it, a
  ping too.
- **A mention in a card notifies** (one in an embed never did), so
  send_card() allows none unless the caller names who to ping.
- **Never edit one to `view=None`:** that would leave an empty message, which
  Discord refuses. A card that is over is edited to its finished form.
- **4000 characters and 40 components per message.** A longer card goes over
  several messages (card_kit.split); LiveCard keeps them updated.
- **Files a card shows** ("attachment://name") must be sent with the message
  that shows them. Discord then lists them in no `message.attachments`, only
  in the card's components: files_of() reads them back (the image-edit and
  chat-file code find them by name).
- **Its text is not message.content.** text_of() reads it back, and kind_of()
  says what it is (its container's id), for the history.
- **Rows (Discord's Collapsible) are newer than our discord.py**, which drops
  what it does not know when it reads a message. So this module has its own
  item to send them (Collapsible) and teaches discord.py to keep them
  (_teach_rows).

Buttons come in rows of at most 5, in four colours: blurple, grey, green, red.
"""
import asyncio
import io
import itertools
import logging
import time

import discord

from classes import card_kit as K
from classes.card_kit import CardSpec

logger = logging.getLogger(__name__)

NO_MENTIONS = discord.AllowedMentions.none()


# --- rows: Discord's Collapsible, until discord.py has it -------------------------

class RowsComponent(discord.components.Component):
    """A Collapsible as read from a message: `rows` of (label, description,
    children), and every child of every row in `children`, where the readers
    below look for files."""

    __slots__ = ("id", "rows", "children", "data")
    __repr_info__ = ("id", "rows")

    def __init__(self, data: dict, state=None):
        self.data = data
        self.id = data.get("id")
        self.rows = []
        for row in data.get("items") or []:
            built = (discord.components._component_factory(c, state)
                     for c in row.get("components") or [])
            self.rows.append((str(row.get("label") or ""), str(row.get("description") or ""),
                              [c for c in built if c is not None]))
        self.children = [child for _l, _d, children in self.rows for child in children]

    @property
    def type(self):
        return _COLLAPSIBLE_TYPE

    def to_dict(self) -> dict:
        return self.data


_COLLAPSIBLE_TYPE = discord.enums.try_enum(discord.ComponentType, K.COLLAPSIBLE)


class Collapsible(discord.ui.Item):
    """K.Rows as a discord item. `rows` is [(K.Row, [items])]. Built by
    from_component (a pressed button's card, rebuilt by discord.py) it only
    carries the message's own data."""

    def __init__(self, rows=(), data: dict | None = None):
        super().__init__()
        self.rows = list(rows)
        self.data = data

    @property
    def type(self):
        return _COLLAPSIBLE_TYPE

    def _is_v2(self) -> bool:
        return True

    def _has_children(self) -> bool:
        return True

    @property
    def _total_count(self) -> int:
        if self.data is not None:
            return 1 + sum(len(r.get("components") or []) for r in self.data.get("items") or [])
        return 1 + sum(item._total_count for _row, items in self.rows for item in items)

    def walk_children(self):
        for _row, items in self.rows:
            for item in items:
                yield item
                if item._has_children():
                    yield from item.walk_children()

    def to_component_dict(self) -> dict:
        if self.data is not None:
            return self.data
        out = []
        for row, items in self.rows:
            entry = {"label": row.label, "components": [i.to_component_dict() for i in items]}
            if row.description:
                entry["description"] = row.description
            out.append(entry)
        return {"type": K.COLLAPSIBLE, "items": out}

    @classmethod
    def from_component(cls, component):
        return cls(data=component.to_dict())


def _teach_rows() -> None:
    """Makes discord.py keep a Collapsible it reads (2.7.1 drops it), so the
    bot can read its own cards back, and rebuild it when a button of that card
    is pressed: it looks through the card's items in order, and one it cannot
    name, above the button, ends the press with nothing done. Remove this and
    RowsComponent / Collapsible's own code once discord.py has them (PR
    #10574); card_rows_tests.py fails when it does."""
    import discord.ui.container as container

    read, build = discord.components._component_factory, container._component_to_item

    def _component_factory(data, state=None):
        return RowsComponent(data, state) if data["type"] == K.COLLAPSIBLE else read(data, state)

    def _component_to_item(component, parent=None):
        if isinstance(component, RowsComponent):
            item = Collapsible.from_component(component)
            item._parent = parent
            return item
        return build(component, parent)

    discord.components._component_factory = _component_factory
    container._component_to_item = _component_to_item


if not getattr(discord.components._component_factory, "_dcb_rows", False):
    _teach_rows()
    discord.components._component_factory._dcb_rows = True


def _accessory(item):
    if isinstance(item, K.Link):
        return discord.ui.Button(label=item.label[:K.MAX_BUTTON_LABEL], url=item.url,
                                 emoji=item.emoji, style=discord.ButtonStyle.link)
    if isinstance(item, K.Thumb):
        return discord.ui.Thumbnail(item.url)
    return item  # a ready-made discord button


def _item(block, ids=None):
    """`ids`: the message's counter for the texts it marks (K.text_id)."""
    if isinstance(block, K.Text):
        marked = ids is not None and (block.keep or block.live)
        return discord.ui.TextDisplay(K.sendable(block.content), id=K.text_id(block, next(ids)) if marked else None)
    if isinstance(block, K.Rows):
        return Collapsible([(row, [_item(b, ids) for b in row.blocks]) for row in block.rows])
    if isinstance(block, K.Gap):
        return discord.ui.Separator(visible=False)
    if isinstance(block, K.Divider):
        return discord.ui.Separator(visible=True)
    if isinstance(block, K.Section):
        return discord.ui.Section(*[discord.ui.TextDisplay(t) for t in block.texts],
                                  accessory=_accessory(block.accessory))
    if isinstance(block, K.Buttons):
        return discord.ui.ActionRow(*[_accessory(item) for item in block.items])
    if isinstance(block, K.Gallery):
        return discord.ui.MediaGallery(*[discord.MediaGalleryItem(url) for url in block.urls])
    if isinstance(block, K.FileRef):
        return discord.ui.File(f"attachment://{block.name}")
    if isinstance(block, K.Thumb):
        return discord.ui.Thumbnail(block.url)
    return block  # already a discord item


def safe_filename(name: str) -> str:
    """A file name Discord keeps unchanged on upload (it rewrites spaces and
    other characters, which would break a card's attachment:// link). One
    rule with the chat-file lookup, which finds the file by either name."""
    from classes.workspace_inputs import upload_name
    return upload_name(name)


def files_shown(blocks) -> set:
    """The attachments these blocks show ("attachment://name")."""
    names = set()
    for block in blocks:
        if isinstance(block, K.FileRef):
            names.add(block.name)
        elif isinstance(block, K.Gallery):
            names.update(u.removeprefix("attachment://") for u in block.urls
                         if u.startswith("attachment://"))
        elif isinstance(block, K.Rows):
            for row in block.rows:
                names |= files_shown(row.blocks)
    return names


class KitView(discord.ui.LayoutView):
    """One message of a card: one Container holding the blocks."""

    def __init__(self, blocks, *, colour: int = K.ACTIVE, kind: str = K.NOTICE,
                 timeout: float | None = None):
        super().__init__(timeout=timeout)
        self.kind = kind
        self.colour = colour
        self.blocks = list(blocks)
        self.box = discord.ui.Container(accent_colour=colour, id=K.KIND_IDS.get(kind))
        ids = itertools.count()
        for block in self.blocks:
            self.box.add_item(_item(block, ids))
        self.add_item(self.box)

    @property
    def buttons(self) -> list:
        """The buttons a person presses (not link buttons)."""
        return [item for item in self.walk_children()
                if isinstance(item, (discord.ui.Button, discord.ui.DynamicItem))
                and getattr(item, "url", None) is None]

    def file_names(self) -> set:
        return files_shown(self.blocks)


def views(spec: CardSpec, timeout: float | None = None) -> list[KitView]:
    """The card as one view per message."""
    return [KitView(blocks, colour=spec.colour, kind=spec.kind, timeout=timeout)
            for blocks in K.split(spec)]


def _files_for(view: KitView, files: dict) -> list:
    """Fresh discord.Files for what this view shows: one is used up by a send."""
    return [discord.File(io.BytesIO(files[name]), filename=name)
            for name in sorted(view.file_names()) if name in files]


async def _send_one(target, view, *, files, mentions, reference, mention_author,
                    ephemeral, first, interaction=None):
    kwargs = {"view": view, "allowed_mentions": mentions}
    if files:
        kwargs["files"] = files
    if interaction if interaction is not None else isinstance(target, discord.Interaction):
        if first and not target.response.is_done():
            answered = await target.response.send_message(ephemeral=ephemeral, **kwargs)
            # The answer comes back with the message it made: no second call.
            message = getattr(answered, "resource", None)
            if isinstance(message, discord.InteractionMessage):
                return message
            return await target.original_response()
        return await target.followup.send(ephemeral=ephemeral, wait=True, **kwargs)
    if first and reference is not None:
        kwargs["reference"] = reference
        if mention_author is not None:
            kwargs["mention_author"] = mention_author
    return await target.send(**kwargs)


async def send_card(target, spec: CardSpec, *, files: dict | None = None,
                    mentions: discord.AllowedMentions | None = None, reference=None,
                    mention_author: bool | None = None, ephemeral: bool = False,
                    timeout: float | None = None, interaction: bool | None = None) -> list:
    """Sends the card: to a channel (anything with .send) or as the answer to
    an interaction (its continuations as follow-ups). `files` is
    {name: bytes}, each sent with the message that shows it. Returns the
    messages sent. Raises what the first send raises; a continuation that
    fails is logged."""
    files = dict(files or {})
    mentions = mentions or NO_MENTIONS
    sent = []
    for index, view in enumerate(views(spec, timeout)):
        try:
            sent.append(await _send_one(
                target, view, files=_files_for(view, files), mentions=mentions,
                reference=reference, mention_author=mention_author,
                ephemeral=ephemeral, first=index == 0, interaction=interaction))
        except Exception:
            if index == 0:
                raise
            logger.warning("Could not send the rest of a card", exc_info=True)
            break
    return sent


async def reply(interaction, spec: CardSpec, *, ephemeral: bool = True, **kwargs) -> list:
    """A slash command's or a button's answer as a card (private by default)."""
    return await send_card(interaction, spec, ephemeral=ephemeral, interaction=True, **kwargs)


async def answer_deferred(interaction, spec: CardSpec, *, files: dict | None = None) -> None:
    """The card as the answer to a deferred interaction (its "thinking…"
    message becomes the first message, the rest go as follow-ups). Raises
    what the first edit raises; a follow-up that fails is logged."""
    files = dict(files or {})
    built = views(spec)
    first = _files_for(built[0], files)
    await interaction.edit_original_response(
        view=built[0], allowed_mentions=NO_MENTIONS, **({"attachments": first} if first else {}))
    for view in built[1:]:
        more = _files_for(view, files)
        try:
            await interaction.followup.send(view=view, allowed_mentions=NO_MENTIONS, wait=True,
                                            **({"files": more} if more else {}))
        except Exception:
            logger.warning("Could not send the rest of a card", exc_info=True)
            return


class LiveCard:
    """A card that changes (a status, a plan): sent once, then edited in
    place. When it outgrows its messages, the new part is sent as more
    messages; only the messages whose content changed are edited."""

    def __init__(self, target, *, mentions: discord.AllowedMentions | None = None,
                 reference=None, mention_author: bool | None = None):
        self.target = target
        self.mentions = mentions or NO_MENTIONS
        self.reference = reference
        self.mention_author = mention_author
        self.messages: list = []
        self._shown: list = []
        # One show() at a time. Two at once (hooks of tools running side by
        # side, a background show_soon) both saw "no message yet" and each
        # sent one: the card was posted twice, its spill above its head.
        self._lock = asyncio.Lock()

    @property
    def message(self):
        return self.messages[0] if self.messages else None

    async def show(self, spec: CardSpec, timeout: float | None = None,
                   files: dict | None = None) -> bool:
        """Sends or updates the card. Never raises: False when something
        could not be sent or edited (the next call tries again; a message
        deleted meanwhile is sent anew). Only the messages whose content
        changed are edited; a card edited often keeps under Discord's edit
        rate with an Editor. Calls run one after another, so a call
        made while one is sending edits what that one sent."""
        # Finished even when the caller is cancelled during the first send:
        # the message would be up with nothing knowing it, and the last edit
        # would post a second card.
        showing = asyncio.ensure_future(self._show_next(spec, timeout, files))
        _background.add(showing)  # asyncio itself keeps only a weak reference
        showing.add_done_callback(_background.discard)
        return await (showing if self.messages else asyncio.shield(showing))

    async def _show_next(self, spec: CardSpec, timeout: float | None, files: dict | None) -> bool:
        async with self._lock:
            return await self._show(spec, timeout, files)

    async def _show(self, spec: CardSpec, timeout: float | None, files: dict | None) -> bool:
        files = dict(files or {})
        ok = True
        built = views(spec, timeout)
        if len(built) < len(self.messages):
            # Shorter than before (a footer or a button row that had spilled
            # over is gone): the messages it no longer needs must not stay up
            # saying "Thinking…" or offering a dead Cancel.
            ok = await self._drop(len(built), spec.colour)
        for index, view in enumerate(built):
            payload = view.to_components()
            if index < len(self.messages):
                if self._shown[index] == payload:
                    continue
                attachments = _files_for(view, files) if view.file_names() else None
                try:
                    if attachments:
                        await self.messages[index].edit(view=view, attachments=attachments)
                    else:
                        await self.messages[index].edit(view=view)
                    self._shown[index] = payload
                except discord.NotFound:
                    # Only it and the ones after it go: the next show() sends
                    # them anew. Forgetting all would post the earlier ones
                    # twice, the old copies left up and never edited again.
                    logger.info("A card's message was deleted; it is sent anew next time")
                    await self._drop(index + 1, spec.colour)
                    del self.messages[index:], self._shown[index:]
                    return False
                except Exception as e:
                    logger.info(f"Could not update a card: {e!r}")
                    ok = False
                continue
            try:
                message = await _send_one(
                    self.target, view, files=_files_for(view, files), mentions=self.mentions,
                    reference=self.reference, mention_author=self.mention_author,
                    ephemeral=False, first=not self.messages)
            except Exception as e:
                logger.info(f"Could not send a card: {e!r}")
                return False
            self.messages.append(message)
            self._shown.append(payload)
        return ok

    async def _drop(self, keep: int, colour: int) -> bool:
        """Removes the messages past the first `keep`: deleted, or (when that
        fails) emptied to a small grey line, since a card is never edited to
        no view. True when all went."""
        ok = True
        for message in self.messages[keep:]:
            try:
                await message.delete()
            except discord.NotFound:
                pass
            except Exception as e:
                logger.info(f"Could not delete a card's extra message ({e!r}); emptying it")
                try:
                    await message.edit(view=KitView([K.Text(K.small("⋯"))], colour=K.CLOSED))
                except Exception as e:
                    logger.info(f"Could not empty a card's extra message: {e!r}")
                    ok = False
        del self.messages[keep:], self._shown[keep:]
        return ok

    def forget(self) -> None:
        """The messages are gone (deleted): the next show() sends anew."""
        self.messages, self._shown = [], []

    @property
    def dropped(self) -> bool:
        """Nothing really posted: no message, or a QuietChannel kept it."""
        return not self.messages or getattr(self.messages[0], "dropped", False) is True

    def show_soon(self, spec: CardSpec) -> None:
        """show() in the background: an edit that only adds detail (the pages
        a search read) must not hold up the tool when Discord rate-limits
        edits (discord.py waits out a 429 inside the call)."""
        task = asyncio.create_task(self.show(spec))
        _background.add(task)
        task.add_done_callback(_background.discard)


_background: set = set()


async def notice(channel, spec: CardSpec) -> LiveCard | None:
    """Posts a tool's notice card where the run is. Never raises; None when
    there is no channel (a sandbox run may have none: its tests, and any
    caller that passes none). The LiveCard can be updated later."""
    if channel is None:
        return None
    live = LiveCard(channel)
    await live.show(spec)
    return live


# The run context's key for the card that lists the run's steps: anything with
# `async step(spec)` (brain_progress.StepHooks). A brain call and each workflow
# helper have one.
STEPS = "steps_card"


async def step_notice(context: dict, spec: CardSpec):
    """A step worth listing but not worth a message of its own (a web search,
    a page, messages searched, read or saved, a skill opened): a line in the
    run's own card. What comes back is updated with show_soon(spec), like a
    card. With no such card in the run it is a notice of its own; None when
    there is no channel either. Never raises."""
    steps = context.get(STEPS)
    if steps is not None:
        return await steps.step(spec)
    return await notice(context.get("channel"), spec)


class Editor:
    """Keeps one live card up to date within Discord's edit rate (5 a minute
    per channel). `show` sends or edits the card and says whether it worked.
    soon() asks for an edit at the next free moment, in the background, so the
    work never waits; now() makes it at once; close() ends the background
    edits, so none lands on the finished card."""

    def __init__(self, show, *, interval: float, backoff: float = 25.0):
        self._show = show
        self.interval = interval
        self.backoff = backoff
        self._dirty = False
        self._next = float("-inf")
        self._task: asyncio.Task | None = None
        self._closed = False

    async def now(self) -> bool:
        self._dirty = False
        self._next = time.monotonic() + self.interval
        try:
            ok = await self._show()
        except Exception as e:  # a card must never break the work it shows
            logger.warning(f"Could not update a live card: {e!r}")
            ok = False
        if not ok:
            self._dirty = True
            self._next = time.monotonic() + max(self.interval, self.backoff)
        return ok

    def soon(self) -> None:
        self._dirty = True
        if self._closed or (self._task is not None and not self._task.done()):
            return
        self._task = asyncio.get_running_loop().create_task(self._run())
        _background.add(self._task)  # asyncio itself keeps only a weak reference
        self._task.add_done_callback(_background.discard)

    async def _run(self) -> None:
        while self._dirty and not self._closed:
            wait = self._next - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
                continue  # now() may have run meanwhile
            await self.now()

    async def close(self) -> None:
        self._closed = True
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            # Its own end only: a cancel of the caller still propagates.
            await asyncio.gather(task, return_exceptions=True)


# --- a card waiting on a person (a question, a plan) ----------------------------

class Card(KitView):
    """A card with buttons that wait on a person, in one message. `rows` are
    lists of buttons, plain or discord.ui.DynamicItem; `label` is the small
    line on top, `outcome` a line under the text (how it ended) and `note`
    the small line under the buttons. Its callers keep what it holds short
    (a question is at most 1800 characters)."""

    def __init__(self, text: str, *, note: str = "", rows=(), colour: int = K.ASK,
                 timeout: float | None = None, label: str = "", kind: str = K.CARD,
                 outcome: str = ""):
        self.text = str(text)
        self.note = str(note or "")
        self.label = str(label or "")
        self.outcome = str(outcome or "")
        blocks = ([K.Text(K.small(self.label))] if self.label else []) + [K.Text(self.text)]
        if self.outcome:
            blocks.append(K.Text(self.outcome))
        blocks += [K.Buttons(tuple(row)) for row in rows if row]
        if self.note:
            blocks.append(K.Text(K.small(self.note)))
        super().__init__(blocks, colour=colour, kind=kind, timeout=timeout)

    def add_row(self, buttons) -> None:
        """Another row of buttons, above the note."""
        if not buttons:
            return
        row = discord.ui.ActionRow(*buttons)
        if self.note:
            note = self.box.children[-1]
            self.box.remove_item(note)
            self.box.add_item(row)
            self.box.add_item(note)
        else:
            self.box.add_item(row)

    def finished(self, outcome: str = "") -> "Card":
        """This card with its buttons and note gone, in grey, so it never
        looks open, and `outcome` (how it ended) under its text."""
        return Card(self.text, colour=K.CLOSED, label=self.label, kind=self.kind,
                    outcome=outcome or self.outcome)


def button(label: str, style: discord.ButtonStyle, callback,
           emoji: str | None = None) -> discord.ui.Button:
    item = discord.ui.Button(label=label, style=style, emoji=emoji)
    item.callback = callback
    return item


# --- reading a card back ----------------------------------------------------------

def _texts(items, out: list, working: bool = False) -> None:
    for item in items:
        if isinstance(item, discord.components.TextDisplay):
            if not K.is_live(item.id):
                out.append(item.content)
        elif isinstance(item, RowsComponent):
            for label, description, children in item.rows:
                out.extend(K.row_history(label, description, _kept(children), working))
            # Once, however many lists there are: a card can get another.
            if working and item.rows and K.STILL_WORKING not in out:
                out.append(K.STILL_WORKING)
        else:
            colour = getattr(item, "accent_colour", None)
            _texts(getattr(item, "children", None) or [], out,
                   working or getattr(colour, "value", None) == K.WORKING)


def _kept(items) -> list[str]:
    """The texts in a row that are marked for reading back (K.Text.keep)."""
    return [i.content for i in items
            if isinstance(i, discord.components.TextDisplay) and K.is_kept(i.id)]


def texts_of(message) -> list[str]:
    """The texts of a card posted earlier, in order ([] for any other
    message): every one outside its rows, and of each row its line and the
    texts it keeps for this (a job's request and result, never its steps)."""
    out: list = []
    components = getattr(message, "components", None)
    if isinstance(components, (list, tuple)):
        _texts(components, out)
    return out


def text_of(message) -> str:
    """The text in a card posted earlier ("" for any other message)."""
    return "\n".join(texts_of(message))


def kind_of(message) -> str | None:
    """What a card posted earlier is (card_kit.NOTICE, ANNOUNCE, CARD), from
    its container's id; None for anything else."""
    components = getattr(message, "components", None)
    if not isinstance(components, (list, tuple)):
        return None
    for component in components:
        kind = K.kind_of_id(getattr(component, "id", None))
        if kind:
            return kind
    return None


class CardFile:
    """A file shown inside a card, read like a discord.Attachment (filename,
    size, url, proxy_url, content_type, id, read()). Discord lists a
    Components V2 message's files in no `attachments`: they are only in its
    File and MediaGallery components."""

    def __init__(self, media, filename: str, size: int | None, state=None):
        self.media = media
        self.id = media.attachment_id
        self.filename = filename
        self.size = size  # None for a picture: a gallery item has no size
        self.url = media.url
        self.proxy_url = media.proxy_url
        self.content_type = media.content_type
        self._state = state

    async def read(self) -> bytes:
        # Through the message's connection: discord.py builds a message's
        # components with none of their own (media.read() raises "Invalid
        # state"; found live).
        if self._state is not None:
            return await self._state.http.get_from_cdn(self.url)
        return await self.media.read()

    def __repr__(self) -> str:
        return f"CardFile({self.filename!r})"


def _name_in_url(url: str) -> str:
    from urllib.parse import unquote, urlsplit
    return unquote(urlsplit(url or "").path.rsplit("/", 1)[-1])


def _card_files(items, out: list, state) -> None:
    for item in items:
        if isinstance(item, discord.components.FileComponent):
            if item.media.attachment_id:
                out.append(CardFile(item.media, item.name or _name_in_url(item.media.url),
                                    item.size, state))
        elif isinstance(item, discord.components.MediaGalleryComponent):
            # Only pictures uploaded with the message, not a linked one.
            out.extend(CardFile(g.media, _name_in_url(g.media.url), None, state)
                       for g in item.items if g.media.attachment_id)
        else:
            _card_files(getattr(item, "children", None) or [], out, state)


def files_of(message) -> list:
    """A message's files: its attachments, and the files and pictures inside
    its card. Use this, never message.attachments, wherever the bot's own
    messages are read for files (the picture to edit, a chat file for the
    brain, images in the history): a card's files are in no attachments."""
    found = list(getattr(message, "attachments", None) or [])
    components = getattr(message, "components", None)
    if isinstance(components, (list, tuple)):
        _card_files(components, found, getattr(message, "_state", None))
    return found
