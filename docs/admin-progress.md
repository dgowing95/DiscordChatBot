# Admin dashboard: progress

How the admin dashboard was built: all eight phases are done. The plan is [admin-plan.md](admin-plan.md); its
section "How to work on this" says how this file is kept. In short: one phase per pull request, and
the pull request that does a phase also updates this file.

## Status

Status is one of: not started, in progress, in review, done.

| Phase | Status | Pull request | Merged |
|---|---|---|---|
| 1. Settings in core, no UI | done | #271 | 2026-12-30 |
| 2. The dashboard, login and global settings | done | #272 | 2026-12-30 |
| 3. Per-server settings and feature requests | done | #282 | 2026-12-30 |
| 4. Running work and cancel | done | #283 | 2026-12-31 |
| 5. Schedules and rules | done | #284 | 2026-12-31 |
| 6. Workflows and workspaces | done | #286 | 2026-12-31 |
| 7. Skills and memories | done | #285 | 2026-12-31 |
| 8. Audit log page and usage | done | #287 | 2026-12-31 |

Order: 2 needs 1. 3 needs 2. 4 needs 2. 5 to 8 need 3, in any order.

Section numbers below are sections of the plan.

## Phase 1: Settings in core, no UI

- [x] `settings_registry.py`: every managed row of `admin-settings.md`, and the `CHART_ONLY` set
      with a reason for each entry (4.1)
- [x] `runtime_settings.py`: the four-step resolution, stored beats empty, `needs_chart`, and the
      `current_guild` context variable (4.3, 4.4)
- [x] `settings_sync.py`: first load in `Bot.setup_hook`, reload on pub/sub, the `rev` check every
      15 seconds, failure rules (4.4)
- [x] The import from the chart: the `chart`, `global` and `origin` hashes, safe to repeat (4.2, 4.5)
- [x] The `env` argument on every reader listed in 4.4, and one parser for `SHOW_THINKING`
- [x] `current_guild` set at every entry point, with the test that walks them (4.4)
- [x] Only valid values reach a parser (4.4)
- [x] Fewer restarts: `SHOW_THINKING` read per reply, a brain-call limiter whose size can change,
      the schedule loop and skills tidy-up always started and checking their switch (4.6)
- [x] Restart done right: the queue built after the first load, one value of `WORKSPACE_MAX_WARM`
      per process (4.6)
- [x] A workflow takes its limits once, when it starts (`admin-settings.md`, workflows)
- [x] On-change hooks: block list to the voice sidecar, `LLM_CHAT_RESERVED`, `QUEUE_WORKERS` (4.8)
- [x] The container label check before a workspace container is resumed or removed (5.4)
- [x] `DASHBOARD_ENABLED`: `AGENTS.md` env row, `.env.example` line
- [x] Tests: resolution order, stored-empty against absent, the import, invalid values, the block
      list never unblocking on a bad value, dashboard-off behaviour identical to today, the two
      registry tests
- [x] `AGENTS.md`: layout, the new rule for where a setting goes

Differences from the plan (the plan is updated where it said otherwise):

- **`SHOW_THINKING` changes with the dashboard off, for unusual values only.** Its two readers
  parsed it differently, and the one parser (`response_filter.show_thinking`) is on for `1`, `true`,
  `yes`, `on` and off for anything else. Before, a blank value, `no`, `off` or other text meant on
  in chat, and `yes` or `on` meant off in automatic runs. Unset, `0`, `1`, `true` and `false` (what
  the chart renders) read as before.
- **A voice call's tasks start from an empty context** with only the server set
  (`VoiceSession._spawn`), also with the dashboard off. A call joined through `join_voice_channel`
  used to inherit the brain call's context; every model call it makes names its lane, so nothing it
  relied on is lost. A voice turn is always given `leave_voice_channel`; the switch only decides
  who may start a call.
- **A call takes all its settings when it starts**, the thinking switch included (the plan's
  "next call").
- **The registry is stricter than some parsers**, so a stored value means one thing: a switch is
  stored as `1` or `0` and accepts only `1`, `true`, `0`, `false`; a timezone must be an exact IANA
  name; `RESEARCH_FETCH_TIMEOUT` and `WEB_FETCH_TIMEOUT` have a minimum of 1. An env value the
  registry does not accept is not imported: it is logged and still read from the env var.
- **The import writes a value and its origin in one step** (a script), not `HSETNX` then `HSET`.
- **Stored settings that vanish while core runs are not loaded**: core keeps the last values and
  logs an error (4.4). The plan's order would have put the chart's block list back.
- **The workspace check goes further than the labels** (5.4): nothing but the container id is
  taken from a record. The stored session state is never given to the sandbox SDK (a forged one
  could copy a file from core's disk into a workspace), and a recorded container that no longer
  exists is never resumed.
- **A hook has its own limit** (30 seconds each) and is not retried; the slow ones (the voice
  sidecar, the lanes) run in a task of their own.
- **A server's `AUTOMATIONS_ENABLED` already works one way**: rule matching runs inside
  `on_message`'s server, and the schedule poll leaves a due schedule alone (still due) in a server
  that is switched off. A server switched on while the global switch is off does not run yet (see
  the notes).
- **Stored numbers have a ceiling the env vars do not.** A typo in Redis must not start workers
  until memory runs out or overflow a date: `QUEUE_WORKERS` is at most 100,
  `SCHEDULE_MIN_INTERVAL_HOURS` and `SKILLS_CURATOR_INTERVAL_HOURS` 8760 (a year),
  `SKILLS_RETIRE_DAYS` 3650, `WORKSPACE_JOB_RETENTION_HOURS` 87600, and every other number a
  billion (`settings_registry.MAX_NUMBER`). A larger env value is not imported and is still read
  from the env var.
- **The skills tidy-up skips a server with skills off** on each tick, so that server is also left
  out of the live-skills gauge until skills are on again.
- **84 settings are managed and 66 are chart-only.** `DASHBOARD_ENABLED` is chart-only and is read
  from the real environment, never from Redis.

Notes for later phases:

- **Saving a setting** (phase 2): write the value `settings_registry.canonical` gives, then `INCR`
  the `rev` key and `PUBLISH` on `changed`. Never save into a `global` hash that has lost its
  values: core would load it and drop everything else to the chart's values. Check that the hash
  still has what the dashboard last read, or refuse.
- **A value with no origin** was set by hand (`redis-cli`). Show its origin as unknown.
- **For the status core reports** (section 7): `runtime_settings.restart_pending()` (saved against
  running), `invalid()` (values the registry refused), `rev()`; `brain._brain_slots().in_use` and
  `.limit`; `workspace_manager.workspaces().max_warm`. `LLM_CHAT_RESERVED` and
  `SUBAGENT_MAX_CONCURRENT` are also cut at run time to the slots the LLM server has, so show the
  running value, not only the stored one.
- **Phase 3, per-server switches**: `automation_runner.poll_schedules` returns early when the
  global `AUTOMATIONS_ENABLED` is off; it must then still run a server that is on (the early return
  becomes "off everywhere"). `register_commands` still reads the global switches once at startup
  (4.7). The tidy-up already checks per server.
- **New work for a server must start under `runtime_settings.use_guild`**, and the entry goes in
  `settings_entry_points_tests.py`, which fails for a new event handler, startup loop or
  empty-context task that is not listed. Two places have no server set and read no setting today:
  `VoiceSession.on_speech`, and a view's `on_timeout` (it does not come through the interaction
  parser).
- **Hooks** run only on a reload, never on the first load, and a synchronous hook cannot be
  time-limited: keep new ones async.
- **Not covered by "one bad value never stops a load"**: a settings key of the wrong Redis type
  (`SET` where a hash is expected) fails the whole read, and at startup core exits. The dashboard
  only ever writes hashes; `docs/admin.md` should say so for people using `redis-cli`.
- **The import's script uses two keys with no shared hash tag**, so it needs a single-node Redis,
  which is what the chart runs. It would fail on Redis Cluster.
- **Redis is still the trust boundary** (5.4): someone who can write to it can replace a server's
  saved workspace snapshot (unpacked only into that server's own container) or delete its record.
  The password and NetworkPolicy of phase 2 are what close that.
- **Startup with Redis unreachable** takes about a minute to give up (five tries of 10 seconds).
  The chart's probes in phase 2 should allow for it.
- **Checks on real services**: `WORKSPACE_TEST_DOCKER=1 pytest core/tests/workspace_docker_tests.py`
  runs the resume path on a real Docker daemon. The import, a change by hand, pub/sub, the `rev`
  poll and the emptied-Redis rule were run once by hand against Redis 7 (the import's script
  included), and once with the bot itself running: a block and an unblock, a server's timezone and
  `SHOW_THINKING` each took effect without a restart, and a workspace container was resumed.
  Phase 2's E2E check ("a saved setting reaches core") should keep that covered.

## Phase 2: The dashboard, login and global settings

- [x] The `dashboard/` service: FastAPI app, Jinja pages, HTMX served locally (section 3, 14)
- [x] Its image, built without sending the whole repository to the build (14)
- [x] Discord login: `state`, the admin list, PKCE if Discord accepts it (5.1; check and record
      the answer in the plan)
- [x] Sessions in Redis, stored hashed; idle and hard limits; the admin list checked on every
      request (5.2)
- [x] `can(user, action, guild_id)` called by every route (5.3)
- [x] Hardening: CSRF token and `Origin` check, security headers and CSP, rate limits, trusted
      proxies, `no-store`, the separate list of refused sign-ins (5.4)
- [x] The dev login, refused unless `baseUrl` is localhost (5.4)
- [x] The dashboard resolves settings itself, with the `chart` hash as its env step (4.4)
- [x] Overview page (6.3)
- [x] Global settings page: save, "Use chart value", two operators editing at once (4.2, 6.3)
- [x] Chart changes panel: "Apply" and "Keep mine" (4.5)
- [x] Export and import of settings as JSON (6.3)
- [x] Blocked users page, with names and notes (6.3)
- [x] The audit log's writing side, and the same line in the pod's log (section 12)
- [x] Core: the `core`, `guilds` and `users` status (section 7)
- [x] Core: the command stream, with `user.lookup` (section 8)
- [x] Chart: `dashboard.*` values, Deployment and Service, Ingress, NetworkPolicy, the client
      secret, `DASHBOARD_ENABLED` for core, the render checks, `NOTES.txt`, a comment on every
      managed key in `values.yaml` (section 13)
- [x] Chart: the optional Redis password, the Redis NetworkPolicy, and a `redisHost` default that
      works for any release name (5.4, 13)
- [x] `docker-compose.yaml`: the `dashboard` service, published on `127.0.0.1` only (13)
- [x] CI and release: `release.yaml`, `verify-artifacts.yaml`, `tests.yaml`, `v3-dev-images.yaml`,
      `dependabot.yml`, `pyproject.toml`, `core/requirements-dev.txt` (14)
- [x] `dashboard_boundary_tests.py`, and `settings_docs_tests.py` scanning `dashboard/` (3, 14)
- [x] Tests: auth, every route refusing a signed-out request, validation on save
- [x] E2E: the dashboard starts, a signed-out page redirects to login, a saved setting reaches core
- [x] The check of whether a workspace container can reach Redis, with the result written in
      `docs/admin.md` (5.4)
- [x] `docs/admin.md`: the operator's guide
- [x] `AGENTS.md`: layout, a runtime item for the dashboard, the env table

Differences from the plan:

- **A Redis password is required with the dashboard on** (decided 2026-12-30, after the check
  below), unless `redis.allowNoPassword` waives it. The plan had it optional. With the dashboard
  off nothing is required. E2E runs with one.
- **The check of what a workspace container can reach** (5.4) was run on a real cluster, with no
  NetworkPolicy on Redis: a container on the node's Docker network, started the way a workspace is,
  could open a connection to Redis at its Service address and at the pod's. `docs/admin.md` says
  so, and that the password is what closes it. Not checked: the same with the Redis NetworkPolicy
  in place (it is only rendered with the dashboard on).
- **The image** is built from `dashboard/` with `core/` as a named build context, and takes the
  versions of every package it shares with core from `core/requirements.txt` as pip constraints
  (the plan had its own pins). `core/requirements-dev.txt` no longer holds the dashboard's
  packages: tests install both files in one call.
- **The `core` status** has `restart_pending` (saved against running, only for settings that
  differ) and not the running value of every restart setting (section 7). The pages need no more.
- **Sign-in limits** are stricter about who is counted alone than 5.4 says: a per-address limit
  only for a public address the trusted proxy really passed on (IPv6 by /64), else one limit of
  6000 per 5 minutes for everyone, and the callback is counted only once its `state` was accepted.
  The first shape let a stranger lock the operators out.
- **Requests to Discord's token endpoint** stop for as long as Discord says after it answers
  429, so a flood of callbacks cannot get the address blocked by Discord, and have an overall
  limit as a backstop (5.4 is updated). A 429 for one visitor's own token pauses nobody else.
- **The Blocked users page** carries a digest of the stored list in each row's form, not the
  list (the page grew with the square of the list). A form drawn before someone else's change is
  refused as a conflict, where it used to be merged onto the newer list.
- **"Apply" or "Keep mine" on a chart change someone else already settled** is refused and said
  so, never reported as done.
- **A confirmation covers only what its page showed** (4.5 and 6.3 do not say so): an import, and
  "Apply" / "Keep mine" on the chart changes, act only on the settings the page was drawn with,
  each compared with the stored value and the chart value it showed. Anything changed meanwhile is
  left alone and reported. "Use chart value" checks the chart value the row showed.
- **Unblocking as a side effect asks first**: an import or an applied chart list that would
  remove ids from the block list names them and needs a tick of its own (its value is those ids).
- **A command's answer is waited for 26 seconds**, not 15: core takes a command up to 15 seconds
  old and gives its handler 10 (section 8 is updated).
- **`user.lookup` is not audited**: it is a read for display. Every command that changes
  something will be (section 8 says every command).
- **Secrets**: the client secret and the Redis password each have a Secret of their own
  (`<release>-dashboard-secret`, `<release>-redis-secret`), so the dashboard's pod never mounts
  core's. Probes are `exec`, as the browser's are, since a NetworkPolicy guards the port.
- **`redirect_slashes` is off** and `Referrer-Policy` is `same-origin`: FastAPI builds the slash
  redirect from the `Host` header, and with `no-referrer` a browser sends `Origin: null` on a
  plain form.
- **Global settings**: a row shows the value core runs with, which for a chart value the registry
  refuses is that raw text. "Changed here" lists stored values not set by the chart. A stored
  value the chart does not set has "Use default", which removes it. Saving an unchanged value
  writes nothing. An export leaves out stored values the registry refuses.
- **Blocked users**: a block with no reason stores "No reason given" (an empty note is no note).
  One audit entry per block, unblock or note edit. With no stored list the chart's list is
  shown, and the first change starts from it.
- **Also fixed in the chart**: a whole number of a million or more in a values file was rendered
  in exponent form (`"2e+06"`), which core's parsers refuse.
- **E2E runs with the dashboard off, then on**: every existing check runs as before (the mode
  production is in until its chart switches the dashboard on, and the one Dependabot's
  auto-merged updates deploy into), with a Redis password; then core is restarted with
  `DASHBOARD_ENABLED=1` for the one check that saves a setting. Chat, tools and workflows with
  stored settings on are covered by the unit tests and the hand checks below. (Turned around on
  2026-12-31, when production switched the dashboard on: AGENTS.md, "End-to-end CI".)

Notes for later phases:

- **A new page**: a module in `dashboard/views/` listed in `views.ROUTERS`; every route takes
  `require(action)` (`guild=True` reads the path's `guild_id`; `poll=True` on anything HTMX asks on
  a timer); templates extend `base.html`; no inline script or style; the form is read after
  `require`. `dashboard_routes_tests.py` walks the routes. Tests use the `client` fixture and
  `fake_redis`; a Lua script needs a Python twin registered on the fake
  (`dashboard/tests/settings_script.py` is the model, with the script's hash pinned).
- **Settings are written only through `dashboard/settings_store.py`** (`save`, `use_chart_value`,
  `set_note`; compare-and-set, origin, `rev`, `changed`, audit). Phase 3 adds the per-server
  write beside it: `read(guilds=True)` already returns the overrides, and `resolved(stored,
  guild_id)` already resolves for a server. `resolved()` loads `runtime_settings` under a lock and
  resets it afterwards; code that wants `runtime_settings.env()` itself in the dashboard (phase 5,
  for timezones) needs the values left loaded, which is a change there.
- **A new command**: its name and argument check in `admin_protocol.COMMANDS_ALLOWED`, a handler
  registered in `main._start_admin_tasks`, and the page writes the audit entry with the result.
  The dashboard waits `COMMAND_MAX_AGE_SECONDS + HANDLER_TIMEOUT_SECONDS + 1`; a handler that
  needs longer than 10 seconds needs that number raised for everyone.
- **What the Overview leaves out until its phase**: running work (4), upcoming schedules (5).
  The `core` JSON has room for them; `admin_status.core_status` is the one builder.
- **`guilds` entries** are `{name, icon, members}` with `icon` a full CDN URL or `""`; `users`
  entries are `{name, at}` and are a day fresh. Phase 3's server list reads them; phase 5 adds
  channel names beside them.
- **The audit stream's actions so far**: `sign-in`, `sign-out`, `settings.save`,
  `settings.use_chart`, `settings.apply_chart`, `settings.keep_mine`, `settings.import`,
  `settings.note`, `blocked.add`, `blocked.remove`, `blocked.note`. The Overview's wording for
  each is in `views/overview.py`; phase 8's page should share it.
- **Dependabot**: `/dashboard` (pip and docker) is not in the auto-merge allowlist. A bump of a
  shared package comes through `/core` and reaches the dashboard's image by itself.
- **Not checked**: the real Discord sign-in (only a stubbed one, and the dev login in a browser);
  the NetworkPolicies and the `--requirepass` expansion on a cluster; a chunked upload against a
  real server. The first real sign-in happens when the dashboard is first switched on.
- **Checked by hand** (2026-12-30): the dashboard image, a Redis with a password and the bot
  itself running together: a setting saved in a browser reached the bot, a second writer's change
  was refused as a conflict by the real script, a blocked id's name came back through
  `user.lookup`, and sign-out worked as a plain form. Without the bot: applying a changed chart
  block list was refused without its tick and again when the chart's value had moved, and an
  import left the block list alone when someone else had changed it after the preview.
- **A chart's proxy list** is checked for its shape only at render time: a malformed IPv6 network
  or anything inside an `existingSecret` is still found by the dashboard at startup, which then
  does not start.
- **The dashboard's tests hung twice on Windows** (about one run in ten, never on Linux so far):
  a thread stuck in `socket.accept` while asyncio made a new event loop's socket pair. A
  `TestClient` used without `with` makes a loop per request, so the fixtures now enter each
  client, which halved the loops made. If it comes back, `-o faulthandler_timeout=90` prints
  where it is stuck. It is in the tests' setup, not in the dashboard.
- **The Blocked users page is about 2 KB per blocked id** (1 MB at 500). Fine for the lists this
  bot has; a list in the thousands wants paging. With the stored settings lost, that page still
  shows the chart's list (the notice at the top says the settings are gone).
- **An import's preview is its confirmation for the content guard** (a warning on the preview, no
  tick of its own); unblocking has the tick.


## Phase 3: Per-server settings and feature requests

- [x] The four request-flow defaults of section 16 confirmed with the owner (2026-12-30), and
      recorded in the Decisions table
- [x] Servers list (6.3; its running work comes with phase 4)
- [x] A server's Settings tab: override, "Use global" (4.3, 6.3)
- [x] A server's Personality and chat tab, through `config_manager` (4.2, 6.3)
- [x] Per-server feature switches: the command refuses, the brain gets no tools for it, `/help`
      leaves it out (4.7)
- [x] One long-lived command tree; commands exist while a feature is on anywhere; syncs batched to
      one a minute (4.7)
- [x] `feature_requests.py`, `/features` with its Request button, the Requests page (4.7)
- [x] `/features` in `help_catalog.py`
- [ ] The `/features` note in `core/whats_new.md` (not shipped, see below)
- [x] Tests: the four rows of the switch table; a request needs Manage Server, cannot be made
      twice, and cannot be made again for 7 days after a refusal; approving sets the override
- [x] `AGENTS.md` and `docs/admin.md` updated

Differences from the plan:

- **No What's New note for `/features`.** Production ran with the dashboard off then, so the note
  would have announced a command it did not have. Production switched it on on 2026-12-31; the note
  is still to be written (or gated in code, since other installs may have the dashboard off).
- **`/voice` is never removed by the stored switch** (4.7 removes a feature's commands): a call
  may be running, and `/voice leave` has to end it. The rest of the group answers "switched off".
- **A command still listed while its sync waits** is answered "switched off" too.
- **Approve on a waiting plan** reads the workflow switch again, and is refused when it is off.
- **Requests:** an approval of a feature still off reads as waiting for five minutes. A request for
  a feature already on is only closed. Decided requests are not listed on the Requests page (the
  store lists only open ones).
- **The dashboard has its own bounds where the bot has none:** temperature 0 to 2, personality
  6000 characters. The voice name is checked for its shape only.
- **Server overrides record no origin.**
- **The chat keys are not per instance**, so bots that share a Redis share them. The Servers list
  also shows, as left, a server that only has stored values or chat keys.
- **The action names** `requests.read` / `requests.write` were chosen here; the plan names none.
- **A server key that is not a hash** is skipped, by core and by the dashboard, where it used to
  stop the whole load. The `global` key still does.
- **Known and not fixed, on purpose:**
  - A switch changed during a fifth failed command sync waits for the next switch change (or the
    bot joining or leaving a server).
  - Command creates have no daily cap of the bot's own.
  - A panel opened before a feature was switched off still saves.
  - An approve racing a refuse can leave the feature on while the request reads refused. Both are
    in the audit log.
  - A skipped server key is not in the `invalid` report core sends the dashboard.

Notes for later phases:

- **`can()` already gets the server id** on every route about one server (a test pins it).
- **Phase 4** adds the running-work column to the Servers list.
- **`config_manager` now has the chat values' names and bounds.** Core's `/temperature`, `/chance`,
  voice speed and workspace progress commands could switch to them.

## Phase 4: Running work and cancel

- [x] `brain_runs.py`: every brain call registered with its state (section 9)
- [x] The `runs` status (section 7)
- [x] `brain.cancel`: a partial report with its files while running, a failed report while
      waiting, left alone while posting files (section 9)
- [x] An admin's cancel told apart from a shutdown (section 9)
- [x] `ask_brain` refuses for the rest of a reply after an admin's stop (section 9)
- [x] `workflow.cancel` through `request_cancel` (section 9)
- [x] Running work page, and running work on the Overview and the Servers list (6.3)
- [x] Tests against the real `Runner` with `ScriptedModel`: cancel while running, while waiting
      for a slot, in an automatic run; a stale command is dropped
- [x] `AGENTS.md` and `docs/admin.md` updated

Differences from the plan:

- **More places end with a failed report** than the plan's two waits: reading the chat's files and
  setting up the call's folder too.
- **`ask_user`'s wait has no handle of its own** (section 9 asks for one): it is inside the agent
  run's task, so cancelling that ends it and closes the question.
- **A fourth outcome, `workflow`,** for a brain call that had already handed its job to a workflow:
  nothing is stopped, and the workflow has its own row.
- **A run that is not listed is still sent** while the bot reports. Core answers `finished`.
- **A workflow can be stopped as it starts**: a cancelled start gives the server's slot back and
  starts nothing.
- **An old bug, found by review, is fixed here:** a resumed workspace container did not count as
  changed, so an idle stop could remove it without saving. After a core restart, files were lost if
  nothing ran in it.
- **The page draws the 200 longest-running** and names from Redis are cut to 100 characters.
- **The row has less than 6.3 lists:** the channel is its id (names come in phase 5), a person is
  their id unless the bot looked their name up in the last day, and a workflow has a state but no
  status line.
- **The permission names** `runs.read` / `runs.cancel` were chosen here.
- **Known and not fixed, on purpose:**
  - A second cancel landing inside the slot's release leaves the server's workflow slot taken until
    its claim expires (10 minutes), or until the bot's next start when its record was already saved.
  - A hand-made `/running?press=...` link shows a notice for something that did not just happen
    (display only).
  - A cancelled start can leave its starter card or thread in Discord.

Notes for later phases:

- **`dashboard/published.py` is the one reader** of the servers' list and the running work.
- **A key of the wrong type is never an error page:** read what core publishes with
  `redis_store.get_json` / `get_hash` / `get_field`, which answer None for one.
- **Running counts need `runs.read`** wherever they are shown (Overview, Servers list).
- **A timer-redrawn part with a confirm box** needs `hx-preserve` and a stable `id` on the box.
- **`can()` gets the run's server at cancel time**, so a server's own admins could be added there.
- **Phase 6's Workflows tab** can send `workflow.cancel`, which reaches the workflows of the running
  core process.
- **New audit actions:** `brain.cancel` and `workflow.cancel`, with the outcome in `new`. Their
  wording is `_CANCEL_WORDS` in `views/overview.py`.

## Phase 5: Schedules and rules

- [x] Schedules page: upcoming runs across all servers (section 10)
- [x] A server's Schedules and rules tab: pause, resume, delete, and no edit (section 10)
- [x] `AutomationStore.update`: an explicit argument that keeps `editor_id` and records
      `admin_edit` (section 10)
- [x] The reason an entry is suspended is shown (section 10)
- [x] The `guild:<id>:channels` status (section 7)
- [x] Schedules and rules switched off for one server: due entries wait (section 10)
- [x] Upcoming schedules on the Overview (6.3)
- [x] Tests, `AGENTS.md` and `docs/admin.md` updated

Differences from the plan:

- **A switched-off server needed no fix**: the poll already leaves its due schedules due and runs
  the other servers'. A test with the real store now covers it, the one run after switching on too.
- **Resume is as `/schedule resume`**: the minimum interval is checked, and no count limit, since a
  paused entry already counts (section 10 says quotas apply; they apply to new entries). A one-off
  whose time has passed cannot be resumed.
- **An admin's edit also keeps `updated_at`**, which belongs to the editor. `admin_edit` is
  `{by, name, at}`, the last one only. It is left out of what the model is shown.
- **Only real transitions**: resume from paused or suspended, pause from on. Delete from any state.
- **A run that ends after its entry was deleted keeps the record's week to live** (it used to
  keep the record for good). This changes the bot with the dashboard off too.
- **Channel names leave out categories and threads.**
- **The Schedules page shows the soonest 100**, a server's tab up to 100 schedules and 100 rules.
  Neither redraws on a timer.
- **The permission names** are `schedules.read` / `schedules.write`.
- **A wait for a voice call is not shown**: core does not report which servers are in one.
- **The resume of a waiting (switched-off) server's entry is allowed**; it then waits as before.

Notes for later phases:

- **`published.channel_names(pairs)`** gives channel names for (server id, channel id) pairs.
  Running work uses it too. Threads are not in it: show the id.
- **`AdminStatus._write_channels`** is called wherever a server is written or removed.
- **`fake_redis.py` has sorted sets** now.
- **New audit actions:** `schedule.pause`, `schedule.resume`, `schedule.delete`, with the kind in
  `detail` and the states in `old` / `new`.

Known issues:

- **A pause and a resume that both land between the poll's read and its `zrem`**
  (`automation_runner.poll_schedules`) can leave an enabled entry out of `due`. It was there before,
  the window is tiny, and it is not fixed here.

## Phase 6: Workflows and workspaces

- [x] The recent-workflows index in `WorkflowStore.save` (section 11)
- [x] A server's Workflows tab: running and recent, cancel (6.3)
- [x] The `workspaces` status (section 7)
- [x] A server's Workspace tab (6.3)
- [x] `workspace.reset`, asking for the server's name to be typed (6.2, section 8)
- [x] Tests, `AGENTS.md` and `docs/admin.md` updated

Differences from the plan:

- **The index is written only while the dashboard is on**, so older workflows are not listed.
- **The `core` status also carries the save size limit** (`snapshot_max_bytes`):
  `WORKSPACE_SNAPSHOT_MAX_BYTES` is the chart's alone, so the dashboard cannot work it out.
- **A third reset answer, `started`**, for a reset still running after 5 seconds. It runs in a task
  of its own, so the command's limit never cuts it off. A clean stop waits up to 10 seconds for it.
- **The `workspaces` status is looked at every second**, not told of changes, and written again in
  full every 5 seconds.
- **A workspace left running from before a restart reads as stopped**, with a line saying its
  container is kept. Core asks Docker nothing for this.
- **A workflow's cost, title and steps are its record's**, as of the last saved step. The steps are
  how many have run, not which one is running.
- **A server the bot has left** still lists its workflows, but shows no workspace and no reset.
- **A mistyped name is not audited**: nothing was asked of the bot.
- **The permission names** `workflows.read`, `workspace.read` and `workspace.reset` were chosen here.

Notes for later phases:

- **A server's tabs** are pages of their own (`views/workflow_page.py`, `views/workspace_page.py`);
  `views/servers._server()` draws their header.
- **`dashboard/tests/fake_redis.py`** now has sorted sets and `strlen`.
- **New audit action:** `workspace.reset`, with the outcome in `new`.

## Phase 7: Skills and memories

- [x] A server's Skills tab: list, show, history, delete, restore, revert, export (section 11)
- [x] A server's Memories tab: read (written to the audit log), delete one, delete all for a
      person (section 11)
- [x] `UserMemory` changes made atomic (section 11)
- [x] Nothing is posted in Discord for any of these (section 9)
- [x] Tests, `AGENTS.md` and `docs/admin.md` updated

Differences from the plan:

- **`UserMemory` is atomic with the dashboard off too**: it fixes a race between two memory tools
  of one reply. What is stored is unchanged.
- **A stored memory value that is not a list** is treated as before by the bot: not JSON, a
  number, `true`, `null` or a list holding an object makes a change fail and is left as it is; an
  object or a string reads as its keys or characters, and a new memory writes those back as a
  list. The dashboard shows none of these and changes none.
- **A delete whose answer was lost** (a dropped connection, not a plain race) is said as "may
  have been done" and audited with `unknown`. A store that stays busy says so and audits nothing.
- **`/skills export` leaves out** a record, a name or a file path the store would not have
  written, where it used to fail or put it in the zip.
- **Skills cannot be edited**, only deleted, restored and reverted, as the plan lists.
- **An operator is author `0`** on a reverted version, with "by an admin" in its note, so
  `/skills history` and the export never name them. A restore and a delete add no version; their
  `restored_by` / `deleted_by` is `"admin"`.
- **Restore and revert take the server's limits** from the dashboard's own resolution
  (`SKILLS_MAX_PER_GUILD`, `SKILLS_MAX_VERSIONS`). With the server's stored settings unreadable
  they are refused.
- **A server the bot has not reported being in shows neither tab**, as on "Personality and chat":
  the keys are not per instance.
- **Export** is all of a server's skills (as `/skills export` gives) or one skill in the same
  layout. It is not audited: it changes nothing.
- **The permission names** `skills.read` / `skills.write` / `skills.export` and `memories.read` /
  `memories.write` were chosen here.
- **Caps:** 500 skills and 500 people listed, 500 memories of one person shown, a skill's texts
  cut at 20 000 characters and a memory at 2000.
- **`prometheus_client` is in the dashboard's requirements** (`skill_store` imports `metrics` to
  count saves), and core now pins its version.

Notes for later phases:

- **New audit actions:** `skills.delete`, `skills.restore`, `skills.revert`, `memories.read`,
  `memories.delete`, `memories.delete_all`. The target is the skill's name or the person's id; no
  entry holds any text. Their wording is in `views/overview.py` `_what`.
- **`views/skills.py` has `redirect` and `names_of`** (a 303 or `HX-Redirect`, and the names core
  has looked up), which other pages can use.
- **The export and the store's reads of one record are not tolerant of everything:** the bot's own
  `/skills list` still fails on a broken record. The dashboard leaves it out.

## Phase 8: Audit log page and usage

- [x] Audit log page with filters (section 12)
- [x] `usage_counters.py`: daily counters per server, counted through `current_guild`, written
      only while the dashboard is on (section 12)
- [x] Usage page (6.3)
- [x] Tests, `AGENTS.md` and `docs/admin.md` updated

Differences from the plan:

- **Two keys beside the plan's per-server days**: `dcb:usage:v1:all:<date>` (every server added up,
  so the page's totals need no read per server) and `dcb:usage:v1:servers` (server to its newest
  day, so a server that left is still listed). A third, `...:flush:<process>`, holds the last batch
  written, so a write whose answer was lost is not repeated. The write watches that key, because
  redis-py re-sends an unwatched transaction on its own.
- **The usage keys carry no instance label** (the plan's key has none), so bots that share a Redis
  share the counts.
- **What is counted:** messages are the chat messages taken on to answer. Replies also include voice
  turns, automatic runs and workflows' completion replies (not the plain fallback note). A rule's
  message is not a message. A call cancelled by a shutdown is not counted.
- **Voice turns' tokens may be missing**: the SDK asks only OpenAI's own API for a stream's usage,
  so with another server they are counted only if it sends them unasked (the Prometheus metrics
  have the same gap).
- **The Usage page shows fewer servers on a longer range**: at most about 600 keys a request.
- **The permission names** `audit.read` and `usage.read` were chosen here.

- **Shutdown has a limit** (with the dashboard off too): the cancelled loops and workflows together
  get `TASK_STOP_SECONDS` (10 s), then the workspaces are saved whatever is left. It used to wait
  for ever. A queue worker stops on `Bot.stopping`, never on its task's cancel count. The save
  itself first waits up to 5 s for cancelled brain calls to give their workspace back: before, a
  bot stopped in the middle of a brain call did not save that workspace (found in a live check).
- **Removing a workspace's container no longer holds the bot up** (dashboard off too): the SDK
  stops it on the event loop, 10 s for every idle stop and reset. It is killed in a thread first.

Notes for later phases:

- **A new audit action** reads as its own name on both pages until it gets words in
  `views/overview._what`. A new group of actions can be added to `audit_log.ACTIONS`, which only
  fills the filter's suggestions.
- **A new model call** is counted if it goes through `LanedModel` or `SideLLM`. Work started from
  an empty context must set the server, or its tokens are counted under "No server".
