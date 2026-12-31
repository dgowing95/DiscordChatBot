# Admin dashboard: architecture and plan

A plan for an operator's web dashboard for the bot. It says what to build, where each part lives,
and in which order. The per-setting list is in [admin-settings.md](admin-settings.md). All
eight phases are built; [admin-progress.md](admin-progress.md) says where the result differs.

The bot is open source and anyone may host it, on a private network or on the public internet. The
design therefore assumes the dashboard can be reached by strangers and must hold up to that.

## How to work on this (people and AI agents)

Read `AGENTS.md`, this file, `admin-settings.md` and `admin-progress.md` before changing anything.

**One phase, one pull request.**

- Section 15 lists eight phases. A pull request does exactly one of them: all of it, and nothing
  from a later phase.
- Pick the phase from `admin-progress.md`: the first one that is not done and whose earlier phases
  are merged. Phase 2 needs 1. Phase 3 needs 2. Phase 4 needs 2. Phases 5 to 8 need 3 and can be
  taken in any order.
- If a phase turns out too big to review as one pull request, stop and ask the owner how to split
  it. Do not split it yourself.
- Branch from an up-to-date `main`, named `feat/admin-phase-<n>-<a few words>`. Title the pull
  request "Admin dashboard phase <n>: <the phase's name>".
- Write the pull request's description once, and do not edit it afterwards. Put later notes in
  comments.
- Do not merge. The owner merges, and every merge to `main` is a release. So each phase must leave
  the bot working exactly as before with the dashboard off.

**Track the work in `admin-progress.md`, in the same pull request.**

- When you start a phase: set its status to "in progress" in the table and commit that first.
- As you finish each item of the phase's checklist, tick it. A later session, or another agent,
  must be able to pick up from the file alone.
- When the phase is ready for review: set the status to "in review" and fill in the pull request's
  number. The owner, or the next agent, sets "done" and the date once it is merged.
- Write anything the next phase needs to know under that phase's "Notes for later phases".

**This plan is the specification.**

- Build what it says. Where the code turns out to differ from what the plan assumed, change the
  plan in the same pull request and list the change under the phase's "Differences from the plan"
  in `admin-progress.md`.
- Where the plan does not decide something that changes what a user or an operator sees, or what
  is stored, stop and ask the owner. Record the answer in the Decisions table (section 2). Do not
  guess. Section 16 lists what is already known to need confirming.
- Small choices a careful builder would make the same way need no question.

**The usual rules of the repository still apply.** In particular:

- `pytest` from the repository root passes, with tests for what the phase adds.
- A new setting needs its `AGENTS.md` env-table row and its `.env.example` line, and from phase 1
  on its place in `settings_registry.py` or in `CHART_ONLY`.
- `AGENTS.md` is updated for new modules, new runtime behaviour and new rules.
- `core/whats_new.md` is only touched by phase 3 (section 14).
- Nothing may be specific to one host: placeholder names in docs and tests, no real server, user
  or machine names.

## 1. Goals

- Change limits and feature switches without editing `values.yaml` and redeploying.
- Set them globally, and override them for one Discord server.
- Do things that are not possible today: see and cancel running brain work, see upcoming schedules.
- Manage a server's schedules and rules, workflows, workspace, skills and memories.
- Keep a record of who changed what.

Not goals:

- Managing models, LLM hosts, API keys, or anything another pod reads. These stay in the chart.
- Access for Discord server admins. Only the operators get in (see Decisions). The access check is
  one function, so this can be added later without a redesign.
- Installing an ingress controller or issuing certificates. The cluster is expected to have both.

## 2. Decisions

These were settled before writing the plan.

| Topic | Decision |
|---|---|
| Login | Sign in with Discord (OAuth). |
| Who gets in | Operators only: Discord user ids listed in the chart. |
| Network | Private or public, the host's choice. Hardened for public. |
| Scope of settings | Limits and feature switches. Models, hosts, keys and other pods' settings stay in the chart. |
| Chart against dashboard | The dashboard wins. A chart value is only the starting value. Every setting has "Use chart value". Turning the dashboard off makes the bot use the chart again; stored values are kept but ignored. |
| Pages | Server-rendered Python pages with HTMX. No JavaScript build. |
| Blocked users | One global list, as today. No per-server list. |
| Extra views | Schedules and rules, workflows and workspaces, skills and memories, audit log and usage. |
| A chart value that changes later | The stored value stays. The dashboard shows that the chart changed and has a button to apply the chart's value, for one setting or for all of them. |
| Content guard | Its on/off switch is a global dashboard setting. Its key and endpoint stay in the chart. |
| Memories | Operators may read and delete them. Every read is written to the audit log. |
| Scout limits | Stay fixed in code. They are not settings and the dashboard does not show them. |
| Spend limits | No ceiling. An operator may raise a workflow's cost and token limits, or switch them off. |
| Redis password | Required when the dashboard is on, unless waived with `redis.allowNoPassword` (changed 2026-12-30: the check of section 5.4 showed a workspace container can reach Redis). Optional with the dashboard off. The dashboard warns when there is none. |
| Feature switches | A feature can be switched off for the whole bot or for one server. A server can ask for a feature that is off globally, and an operator must approve it (section 4.7). |
| Schedules and rules | The dashboard can pause, resume and delete them. It cannot edit them. |
| Notices in Discord | None. What an operator does in the dashboard posts nothing in the server. |
| Feature requests (section 16's defaults, confirmed 2026-12-30) | Asked in Discord with `/features`, by a member with Manage Server. One open request per server and feature. A refused one cannot be made again for 7 days. An operator can also switch a feature on for a server without a request. |

## 3. The shape of it

```mermaid
flowchart LR
    B[Browser] -->|HTTPS| I[Ingress<br/>already in the cluster]
    I --> D[dashboard pod<br/>FastAPI + Jinja + HTMX]
    D -->|login only| DA[Discord OAuth]
    D <-->|settings, stores,<br/>commands, sessions| R[(Redis)]
    C[core pod<br/>the bot] <-->|settings, stores,<br/>status, commands| R
    C --> DG[Discord gateway]
    C --> DS[Docker socket]
```

- **A new service, `dashboard/`, in its own pod and image.** It never runs inside core. Core holds the
  node's Docker socket and the bot token; a web login must not sit in the same process.
- **The dashboard talks only to Redis and, at login, to Discord's OAuth endpoints.** It has no bot
  token, no Docker socket and no LLM keys.
- **Core stays the only thing that acts.** The dashboard stores a setting or sends a command; core
  reads it and does the work.

Three kinds of traffic go through Redis:

| Kind | Direction | How |
|---|---|---|
| Settings | dashboard writes, core reads | Redis hashes, plus a pub/sub message so core reloads at once |
| Data the stores already hold (schedules, skills, memories, workflow records) | both read; the dashboard writes through the same store classes core uses | the existing keys |
| Things only the core process knows or can do (running work, cancel, workspace reset, names of servers) | core publishes status; the dashboard sends commands | a status hash with a heartbeat, and a command stream |

### Why Redis and not an HTTP API in core

- Core needs no inbound port besides `/metrics`, so nothing new in core faces the network.
- Core already depends on Redis for everything else. No second failure mode.
- Settings must be in Redis anyway, so that they survive restarts.

The cost is that a command is not a direct call: the dashboard sends it, then waits a moment for
the result (section 8).

### Shared code

The dashboard reuses core's own modules, so a rule has one home:

- the pure policy modules (`automation_policy`, `skill_format`, `workflow_policy`, the new
  `settings_registry`), and
- the stores that need only Redis (`automation_store`, `skill_store`, `workflow_store`,
  `user_memory`, `config_manager`, `redis_client`).

The dashboard image is built from the repository root and copies `core/classes` in. A new test
(`dashboard_boundary_tests.py`) walks the imports the dashboard reaches and fails if any of them
needs `discord`, `agents`, `docker` or `openai`. That keeps the dashboard image small and stops a
later change from dragging the bot's runtime into it.

## 4. Settings

### 4.1 One list of managed settings

A new pure module, `core/classes/settings_registry.py`, lists every setting the dashboard manages.
One entry per setting:

| Field | Meaning |
|---|---|
| `name` | The existing env var name (`BRAIN_MAX_TURNS`). It stays the one name a setting has: in AGENTS.md, `.env.example`, the chart and now the dashboard. |
| `kind` | `int`, `float`, `bool`, `choice`, `timezone` or `id_list`. |
| `min` / `max` / `choices` | What is accepted. |
| `scope` | `global` (one value for the bot) or `server` (a global value that one server may override). |
| `applies` | `live`, `new work` (jobs started after the change), `next call` (the next voice call) or `restart`. |
| `needs_chart` | For features with their own pods (voice, pictures): the switch can only turn off what the chart installed. |
| `group`, `label`, `help` | What the page shows, in plain words. |
| `values_key` | The chart key it came from, shown next to "Use chart value". |

The registry is the only place that knows what is managed. Core validates with it when loading, the
dashboard validates with it when saving.

Two tests keep it honest, in the style of `settings_docs_tests.py`:

- Every env var core reads is either in the registry or in an explicit `CHART_ONLY` set with a
  reason. A new setting fails the test until someone decides where it belongs.
- The table in `docs/admin-settings.md` matches the registry.

### 4.2 Where values are stored

Stored as text, in the same form as the env var. The existing parsers then need no change.

| Key | What |
|---|---|
| `dcb:settings:v1:<instance>:global` | hash: setting name → value. The global values. |
| `dcb:settings:v1:<instance>:origin` | hash: setting name → `chart` (copied in) or `admin`, with who, when, and the chart's value at that moment. The last part is how the dashboard tells "an operator changed this" from "the chart changed since". |
| `dcb:settings:v1:<instance>:chart` | hash: setting name → the value core's environment has now. Written by core at every start. Used for "Use chart value" and for the "differs from chart" badge. |
| `dcb:settings:v1:<instance>:guild:<guild id>` | hash: setting name → value. One server's overrides. Only settings with scope `server`. |
| `dcb:settings:v1:<instance>:notes` | hash: setting name, or `blocked:<user id>` → a note an operator wrote (why a user is blocked). Never read by core. |
| `dcb:settings:v1:<instance>:rev` | a counter, raised on every change. |
| `dcb:settings:v1:<instance>:changed` | pub/sub channel: "something changed, reload". |

`<instance>` is the existing `WORKSPACE_INSTANCE` label, so two bots on one Redis keep separate
settings, global and per server. Otherwise the operators of one bot could change the limits of
another in a server both are in.

Formats, so that two builders write the same thing:

- A value is the env var's text, checked by the registry before it is stored.
- An `origin` value is JSON: `{"source": "chart" | "admin", "by": "<user id or empty>", "at":
  "<ISO time>", "chart": "<the chart's value then>"}`.
- Values are compared after parsing, never as text: `0.50` equals `0.5`, `true` equals `1`, and a
  block list is a set, so its order does not matter.
- Two operators editing at once: a form carries the value it was drawn with. A save is refused, and
  the row redrawn, when the stored value is no longer that one.

The per-server settings that are already in Redis (personality, temperature, reply chance, voice
name, speed and wake word, workspace progress) keep their keys. The dashboard reads and writes them
through `config_manager`; they are not moved.

### 4.3 How a value is resolved

Per setting, the first of these that has a valid value:

1. the server's override (scope `server` only),
2. the global value in Redis,
3. the env var (the chart value),
4. the default in code.

**Stored beats empty.** A setting that is present in a hash wins, even when its value is empty, `0`
or `false`. Only a setting that is absent falls through to the next step. So an operator who
removes the last blocked user stores an empty list, and the chart's list does not come back. The
two ways back are exact:

- **"Use global"** on a server's row deletes that field from the server's hash.
- **"Use chart value"** on a global row stores the chart's current value and records the origin as
  `chart`. It does not delete the field, so the setting stays pinned like every other.

A stored value that is not valid for its kind is the one other case that falls through
(section 4.4).

Because it is per setting, a setting added in a later release works before anyone has seen it in the
dashboard: it falls through to the chart value.

With the dashboard off (`DASHBOARD_ENABLED` unset), steps 1 and 2 are skipped. The bot behaves
exactly as it does today, and every existing test keeps passing unchanged.

A feature with `needs_chart` is on only when the chart installed it **and** the dashboard switch is
on. The dashboard can never switch on voice in a release that has no voice sidecar.

### 4.4 How core reads them

Some readers cannot wait for Redis. `blocklist.is_blocked` runs on the first line of `on_message`
and inside a synchronous gateway parser. So core keeps the settings in memory:

- **`core/classes/runtime_settings.py`** (pure): holds the loaded hashes and does the resolution.
  `runtime_settings.env(guild_id=None)` returns a read-only mapping that looks like `os.environ`.
- **`core/classes/settings_sync.py`** (needs Redis): loads the hashes at startup and reloads on a
  pub/sub message. It also checks `rev` every 15 seconds, because pub/sub messages are lost while a
  connection is down. The first load runs in `Bot.setup_hook`, on the bot's own event loop and
  before the gateway connects, ahead of the line that installs the block list's interaction gate.

The policy modules stay pure. Most already take an `env` argument (`brain_policy`,
`workflow_policy`, `workspace_lifecycle`, `llm_roles`, `skill_format`).

The readers that use `os.environ` directly get the same `env` argument: `automation_policy`,
`blocklist`, `history_policy`, `reply_policy`, `event_format`, `voice_policy`, `web_policy`,
`research_format`, `image_generation`, `image_review`, `image_prompt`, `whats_new`,
`message_queue`, `content_guard`, `workspace_inputs`, `text_llm_handler.persona_max_turns`, and both readers of `SHOW_THINKING` (`message_handler` and
`automation_runner`, which parsed it differently and now share one parser,
`response_filter.show_thinking`: on for `1`, `true`, `yes` and `on`, off for anything else. This
changes the bot with the dashboard off too: a blank value, `no` or `off` used to mean on in chat,
and `yes` or `on` used to mean off in automatic runs. `admin-progress.md` lists the other two
changes that do, the workspace check and a voice call's context). Keep the argument
named `env`: the AST walk in `settings_docs_tests.py` finds setting names through it.

**Which server.** Many readers have no server id to hand: `get_current_datetime()` (the timezone),
`brain_tools()`, the help card, and `automation_policy.settings()` as the stores call it. Passing
an id through every one of them would be easy to miss in one place, and a missed place would
quietly use the global value. So the server is carried the way the lane is
(`llm_lanes.current_lane`):

- `runtime_settings.current_guild` is a context variable, set where work for a server starts: a
  queue worker taking a message or an automation job, a voice turn, a workflow's task (which
  starts from an empty context, so it sets its own), a slash command or button, and a dashboard
  request for a server's page. Slash commands, buttons and modals get it from a wrapper around
  discord.py's interaction parser (`runtime_settings.scope_interactions`): discord.py creates each
  one's task inside that call, so the task inherits it. A voice call's tasks start from an empty
  context with only the server set (`VoiceSession._spawn`).
- `runtime_settings.env()` with no argument resolves for that server, and globally when none is
  set. `env(guild_id)` is still there for code that handles several servers at once, such as the
  schedule poll.
- A test walks every entry point and fails when one does not set it.

**Only valid values reach a parser.** Some parsers raise on a bad value
(`automation_policy.settings()` does, below a minimum). The registry checks every value when it is
loaded, so the mapping a parser sees only ever holds values the registry accepted.

**The dashboard resolves settings the same way.** It reuses stores that read settings themselves:
`AutomationStore` checks a server's quota and minimum interval when an entry is edited. The
dashboard process has none of core's environment, so it runs the same `runtime_settings`
resolution with the `chart` hash (section 4.2) standing in for the env step. It does not use a copy
of the configmap: core is the one that reports which chart values it is really running with.

Failure rules:

- **Redis is down at startup, dashboard on**: core retries, then exits. It must not start with the
  wrong block list or limits.
- **Redis drops later**: core keeps the last values it loaded.
- **The stored settings vanish while core runs** (a flush, or a Redis restarted without its data):
  core keeps the last values it loaded and logs an error. Loading the empty hash would put the
  chart's block list back and unblock anyone blocked only in Redis. A restart of core imports the
  chart's values again. If anything is written to the emptied hash, core loads it; the dashboard
  must not save into a `global` hash that has lost its values (phase 2).
- **A stored value is not valid**: that setting falls to the next step, core logs it, and the
  dashboard shows a warning. The block list is the exception: an invalid list keeps the previous
  list, so a typo never unblocks anyone. At startup there is no previous list, so core exits, as it
  does today for an invalid `BLOCKED_USER_IDS`.

### 4.5 Taking over from the chart

When core starts with `DASHBOARD_ENABLED` set:

1. It writes its environment's value of every managed setting to the `chart` hash.
2. For every managed setting whose env var is set and has no global value yet, it copies the env
   value in (`HSETNX`) and records the origin as `chart`. "Set" includes set to empty: the chart
   renders an empty block list as `BLOCKED_USER_IDS: ""`, and that is imported as an empty list.
   The value and its origin are written in one step (a script), so a dropped connection never
   leaves a value without an origin. An env value the registry does not accept is not copied: it
   is logged, and the reader keeps using the env var as it does today. A value with no origin was
   set by hand.

That is the import. It is per setting and safe to repeat: the first start imports everything, a later
release imports only the settings it added, and nothing an operator changed is ever overwritten.

From then on a changed chart value does nothing to a stored setting, whether a host edited
`values.yaml` or a new release changed a default. The dashboard shows it instead:

- A row whose stored value is not the chart's value has a "differs from chart" badge and a "Use
  chart value" button.
- A row whose chart value is no longer the one recorded in `origin` has a "chart changed" badge.
  These are the ones worth a look after an upgrade.
- The Global settings page has a **Chart changes** panel listing every "chart changed" setting,
  with the stored and the chart value side by side, and two buttons for the ticked ones or for
  all: "Apply" and "Keep mine".

"Apply" stores the chart's value and records the origin as `chart` again. "Keep mine" leaves the
value alone and only records the chart's new value in `origin`, so the badge and the Overview
warning go away once an operator has looked. Both are written to the audit log. Nothing is ever
applied without a button.

Turning the dashboard off and on again does not import a second time. The values stored before are
still there and win again, whatever the chart says now.

The chart keeps rendering every value into the configmap. Nothing is removed from `values.yaml`,
so no upgrade breaks, and turning the dashboard off needs no migration. The managed keys get a
comment in `values.yaml` ("managed in the dashboard when `dashboard.enabled`"), and `NOTES.txt`
says so after an install.

### 4.6 When a change takes effect

| Applies | Meaning | Examples |
|---|---|---|
| live | The next read uses it. | blocked users, schedule and rule quotas, reply behaviour, history window |
| new work | A running job keeps the limits it started with. | brain and workflow turn, time, token and cost limits |
| restart | Sized or started once in the process. The page shows the pending value beside the running one. | queue size, workspace idle time and save interval |

Core reports the values it is actually running with (section 7), so the page can say "8 saved,
4 running until the next restart" instead of guessing.

Work needed in core so that fewer settings need a restart:

- `SHOW_THINKING` is a module constant in `message_handler.py`. Read it per reply.
- `BRAIN_MAX_CONCURRENT` sizes a semaphore built once (`brain._brain_slots`). Replace it with a
  small limiter whose size can change.
- The schedule loop and the skills tidy-up are started in `on_ready` only when their feature is on.
  With the dashboard on, start them always and let each tick check the switch.

Work needed so that `restart` is true:

- **The queue is built too early.** `main.py` builds it when the module is imported, before any
  setting can be loaded, so a stored `QUEUE_MAX_SIZE` would never be used. Build it after the first
  load.
- **One value per process.** A `restart` setting is read once, at start, and every reader uses that
  value. Today `workflows.py` reads `WORKSPACE_MAX_WARM` again for each workflow while the workspace
  manager keeps the number it started with; after a change the two would disagree.

### 4.7 Feature switches and slash commands

Slash commands are registered once, for every server. Discord can also register commands per
server, but that means a sync for each server and its own rate limits, so the plan keeps one global
set.

- **A feature's commands exist while it is on anywhere**: on globally, or on for at least one
  server. When that changes, core adds or removes the commands and syncs, without a restart. This
  needs one command tree that lives as long as the bot: today `register_commands` builds a new
  tree on every call, and discord.py allows a client only one. Syncs are batched: at most one a
  minute, since Discord limits how often commands may be created.
- **A per-server switch** refuses at run time: the command answers with a short private card ("This
  is switched off on this server"), the brain is not given the feature's tools in that server, and
  `/help` leaves it out there.

A brain call's tool list is still fixed for a given server, so the cached prompt prefix holds.

**What a switch can be set to.**

| Global | Server | Result in that server |
|---|---|---|
| on | (nothing set) | on |
| on | off | off |
| off | (nothing set) | off |
| off | on, approved by an operator | on |

A server's "on" only ever exists because an operator set it: either directly on the server's
Settings tab, or by approving a request. The feature's loops (the schedule poll, the skills
tidy-up) run while the feature is on anywhere and skip the servers where it is off. A feature with
its own pods can only be on where the chart installed it.

**Asking for a feature.** Server admins have no dashboard access, so the request comes from
Discord:

- A new command, `/features`, shows which features are on in this server. It answers privately.
- A feature that is off globally has a "Request" button, for members with Manage Server. One open
  request per server and feature. A refused request cannot be made again for 7 days.
- Requests are kept in Redis (`dcb:admin:v1:<instance>:requests`: server, feature, who asked,
  when, state) by a small store, `feature_requests.py`, that both core and the dashboard use.
- The dashboard has a **Requests** page, and the Overview shows how many are open. "Approve" sets
  the server's switch to on. "Refuse" closes the request. Both go in the audit log.
- Nothing is posted in the server either way (see Decisions). `/features` shows the outcome the
  next time someone looks: on, requested, or refused.
- A feature that is off for one server only (global on, server off) cannot be requested. An
  operator switched it off for that server on purpose.

`/features` is a new command a Discord user can see, so the phase that adds it also adds its
`/help` entry and its What's New note.

### 4.8 On-change hooks

A few settings need more than a new value. The registry lets a setting name a hook that core runs
after a reload:

- `BLOCKED_USER_IDS`: send the new ignore list to the voice sidecar for calls in progress. The
  sidecar's `config` message already takes one at any time (`VoiceSession._configure_sidecar`), so
  the protocol does not change.
- Global feature switches: sync the slash commands.
- `LLM_CHAT_RESERVED`: resize the lanes now, not at the next 5-minute refresh.
- `QUEUE_WORKERS`: top the worker pool up to the new number. A lower number already takes effect as
  workers come back for their next item.

The voice bridge is still started in `on_ready` only when the chart turned voice on. The dashboard's
voice switch decides who may start a call, not whether the bridge runs.

## 5. Login and access

### 5.1 Signing in

Discord's OAuth2 authorization-code flow. It needs two things from the Discord developer portal: an
application's **client id and client secret**, and a redirect URL (`<baseUrl>/auth/callback`) added
to that application.

Any Discord application works, because the login only asks who the user is and user ids are the
same everywhere. `docs/admin.md` recommends **a separate application made only for the login**, not
the bot's own. A client secret is more than login material: Discord can issue tokens for the
application's owner from it. Keeping the bot's secret out of the dashboard keeps that power out
too.

1. `/login` creates a random `state`, stores it in Redis for 10 minutes and sends the browser to
   Discord, asking only for the `identify` scope.
2. `/auth/callback` checks the `state` (used once), swaps the code for a token, asks Discord who the
   user is, and throws the token away. Nothing from Discord is kept except the user's id, name and
   avatar.
3. If the id is in `dashboard.admins`, a session is created. If not, the page says the account has
   no access, and the attempt is written to the audit log.

PKCE (`S256`) is used on top of `state`. Checked when phase 2 was built (2026-12-30): Discord's
OAuth2 documentation says it supports PKCE with the authorization code grant, accepts only `S256`,
and still wants the verifier when the client also sends its secret. The dashboard sends both. The
`state` is also set as a short-lived cookie, so a sign-in only finishes in the browser that
started it.

### 5.2 Sessions

- Kept in Redis, not in a signed cookie. Logging out, or removing someone from `dashboard.admins`,
  ends their access at once. There is no signing key to manage.
- The cookie holds a random session id: `__Host-` prefix, `Secure`, `HttpOnly`, `SameSite=Lax`.
  Redis holds only its SHA-256 (`dcb:admin:v1:<instance>:session:<hash>`), so reading Redis does
  not give anyone a session they can use.
- Idle timeout 12 hours, hard limit 7 days. Both can be set in the chart.
- The admin list is checked on every request, not only at login.

### 5.3 Who may do what

One function decides: `can(user, action, guild_id)`. Today it answers yes for anyone in
`dashboard.admins`. Every route calls it, so adding a read-only role, or access for a server's own
admins, later means changing that function and not every page.

### 5.4 Hardening

| Risk | Defence |
|---|---|
| Forged requests from another site | A per-session CSRF token on every request that changes something, sent by HTMX as a header; the `Origin` header is checked too. `SameSite=Lax` cookie. |
| Script injection | Jinja auto-escaping everywhere. Text from Discord (names, skills, memories, schedule actions, requests) is always shown as text, never as HTML or Markdown. A strict Content-Security-Policy: scripts and styles only from the dashboard itself, no inline script, HTMX served locally with `allowEval` off. |
| Clickjacking | `frame-ancestors 'none'`. |
| Stolen or sniffed session | TLS at the ingress, HSTS, `Secure` cookies, short idle timeout, sessions that can be revoked. |
| Login abuse | Rate limits on `/login` and `/auth/callback`, counted in Redis: per client address when `dashboard.trustedProxies` is set, and per Discord id once the callback knows it. With no trusted proxies every visitor looks like the ingress, so only a high overall limit applies, or one visitor could lock the operators out; the chart's notes say to set the proxies. Requests to Discord's token endpoint stop for as long as Discord says after it answers 429 (and have an overall limit as a backstop), so a flood of callbacks cannot get the address blocked by Discord. The limits make locking the operators out expensive, not impossible: a flood from hundreds of addresses stops new sign-ins while it lasts, and existing sessions keep working. Unknown accounts get the same plain page. |
| A flooded audit log | Refused sign-ins go to their own short list, limited per Discord id, so they cannot push real changes out of the audit log. |
| Host-header and redirect tricks | The external address comes only from `dashboard.baseUrl`, never from the request. `next=` after login accepts only a local path. Forwarded headers are trusted only from `dashboard.trustedProxies`. |
| Cached private pages | `Cache-Control: no-store` on every signed-in page. |
| A compromised dashboard | It has no bot token, Docker socket or LLM key. Settings that guard the host stay in the chart (section 5.5). Commands are a fixed list that core validates. A NetworkPolicy limits what the pod can reach. What it does have is Redis: see "Redis is the trust boundary" below. |
| A compromised container | Runs as a non-root user with a read-only root filesystem, no added capabilities and no service-account token. |
| Tampering nobody notices | Every change is written to the audit log in Redis and to the pod's log. |

**Redis is the trust boundary.** Whoever can write to Redis can change settings, send commands and
edit what the bot reads. Three things follow, and all three are part of the plan:

1. **Core must not trust a container id from Redis.** Today it does. A server's workspace record
   names a container, and core resumes that container (`workspace_manager._start`) and, on a reset,
   force-removes it (`_wipe`, `_remove_container_id`), without checking that it is one of its own.
   A forged record plus a reset would delete any container on the node. Core must check the
   container's `dcb.role`, `dcb.instance` and `dcb.guild` labels before it resumes or removes one.
   The rest of the record is not trusted either: the sandbox SDK would act on a stored session
   state (a forged one could copy a file from core's own disk into a workspace), so core takes
   only the container id from the record and builds the state itself. A recorded container that
   no longer exists is never resumed.
   This is worth fixing whether or not the dashboard is built, and it goes in phase 1.
2. **Redis can have a password** (`redis.password` / `redis.existingSecret`, read by core and the
   dashboard as `REDIS_PASSWORD`), and a NetworkPolicy lets only core and the dashboard reach it.
   With the dashboard on, the chart refuses to render without one unless `redis.allowNoPassword`
   is set (first the password was optional; the check in point 3 changed that). The Overview
   warns when there is none, and
   `docs/admin.md` recommends one for a dashboard on the public internet.
3. **Check what the workspace containers can reach.** They run on the node's Docker network, not
   in a pod, so a pod NetworkPolicy may not cover them. If one can reach Redis, a Discord user who
   steers the brain's shell could write to it. Phase 2 tests this on a cluster and writes down
   what it finds in `docs/admin.md`. If they can reach it, a Redis password is what closes it,
   and the guide says so plainly.

**The dev login.** OAuth cannot be exercised in CI or without a public callback, so the dashboard has
`DASHBOARD_DEV_LOGIN`, like `WORKFLOW_DEV_INJECT`: local testing and E2E only, never in the chart.
The dashboard refuses to start with it set unless `baseUrl` is a localhost address, and compose
publishes the dashboard's port on `127.0.0.1` only, so the dev login is never reachable from another
machine.

### 5.5 What a dashboard may never change

A stolen operator session, or a broken dashboard, should not be able to reach the host. So these
stay in the chart whatever the scope:

- the workspace's container image and its memory, CPU and process limits,
- the Docker socket path,
- every credential, LLM host and model,
- the content guard's key and endpoint.

Spending is not on this list. By decision the dashboard may raise a workflow's cost and token
limits or switch them off, within the registry's own bounds. A stolen session could therefore run
up the LLM bill; the audit log and the provider's own spending limit are the checks on that.

The content guard's on/off switch is the one safety control the dashboard does manage, as a global
setting. Turning it off asks for confirmation, is written to the audit log, and the Overview shows
a warning for as long as it is off.

## 6. The pages

### 6.1 Layout

- A left menu: **Overview**, **Running work**, **Servers**, **Global settings**, **Blocked users**,
  **Requests**, **Schedules**, **Audit log**, **Usage**.
- A top bar: the bot's state (online, version, last heartbeat) and the signed-in user with "Sign
  out".
- A server's page has tabs: Overview, Settings, Personality and chat, Schedules and rules,
  Workflows, Workspace, Skills, Memories.

### 6.2 Design rules

- **Plain words**, like the bot's cards. "Model turns per brain call", not `BRAIN_MAX_TURNS`; the
  env name is shown small underneath for people who know it.
- **Colour means state**, and the same colours as the cards: blurple active, yellow working, green
  done, orange heads-up, red failed, grey over, pink waiting on someone.
- **A setting row shows where its value comes from.** Example for a server override:

  ```
  Model turns per brain call                                  [ 60 ]  Save
  BRAIN_MAX_TURNS · applies to new work
  ● Overridden for this server   Global: 100   Chart: 100     Use global
  ```

- **Nothing destructive in one click.** Cancel, delete and reset ask first. A workspace reset asks
  for the server's name to be typed.
- **Light and dark** from the browser's setting. Keyboard reachable, labelled controls, readable
  contrast. Works on a phone.
- **Live parts poll** with HTMX (running work every few seconds). No WebSocket.
- **Empty and error states say what to do**: "The bot has not reported in for 2 minutes. Changes are
  saved and apply when it is back."

### 6.3 What each page does

| Page | Shows | Actions |
|---|---|---|
| Overview | Bot state, servers, queue depth, brain slots and LLM lanes in use, running work, the next few schedules, recent changes, warnings (restart pending, chart changed, invalid value, content guard off, Redis without a password) | - |
| Global settings | Every managed setting by group, with value, chart value, origin and when it applies. Filters: changed, differs from chart, chart changed, needs restart | Save, use chart value, apply chart changes (one or all), export and import as JSON |
| Blocked users | The list, with each id's name and an optional note (why, when, by whom) | Add by id, remove |
| Servers | Every server the bot is in: name, members, overrides in force, running work | Open one |
| Server · Settings | Server-scope settings, each either "uses global" or overridden | Override, use global |
| Server · Personality and chat | Personality, temperature, reply chance, voice name, speed and wake word, workspace progress | Edit |
| Running work | Brain calls and workflows across all servers: server, channel, who asked, the request (shortened), how long, what it is doing now, turns and tokens so far | Cancel |
| Schedules | Upcoming runs across all servers, soonest first | Open the entry |
| Server · Schedules and rules | Schedules, follow-ups and rules: state, next run, last result, who last edited | Pause, resume, delete |
| Requests | Servers asking for a feature that is off globally: server, feature, who asked, when | Approve, refuse |
| Server · Workflows | Running and recent workflows: state, step, tokens and cost | Cancel a running one |
| Server · Workspace | Running or stopped, calls using it, last save, saved size against the limit | Reset |
| Server · Skills | Skills with use counts and versions; a skill's text and history | Delete, restore, revert, export |
| Server · Memories | People with saved memories, and a person's memories | Delete one, delete all for a person |
| Audit log | Who did what, when, from where; old and new value | Filter |
| Usage | Per server and per day: messages, replies, brain calls, workflows, tokens, reported cost | - |

## 7. What core publishes

The dashboard cannot ask Discord or the core process directly, so core writes what it knows to
Redis. Everything is under `dcb:admin:v1:<instance>:`.

| Key | What | Updated |
|---|---|---|
| `core` | Version, start time, queue depth, brain slots and lanes in use, the running value of every `restart` setting. Expires after 30 seconds. | every 10 seconds |
| `guilds` | hash: server id → name, icon, member count | at start, and when a server is joined, left or renamed |
| `guild:<id>:channels` | hash: channel id → name, so a schedule can show where it posts | at start and on channel changes |
| `runs` | hash: run id → a running brain call or workflow (server, channel, requester, shortened request, kind, started, state, status line, turns, tokens) | on start, on end, and at most every 5 seconds while it runs |
| `users` | hash: user id → name, kept a day | when the dashboard asks for a name it does not have |
| `workspaces` | hash: server id → whether its workspace is running, how many calls hold it, and whether a reset is waiting | when any of these changes |

If `core` has expired, the dashboard treats `runs` and `workspaces` as out of date and says so. Core
clears both when it starts.

Each entry is one JSON object. `core`, `guilds` and `users` arrive with phase 2, `runs` with phase
4, `guild:<id>:channels` with phase 5 and `workspaces` with phase 6. Core writes none of them, and
reads no commands, while the dashboard is off.

## 8. Commands

For anything only the core process can do, the dashboard adds an entry to a Redis stream,
`dcb:admin:v1:<instance>:commands`: an id, a type, arguments, who asked and when.

Core reads the stream in one background task and answers by writing
`dcb:admin:v1:<instance>:result:<id>` (kept 5 minutes). The page polls for the result for up to
26 seconds and then shows it: "Stopped", "It had already finished", or "The bot did not answer".
Core drops a command older than 15 seconds and gives its handler 10 seconds, so after 26
seconds "did not answer" always means the action did not happen and will not happen later.

| Command | Does |
|---|---|
| `brain.cancel` | Stops one brain call (section 9). |
| `workflow.cancel` | Calls the existing `workflows.request_cancel`. |
| `workspace.reset` | The same reset as `/workspace reset`: now, or as soon as the workspace is free. |
| `user.lookup` | Fetches a user's name for the block list page. |
| `voice.leave` | Ends a call in a server (optional, later). |

Rules:

- The list is fixed. Core rejects an unknown type or arguments that do not validate.
- A command older than 15 seconds is dropped. A cancel sent while core was down must not hit
  something else after it restarts.
- Core reads only commands that arrive after it started.
- Every command is in the audit log, with its result.

## 9. Cancelling brain work

Today nothing can stop a brain call from outside. `message_queue._in_flight` knows a run exists in a
channel but holds no task and no server id.

**A registry of runs.** A new module, `core/classes/brain_runs.py`, records each brain call when
`run_brain` starts: an id, the server, the channel, who asked, the request, the kind (chat,
automatic, voice), when it started, and its state (waiting for a slot, waiting for the workspace,
running, asking the user, posting files). It also holds a way to cancel it. The same registry feeds
`runs` in section 7.

**Cancel stops the brain, not the reply.** Cancelling the worker's task would kill the whole reply:
no files, no answer, and for an automatic run a claim that is never recorded. Instead a cancel is
handled like the limits that exist already:

- The brain's `Runner.run` is started as its own task inside `_run_and_deliver`. A cancel marks the
  run as stopped by an admin and cancels only that task.
- `_run_and_deliver` treats it like a timeout: `stopped = "An admin stopped it."`. The files made
  so far are posted, the status card closes, and the persona gets a `partial` report and is told
  not to ask again in that reply.
- A call that is still waiting for a slot or for the workspace ends at once with a `failed` report
  that says the same.
- A call that is already posting its files is left to finish.

So an automatic run still records its outcome, a voice turn still speaks, and whatever the call
left running in the workspace is killed when the last call lets go of it, as today.

Details a builder needs:

- **Telling an admin's cancel from a shutdown.** Both arrive as `CancelledError`. Use the pattern
  the workflows already have (`workflows.py`, where a helper is cancelled): set a flag on the run
  first, and treat the error as an admin's stop only when the flag is set and the surrounding task
  is not itself being cancelled (`asyncio.current_task().cancelling()`). Anything else is raised
  as it is today.
- **Each waiting state needs its own handle**: the wait for a slot, the wait for the workspace, the
  download of chat files, and `ask_user`'s wait for an answer.
- **Close the model call's metrics** with `hooks.abandon_llm_call`, as the timeout path does.
- **The in-flight hint and the status card need no new code.** `ask_brain` returns normally, so
  the tool-end hook clears the hint and `progress.finalize` closes the card.
- **No second try in that reply.** After an admin's stop, `ask_brain` refuses for the rest of that
  reply. The persona is already told not to ask again; this makes sure of it.

**Workflows** need nothing new: `request_cancel(wf, "an admin stopped it")` already cancels every
running helper and keeps the files.

**What Discord sees**: only that it was stopped ("an admin stopped it"). Never who. This is the
one dashboard action a server notices, because a reply that was already under way has to end
somehow. Every other action is silent: deleting or restoring a skill, pausing or deleting a
schedule, resetting a workspace and deleting memories post nothing, unlike the slash commands
that do the same from inside Discord.

## 10. Schedules, rules and follow-ups

Upcoming runs are already in Redis: `dcb:automations:v1:due` is a sorted set of `guild:id` scored by
the next run. The Schedules page reads the soonest entries and their records. Times are shown in
each schedule's own timezone.

A server's tab lists schedules, follow-ups and rules through `AutomationStore`, with state, next
run, `last_result` and the last editor.

**The dashboard can pause, resume and delete. It cannot edit.** An automatic run acts as the
entry's **last editor**: their permissions are checked, and an entry whose editor left the server
is suspended. Text edited by an operator would run in that member's name, so editing stays in
Discord, with the people who are in the server.

Pausing and resuming go through `AutomationStore.update`, which today records whoever made the
change as the editor. An operator is usually not a member of the server, so a dashboard change
must keep `editor_id` as it was and record the operator separately (`admin_edit`: who and when).
`update` gets an explicit argument for this; it is never guessed from the id.

Resuming does not help an entry that was suspended because its editor left or lost a permission:
it is suspended again at its next run. The page says why an entry is suspended, so an operator
does not try.

Quotas still apply to dashboard edits. They are the server's resolved quotas (section 4.3).

**Schedules and rules switched off for one server.** That server's due schedules stay due and are
not run, which is what happens today when the feature is off for the whole bot. Switched back on,
an overdue schedule runs once and then returns to its normal times.

## 11. Workflows, workspaces, skills, memories

- **Workflows.** Running ones come from `runs`. Recent ones are in Redis for 30 days but have no
  per-server index, so `WorkflowStore.save` also adds each id to a new sorted set
  (`dcb:workflows:v1:<guild>:recent`, trimmed to the newest 50).
- **Workspaces.** The saved record and snapshot size are in Redis. Whether it is running and how
  many calls hold it comes from core's status. Reset is a command.
- **Skills.** Through `SkillStore`: list, show, history, delete (soft), restore, revert, export. An
  operator's change counts as a person's change, so the daily tidy-up leaves that skill alone.
- **Memories.** `guild:<id>:user:<id>` lists. Operators may read them and delete them, one memory
  or all of a person's. Finding who has memories in a server uses `SCAN` with a pattern, never
  `KEYS`. Memories are personal data: opening a person's memories is written to the audit log, and
  the page says so. `UserMemory` reads, changes and writes a list with no guard today, so a delete
  from the dashboard could undo a memory the bot saves at the same moment; phase 7 makes its
  changes atomic.

## 12. Audit log and usage

- **Audit log.** A Redis stream (`dcb:admin:v1:<instance>:audit`, trimmed to about 10,000 entries):
  who, when, from which address, what, which server, the old and the new value. Sign-ins, refused
  sign-ins, every change, every command, and every look at a person's memories. The same line goes
  to the pod's log, so a copy exists outside Redis.
- **Usage.** Prometheus has totals, but not every host runs it, and tokens are not counted per
  server. Core adds daily counters per server (`dcb:usage:v1:<guild>:<date>`, kept 90 days):
  messages, replies, brain calls, workflows, images, tokens in and out, and the cost the provider
  reported. The token and cost numbers exist per model call (`token_usage.py`, `laned_model.py`,
  `side_llm.py`) but carry no server today; the `current_guild` context variable of section 4.4
  is what lets each call be counted for its server. They are shown to operators only and never
  appear in Discord. The counters are written only while the dashboard is on. Beside the
  per-server days there are `dcb:usage:v1:all:<date>` (every server added up, for the totals),
  `dcb:usage:v1:servers` (each server's newest day) and `dcb:usage:v1:flush:<process>` (the last
  batch written, so it is not written twice).

## 13. The chart

New values, following what `helm create` produces, so they look familiar:

```yaml
dashboard:
  enabled: false
  image: ""                # empty = the release's repository, tag dashboard-<version>
  # The address people open, exactly as the browser sees it. Used for the
  # Discord redirect and the cookie. Add <baseUrl>/auth/callback to the
  # application's redirects in the Discord developer portal.
  baseUrl: ""              # https://bot-admin.example.com
  # Discord user ids that may sign in. Quote every id.
  admins: []               # ["123456789012345678"]
  # The Discord application used for the login. Best a separate one made
  # only for this, not the bot's own.
  discord:
    clientId: ""           # the application's id
    clientSecret: ""       # the application's client secret (not a bot token)
  # A Secret you manage yourself, instead of clientSecret above.
  # Key: DASHBOARD_DISCORD_CLIENT_SECRET
  existingSecret: ""
  session:
    idleMinutes: 720
    maxHours: 168
  service:
    type: ClusterIP
    port: 80
    annotations: {}
  ingress:
    enabled: false
    className: ""          # e.g. nginx or traefik; empty = the cluster's default
    annotations: {}        # e.g. cert-manager.io/cluster-issuer: letsencrypt
    hosts:
      - host: bot-admin.example.com
        paths:
          - path: /
            pathType: Prefix
    tls: []
    #  - secretName: bot-admin-tls
    #    hosts:
    #      - bot-admin.example.com
  # Addresses (CIDRs) of the proxies whose X-Forwarded-* headers are trusted:
  # the ingress controller's pods. Empty = none are trusted, and login limits
  # cannot tell visitors apart.
  trustedProxies: ""
  networkPolicy:
    enabled: true
    # Which pods may reach the dashboard: usually the ingress controller's
    # (a list of NetworkPolicy "from" entries). Empty = any pod in the
    # cluster may; the limits on what the dashboard can reach still apply.
    ingressFrom: []
    # Extra places the dashboard may reach, e.g. a Redis outside the chart.
    extraEgress: []
  resources:
    limits: {cpu: 500m, memory: 256Mi}
    requests: {cpu: 100m, memory: 128Mi}
  podAnnotations: {}
  nodeSelector: {}
  tolerations: []
  affinity: {}

redis:
  password: ""             # required with the dashboard on, recommended always
  existingSecret: ""       # key REDIS_PASSWORD
  allowNoPassword: false   # true = run the dashboard with an open Redis anyway
  networkPolicy:
    enabled: true          # rendered only with the dashboard on
    extraFrom: []          # anything else that must reach this Redis
```

How certificates work, for a host new to this: the Ingress names a TLS secret under `tls`. Either
create that secret yourself from a certificate you have, or, with cert-manager in the cluster, add
its annotation and it creates and renews the secret. The chart installs neither an ingress
controller nor cert-manager.

New templates:

- `dashboard.yaml`: Deployment (one replica; a `checksum/config` annotation so a changed admin list
  restarts the pod; non-root, read-only filesystem, no service-account token; `/healthz` probes)
  and Service.
- `dashboard-ingress.yaml`: the Ingress, only when `dashboard.ingress.enabled`.
- `dashboard-networkpolicy.yaml`: in from `ingressFrom`; out to the chart's Redis pod, cluster DNS,
  public HTTPS (for Discord's OAuth) and `extraEgress`, in the style of the browser's policy. That
  style blocks private addresses, which is why a Redis outside the chart needs `extraEgress`.
- `secret.yaml` gains the client secret; `configmap.yaml` gains `DASHBOARD_ENABLED` for core.

The render fails, like the existing checks, when `dashboard.enabled` is true and:

- `baseUrl` is empty, or is not `https://` (localhost excepted),
- `admins` is empty or holds an unquoted id,
- `discord.clientId` is empty, or neither `clientSecret` nor `existingSecret` is set.

A Gateway API `HTTPRoute` can be added later as `dashboard.httpRoute`, beside the Ingress.

`docker-compose.yaml` gets a `dashboard` service for local work, with the dev login and its port
published on `127.0.0.1` only.

The dashboard reads the same `redisHost` as core. Its default today names one particular release
and namespace, so it only works for an install with those names; it should default to the release's
own Redis service. That is an existing fault, fixed in phase 2 because the dashboard depends on it.

## 14. Repository changes

```
dashboard/                    # the new service
  app.py                      # FastAPI app, routes, security headers
  auth.py                     # Discord OAuth, sessions, can()
  commands.py                 # send a command, wait for its result
  views/                      # one module per page group
  templates/                  # Jinja pages and HTMX fragments
  static/                     # one CSS file, htmx (vendored, pinned)
  tests/
  Dockerfile                  # built from the repository root
  requirements.txt
core/classes/
  settings_registry.py        # P  the managed settings: types, bounds, scope, when they apply
  runtime_settings.py         # P  the loaded values and their resolution
  settings_sync.py            #    load, reload on change, the import from the chart
  admin_status.py             #    what core publishes (section 7)
  admin_commands.py           #    the command stream (section 8)
  brain_runs.py               # P  the registry of running brain calls
  feature_requests.py         #    a server's requests for a feature that is off globally
  feature_commands.py         #    /features
  usage_counters.py           #    daily per-server counters
docs/
  admin.md                    # the operator's guide (written with phase 2)
  admin-plan.md               # this file
  admin-settings.md           # the per-setting list
```

Also touched:

- `release.yaml`: a sixth image, `dashboard-<tag>`. Every other image builds from its own folder;
  this one needs `core/classes` too. Do not simply use the repository root as the build context:
  there is no root `.dockerignore`, so `.env` files, the virtual environment and local private data
  would be sent to the build. As built: the context is `dashboard/`, with `core/` as a named
  build context for its modules and for `requirements.txt`, which pip takes as constraints, so
  a package the two share is pinned in one place.
- `verify-artifacts.yaml` (the per-image build and smoke test on a pull request, and `helm lint`,
  the one place helm is installed, so the chart's render checks are tested there), `tests.yaml`,
  `v3-dev-images.yaml` and `.github/dependabot.yml` (a `/dashboard` entry).
- `pyproject.toml`: `dashboard/tests` in `testpaths`. It keeps `pythonpath = ["core"]` on purpose,
  so the dashboard is imported as one package, `dashboard.<module>`, from the repository root, and
  none of its module names may match a module in core or another service.
- `core/requirements-dev.txt`: CI installs only this file, so the dashboard's packages (FastAPI and
  what it needs) are added to it for the tests.
- `dashboard_boundary_tests.py` reads import statements, including the ones inside functions (the
  stores import `metrics` that way), so a lazy import is caught too.
- `settings_docs_tests.py`: scan `dashboard/` for env vars, so its settings need an AGENTS.md row
  and an `.env.example` line like any other.
- `e2e.yaml`: run on changes to `dashboard/`; `e2e/start_stack.sh` starts it with the dev login.
- `dependabot-auto-merge.yaml`: `/dashboard` stays manual until it is added to the allowlist.
- `AGENTS.md`: the layout, a runtime item for the dashboard, the env table, and the rule that a new
  setting must be placed in the registry or in `CHART_ONLY`.
- `core/whats_new.md`: untouched by every phase but 3. The dashboard is an operator feature; the
  one thing a Discord user can newly see is `/features`, which phase 3 adds, with its note and its
  `help_catalog.py` entry.

New env vars: `DASHBOARD_ENABLED` and `REDIS_PASSWORD` (core and dashboard); `DASHBOARD_BASE_URL`,
`DASHBOARD_ADMINS`, `DASHBOARD_DISCORD_CLIENT_ID`, `DASHBOARD_DISCORD_CLIENT_SECRET`,
`DASHBOARD_SESSION_IDLE_MINUTES`, `DASHBOARD_SESSION_MAX_HOURS`, `DASHBOARD_TRUSTED_PROXIES` and
`DASHBOARD_DEV_LOGIN` (dashboard only).

The dashboard pod also gets two that exist already: `REDIS_HOST`, and `WORKSPACE_INSTANCE`, which
must be the same label core has so that both use the same keys. It gets nothing else from core's
configmap or Secret.

## 15. Phases

One pull request each. Every phase leaves the bot working with the dashboard off.

**1. Settings in core, no UI.**
`settings_registry`, `runtime_settings` with `current_guild`, `settings_sync`, the import from the
chart, the `env` argument on the readers that lack it, the changes of section 4.6, and the
on-change hooks for the block list, the lanes and the queue workers. Also the container label check
of section 5.4, which stands on its own. `DASHBOARD_ENABLED` exists but there is no dashboard yet;
settings can be changed with `redis-cli` to prove the path.
Tests: resolution order, stored-empty against absent, the import (repeatable, never overwrites),
invalid values, the block list never unblocking on a bad value, every entry point setting
`current_guild`, dashboard-off behaviour identical to today, the two registry tests.

**2. The dashboard, login and global settings.**
The `dashboard/` service, Discord login, sessions, the hardening of section 5.4, the Overview and
Global settings pages with the Chart changes panel and export and import, Blocked users, the audit
log's writing side, core's `core`, `guilds` and `users` status, the command stream with
`user.lookup` (the Blocked users page needs names), the chart templates and values, compose, the
release image, `docs/admin.md`, the Redis password, and the check of what a workspace container can
reach.
A global feature switch changed in this phase takes effect for the brain's tools at once and for
the slash commands after a restart; phase 3 removes the restart.
Tests: auth (state, allowlist, session expiry, CSRF, redirect safety), every route refusing a
signed-out request, validation on save, chart render checks, the import boundary.
E2E: the dashboard starts, a signed-out page redirects to login, and a setting saved through it
reaches core.

**3. Per-server settings and feature requests.**
Servers list, a server's Settings and Personality tabs, per-server feature switches with their
run-time refusal, the long-lived command tree with its re-sync, and feature requests: `/features`,
`feature_requests`, the Requests page.
Tests: the four rows of the switch table in section 4.7; a request needs Manage Server, cannot be
made twice, and cannot be made again for 7 days after a refusal; approving sets the override.

**4. Running work and cancel.**
`brain_runs`, the `runs` status, `brain.cancel` and `workflow.cancel`, the Running work page.
Tests: against the real `Runner` with `ScriptedModel`, as `brain_tests.py` does: a cancel while
running gives a `partial` report with its files; while waiting for a slot gives `failed`; an
automatic run still records its outcome; a stale command is dropped.

**5. Schedules and rules.**
The Schedules page and the server tab (pause, resume, delete), with the editor rule of section 10,
and the `guild:<id>:channels` status.

**6. Workflows and workspaces.**
The recent-workflows index, both tabs, the `workspaces` status, `workspace.reset`.

**7. Skills and memories.**
Both tabs, and atomic changes in `UserMemory`.

**8. Audit log page and usage.**
The audit page with filters, `usage_counters`, the Usage page.

Phases 5 to 8 do not depend on each other and can be taken in any order. The Overview and the
Servers list show running work and upcoming schedules from the phase that adds each; until then
those parts are left out, not shown empty.

## 16. Open points

### Details of the request flow (confirmed 2026-12-30)

The owner decided that a server may ask for a feature that is off globally and that an operator
must approve it. Section 4.7 fills in the parts that were not said. The owner confirmed them as
built in phase 3:

1. The request is made in Discord, with a new `/features` command, by a member with Manage Server.
2. A refused request cannot be made again for 7 days.
3. The server is not told the outcome. `/features` shows it the next time someone looks.
4. An operator can also switch a feature on for a server directly, without a request.

### Other points

1. **PKCE with Discord** needs checking against Discord's current documentation.
2. **Per-server switches leave the command visible.** It answers "switched off on this server".
   Registering commands per server would hide it, at the cost of a sync for every server.
3. **Restart from the dashboard** is not planned. The dashboard has no access to the cluster, on
   purpose. A `restart` setting shows as pending until the host restarts core.
4. **More than one dashboard replica** works, since sessions are in Redis, but the chart starts with
   one.
5. **Default improvements do not arrive on their own.** This follows from the decision that a
   stored value stays when the chart changes. A release that changes a default should say so in
   its notes, so hosts know to look at the Chart changes panel.

## 17. Ideas for later

Not in the phases above, but they fit the same design:

- A switch to pause the bot in one server, or everywhere (maintenance).
- "Leave this server" and "Forget this server" (delete its settings, memories, skills, schedules
  and saved workspace).
- Calls in progress, with a button to leave.
- The message queue's waiting items.
- Clearing the web cache.
- Health: Redis' last save, whether Docker and each LLM server answer.
- Access for a server's own admins, limited to their server and unable to raise a limit above the
  global value.
