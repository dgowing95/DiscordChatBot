# Admin dashboard: progress

Where the build of the admin dashboard stands. The plan is [admin-plan.md](admin-plan.md); its
section "How to work on this" says how this file is kept. In short: one phase per pull request, and
the pull request that does a phase also updates this file.

## Status

Status is one of: not started, in progress, in review, done.

| Phase | Status | Pull request | Merged |
|---|---|---|---|
| 1. Settings in core, no UI | in progress | | |
| 2. The dashboard, login and global settings | not started | | |
| 3. Per-server settings and feature requests | not started | | |
| 4. Running work and cancel | not started | | |
| 5. Schedules and rules | not started | | |
| 6. Workflows and workspaces | not started | | |
| 7. Skills and memories | not started | | |
| 8. Audit log page and usage | not started | | |

Order: 2 needs 1. 3 needs 2. 4 needs 2. 5 to 8 need 3, in any order.

Section numbers below are sections of the plan.

## Phase 1: Settings in core, no UI

- [ ] `settings_registry.py`: every managed row of `admin-settings.md`, and the `CHART_ONLY` set
      with a reason for each entry (4.1)
- [ ] `runtime_settings.py`: the four-step resolution, stored beats empty, `needs_chart`, and the
      `current_guild` context variable (4.3, 4.4)
- [ ] `settings_sync.py`: first load in `Bot.setup_hook`, reload on pub/sub, the `rev` check every
      15 seconds, failure rules (4.4)
- [ ] The import from the chart: the `chart`, `global` and `origin` hashes, safe to repeat (4.2, 4.5)
- [ ] The `env` argument on every reader listed in 4.4, and one parser for `SHOW_THINKING`
- [ ] `current_guild` set at every entry point, with the test that walks them (4.4)
- [ ] Only valid values reach a parser (4.4)
- [ ] Fewer restarts: `SHOW_THINKING` read per reply, a brain-call limiter whose size can change,
      the schedule loop and skills tidy-up always started and checking their switch (4.6)
- [ ] Restart done right: the queue built after the first load, one value of `WORKSPACE_MAX_WARM`
      per process (4.6)
- [ ] A workflow takes its limits once, when it starts (`admin-settings.md`, workflows)
- [ ] On-change hooks: block list to the voice sidecar, `LLM_CHAT_RESERVED`, `QUEUE_WORKERS` (4.8)
- [ ] The container label check before a workspace container is resumed or removed (5.4)
- [ ] `DASHBOARD_ENABLED`: `AGENTS.md` env row, `.env.example` line
- [ ] Tests: resolution order, stored-empty against absent, the import, invalid values, the block
      list never unblocking on a bad value, dashboard-off behaviour identical to today, the two
      registry tests
- [ ] `AGENTS.md`: layout, the new rule for where a setting goes

Differences from the plan: none yet.

Notes for later phases: none yet.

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
