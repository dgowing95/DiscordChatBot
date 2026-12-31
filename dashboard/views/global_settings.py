"""The Global settings page (docs/admin-plan.md, 4.5, 5.5 and 6.3): every managed
setting with where its value comes from, the chart changes panel, and export and
import. All reading and writing goes through settings_store.

Each row saves on its own, with HTMX when the browser has it and as a plain form
post when not. A form carries the stored value it was drawn with, so a save over
someone else's change is refused and the row drawn again.

Turning the content guard off is checked here, not only in the template: every
way of doing it (the row, the chart's value, an import) needs a confirmation.

So does unblocking anyone by replacing the block list (an import, "Apply" on
the chart changes panel): the page names who, and its tick carries those ids,
so a confirmation never covers somebody it did not show. A long list is folded
away, never left out. No row here saves the
block list, or takes the chart's.

What confirms a preview or the panel acts only on what it showed: the form
carries the stored value (and on the panel the chart's) of each name, and the
store refuses the rest.
"""
import json
import re
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from classes import admin_protocol, feature_requests, settings_registry as registry

from dashboard import redis_store, settings_store as store
from dashboard.app import render
from dashboard.auth import User, require
from dashboard.views.blocked import fresh_name

router = APIRouter()

GUARD = "CONTENT_GUARD_ENABLED"
BLOCKLIST = store.BLOCKLIST
IMPORT_MAX_BYTES = 256 * 1024
GUARD_NEEDS_CONFIRM = "Turning the content guard off needs confirming."
UNBLOCK_NEEDS_CONFIRM = "Unblocking people needs confirming: tick the box that names them."
NOT_APPLIED = "Some of it was not applied. Check what would change now, and apply again."
SHOWN_MAX = 500           # characters of one value
IDS_SHOWN = 100           # of a block list's difference, with names and not folded away

APPLIES = {registry.LIVE: "applies at once", registry.NEW_WORK: "applies to new work",
           registry.NEXT_CALL: "applies to the next voice call",
           registry.RESTART: "applies after the bot restarts"}
# The live switches that have slash commands, which follow more slowly
# (classes/command_sync.py).
COMMAND_SWITCHES = frozenset(f.switch for f in feature_requests.FEATURES.values() if f.commands)
APPLIES_COMMANDS = "applies at once; slash commands can take about a minute to appear or go"
FILTERS = (("", "All"), ("changed", "Changed here"), ("differs", "Differs from chart"),
           ("chart", "Chart changed"), ("restart", "Needs restart"))


# --- what a row shows ----------------------------------------------------------
def _cut(text: str) -> str:
    return text if len(text) <= SHOWN_MAX else text[:SHOWN_MAX] + "..."


def applies_text(setting: registry.Setting) -> str:
    """When a saved value takes hold, in a row's words."""
    if setting.applies == registry.LIVE and setting.name in COMMAND_SWITCHES:
        return APPLIES_COMMANDS
    return APPLIES[setting.applies]


def _shown(setting: registry.Setting, text: str | None, *, as_core: bool = False) -> str:
    """`as_core` for a text core reads unchecked (the chart's, a running one):
    a switch then shows what its reader makes of it."""
    if text is None:
        return "not set"
    if as_core and setting.kind == registry.BOOL:
        return "On" if store.switch_on(setting.name, text) else "Off"
    if not text:
        return "empty"
    if setting.kind == registry.BOOL:
        try:
            return "On" if registry.parse(setting.name, text) else "Off"
        except registry.Invalid:
            return _cut(text)
    return _cut(text)


def _block_diff(before: str | None, after: str, users: dict) -> dict:
    """Who replacing the list `before` with `after` unblocks and blocks.
    `before` None = not known, as for a stored list that cannot be read: the
    bot keeps its last good one. `token` is what the confirming tick must
    carry, "" when nobody is unblocked."""
    old = None if before is None else store.block_ids(before)
    new = store.block_ids(after)
    if new is None:     # refused by the registry, so nothing would be replaced
        return {"unknown": False, "unblocks": "", "blocks": "", "token": ""}
    if old is None:
        return {"unknown": True, "unblocks": "", "blocks": "", "token": "unknown"}

    def named(ids: list) -> str:
        shown = []
        for user_id in (str(i) for i in ids[:IDS_SHOWN]):
            name = fresh_name(users.get(user_id))
            shown.append(f"{_cut(name)} ({user_id})" if name else user_id)
        return ", ".join(shown)

    unblocked, blocked = sorted(old - new), sorted(new - old)
    blocks = named(blocked)
    if len(blocked) > IDS_SHOWN:
        blocks += f" and {len(blocked) - IDS_SHOWN} more"
    # The tick covers every unblocked id, so the page has to show every one.
    rest = unblocked[IDS_SHOWN:]
    return {"unknown": False, "unblocks": named(unblocked), "unblocks_more": len(rest),
            "unblocks_rest": ", ".join(str(i) for i in rest), "blocks": blocks,
            "token": ",".join(str(i) for i in unblocked)}


def _guard_off(text: str | None) -> bool:
    """Whether core would have the guard off with this value."""
    return not store.switch_on(GUARD, text)


async def _names(user: User, ids: set) -> dict:
    """The names of the operators who set something: who is signed in, then what
    core looked up, then the audit log."""
    names = {user.id: user.name}
    missing = ids - set(names)
    if missing:
        stored = await redis_store.get_hash(redis_store.key(admin_protocol.USERS)) or {}
        for user_id, text in stored.items():
            entry = admin_protocol.load(text)
            if user_id in missing and entry and entry.get("name"):
                names[user_id] = str(entry["name"])
        missing -= set(names)
        if missing:
            entries = await redis_store.get_entries(redis_store.key(admin_protocol.AUDIT),
                                                    "+", "-", 500) or []
            for _, fields in entries:
                if fields.get("by") in missing and fields.get("name"):
                    names.setdefault(fields["by"], fields["name"])
    return names


def _date(text) -> str:
    try:
        return datetime.fromisoformat(str(text)).strftime("%d %b %Y %H:%M UTC")
    except ValueError:
        return "an unknown date"


def _origin_text(row: store.Row, names: dict) -> str:
    if row.stored is None:
        return "Default" if row.chart is None else "From the chart"
    if row.origin is None:
        return "Set by hand in Redis (origin unknown)"
    if row.origin.get("source") == "chart":
        return "From the chart"
    by = str(row.origin.get("by") or "")
    return f"Set here by {names.get(by, by or 'someone')} on {_date(row.origin.get('at'))}"


class _Page:
    """One read of everything the rows need."""

    def __init__(self, stored: store.Stored, core: dict, names: dict, users: dict):
        self.stored = stored
        self.users = users
        self.rows = {row.setting.name: row for row in store.rows(stored)}
        pending = core.get("restart_pending")
        self.pending = pending if isinstance(pending, dict) else {}
        features = core.get("chart_features")
        self.features = features if isinstance(features, dict) else {}
        self.names = names
        self.locked = store.locked_reason(stored)

    def installed(self, name: str) -> bool:
        return store.installed(self.stored, self.features, name)

    def item(self, name: str, error: str = "", typed: str | None = None) -> dict:
        row = self.rows[name]
        setting = row.setting
        if typed is not None:
            value = typed
        elif setting.kind == registry.BOOL:
            value = row.value
        elif row.invalid:
            value = row.stored
        else:
            # A box cannot hold a chart text the registry refuses.
            value = "" if row.chart_refused else row.value
        item = {
            "row": row, "name": name, "setting": setting, "applies": applies_text(setting),
            "origin": _origin_text(row, self.names),
            "in_force": _shown(setting, row.value) if row.value else "Default",
            "chart": _shown(setting, row.chart, as_core=True),
            "value": value,
            "error": error, "locked": bool(self.locked),
            "installed": not setting.needs_chart or self.installed(name),
            "running": None, "needs_restart": name in self.pending,
            "guard": name == GUARD, "guard_off": name == GUARD and _guard_off(row.value),
            "use_chart": row.stored is not None and (row.differs_from_chart or bool(row.invalid)),
            "use_chart_off": name == GUARD and _guard_off(row.chart) and not _guard_off(row.value),
        }
        if name in self.pending:
            # What core wrote is not trusted to be an object, or to hold text.
            entry = self.pending[name]
            running = entry.get("running") if isinstance(entry, dict) else entry
            if isinstance(entry, dict) and (running is None or isinstance(running, str)):
                item["running"] = _shown(setting, running, as_core=True)
            else:
                item["running"] = "unknown"
        if setting.kind == registry.BOOL and item["value"]:
            try:
                item["value"] = "1" if registry.parse(name, item["value"]) else "0"
            except registry.Invalid:
                pass
        if name == BLOCKLIST:
            item["blocked"], item["in_force"] = self.block_list()
        return item

    def block_list(self) -> tuple:
        """(the row's link, what is in use). Not row.value: for a stored list
        that cannot be read that holds the chart's, which the bot does not.
        The same goes for stored settings that are gone."""
        if self.locked == store.LOST:
            return ("The stored settings are gone; the bot keeps the list it last loaded",
                    "the list it last loaded")
        if self.rows[BLOCKLIST].invalid:
            return "The stored list cannot be read; the bot keeps its last good list", "the last good list"
        ids = store.block_ids(store.block_list_text(self.stored))
        if ids is None:
            return "The chart's list cannot be read", "unknown"
        if not ids:
            return "Nobody is blocked", "nobody"
        text = f"{len(ids)} user{'' if len(ids) == 1 else 's'} blocked"
        return text, text

    def matches(self, name: str, wanted: str, query: str) -> bool:
        row = self.rows[name]
        if query and query not in row.setting.label.lower() and query not in name.lower():
            return False
        if wanted == "changed":
            return row.stored is not None and (row.origin is None or row.origin.get("source") != "chart")
        if wanted == "differs":
            return row.differs_from_chart
        if wanted == "chart":
            return row.chart_changed
        if wanted == "restart":
            return name in self.pending
        return True

    def chart_changes(self) -> list:
        changes = []
        for row in self.rows.values():
            if not row.chart_changed:
                continue
            name = row.setting.name
            diff = None
            if name == BLOCKLIST:
                before = None if row.invalid else row.stored
                diff = _block_diff(before, row.chart or "", self.users)
            changes.append({
                "name": name, "label": row.setting.label, "stored": row.stored,
                "chart_text": row.chart, "yours": _shown(row.setting, row.stored),
                "chart": _shown(row.setting, row.chart, as_core=True), "diff": diff,
                "guard_off": name == GUARD and _guard_off(row.chart) and not _guard_off(row.value)})
        return changes


async def _load(user: User) -> _Page:
    stored = await store.read()
    core = await redis_store.get_json(redis_store.key(admin_protocol.CORE)) or {}
    users = await redis_store.redis().hgetall(redis_store.key(admin_protocol.USERS))
    ids = {str(origin.get("by")) for origin in stored.origin.values() if origin.get("by")}
    return _Page(stored, core, await _names(user, ids), users)


def _page(request: Request, page: _Page, *, wanted: str = "", query: str = "", errors: dict | None = None,
          typed: dict | None = None, notices: list | None = None, status_code: int = 200):
    errors, typed = errors or {}, typed or {}
    groups = {}
    for name, row in page.rows.items():
        if name in errors or page.matches(name, wanted, query.strip().lower()):
            groups.setdefault(row.setting.group, []).append(
                page.item(name, errors.get(name, ""), typed.get(name)))
    filters = []
    for value, label in FILTERS:
        params = {key: text for key, text in (("filter", value), ("q", query)) if text}
        filters.append((label, "/settings" + (f"?{urlencode(params)}" if params else ""), value == wanted))
    return render(request, "settings.html", status_code=status_code, title="Global settings",
                  groups=groups, filters=filters, wanted=wanted, query=query, locked=page.locked,
                  changes=page.chart_changes(), guard_off=store.guard_off(page.stored), notices=notices or [])


@router.get("/settings")
async def global_settings(request: Request, user: User = Depends(require("settings.read"))):
    return _page(request, await _load(user), wanted=request.query_params.get("filter", ""),
                 query=request.query_params.get("q", "")[:100])


# --- export and import ----------------------------------------------------------
@router.get("/settings/export")
async def export_settings(request: Request, user: User = Depends(require("settings.export"))):
    data = store.export(await store.read())
    name = re.sub(r"[^A-Za-z0-9._-]", "-", redis_store.instance())
    return Response(json.dumps(data, indent=2), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="settings-{name}.json"'})


def _import_page(request: Request, *, status_code: int = 200, **context):
    context = {"error": "", "plan": None, "report": None, "data": "", "locked": "", "guard_off": False,
               "diff": None, **context}
    return render(request, "settings_import.html", status_code=status_code, title="Import settings",
                  **context)


def _labelled(name: str) -> str:
    setting = registry.get(name)
    return name if setting is None else setting.label


def _value(name: str, text: str | None) -> str:
    setting = registry.get(name)
    return _shown(setting, text) if setting is not None else _cut(str(text))


async def _upload(form) -> str | None:
    """The export's text, from the file or else the text box. None when it is
    larger than an export can be. Raises UnicodeDecodeError."""
    upload = form.get("file")
    raw = b""
    if upload is not None and not isinstance(upload, str):
        raw = await upload.read(IMPORT_MAX_BYTES + 1)
    if not raw:
        raw = str(form.get("data") or "").encode()
    if len(raw) > IMPORT_MAX_BYTES:
        return None
    return raw.decode("utf-8-sig").strip()


def _block_list_diff(stored: store.Stored, plan: store.ImportPlan, users: dict) -> dict | None:
    """The difference an import makes to the list in force, None for none."""
    for name, _, new in plan.changes:
        if name == BLOCKLIST:
            return _block_diff(store.block_list_text(stored), new, users)
    return None


async def _preview(request: Request, stored: store.Stored, data, plan: store.ImportPlan, *,
                   status_code: int = 200, **context):
    """What would change, with the form that confirms exactly that."""
    users = await redis_store.redis().hgetall(redis_store.key(admin_protocol.USERS))
    changes = [{"name": name, "label": _labelled(name), "old": old, "shown_old": _value(name, old),
                "shown_new": _value(name, new)} for name, old, new in plan.changes]
    return _import_page(request, status_code=status_code, plan=plan, changes=changes,
                        data=json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                        locked=store.locked_reason(stored), diff=_block_list_diff(stored, plan, users),
                        guard_off=any(name == GUARD and _guard_off(new) for name, _, new in plan.changes),
                        **context)


@router.post("/settings/import")
async def import_settings(request: Request, user: User = Depends(require("settings.import"))):
    too_large = "That is too large for a settings export (the limit is 256 KB)."
    length = request.headers.get("content-length", "")
    # A form encodes some characters as three bytes.
    if length.isdigit() and int(length) > 4 * IMPORT_MAX_BYTES:
        return _import_page(request, status_code=413, error=too_large)
    form = await request.form()
    stored = await store.read()
    try:
        text = await _upload(form)
        if text is None:
            return _import_page(request, status_code=413, error=too_large)
        data = json.loads(text) if text else None
        # JSON can spell half a surrogate pair, which no page or Redis can hold.
        json.dumps(data, ensure_ascii=False).encode()
        plan = store.plan_import(stored, data)
    except store.BadImport as exc:
        return _import_page(request, status_code=422, error=str(exc))
    except UnicodeError:
        return _import_page(request, status_code=422,
                            error="That file holds text that is not valid UTF-8. Choose a file made "
                                  "with Export.")
    except (ValueError, RecursionError):
        return _import_page(request, status_code=422,
                            error="That is not JSON. Choose a file made with Export, or paste its text.")
    if form.get("confirm") != "1" or store.locked_reason(stored):
        return await _preview(request, stored, data, plan)
    expected = {}
    for name, _, _ in plan.changes:
        had = form.get(f"had_{name}")
        if had is not None:
            expected[name] = _expected(had, form.get(f"expected_{name}"))
    if BLOCKLIST in expected:
        users = await redis_store.redis().hgetall(redis_store.key(admin_protocol.USERS))
        token = _block_list_diff(stored, plan, users)["token"]
        if stored.globals.get(BLOCKLIST) != expected[BLOCKLIST]:
            del expected[BLOCKLIST]     # changed since the preview: a conflict, whatever was ticked
        elif token and form.get("confirm_unblock") != token:
            return await _preview(request, stored, data, plan, status_code=422,
                                  error=UNBLOCK_NEEDS_CONFIRM)
    report = await store.import_(request, data, expected)
    new = {name: text for name, _, text in plan.changes}
    # With the value: a switch's label alone ("Content guard on") reads as its state.
    context = {"report": report,
               "applied": [f"{_labelled(name)}: {_value(name, new.get(name))}" for name in report.applied],
               "failed": [(_labelled(name), why) for name, why in report.failed]}
    if not report.failed:
        return _import_page(request, **context)
    stored = await store.read()
    return await _preview(request, stored, data, store.plan_import(stored, data),
                          status_code=409 if any(why == store.CONFLICT for _, why in report.failed) else 422,
                          error=NOT_APPLIED, **context)


# --- the chart changes panel ------------------------------------------------------
def _expected(had, value) -> str | None:
    """The stored text a form was drawn with. A browser sends a line break as
    CRLF, so a hand-set value with one would never match."""
    return str(value or "").replace("\r\n", "\n") if had == "1" else None


def _drawn_charts(form, names) -> dict:
    """name -> the chart's value the panel showed, for the names it carried."""
    charts = {}
    for name in names:
        had = form.get(f"had_chart_{name}")
        if had is not None:
            charts[name] = _expected(had, form.get(f"chart_{name}"))
    return charts


@router.post("/settings/chart-changes")
async def chart_changes(request: Request, user: User = Depends(require("settings.write"))):
    form = await request.form()
    action = form.get("action")
    if action not in ("apply", "keep"):
        raise HTTPException(400)
    page = await _load(user)
    if form.get("all") == "1":
        # What the panel showed, and anything changed since, which the store
        # then reports and leaves alone.
        names = [key.removeprefix("had_") for key in form
                 if key.startswith("had_") and not key.startswith("had_chart_")]
        names += [change["name"] for change in page.chart_changes()]
        names = list(dict.fromkeys(name for name in names if name in page.rows))
    else:
        names = [str(name) for name in form.getlist("names")]
    if not names:
        return _page(request, page, status_code=422,
                     notices=[("notice-error", "Tick at least one setting first.")])
    expected = {name: _expected(form.get(f"had_{name}"), form.get(f"expected_{name}"))
                for name in names if form.get(f"had_{name}") is not None}
    charts = _drawn_charts(form, names)
    if action == "apply":
        # Judged on what the panel showed: the store writes only if that is
        # still both what is stored and what the chart has.
        drawn = expected.keys() & charts.keys()
        refused = []
        if (GUARD in drawn and form.get("confirm") != "1" and _guard_off(charts[GUARD])
                and not _guard_off(page.rows[GUARD].value)):
            refused.append(GUARD_NEEDS_CONFIRM)
        if BLOCKLIST in drawn:
            before = expected[BLOCKLIST] or ""
            before = None if store.block_ids(before) is None else before
            token = _block_diff(before, charts[BLOCKLIST] or "", page.users)["token"]
            if token and form.get("confirm_unblock") != token:
                refused.append(UNBLOCK_NEEDS_CONFIRM)
        if refused:
            return _page(request, page, status_code=422,
                         notices=[("notice-error", text) for text in refused])
    do = store.apply_chart if action == "apply" else store.keep_mine
    results = await do(request, names, expected=expected, charts=charts)
    failed = [(name, saved) for name, saved in results if not saved.ok]
    if not failed:
        return RedirectResponse("/settings", status_code=303)
    # The rest was written: say so, or the page shows only what was not.
    done = ", ".join(_labelled(name) for name, saved in results if saved.ok)
    notices = [("notice-info", f"{'Applied' if action == 'apply' else 'Kept'}: {done}.")] if done else []
    return _page(request, await _load(user),
                 status_code=409 if any(saved.conflict for _, saved in failed) else 422,
                 notices=notices + [("notice-error", f"{_labelled(name)}: {saved.error}")
                                    for name, saved in failed])


# --- one row ------------------------------------------------------------------------
def _managed(name: str) -> registry.Setting:
    setting = registry.get(name)
    if setting is None or name == BLOCKLIST:
        raise HTTPException(404)    # the block list has its own page
    return setting


async def _answer(request: Request, user: User, name: str, saved: store.Saved, typed: str | None = None):
    """The row redrawn for HTMX; for a plain form post a redirect, or the page
    with the error in its row."""
    status = 200 if saved.ok else 409 if saved.conflict else 422
    htmx = bool(request.headers.get("hx-request"))
    if saved.ok and not htmx:
        return RedirectResponse(f"/settings#{name}", status_code=303)
    page = await _load(user)
    errors = {} if saved.ok else {name: saved.error}
    # After a conflict the row shows what is stored now, not what was typed.
    typed_values = {} if saved.ok or saved.conflict or typed is None else {name: typed}
    if not htmx:
        return _page(request, page, errors=errors, typed=typed_values, status_code=status)
    return render(request, "partials/setting_saved.html", status_code=status,
                  item=page.item(name, errors.get(name, ""), typed_values.get(name)),
                  changes=page.chart_changes(), guard_off=store.guard_off(page.stored))


@router.post("/settings/{name}")
async def save_setting(name: str, request: Request, user: User = Depends(require("settings.write"))):
    setting = _managed(name)
    form = await request.form()
    value = form.get("value")
    expected = _expected(form.get("had_value"), form.get("expected"))
    if not isinstance(value, str):
        message = "Choose on or off." if setting.kind == registry.BOOL else "Enter a value."
        return await _answer(request, user, name, store.Saved(False, message))
    if name == GUARD and _guard_off(value) and form.get("confirm") != "1":
        return await _answer(request, user, name, store.Saved(False, GUARD_NEEDS_CONFIRM))
    saved = await store.save(request, name, value, expected=expected)
    return await _answer(request, user, name, saved, typed=value)


@router.post("/settings/{name}/chart")
async def use_chart(name: str, request: Request, user: User = Depends(require("settings.write"))):
    _managed(name)
    form = await request.form()
    expected = _expected(form.get("had_value"), form.get("expected"))
    if name == GUARD and form.get("confirm") != "1":
        row = next(row for row in store.rows(await store.read()) if row.setting.name == GUARD)
        if _guard_off(row.chart) and not _guard_off(row.value):
            return await _answer(request, user, name, store.Saved(False, GUARD_NEEDS_CONFIRM))
    had = form.get("had_chart")
    if had is None:
        return await _answer(request, user, name, store.Saved(False, store.CONFLICT, conflict=True))
    saved = await store.use_chart_value(request, name, expected=expected,
                                        chart=_expected(had, form.get("chart")))
    return await _answer(request, user, name, saved)
