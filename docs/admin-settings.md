# Admin dashboard: which settings it manages

The companion to [admin-plan.md](admin-plan.md). It places every `values.yaml` key: managed in the
dashboard, or kept in the chart, and why. It is a proposal until phase 1 turns it into
`settings_registry.py`; after that a test keeps this file and the registry the same.

How to read the tables:

- **Scope** `global`: one value for the whole bot. `server`: a global value that one Discord server
  may override.
- **Applies** `live`: the next read uses it. `new work`: jobs started after the change. `next call`:
  the next voice call. `restart`: after core restarts; the dashboard shows it as pending.
- **Needs chart**: the feature has its own pods. The dashboard can switch it off, or back on, only
  when the chart installed it.

The rule for what is managed: limits and feature switches that only core reads, and that cannot
weaken the host's protection.

Two decisions shape the tables:

- **Feature switches** (every "… on" row with scope `server`) can be switched off for the whole
  bot or for one server. A server gets a feature that is off globally only when an operator
  approves its request, or sets it directly (plan, section 4.7).
- **Spend limits have no ceiling.** An operator may raise a workflow's cost and token limits, or
  switch them off with 0, within the bounds the registry gives each setting.

## Managed in the dashboard

### Access

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Blocked users | `blockedUserIds` | `BLOCKED_USER_IDS` | global | live |

A change also updates the ignore list of voice calls in progress. An invalid list is refused when
saving, and core keeps the previous list if it ever reads a bad one.

### Safety

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Content guard on | `contentGuard.enabled` | `CONTENT_GUARD_ENABLED` | global | live |

Turning it off asks for confirmation, and the Overview warns while it is off. The guard still needs
its key, which stays in the chart: with no key it lets everything through, whatever this switch
says, and the page says so.

### Chat

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Messages in a prompt | `history.limit` | `MSG_HISTORY_LIMIT` | server | live |
| History mode | `history.mode` | `MSG_HISTORY_MODE` | server | live |
| Messages before the window moves | `history.refreshMessages` | `MSG_HISTORY_REFRESH_MESSAGES` | server | live |
| Context kept free | `history.reserveTokens` | `MSG_HISTORY_RESERVE_TOKENS` | global | live |
| Show the model's thinking | `showThinking` | `SHOW_THINKING` | server | live |
| Chance of a double reply | `doubleReply.chance` | `DOUBLE_REPLY_CHANCE` | server | live |
| Replies between double replies | `doubleReply.cooldownReplies` | `DOUBLE_REPLY_COOLDOWN_REPLIES` | global | live |
| Post What's New | `whatsNew.enabled` | `WHATS_NEW_ENABLED` | server | live |
| Model turns per reply | `persona.maxTurns` | `PERSONA_MAX_TURNS` | global | live |

`SHOW_THINKING` is a module constant today; phase 1 makes it a per-reply read.

### The brain

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Model turns per call | `brain.maxTurns` | `BRAIN_MAX_TURNS` | server | new work |
| Seconds per call | `brain.timeout` | `BRAIN_TIMEOUT` | server | new work |
| Repeats before the loop guard | `brain.repeatLimit` | `BRAIN_REPEAT_LIMIT` | server | new work |
| Seconds a question waits | `brain.askTimeout` | `BRAIN_ASK_TIMEOUT` | server | live |
| Tool outputs kept whole | `brain.trimKeepRecent` | `BRAIN_TRIM_KEEP_RECENT` | global | new work |
| Brain calls at once | `brain.maxConcurrent` | `BRAIN_MAX_CONCURRENT` | global | live |
| Seconds a call waits for a slot | `brain.queueWait` | `BRAIN_QUEUE_WAIT` | global | live |

"Brain calls at once" sizes a semaphore that is built once today. Phase 1 replaces it with a
limiter whose size can change, which is what makes it live.

### Workflows and their helpers

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Workflows on | `workflows.enabled` | `WORKFLOW_ENABLED` | server | live |
| Seconds a question waits | `workflows.askTimeout` | `WORKFLOW_ASK_TIMEOUT` | server | new work |
| Seconds a plan waits | `workflows.planApprovalSeconds` | `WORKFLOW_PLAN_APPROVAL_SECONDS` | server | new work |
| Changes a plan may get | `workflows.planRevisions` | `WORKFLOW_PLAN_REVISIONS` | server | new work |
| Steps in a plan | `workflows.maxSteps` | `WORKFLOW_MAX_STEPS` | server | new work |
| Seconds per workflow | `workflows.timeout` | `WORKFLOW_TIMEOUT` | server | new work |
| Model turns per workflow | `workflows.maxTurns` | `WORKFLOW_MAX_TURNS` | server | new work |
| Tokens per workflow | `workflows.maxTokens` | `WORKFLOW_MAX_TOKENS` | server | new work |
| Cost per workflow | `workflows.maxCost` | `WORKFLOW_MAX_COST` | server | new work |
| Workflows at once per server | `workflows.maxPerGuild` | `WORKFLOW_MAX_PER_GUILD` | server | live |
| Model turns per helper | `subagents.maxTurns` | `SUBAGENT_MAX_TURNS` | server | new work |
| Output tokens per helper call | `subagents.maxOutputTokens` | `SUBAGENT_MAX_OUTPUT_TOKENS` | server | new work |
| Researchers at once | `subagents.maxConcurrent` | `SUBAGENT_MAX_CONCURRENT` | global | new work |

A workflow reads some limits while it runs. Phase 1 makes each workflow take its limits once, when
it starts, so "new work" is true for all of them.

**Scouts have no settings today.** The scouts that look around before a plan is written are capped
by constants in `workflow_policy.py`: 2 scouts (`MAX_SCOUTS`), 12 turns each (`SCOUT_MAX_TURNS`)
and 5 minutes each (`SCOUT_SECONDS`). They are in no chart value and are small on purpose, so
that discovery stays a quick look and does not turn into the research itself. The tokens they use
count towards the workflow's token and cost limits above, which cover every agent together.
Decided: they stay fixed, and the dashboard does not show them.

### Schedules, rules and events

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Schedules and rules on | `automations.enabled` | `AUTOMATIONS_ENABLED` | server | live |
| Timezone | `automations.timezone` | `AUTOMATIONS_TIMEZONE` | server | live |
| Hours between runs | `schedules.minIntervalHours` | `SCHEDULE_MIN_INTERVAL_HOURS` | server | live |
| Schedules per server | `schedules.maxPerGuild` | `SCHEDULE_MAX_PER_GUILD` | server | live |
| Rules per server | `rules.maxPerGuild` | `RULE_MAX_PER_GUILD` | server | live |
| Seconds before a rule fires again | `rules.cooldownSeconds` | `RULE_COOLDOWN_SECONDS` | server | live |
| Follow-ups per server | `followups.maxPerGuild` | `FOLLOWUP_MAX_PER_GUILD` | server | live |
| Server events on | `events.enabled` | `EVENTS_ENABLED` | server | live |

A per-server timezone is new: today every server shares one. It also sets the date and time the
model is told, and how a time with no zone is read for an event. A lower quota keeps the entries
that exist, as today.

### Skills

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Skills on | `skills.enabled` | `SKILLS_ENABLED` | server | live |
| Skills per server | `skills.maxPerGuild` | `SKILLS_MAX_PER_GUILD` | server | live |
| Skills named in a task | `skills.indexMax` | `SKILLS_INDEX_MAX` | server | new work |
| Versions kept | `skills.maxVersions` | `SKILLS_MAX_VERSIONS` | global | live |
| Size of one skill | `skills.maxBytes` | `SKILLS_MAX_BYTES` | global | live |
| Length of the steps | `skills.maxBodyChars` | `SKILLS_MAX_BODY_CHARS` | global | live |
| Files per skill | `skills.maxFiles` | `SKILLS_MAX_FILES` | global | live |
| Review after a long job | `skills.reflection.enabled` | `SKILLS_REFLECTION_ENABLED` | server | live |
| Tool calls that earn a review | `skills.reflection.minToolCalls` | `SKILLS_REFLECTION_MIN_TOOL_CALLS` | global | live |
| Daily tidy-up | `skills.curator.enabled` | `SKILLS_CURATOR_ENABLED` | server | live |
| Hours between tidy-ups | `skills.curator.intervalHours` | `SKILLS_CURATOR_INTERVAL_HOURS` | global | live |
| Skills needed for a tidy-up | `skills.curator.minSkills` | `SKILLS_CURATOR_MIN_SKILLS` | global | live |
| Days unused before retiring | `skills.curator.retireDays` | `SKILLS_RETIRE_DAYS` | global | live |

### Pictures

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Pictures on (needs chart) | `diffusion.enabled` | `IMAGE_GEN_ENABLED` | server | live |
| Rewrite the prompt | `diffusion.promptRewrite.enabled` | `IMAGE_PROMPT_REWRITE_ENABLED` | global | live |
| Check each picture | `diffusion.review.enabled` | `IMAGE_REVIEW_ENABLED` | global | live |
| Extra attempts | `diffusion.review.retries` | `IMAGE_REVIEW_RETRIES` | global | live |

In the chart `diffusion.enabled` also decides whether the diffusion pod exists. That part stays in
the chart; the dashboard switch only allows or refuses the tool and the command.

### Voice

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Voice calls on (needs chart) | `voice.enabled` | `VOICE_ENABLED` | server | next call |
| Seconds alone before leaving | `voice.idleLeaveSeconds` | `VOICE_IDLE_LEAVE_SECONDS` | global | next call |
| Seconds after the wake phrase | `voice.followupSeconds` | `VOICE_FOLLOWUP_SECONDS` | global | next call |
| Think before speaking | `voice.thinking` | `VOICE_THINKING` | global | next call |
| Clips in a call's prompt | `voice.historyLimit` | `VOICE_HISTORY_LIMIT` | global | next call |
| Clips before the window moves | `voice.historyRefresh` | `VOICE_HISTORY_REFRESH` | global | next call |
| Seconds between prefills | `voice.prefillMinSeconds` | `VOICE_PREFILL_MIN_SECONDS` | global | next call |

In the chart `voice.enabled` also adds the voice sidecar and the speech pod, and core starts its
bridge to the sidecar at startup from that value. The dashboard switch only decides who may start a
call.

### Web search and links

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Write a brief for a search | `research.enabled` | `RESEARCH_BRIEF_ENABLED` | global | live |
| Results read in full | `research.pages` | `RESEARCH_PAGES` | global | live |
| Characters of each result | `research.pageChars` | `RESEARCH_PAGE_CHARS` | global | live |
| Seconds for the pages | `research.fetchTimeout` | `RESEARCH_FETCH_TIMEOUT` | global | live |
| Characters per part of a page | `webFetch.partChars` | `WEB_FETCH_PART_CHARS` | global | live |
| Characters kept per page | `webFetch.maxChars` | `WEB_FETCH_MAX_CHARS` | global | live |
| Bytes downloaded per page | `webFetch.maxBytes` | `WEB_FETCH_MAX_BYTES` | global | live |
| Seconds per page | `webFetch.timeout` | `WEB_FETCH_TIMEOUT` | global | live |
| Seconds a page stays cached | `webFetch.cacheTtlSeconds` | `WEB_CACHE_TTL_SECONDS` | global | live |
| Seconds a transcript stays cached | `webFetch.videoCacheTtlSeconds` | `WEB_CACHE_VIDEO_TTL_SECONDS` | global | live |
| Seconds a failure stays cached | `webFetch.failureCacheTtlSeconds` | `WEB_CACHE_FAILURE_TTL_SECONDS` | global | live |
| Text below which the browser is used | `webFetch.browserMinChars` | `BROWSER_MIN_CHARS` | global | live |

### Capacity

| Setting | Chart key | Env var | Scope | Applies |
|---|---|---|---|---|
| Queue workers | `queue.workers` | `QUEUE_WORKERS` | global | live |
| Messages waiting | `queue.maxSize` | `QUEUE_MAX_SIZE` | global | restart |
| LLM slots kept for chat | `llm.chatReserved` | `LLM_CHAT_RESERVED` | global | live |
| Seconds idle before a workspace stops | `brain.workspace.idleSeconds` | `WORKSPACE_IDLE_SECONDS` | global | restart |
| Seconds between workspace saves | `brain.workspace.snapshotIntervalSeconds` | `WORKSPACE_SNAPSHOT_INTERVAL_SECONDS` | global | restart |
| Workspaces running at once | `brain.workspace.maxWarm` | `WORKSPACE_MAX_WARM` | global | restart |
| Hours a job folder is kept | `brain.workspace.jobRetentionHours` | `WORKSPACE_JOB_RETENTION_HOURS` | global | live |
| Start a workspace early | `brain.workspace.prewarm` | `WORKSPACE_PREWARM` | global | live |
| Bytes of chat files per task | `brain.workspace.inputMaxBytes` | `WORKSPACE_INPUT_MAX_BYTES` | global | live |

The workspace manager builds its lifecycle once, with the idle time, the save interval and the
number of warm workspaces fixed in it, so those three need a restart. `workflows.py` reads the
number of warm workspaces again for each workflow; phase 1 makes it use the manager's number, so
the two cannot disagree after a change. Job retention and the early start are read on every use,
through the environment mapping the manager was given; phase 1 hands it the resolved settings. The
chat-file limit is read straight from the environment in `workspace_inputs.py`, on every call.

The queue itself is built when core is imported, before any setting can be loaded. Phase 1 builds
it after the first load; without that a stored size would never be used, even after a restart. The
worker pool already works out its target from `QUEUE_WORKERS` each time: a lower number takes
effect as workers come back, and an on-change hook starts the extra workers for a higher one.

## Already per server, and staying where they are

These live in Redis today under `dcb:<guild id>:<name>` and are changed with slash commands. The
dashboard shows and edits them on a server's "Personality and chat" tab through `config_manager`.
They are not part of the registry and have no global value.

| Setting | Redis name | Changed in Discord with |
|---|---|---|
| Personality | `system` | `/system`, or by asking the bot |
| Temperature | `temperature` | `/temperature` |
| Reply chance | `response_chance` | `/chance` |
| Voice | `voice_name` | `/voice voice` |
| Voice speed | `voice_speed` | `/voice speed` |
| Wake phrase | `voice_wake_word` | `/voice wake_word` |
| Live progress in the workspace card | `workspace_progress` | `/workspace progress` |

The dashboard checks these at least as strictly as the commands do: reply chance 0 to 50, speed
0.5 to 2, and temperature 0 to 2 (a range `/temperature` describes but does not check today).

## Kept in the chart

| Group | Chart keys | Why |
|---|---|---|
| Credentials | `discordToken`, `existingSecret`, every `apiKey`, `llamacpp.hfToken`, `strata.apiKey` and their `existingSecret`s | Secrets belong in a Secret. A dashboard that holds no keys cannot leak them. |
| Connections and models | `redisHost`, `llm.engine`, `llm.model`, `llm.host`, `llm.slots`, every `model` and `llmHost` (persona, brain, subagents, research, prompt rewrite, picture check), `diffusion.url`, `browser.url`, `voice.speechUrl` | Out of scope by decision. A model or host change usually needs matching pods, keys and a restart. |
| How the models are called | every `reasoningEffort` and `callTimeout`, `subagents.researcherReasoningEffort`, and the side calls' timeouts: `research.timeout`, `diffusion.promptRewrite.timeout`, `diffusion.review.timeout` | Out of scope by decision. They belong with the model they tune and could move with the models later. |
| Protection of the host | `brain.workspace.image`, `dockerSocketPath`, `memoryLimit`, `cpuLimit`, `pidsLimit`, `snapshotMaxBytes`, `snapshotTtlSeconds` | A stolen dashboard session must not be able to lift the caps on the containers that run the brain's code. |
| Tied to the pod | `brain.workspace.snapshotTimeout` | The chart also derives the pod's shutdown grace period from it. |
| The content guard's connection | `contentGuard.apiKey`, `baseUrl`, `model`, `maxRetries`, `retryBackoff`, `cacheTtlSeconds`, `debug` | The key is a secret and the endpoint is a connection. The rest tune that endpoint. Only the on/off switch is in the dashboard. |
| Other pods | `llamacpp.*`, `strata.*`, the rest of `diffusion.*` (model, steps, size, guidance, offload, quantize, queue, seed, negative prompt, long prompts, GPU pinning), `browser.*`, and for voice: `image`, `bridgePort`, `speechPort`, `silenceMs`, `defaultVoice`, `stt*`, `tts*`, `queueSize` | Read by a container other than core, at its start. `voice.defaultVoice` and the browser's `timeout` and `settleSeconds` are read by core too, and both readers must agree. |
| Kubernetes | `image`, `nameOverride`, `fullnameOverride`, `pvc.*`, every `*Resources`, `metrics.*`, and the new `dashboard.*` and `redis.*` | They describe the deployment, not the bot's behaviour. |
| No chart key | `LOG_LEVEL`, `LLM_EXTRA_HEADERS`, `IMAGE_GEN_TIMEOUT`, `APP_VERSION`, `VOICE_BRIDGE_TOKEN`, `VOICE_DEBUG`, `WORKFLOW_DEV_INJECT`, `VOICE_DEV_INJECT`, and `WORKSPACE_INSTANCE` (the chart sets it from the namespace and release name) | Set by the platform, or for development only. |

## Suggested additions

Not settings today, but natural once settings can be per server:

- **A default reply chance.** The code default is 5%; a global value would let a host change it for
  servers that never ran `/chance`.
- **Bot on or off for a server**, and for the whole bot (maintenance).
- **Per-server picture cap** (`MAX_IMAGE_CALLS` is a constant, 3 per reply).
