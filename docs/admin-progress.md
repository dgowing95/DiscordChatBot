# Admin dashboard: progress

Where the build of the admin dashboard stands. The plan is [admin-plan.md](admin-plan.md); its
section "How to work on this" says how this file is kept. In short: one phase per pull request, and
the pull request that does a phase also updates this file.

## Status

Status is one of: not started, in progress, in review, done.

| Phase | Status | Pull request | Merged |
|---|---|---|---|
| 1. Settings in core, no UI | done | #271 | 2026-12-30 |
| 2. The dashboard, login and global settings | in progress | | |
| 3. Per-server settings and feature requests | not started | | |
| 4. Running work and cancel | not started | | |
| 5. Schedules and rules | not started | | |
| 6. Workflows and workspaces | not started | | |
| 7. Skills and memories | not started | | |
| 8. Audit log page and usage | not started | | |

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

- [ ] The `dashboard/` service: FastAPI app, Jinja pages, HTMX served locally (section 3, 14)
- [ ] Its image, built without sending the whole repository to the build (14)
- [ ] Discord login: `state`, the admin list, PKCE if Discord accepts it (5.1; check and record
      the answer in the plan)
- [ ] Sessions in Redis, stored hashed; idle and hard limits; the admin list checked on every
      request (5.2)
- [ ] `can(user, action, guild_id)` called by every route (5.3)
- [ ] Hardening: CSRF token and `Origin` check, security headers and CSP, rate limits, trusted
      proxies, `no-store`, the separate list of refused sign-ins (5.4)
- [ ] The dev login, refused unless `baseUrl` is localhost (5.4)
- [ ] The dashboard resolves settings itself, with the `chart` hash as its env step (4.4)
- [ ] Overview page (6.3)
- [ ] Global settings page: save, "Use chart value", two operators editing at once (4.2, 6.3)
- [ ] Chart changes panel: "Apply" and "Keep mine" (4.5)
- [ ] Export and import of settings as JSON (6.3)
- [ ] Blocked users page, with names and notes (6.3)
- [ ] The audit log's writing side, and the same line in the pod's log (section 12)
- [ ] Core: the `core`, `guilds` and `users` status (section 7)
- [ ] Core: the command stream, with `user.lookup` (section 8)
- [ ] Chart: `dashboard.*` values, Deployment and Service, Ingress, NetworkPolicy, the client
      secret, `DASHBOARD_ENABLED` for core, the render checks, `NOTES.txt`, a comment on every
      managed key in `values.yaml` (section 13)
- [ ] Chart: the optional Redis password, the Redis NetworkPolicy, and a `redisHost` default that
      works for any release name (5.4, 13)
- [ ] `docker-compose.yaml`: the `dashboard` service, published on `127.0.0.1` only (13)
- [ ] CI and release: `release.yaml`, `verify-artifacts.yaml`, `tests.yaml`, `v3-dev-images.yaml`,
      `dependabot.yml`, `pyproject.toml`, `core/requirements-dev.txt` (14)
- [ ] `dashboard_boundary_tests.py`, and `settings_docs_tests.py` scanning `dashboard/` (3, 14)
- [ ] Tests: auth, every route refusing a signed-out request, validation on save
- [ ] E2E: the dashboard starts, a signed-out page redirects to login, a saved setting reaches core
- [ ] The check of whether a workspace container can reach Redis, with the result written in
      `docs/admin.md` (5.4)
- [ ] `docs/admin.md`: the operator's guide
- [ ] `AGENTS.md`: layout, a runtime item for the dashboard, the env table

Differences from the plan: none yet.

Notes for later phases: none yet.

## Phase 3: Per-server settings and feature requests

- [ ] The four request-flow defaults of section 16 confirmed with the owner, and recorded in the
      Decisions table
- [ ] Servers list (6.3)
- [ ] A server's Settings tab: override, "Use global" (4.3, 6.3)
- [ ] A server's Personality and chat tab, through `config_manager` (4.2, 6.3)
- [ ] Per-server feature switches: the command refuses, the brain gets no tools for it, `/help`
      leaves it out (4.7)
- [ ] One long-lived command tree; commands exist while a feature is on anywhere; syncs batched to
      one a minute (4.7)
- [ ] `feature_requests.py`, `/features` with its Request button, the Requests page (4.7)
- [ ] `/features` in `help_catalog.py`, and its note in `core/whats_new.md`
- [ ] Tests: the four rows of the switch table; a request needs Manage Server, cannot be made
      twice, and cannot be made again for 7 days after a refusal; approving sets the override
- [ ] `AGENTS.md` and `docs/admin.md` updated

Differences from the plan: none yet.

Notes for later phases: none yet.

## Phase 4: Running work and cancel

- [ ] `brain_runs.py`: every brain call registered with its state (section 9)
- [ ] The `runs` status (section 7)
- [ ] `brain.cancel`: a partial report with its files while running, a failed report while
      waiting, left alone while posting files (section 9)
- [ ] An admin's cancel told apart from a shutdown (section 9)
- [ ] `ask_brain` refuses for the rest of a reply after an admin's stop (section 9)
- [ ] `workflow.cancel` through `request_cancel` (section 9)
- [ ] Running work page, and running work on the Overview and the Servers list (6.3)
- [ ] Tests against the real `Runner` with `ScriptedModel`: cancel while running, while waiting
      for a slot, in an automatic run; a stale command is dropped
- [ ] `AGENTS.md` and `docs/admin.md` updated

Differences from the plan: none yet.

Notes for later phases: none yet.

## Phase 5: Schedules and rules

- [ ] Schedules page: upcoming runs across all servers (section 10)
- [ ] A server's Schedules and rules tab: pause, resume, delete, and no edit (section 10)
- [ ] `AutomationStore.update`: an explicit argument that keeps `editor_id` and records
      `admin_edit` (section 10)
- [ ] The reason an entry is suspended is shown (section 10)
- [ ] The `guild:<id>:channels` status (section 7)
- [ ] Schedules and rules switched off for one server: due entries wait (section 10)
- [ ] Upcoming schedules on the Overview (6.3)
- [ ] Tests, `AGENTS.md` and `docs/admin.md` updated

Differences from the plan: none yet.

Notes for later phases: none yet.

## Phase 6: Workflows and workspaces

- [ ] The recent-workflows index in `WorkflowStore.save` (section 11)
- [ ] A server's Workflows tab: running and recent, cancel (6.3)
- [ ] The `workspaces` status (section 7)
- [ ] A server's Workspace tab (6.3)
- [ ] `workspace.reset`, asking for the server's name to be typed (6.2, section 8)
- [ ] Tests, `AGENTS.md` and `docs/admin.md` updated

Differences from the plan: none yet.

Notes for later phases: none yet.

## Phase 7: Skills and memories

- [ ] A server's Skills tab: list, show, history, delete, restore, revert, export (section 11)
- [ ] A server's Memories tab: read (written to the audit log), delete one, delete all for a
      person (section 11)
- [ ] `UserMemory` changes made atomic (section 11)
- [ ] Nothing is posted in Discord for any of these (section 9)
- [ ] Tests, `AGENTS.md` and `docs/admin.md` updated

Differences from the plan: none yet.

Notes for later phases: none yet.

## Phase 8: Audit log page and usage

- [ ] Audit log page with filters (section 12)
- [ ] `usage_counters.py`: daily counters per server, counted through `current_guild`, written
      only while the dashboard is on (section 12)
- [ ] Usage page (6.3)
- [ ] Tests, `AGENTS.md` and `docs/admin.md` updated

Differences from the plan: none yet.

Notes for later phases: none yet.
