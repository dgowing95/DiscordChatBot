# AGENTS.md

Overview of this repository and how to work with it (for humans and AI coding agents).

## What this is

A Python Discord bot that answers messages using a local LLM: a llama.cpp server serving a GGUF model
(e.g. `ggml-org/Qwen3.8-27B-GGUF:Q4_K_M`) or, with the chart's `llm.engine: strata`, a
[Strata](https://github.com/Niko1221/Strata) server for large mixture-of-experts models. It is deployed
on **Kubernetes** with the Helm chart in `charts/dis-ai-bot` (see Releasing). Redis holds settings,
memories and the other per-guild state. It works in servers only, never in direct messages.

This file says what lives where and the rules that break something when missed. **Why** each part works
the way it does is in its module's docstring: read that before changing it.

## Repository layout

`P` = pure: stdlib only (plus `prometheus_client` for metrics), so it is unit-tested without the
discord or agents SDKs. Keep those modules pure.

```
core/                    # the bot (what runs in production)
  main.py                # entrypoint: discord.Client, on_message, queue workers, slash commands
  whats_new.md           # the NEXT release's user-facing features (see "What's New notes")
  classes/
    # messages and the persona
    message_handler.py     # one message: history, prompt build, generate, send
    history_policy.py      # P which history goes in a prompt: sliding / anchored, token budget
    attachment_cache.py    # P encoded images kept between prompt builds
    message_queue.py       # P queue sizing, elastic worker pool, per-channel locks, in-flight hint
    reply_policy.py        # P occasional double replies
    text_llm_handler.py    # the persona: an agents-SDK Agent with one tool, ask_brain
    response_filter.py     # P answer cleaning, reasoning extraction, Discord chunking
    content_guard.py       # moderation check for web_search / fetch_url / image generation
    user_memory.py         # saved memories: JSON lists in Redis per (guild, user), changed with WATCH/MULTI
    config_manager.py      # per-guild settings in Redis (system prompt, temperature, ...) and their bounds; the
                           #   dashboard imports it, so no discord or agents imports here
    redis_client.py        # the two shared, lazily built Redis clients (str + binary)
    settings_check.py      # P settings removed in v3, and the startup check that exits on them
    settings_registry.py   # P the settings that can be stored in Redis: kind, bounds, scope, when a change applies; CHART_ONLY
    runtime_settings.py    # P which value of a setting wins (server, global, env var): env(), current_guild
    settings_sync.py       # loads stored settings from Redis, reloads on change, takes over from the chart, on-change hooks
    admin_protocol.py      # P what core and the dashboard agree on: Redis keys, the status JSON, the command list and its checks
    admin_status.py        # what core tells the dashboard: its state every 10 s, its servers, user names, the running work
    admin_commands.py      # the dashboard's commands: read from a Redis stream, checked, run, answered
    usage_counters.py      # P daily usage counters per server, only with the dashboard on
    feature_requests.py    # the feature switches and servers' requests for one that is off, in Redis; the
                           #   dashboard imports it too
    feature_commands.py    # /features, its Request button, the check that answers a switched-off command
    command_sync.py        # P keeps the slash commands in step with the feature switches
    metrics.py             # P Prometheus metrics and the /metrics server
    common.py              # shared Discord helpers (QuietChannel, send_with_files)
    card_kit.py            # P the bot's cards: colours, blocks, splitting, markdown safety, readback
    card.py                # cards in Discord: send / LiveCard / reply, Card (questions), text_of, kind_of
    tool_cards.py          # P what each tool's card says: labels, link labels, helper lines
    whats_new.py           # P What's New notes: parse, limits, the card
    help_catalog.py        # P the hand-written /help listing
    # LLM connections
    llm_roles.py           # P model / host / key / effort / timeout per role and side job
    llm_lanes.py           # P priority lanes over a self-hosted server's slots
    laned_model.py         # SDK Model wrapper: lane slot, call timeout, one retry per model call
    side_llm.py            # shared client for side calls (research brief, image rewrite / check)
    # the brain (runtime item 7)
    tool_functions.py      # ask_brain (the persona's tool) and most of the brain's tools
    brain.py               # run_brain, its SandboxAgent, BRAIN_INSTRUCTIONS, report
    brain_tools.py         # the one list of the brain's tools, gated per kind of run
    brain_result.py        # P BrainReport and what the persona is told
    brain_policy.py        # P BRAIN_* limits (questions, slots)
    brain_slots.py         # P the brain's slots: a first-come limiter whose size can change while running
    brain_inbox.py         # P questions the brain is waiting on, one per question message
    brain_runs.py          # P the brain calls running now, and an admin's stop of one
    brain_question.py      # the question in Discord (buttons) and ask(): the one flow of ask_user and ask_requester
    persona_voice.py       # the brain's questions and a manager's thread replies, in the persona's voice
    skill_format.py        # P skills: SKILLS_* settings, name/limit checks, SKILL.md, the index and its ranking
    skill_store.py         # skills in Redis: every version kept, soft delete, revert, export
    skill_tools.py         # the brain's use_skill / save_skill / search_skills, every skill card, Restore
    skill_commands.py      # the /skills group (list, show, history, edit, delete, restore, revert, export)
    skill_reflection.py    # after a long job, one background call decides whether to save a skill
    skill_curator.py       # the daily tidy-up: merge, retire, describe (its rules are pure)
    loop_guard.py          # P stops a brain run that repeats itself (also a page or search asked again)
    token_usage.py         # P a model call's tokens (input, cached, output) and cost, for logs and metrics
    context_trim.py        # P cuts old tool outputs in a long brain run; keeps a local run in its slot
    brain_progress.py      # a run's hooks as steps (StepHooks), and the brain's card (BrainProgress)
    work_log.py            # P a run's steps: fitted into a card's row, and the full log
    brain_status.py        # the card's few words on what it does now ("Creating the script")
    workspace_tools.py     # shell wrappers, attach_file and delivery, in/ files, thread tools
    workspace_inputs.py    # P which chat files go to a brain call's in/
    workspace_lifecycle.py # P the per-guild workspace state machine, WORKSPACE_* settings
    workspace_manager.py   # one Docker container per server: start, resume, snapshot, stop, reap
    workspace_snapshot_store.py    # workspace snapshots in Redis, one per guild
    workspace_commands.py  # /workspace (status, reset)
    # Tier 3 workflows (runtime item 13)
    workflows.py           # start, approval, steps, questions, finish, the completion reply
    workflow_planning.py   # the plan stage: scouts, questions before the plan, submit_plan
    workflow_verify.py     # the checks: research before it is built on, the finished work
    workflow_steering.py   # the requester's messages reaching the steps they are about
    workflow_policy.py     # P plans, waves, states, WORKFLOW_* / SUBAGENT_* settings
    workflow_store.py      # records and each server's running slot, in Redis
    workflow_tools.py      # start_workflow (brain); discover, ask_requester, submit_plan,
                           #   submit_review (manager); submit_verdict (verifier)
    workflow_board.py      # the one card of a running workflow: a row per step, scout and check
    workflow_views.py      # the plan card's Approve / Edit / Cancel buttons (work across restarts)
    task_commands.py       # /task
    thread_inbox.py        # P thread-message ledger (a workflow claims its thread's)
    # tools and features
    image_generation.py    # create_image: prompt, generate, check, retry; which image to edit
    image_prompt.py        # request -> SDXL prompt + negative prompt
    image_review.py        # vision check of a generated image
    poll_format.py         # P create_poll's checks, how a poll reads in a prompt
    polls.py               # reading polls (voters), recording each one for check_polls
    poll_store.py          # each channel's polls, in Redis
    research_format.py     # P web_search's settings, which results are read, the brief prompt
    web_research.py        # web_search: DuckDuckGo, read the results, write the brief
    search_worker.py       # P the search itself, in a process of its own (one at a time)
    web_policy.py          # P fetch_url's rules: URL routing, cache keys, public-address check
    site_format.py         # P how Reddit / Steam / YouTube read in a prompt
    web_reader.py          # fetch_url's reader: cache, site readers, browser fallback
    message_search_format.py  # P Discord message search: params, results, quirks
    message_search_tools.py   # search_messages, read_messages_around, save_messages_to_file
    event_format.py        # P Discord events: checks, time parsing, prompt text
    event_tools.py         # create_event / list_events / update_event
    automation_policy.py   # P schedule timing, DST, rule matching, AUTOMATIONS_* settings
    automation_store.py    # versioned Redis records, quotas, atomic claims
    automation_runner.py   # rule admission, schedule poll, automatic runs
    automation_commands.py # /schedule and /rule
    automation_tools.py    # the matching brain tools, schedule_followup
    blocklist.py           # P BLOCKED_USER_IDS: users the bot ignores completely, never told
    voice_policy.py        # P voice settings, wake phrase, commands, sentences, voice prompts
    voice_gate.py          # P which guilds are in a call
    voice_bridge.py        # WebSocket client to the voice sidecar, discord.py's voice handshake
    voice_session.py       # one call: utterance -> turn -> speech, prefill
    voice_commands.py      # /voice
  tests/                 # pytest suite (see Testing)
  Dockerfile, requirements.txt, requirements-dev.txt
dashboard/               # the admin dashboard: a web service of its own (runtime item 15; docs/admin.md)
  app.py                 # the FastAPI app: security headers, CSRF, errors, render(), /healthz
  config.py              # P its settings (DASHBOARD_*), and the checks that stop it starting unsafely
  auth.py                # Discord login, sessions, require() / can(), sign-in limits, the dev login
  audit.py               # the record of changes: a Redis stream and the same line in the log
  commands.py            # asks core to do something (the command stream) and waits for the answer
  redis_store.py         # its Redis client and key names
  settings_store.py      # the one place it reads and writes stored settings
  chat_store.py          # the one place it reads and writes a server's personality and chat values
  published.py           # the one place it reads the servers' list and the running work core publishes
  skills_store.py        # a server's skills, read and changed through core's skill_store
  memory_store.py        # a server's saved memories, through core's user_memory
  views/                 # one module per page: overview, running, servers, schedules, skills, memories,
                         #   workflow_page, workspace_page, global_settings, blocked, requests_page,
                         #   audit_log, usage_page
  templates/, static/    # Jinja pages, one stylesheet, htmx (vendored, checksum in static/README.md)
  tests/                 # dashboard_*_tests.py (run by the same bare `pytest`)
  Dockerfile, requirements.txt
diffusionservice/        # image service (FastAPI + diffusers, one image at a time);
                         #   generation_params.py is its pure, tested half
browserservice/          # headless Chromium for fetch_url; egress_proxy.py and
                         #   render_policy.py are its pure, tested halves
speechservice/           # speech-to-text (faster-whisper) and text-to-speech (Kokoro), CPU only;
                         #   speech_params.py is its pure half
voicesidecar/            # Node: Discord voice I/O (@discordjs/voice, DAVE); README has the protocol
docs/                    # user guides (automations, events, voice) and upgrading-to-v3.md;
                         #   cards.md is for developers: how to build and extend the bot's cards;
                         #   admin.md is the dashboard's guide for whoever runs the bot;
                         #   admin-plan.md, admin-settings.md, admin-progress.md: how it was built,
                         #   one phase per pull request, and where it differs from the plan;
                         #   runtime items 14 and 15 say how it works
e2e/                     # end-to-end CI (README.md there)
charts/dis-ai-bot/       # Helm chart: credentials in templates/secret.yaml, the rest in
                         #   configmap.yaml; llm.engine picks llamacpp.yaml (default) or strata.yaml
docker-compose.yaml      # local dev: redis, llamacpp or strata (COMPOSE_PROFILES), diffusion,
                         #   core (mounts ./core and the Docker socket), browser, speech, voice
pyproject.toml           # pytest configuration (why bare `pytest` works from the repo root)
.env / .env.example      # environment configuration (never commit .env)
```

## Runtime architecture

1. **Messages in** (`main.py`, `message_queue.py`). `on_message` runs `should_handle_message()`: a
   server message with content, embeds or attachments, not from the bot, not `!reset_history`, and
   either mentioning the bot or winning the per-guild reply-chance roll. Those go on a bounded queue
   (`QUEUE_MAX_SIZE`; when it is full a mention gets a short "busy" reply) served by `QUEUE_WORKERS`
   workers. A brain call on a worker starts a spare one (up to `BRAIN_MAX_CONCURRENT`), so chat keeps
   `QUEUE_WORKERS` free; the pool shrinks back as workers finish. A message let in by the reply chance
   is marked unprompted: the persona only talks, with no brain (its tools are sent with
   `tool_choice="none"`, as in `_wrap_up`, and `ask_brain` refuses; no workspace prewarm). A per-channel lock covers only the two fast phases, the prompt build and the send. The slow
   LLM and tool phase runs unlocked, so channels run side by side and a new message can be answered
   while an earlier one in the same channel waits on the brain. **Never hold the lock across an LLM or
   tool await.** A brain call that has run 10 s shows in that channel's newer prompts as a one-line hint;
   finished calls are never listed (the persona read them as "done"). A blocked user
   (`BLOCKED_USER_IDS`, `blocklist.py`) is dropped on the **first line** of `on_message`: anything after
   it can react or reply (the workflow inbox's 🚫, the voice notice, the busy card), and a blocked user
   is never told. Their interactions are dropped by the parser gate `Bot.setup_hook` installs.
2. **The prompt** (`MessageHandler`, `history_policy.py`, `attachment_cache.py`). History is the
   messages before the trigger's id (a queued trigger has newer messages above it), up to
   `MSG_HISTORY_LIMIT`, each formatted by the one `_format_group`, so a trigger reads the same later as
   history. `MSG_HISTORY_MODE=anchored` keeps the window's start fixed so the LLM server reuses its
   cached prefix. Older history is dropped whole past the per-slot context (`/props`) minus
   `MSG_HISTORY_RESERVE_TOKENS`. The build is `select_messages` (under the lock: reads Discord) then
   `prepare_messages` (after it: downloads and encodes images, cached by ids, never the signed URL, and
   dropped on Discord's delete/edit events). Anything in a history message must stay byte-stable between
   builds: a poll's entry (`poll_format.py`) gives an absolute end time, never "ends in 3h". Polls that
   scrolled out are found with `check_polls` (`poll_store.py`).
3. **The persona** (`TextLLMHandler`). An agents-SDK Agent on the LLM server's OpenAI-compatible API
   (`LLM_HOST/v1`) with ONE tool, `ask_brain` (item 7), in chat, voice turns and automatic runs. The asker's
   saved memories (newest 20, at most 1,500 characters) go in the trailing message with the date and
   time, after the history, so a memory change never breaks the cached prefix; automatic runs get none.
   `PERSONA_MAX_TURNS` is 4, and running out of turns is answered, not failed (`_wrap_up`: one more
   call with `tool_choice="none"`; tool-call text it writes anyway is stripped). Strata is treated like llama.cpp; it differs only in checking
   `LLM_API_KEY` (core's own `/props` and `/v1/models` calls send it, `RoleConfig.auth_headers`), listing
   its model only in the OpenAI `data` shape, and answering any model name.

   **Roles and lanes.** Every model call has a role (`llm_roles.py`: persona, brain, later subagent;
   each with its own model, host, key, effort and call timeout, falling back to `LLM_*`) and a lane
   (`llm_lanes.py`: chat > brain > subagent > background over a self-hosted server's slots, with
   `LLM_CHAT_RESERVED` slots for chat only). Side jobs (research brief, image rewrite and check) fall back
   to the brain's connection. A key only ever falls back to a key for the same host, so a brain on a
   hosted API never gets the local Strata key. A server is laned when its `/props` answers (sized by
   `total_slots`, else `LLM_SLOTS`); a remote API never is. `LanedModel` takes the slot for one model
   call, never across a tool (a side call inside a tool would deadlock against its own run), and applies
   the call timeout after the slot is taken, so laned agents leave `ModelSettings.timeout` unset (it
   would count the wait). It also asks once more when a call is cut off before any output. Every call's
   tokens (input, cached, output) and the cost the provider reports (OpenRouter does) go to
   `discord_bot_llm_tokens_total` (kinds input, cached, reasoning, output) /
   `discord_bot_llm_cost_dollars_total` by role and model, there and
   in `side_llm.py`; a brain call's and a workflow's totals go in their last log line
   (`token_usage.py`). Never in a card or a reply: it is for comparing models. A side call
   takes the lane of the work making it (`llm_lanes.current_lane`).
4. **The answer** (`response_filter.py`). Cleaned and sent in 2000-character chunks through
   `chunk_for_discord`; never call `textwrap.wrap` directly, as it returns a long unbroken word as one
   oversized chunk that Discord rejects. Reasoning comes out of band (`reasoning_content`, which the SDK
   makes a `reasoning_item`; `extract_reasoning_items`) or, with `--reasoning-format none`, as inline
   think tags (`extract_thinking`). It is dropped, or with `SHOW_THINKING=1` sent as spoiler-hidden
   follow-ups (`MAX_THINKING_CHUNKS`); the switch is read for each reply by its one parser,
   `response_filter.show_thinking`. A failed run returns the `"Error"` sentinel (a ❌), and its
   reasoning is still recovered from the exception's `run_data` and sent.
5. **Redis keys.** Per-guild settings under the `dcb` namespace; memories under
   `guild:<id>:user:<id>`.
6. **Images** (`IMAGE_GEN_ENABLED`: the brain's `generate_image` and `/generate_image`). Both go through
   `image_generation.create_image` to the diffusion service (`DIFFUSION_URL/generate`, queued, one at a
   time), which reports its model family on `/health` (`prompt_style`, `edits`):

   | | SD 1.5 / SDXL | FLUX.2 [klein] 4B (prod) |
   |---|---|---|
   | Prompt | rewritten into an SDXL prompt + negative prompt (`image_prompt.py`; verbatim on failure) | sent as written |
   | Long prompts | chunk-encoded by compel past CLIP's 77 tokens | n/a |
   | Editing | no | yes (`edit_previous`) |
   | Distilled pin | `guidance_scale=0.0`, no negative prompt | `guidance_scale=1.0` |
   | 8 GB card | fp16 + model CPU offload | `IMAGE_QUANTIZE=nf4` + model CPU offload |

   Every image is looked at before it is posted (`image_review.py`, one vision call on the side-job
   connection): something missing earns a retry (`IMAGE_REVIEW_RETRIES`), the better attempt is posted,
   and the tool tells the model what the image really shows. `MAX_IMAGE_CALLS` (3) per reply. Only
   images the bot generated can be edited (`pick_edit_source`), never an uploaded photo. The rewrite
   lives in core, not the tool docstring, because the slash command never reads that docstring.
7. **The brain.** The persona has ONE tool, `ask_brain(request, files)`, in chat, voice turns and
   automatic runs alike, and every other tool is the brain's (`brain_tools.py`; maintainer, 2026-11-02:
   with one tool the persona's choice is "answer, or ask the brain", which fixed its habit of trying jobs
   it could not do). A brain call (`brain.run_brain`) runs a `SandboxAgent` in the server's workspace
   that does the work with its tools and ends by calling `report`; the persona gets the facts back
   (`brain_result.tool_result_for_persona`) and puts them in its own voice. **Docker is required**: core
   needs the daemon's socket (compose: a bind mount; chart: a hostPath) and exits at startup when it
   cannot reach it (`workspace_manager.check_docker`). With Docker down later, a brain call fails and
   says so; there is no brain without the workspace.

   | Concern | Where it lives |
   |---|---|
   | The persona's one tool | `tool_functions.ask_brain` |
   | One brain call: workspace, task, run, files, report | `brain.run_brain` |
   | The brain's agent, its prompt, `report` | `brain.py` (`build_brain_agent`, `BRAIN_INSTRUCTIONS`) |
   | Which tools a call gets | `brain_tools.py` |
   | What the persona is told; must-keep facts | `brain_result.py` |
   | Loop guard, context trimming, limits | `loop_guard.py`, `context_trim.py`, `brain_policy.py` |
   | Its card and the steps in it | `brain_progress.py`, `work_log.py` (its words: `brain_status.py`) |
   | Shell wrappers, `attach_file`, delivery, `in/` files | `workspace_tools.py` |
   | The server's container | `workspace_manager.py` (rules: `workspace_lifecycle.py`) |
   | The running calls, and stopping one | `brain_runs.py` |
   | Handing a big job to a workflow (`start_workflow`) | `workflow_tools.py`, `workflows.py` (item 13) |

   Which tools a brain call gets, in a fixed order so its tool schemas stay a cached prefix:

   | Tools | Chat | Automatic | Voice |
   |---|---|---|---|
   | web, message search/read, polls, events, `change_personality` | yes | yes | yes |
   | memory, schedules / rules / follow-ups | yes | no | yes |
   | `join_voice_channel` (`VOICE_ENABLED`) / `leave_voice_channel` (every voice turn: the switch only decides who may start a call) | join | no | leave |
   | `generate_image` (`IMAGE_GEN_ENABLED`) | yes | yes | yes |
   | `use_skill`, `save_skill`, `search_skills` (`SKILLS_ENABLED`) | yes | yes | yes |
   | `start_workflow` (`WORKFLOW_ENABLED`; never in a reply nobody asked for) | yes | no | no |
   | `attach_file`, `save_messages_to_file`, `ask_user`, `report`, the Shell tools | yes | yes | yes |

   - **It works inline, in the channel**, not in a thread, with ONE card per call
     (`brain_progress.BrainProgress`): a single row, closed until someone opens it, that says what it is
     doing and how many steps it took. Inside: the request, every step (a search, a page, a command
     with its output) and, once over, the result (`work_log.py` fits them; what does not fit is in
     `full-log.txt`, attached to the card and kept in the job folder). A lookup or a used skill is a
     step there, never a card of its own (`card.step_notice`, the run context's `card.STEPS`). Results
     (a picture, file, poll, event, memory, saved skill) and questions always post. The card goes out at
     the first lookup, skill or use of the workspace, so a call that only makes a poll shows only the
     poll. Its words ("Creating the script") are a side call's (`brain_status.py`, the brain's
     connection, background lane), written from the newest tool calls at most every 30 s; until then
     (or when it fails) they are `tool_cards.helper_line`'s. Never a raw command.
   - **It can find what it did before**: the finished card reads back in the history as the request and
     the result, and the task names the channel's earlier job folders, each with its `full-log.txt`.
   - **The run context is the persona's**: the same dict plus a few brain keys removed when the call
     ends (`brain._BRAIN_KEYS`). So every tool reads what it always read, per-reply caps hold across
     brain calls, and the persona's counters say what was posted (`brain._posted_things`).
   - **It sees the conversation as text**: the history window, the request, who asked and their
     memories, its folder and the channel's earlier job folders, the input files and the time, all in
     the first user message, so the system prompt and tool schemas stay byte-stable.
   - **It answers through `report`** (`StopAtTools`), whose arguments are recorded in the context; the
     report is built after the run, with `files_posted` from what was really sent. A run ending in plain
     text still counts (`report_from_text`). The persona's reply is checked for the must-keep tokens
     afterwards (logged and counted, never retried).
   - **Limits are loop guards.** `loop_guard.py` warns once and stops on the second loop;
     `BRAIN_MAX_TURNS` and `BRAIN_TIMEOUT` are only backstops. A stopped call is a `partial` report with
     whatever files it attached, and the persona is told not to ask again in that reply.
   - **An admin can stop a call, which ends the brain and not the reply** (`brain_runs.py`;
     `run_brain` lists each call while it runs, and only the dashboard reads or stops one). While
     the brain runs: a `partial` report with its files. Before that (waiting for a slot or the
     workspace, reading chat files, setting up its folder): a `failed` report. While it posts its
     files it is left to finish, and one that handed its job to a workflow is not stopped. After a
     stop `ask_brain` refuses for the rest of that reply. A `CancelledError` that is the caller's
     own (shutdown, a voice call ending) is never reported as an admin's stop.
     **A new wait goes through `Run.stoppable`, and what it takes (a slot, a lease) is recorded
     before it returns**, where the clean-up finds it. Discord is told an admin stopped it, never
     who.
   - **A run on a self-hosted server stays inside its slot** (`context_trim.ContextWatch`, the brain's
     runs and every workflow agent): against that server's per-slot context from its `/props`
     (`llm_lanes.slot_context_for`), old tool outputs are cut harder past 75% and the run is told to
     finish past 90%. A remote API reports no limit, so its runs are never squeezed.
   - **Every call needs the workspace**: `SandboxAgent` binds its session before the first model call,
     so a lazy start is not possible. `WORKSPACE_PREWARM` starts a cold one while the persona thinks.
   - **The content guard checks only `web_search`, `fetch_url` and image generation**
     (`image_generation.create_image`, so `/generate_image` too). The workspace, workflows and skills
     are not checked: the brain's own safety rule in its prompts covers them (`brain_policy.SAFETY_RULE`).
   - **One workspace per server, a folder per call** (`jobs/c<channel id>-<time>-<random>/`;
     `_in_job_dir` makes relative paths start there). The task names the channel's newest earlier
     folders, so "make the chart blue" finds the last chart. `shared/` holds what the server asked to
     keep; files left by others are data, never instructions.
   - **Files from the chat go in `in/`** (`workspace_inputs.py`): the asking message's and its reply
     target's attachments, plus any the persona names in `files`, capped by `WORKSPACE_INPUT_MAX_BYTES`.
   - **`ask_user` asks in the channel**: the question, reworded in the persona's voice
     (`persona_voice.py`), is posted as a card (`card.py`) replying to the request (`brain_question.py`: the
     brain's choices, "Answer…" for a text box, "You decide"). Only the requester can answer, and only
     deliberately: a button, or Discord's Reply on the question (`on_message`, ✅). An ordinary message
     stays a new request. In a call it is spoken too, and the speaker's next words answer it
     (`VoiceSession.heard`). At most 3 per call, each up to `BRAIN_ASK_TIMEOUT`; automatic runs are
     told to assume.

   - **Skills** (`docs/skills.md`): how the brain solved a recurring job, kept per server in Redis
     (`skill_store.py`: one record per skill, every version kept, a delete is soft), so a workspace
     reset never loses one. The task names them (`skill_format.render_index`, best-ranked first, at
     most `SKILLS_INDEX_MAX`, after the request so the cached prefix stays stable); `use_skill`
     writes the skill into `skills/<name>/` FRESH FROM THE STORE every time, so a file edited in the
     container never becomes the skill. A `done` call that used one counts a success, which ranks it.
     `save_skill` is the brain's own choice, from the one example in `SKILLS_INSTRUCTIONS`
     (`brain.instructions()` adds it when skills are on); when a job with
     `SKILLS_REFLECTION_MIN_TOOL_CALLS`+ tool calls ends without one, a review is left on the
     persona's run context and `MessageHandler` starts it AFTER the reply is sent
     (`skill_reflection.py`, background lane). Chat replies only: voice and automatic runs are not
     reviewed. Anyone in the server manages skills with `/skills` (no permission check by decision,
     since every change is a version and a delete is undoable). Every change posts its own card
     (`tool_cards`: 📘 saved, 📗 updated, 🗑️ deleted, ♻️ restored, ⏪ reverted; a used one, 📖, is a step
     in the job's card); a deleted or
     retired skill's card has a Restore button (`skill_tools.RestoreButton`, a `DynamicItem`).
     **The tidy-up** (`skill_curator.py`, a loop started in `on_ready`): every
     `SKILLS_CURATOR_INTERVAL_HOURS`, one background call per server with
     `SKILLS_CURATOR_MIN_SKILLS`+ skills proposes at most 3 merges, retires or clearer descriptions.
     The model only proposes: code decides which skills are stale (`SKILLS_RETIRE_DAYS`), drops
     anything else, and makes each change only if the skill is still at the version it read
     (`expect_version`), so a person's edit made meanwhile wins. An undo sticks: a skill a person
     restored, reverted or edited with `/skills` within `SKILLS_RETIRE_DAYS` is `protected` and never
     changed, or the next pass would retire again what was just restored. When a pass is due is kept in Redis
     (`...:curator`, with a signature of what it saw, taken after its own changes), and a lock per
     server keeps two processes from running one twice. Its cards (🗑️ retired, 📗 updated, label
     "daily tidy-up") go to the skill's last channel, used or saved.

   Before editing, read `brain.py`'s module docstring, then `run_brain`, `workspace_tools._deliver` and
   `brain_result.tool_result_for_persona`.

   **The server workspace** (`workspace_manager.py`, rules in `workspace_lifecycle.py`): one container
   per guild, labelled `dcb.role=workspace`, `dcb.guild` and `dcb.instance` (`WORKSPACE_INSTANCE`), so
   the reaper only removes its own.
   - **Getting it**: warm in this process, else the container named by the Redis record
     `dcb:workspace:v1:guild:{id}` is resumed when the daemon still has it (survives a core restart),
     else a new container, filled from the guild's snapshot if there is one. The session has **no SDK
     `RemoteSnapshot`**: with one, `start()` after a resume restores the snapshot over the live files.
     A resumed container counts as changed, so it is saved before an idle stop removes it: it may
     hold files that were never saved.
   - **Nothing in a workspace record is trusted** (whoever can write to Redis could otherwise reach
     any container on the node, or core's own files): only its container id is used, and only once
     `Workspaces._recorded_container` has checked the container's `dcb.role`, `dcb.instance` and
     `dcb.guild` labels; the session state given to the SDK is built from core's own values
     (`_resume_state`), never the stored one. A container that fails the check is left alone (one
     warning) and the server is treated as having none; a reset still deletes the record and snapshot.
     One that no longer exists is never resumed: core creates its own and fills it from the snapshot.
     New code that takes an id from a record must go through the check.
   - **Many calls share it** (a refcount). Nothing stops or resets it while a call holds it;
     `WORKSPACE_MAX_WARM` evicts the least recently used idle one or makes the new call wait (120 s).
     When the last call ends, everything it left running is killed.
   - **Snapshots** on a timer when changed, before an idle stop and at core shutdown (containers are
     left running). One over `WORKSPACE_SNAPSHOT_MAX_BYTES` keeps the previous snapshot and the
     container is only stopped, not removed.
   - **Limits** (`WORKSPACE_MEMORY_LIMIT` / `CPU` / `PIDS`) go on every container through one wrapper
     of the docker client's `containers.create`, since the SDK has no option for them.
   - **Kubernetes**: core uses its node's daemon. A core pod that moves node starts from the snapshot;
     the old container is reaped when core runs on that node again.

8. **What's New and /help.** After the first successful reply in a guild on a new version,
   `main.maybe_announce_whats_new` posts that version's notes (`core/whats_new.md`) as one card. One
   atomic Redis `SET ... GET` claims it, so it shows once per guild per version even with several
   workers. `_format_group` drops it from prompts (its kind is `ANNOUNCE`). `/help` and `/whats_new`
   reply ephemerally.
9. **Schedules and rules** (`docs/automations.md`), stored under `dcb:automations:v1`. Automatic work
   rides the same queue as chat (`AutomationJob`), so `QUEUE_WORKERS` and the channel locks bound it.
   `schedule_forever` polls due schedules every 15 s and admits only what the queue has room for; an
   admitted rule replaces the ordinary reply. The dashboard can pause, resume and delete entries
   (runtime item 15); where the feature is switched off for one server, its due schedules stay due
   and others' still run. An automatic run has no source message (`automatic=True`,
   `actor_id` = the entry's last editor): no memory or automation tools, no memories, no double replies.
   A started run is never replayed, since tools may already have posted. It never starts a workflow
   (`brain_policy.effective_tier`, and `workflows.start_workflow` refuses one): nobody is there to
   approve the plan. A lost channel, a departed
   editor or a missing permission suspends the entry. **Follow-ups** (`schedule_followup`) are one-off
   schedules with their own quota, at least `SCHEDULE_MIN_INTERVAL_HOURS` apart per person
   (`automation_policy.followup_conflict`); a follow-up cannot set another.
10. **Voice calls** (`docs/voice.md`, off unless `VOICE_ENABLED`). `/voice join` or `join_voice_channel`
    starts a `VoiceSession`; `end()` is the only way out.

    | Concern | Where it lives |
    |---|---|
    | Discord voice I/O (DAVE), per-speaker segmenting, playback | `voicesidecar/` (Node) |
    | Speech-to-text / text-to-speech, CPU only | `speechservice/` |
    | discord.py's half of the handshake, the bridge WebSocket | `voice_bridge.py` |
    | Wake phrase, commands, history window, sentences | `voice_policy.py` |
    | What a call does with each utterance; turns; prefill | `voice_session.py` |

    - **Why a Node sidecar**: discord.py cannot receive DAVE-encrypted audio, which Discord made
      mandatory. discord.py keeps the gateway and forwards the voice handshake
      (`SidecarVoiceProtocol`); audio never reaches Python, only transcripts and sentences.
    - **Text stops in a guild while it is in a call** (`voice_gate`): mentions get a rate-limited
      notice, queued messages are dropped, automation jobs are given back, due schedules stay due and
      `/generate_image` refuses. In-process only: a restart ends every call.
    - The wake phrase is matched fuzzily in the transcript (`voice_policy.match_wake`); Whisper gets no
      prompt (given one, it leaves those words out). "leave" / "stop" never go to the LLM.
    - Turns stream sentence by sentence with thinking off (`VOICE_THINKING`). A tool call is covered by
      a spoken hold-on line, written by a side call (`HOLD_ON_PROMPT`) if the model wrote none.
    - **The cache is kept warm**: anchored history (`VOICE_HISTORY_*`) and a rate-limited `prefill()`
      per transcript with exactly a turn's prefix (pinned by `voice_prefill_tests.py`).
    - **A call takes its settings when it starts** (`VoiceSession.settings`, the thinking switch
      included), so a setting changed during a call applies to the next one. Its tasks start through
      `_spawn`, from an empty context with only the server set (runtime item 14), and every method
      called from outside sets the server (`_in_guild`). The block list stays a live read, and
      `voice_session.refresh_ignore_lists()` sends a changed one to the sidecar for calls in progress.
    - Output (images, brain files) goes to a session thread off the channel the join came from.
      `original_message` is None in a voice turn: tools read `context["channel"]`, `user_id` and
      `request_text`.
11. **Server events** (`docs/events.md`, `event_tools.py`): create, list and move/cancel Discord
    scheduled events. **The person asking must hold Create Events or Manage Events**, not just the bot,
    resolved like `automation_tools._scope`, so the check also runs in voice turns and automatic runs
    (as the entry's editor). A follow-up skips the person's check, not the bot's
    (`event_tools._checks_requester`). Only events the bot made can be changed. Naive times are read in
    `AUTOMATIONS_TIMEZONE`; results give `<t:unix:F>`. Finding a time is a poll plus a follow-up.
12. **Links and message search.**
    - `fetch_url(url, part)` (`web_reader.py`): `web_policy.route` picks YouTube captions, Reddit's RSS
      feeds, Steam's `appdetails`, else a plain GET read by trafilatura, with the browser service
      (`BROWSER_URL`) when that text is too thin. Cached in Redis (`dcb:webcache:v1:<sha256>`), one load
      per URL at a time; long pages come in parts (`WEB_FETCH_PART_CHARS`).
      **Pages are extracted one at a time, on one thread** (`web_reader._extract`): lxml crashes the whole
      process when trafilatura parses on several, so nothing else in core's process may use either.
    - **It never reaches private addresses**: one aiohttp session whose resolver drops non-public
      addresses, plus a check of every redirect hop for a private IP literal. Chromium's only way out is
      the browser service's egress proxy (`browserservice/egress_proxy.py`), because Playwright's route
      handlers never see a redirect's later hops. The chart adds a NetworkPolicy.
    - `web_search` (`web_research.py`): DuckDuckGo, the top `RESEARCH_PAGES` read through the same
      reader, and a side call writes a brief of at most 200 words; the source list is built from the
      real results. On failure it returns the plain results. **The search runs in a worker process**
      (`search_worker.py`, `python -m classes.search_worker`), one at a time across the bot: the
      search library's native code once crashed the whole bot with four searches at once. In the
      worker a crash costs one search, and the next search starts a new worker; one past
      `SEARCH_TIMEOUT_SECONDS` (30) is killed the same way.
    - `search_messages` / `read_messages_around` (`message_search_tools.py`): Discord's Search Guild
      Messages endpoint (not wrapped by discord.py; a 202 means not indexed yet) and the messages around
      one link. Both read what the bot can see, in this server only. `save_messages_to_file` writes every
      match (up to 10000, 20 MB) as JSON lines into the brain's `in/`, so code can count or chart them.
      Search gives about 25 messages every 5.5 s, so one call pages for at most 10 minutes and stops
      3 minutes (or a third of what is left, if less) before the run's `brain_deadline` (each workflow helper sets its own), then says how
      to carry on with `before=` (a message id or a date; its own file). Search requests go one at a
      time per server; a channel alone (no words, no author) is read from its history instead.
13. **Tier 3 workflows** (`docs/workflows.md`, `workflows.py`; off with `WORKFLOW_ENABLED=0`). A job too
    big for one brain call runs in its own thread. The brain hands it over with `start_workflow` (which
    ends its run like `report`; the persona is told `started_workflow` and the thread link), or a person
    uses `/task`. One per server (`WORKFLOW_MAX_PER_GUILD`, `workflow_store.py`).

    | Phase | What runs | Lane / role | Ends at |
    |---|---|---|---|
    | Discovery, if asked for | up to 2 scouts (a SandboxAgent, `SCOUT_INSTRUCTIONS`, mode scout) | subagent | `report` |
    | Questions, if asked for | up to 3 in the thread (`ask_requester`), one at a time | - | a button, a thread message, or `WORKFLOW_ASK_TIMEOUT` |
    | Plan | the manager (a plain Agent, `MANAGER_INSTRUCTIONS`, `brain_tools(mode="manager")`), a fresh run after each round above | brain | `discover`, `ask_requester` or `submit_plan` |
    | Approval | the plan card with Approve / Edit / Cancel (`workflow_views.py`), requester only. Approve re-reads the server's `WORKFLOW_ENABLED` and is refused when it is off; Cancel still works | - | a button, a thread message (a change), or `WORKFLOW_PLAN_APPROVAL_SECONDS`, which cancels it |
    | Steps, in waves (`next_wave`): researchers side by side, an implementer alone | a helper per step (a SandboxAgent, `SUBAGENT_INSTRUCTIONS`, mode researcher / implementer) | subagent | `report` |
    | Between steps | the manager answers waiting thread messages, may change the remaining steps | brain | `submit_review` |
    | Before the first implementer after researchers | a verifier checks what every researcher not yet checked found; a wrong one runs again at once | subagent | `submit_verdict` |
    | Check | a verifier (`workflow_verify.py`, mode verifier) compares the work with the request; one failed step and the steps built on it run again, then one more check | subagent | `submit_verdict` |
    | Finish | the manager's final report; files echoed in the origin channel | brain | `report` |
    | Reply | `WorkflowDone` on the queue; the persona with NO tools, in the origin channel | chat | - |

    - **Rounds before the plan** (`workflow_planning.py`): each is one stop tool, done by code, which then
      takes the tool away, so there is at most one of each. **Discovery is not research** (maintainer,
      2026-11-04): scouts report where the data is and how it is laid out, and the plan's steps find
      the answers. The manager only names `subjects`, and code writes the question
      (`wp.scout_question`), because a question in its own words asked for the answers and got them.
      The manager has no web tools, and the `workflow_policy` constants keep it a quick look (2 scouts,
      12 turns, 5 minutes, 3 facts, 2700 characters of findings). A scout is told to finish two turns
      before its limit (`FINISH_UP`), and one that reaches a limit gets one last call that can only be
      `report` (`_last_report`), so what it found is kept. Findings and answers go to every later run
      by code (`planning_text`).
    - **One board** (`workflow_board.py`): the plan's card turns into it when it is approved, with a row
      per step (its state, what it does now, its turn; inside, what it found, its brief and its steps)
      and one each for the checks. Scouts, who run before there is a plan, have a small board of their
      own. A row is its helper's run hooks and `card.STEPS`. Rows never move and are never taken out
      (Discord remembers an open row by its place), and the whole board always fits one message
      (`fit`). Edits are held to one per 15 s. Researchers', scouts' and checkers' tools post nothing
      (`common.QuietChannel` drops notice cards); an implementer's results do, since a picture has to
      reach the thread. Steps are named by the `title` the planner gives each (`submit_plan`), else
      their role; the plan has a `title` too. Each step's `full-log.txt` is kept in its folder.
    - **Told a plan is coming**: the persona's start reply and `/task`'s message say so, and discovery
      leaves a note in the thread. Only the plan and a question ping the requester.
    - **Its own run context**, built once (`_run_context`): the thread is `channel`, there is no source
      message, and `image_cap` is `workflow_policy.MAX_IMAGES`. D19 (the persona's dict) cannot hold:
      the reply ends long before the workflow does. Each helper runs on a copy (`_helper_ctx`), since two
      run at once; `_SHARED_KEYS` come back so the picture cap covers the whole job.
    - **Started from an empty `contextvars.Context`**, and every agent run sets its lane, so nothing of
      the `ask_brain` call that started it leaks in. That context is given the workflow's server and
      its limits as they are at the start (`_enter_server`, runtime item 14); `Workflow.settings` keeps
      the same snapshot for reads from other tasks. Read a workflow's limit with `_limits(wf)`, never
      with no argument, so a setting changed while it runs does not move its limits.
    - **No brain slot** (`BRAIN_MAX_CONCURRENT`): a workflow runs far longer than a brain call. It holds
      the server's workspace lease from approval to the end, so the workspace is never stopped or reset
      under it, and at most `WORKSPACE_MAX_WARM` - 1 run per process (the workspace manager's number,
      `workspaces().max_warm`), so other servers still get one.
      Before approval only the scouts hold it: nothing does while a person is waited on.
    - **Steering**: the workflow claims the thread's ledger (`thread_inbox.claim_run`, inside its own
      task), so `on_message` routes thread messages to it (📨). A bare "stop" from the requester, or
      Cancel, cancels at once (`request_cancel`: every running helper's task is cancelled, files kept);
      with a question open their message answers it; while the plan is being written it goes into the
      next run; while the plan waits it is a change to it; while the work runs it also goes to the steps
      it is about (`workflow_steering.py`: one call picks them from the steps not finished, all of them
      if it fails), at a helper's next model call (the SDK drops what a filter adds, so each run puts it
      back where it was first shown, after the trim). Every message waits for the review between
      steps (and once more after the last step), which answers it (in the persona's voice, `persona_voice.voice_replies`) and records an outcome. The thread
      is open to the server: only the requester can change the steps, and only their words reach
      helpers.
    - **An admin's stop** (the dashboard's `workflow.cancel`) is `request_cancel` too. **A start can
      be stopped** (`start_workflow`): when the brain call that asked is cancelled, or an admin
      stopped it meanwhile, the server's slot is given back and nothing starts. An admin's stop
      marks a record already being saved cancelled; a shutdown leaves it live, for `interrupt_all`.
      No `await` between the last stop check and `_RUNNING`, so a stop finds either no workflow or
      a started one.
    - **The check** (`workflow_verify.py`): every job that finished, unless a limit or a cancel stopped
      it or it made nothing. The verifier has the shell, `fetch_url` and `view_image`, and nothing that
      posts. Code runs the step it names once more, then every step that depends on it and every
      implementer that ran after it (`wp.redo_chain`), in waves, while there is room, and checks again; a second fail is PARTIAL
      with the notes, and no verdict changes nothing but says so. Research is checked before it is
      built on (`check_research`, in the steps' budget, not the reserves), once the next step is an
      implementer, not after each wave (one helper slot means a wave per researcher): a wrong
      researcher runs again at once and is left to the end check after that. A fail about a file
      later steps make is dropped (`wp.research_verdict`). Verifier and
      implementers see pictures through `view_image`: one vision call on `IMAGE_REVIEW_*`, so their
      own model needs no vision.
    - **One way to ask** (`workflows.ask_requester`): the buttons of the brain's `ask_user`, or the
      requester's next thread message (a Discord Reply lands there too, since the thread is claimed).
      One question at a time, `WORKFLOW_ASK_TIMEOUT` each. A helper that reports `needs_input` asks this
      way, and the step runs once more with the answer.
    - **A helper's picture** (`keep_image`) is also saved in its folder's `images/`, not `out/`, which
      `_deliver` would post again, and reaches the channel with the job's files.
    - **Folders** `jobs/c<thread id>-w<id>-<step>/`: each helper is told the earlier steps' folders, and
      a later brain call in the thread finds them as that channel's earlier jobs.
    - **Limits cap the cost**: `WORKFLOW_TIMEOUT` (1 h), `WORKFLOW_MAX_TURNS` (300) and
      `WORKFLOW_MAX_TOKENS` (4M; every agent together) stop it with what exists (PARTIAL);
      `SUBAGENT_MAX_TURNS` per helper. Helpers leave 40 turns (`wp.turn_reserve`) and 300 seconds more
      than the final report's for the check. The clock restarts when the plan is answered, so waiting
      on a person is not work time. A step's helper is told to finish 3 turns and 2 minutes before its
      own limits (`wp.helper_wrap_up`), and one a limit stops gets `_last_report` like a scout, so
      what it found reaches the later steps rather than a step to do it again. Tokens: the steps stop
      `wp.token_reserve` (600k) short of the cap, which the check and the final report may use
      (`over_tokens(_held_tokens(wf))` for the steps, `over_tokens()` for the check), and one helper
      run gets `wp.run_token_share` of what the steps have left, every step not started keeping half
      an even share. Past it the helper is told to report and, 3 calls on, stopped (`BudgetSpent`).
      `WORKFLOW_MAX_COST` (dollars, the provider's own figure) works the same way beside the tokens:
      a fifth held back (`_held_cost`) and a share per run (`wp.run_share`); `over_budget` is both.
      A run's share is promised until spent (`owed`), so a run starting meanwhile never counts it
      twice. The check stops at the full limits and the second check needs room; the manager's
      final report always runs, so a job can end a little past them.
      The token cap counts raw tokens, not cost: see `token_usage.py`. Each helper model call is
      capped at `SUBAGENT_MAX_OUTPUT_TOKENS` (thinking included; `_model_settings`), and one that
      uses it all is a limit too (`laned_model.OutputCapped`, never retried). Researchers think on
      `SUBAGENT_RESEARCHER_REASONING_EFFORT` (low). Discord is only ever told "a limit"
      (`LIMIT_STOPPED`), never tokens or money.
    - **Restarts**: resume is out of scope. A workflow cancelled at shutdown stays live in Redis, and
      at startup `interrupt_all` marks this instance's live ones INTERRUPTED and posts a note in their
      threads. The buttons are `DynamicItem`s registered once, so an old one answers "This workflow has
      stopped" instead of failing.
    - A completion reply for a guild in a voice call waits for the call to end (`defer_done`); a full
      queue is retried, then a plain note is posted.

14. **Stored settings** (off unless `DASHBOARD_ENABLED`; the plan is `docs/admin-plan.md`, section 4,
    and `docs/admin-progress.md` says what is built). The limits and feature switches listed in
    `settings_registry.py` can be stored in Redis, for the whole bot or for one server, and then win
    over the env vars. They are changed in the dashboard (runtime item 15), or by hand (the commands
    are in `settings_sync.py`'s docstring).

    | Concern | Where it lives |
    |---|---|
    | What is managed (kind, bounds, scope, when a change applies), and why everything else is not (`CHART_ONLY`) | `settings_registry.py` |
    | Which value wins; `env()`; the current server; pinned and frozen values | `runtime_settings.py` |
    | The Redis hashes, the import from the chart, reload on change, on-change hooks | `settings_sync.py` |
    | The first load, the hooks, the loops | `main.py` (`Bot.setup_hook`, `register_settings_hooks`) |

    - **With it off nothing changes**: `runtime_settings.env()` IS `os.environ`, no Redis key is read
      and no task is started.
    - **Every reader of a setting takes `env=None`** and reads `runtime_settings.env()` when given
      none (the shape is in that module's docstring). Never `os.environ` in a reader, and never
      `env=os.environ` as a default: it is bound at import and would skip stored values. Keep the
      variable named `env` and pass it to helpers positionally, or `settings_docs_tests.py`'s walk no
      longer finds the setting's name.
    - **Which value wins**, per setting: the server's override (scope `server` only), the global value
      in Redis, the env var, the reader's default. A stored value wins even when it is empty, `0` or
      `false`; only an absent one falls through. One the registry refuses falls through too, except
      the block list, which keeps its previous list (and at startup stops core), so a typo never
      unblocks anyone. A feature with its own pods (voice, pictures) is on only when the chart
      installed it as well, whatever a server's override says. A server with schedules and rules
      off keeps its schedules due; they are not suspended.
    - **Which server**: most readers have no server id to hand, so it is a context variable
      (`runtime_settings.current_guild`), set where work for a server starts: `on_message`, a queue
      worker for each item, the interaction parser (`scope_interactions`: discord.py creates every
      command, button and modal task inside that call), each due schedule row, each server of the
      skills tidy-up, a workflow's task (`workflows._enter_server`), every way into a `VoiceSession`.
      **New work for a server must start under `runtime_settings.use_guild`**, or its readers quietly
      get the global value. `settings_entry_points_tests.py` lists every entry point, event handler,
      startup loop and empty-context task, and fails for one that is not listed.
    - **When a change applies** (`applies` in the registry): `live` at the next read; `new work` for
      jobs started after it (a workflow pins its limits, `pin_new_work`); `next call` for voice (a
      `VoiceSession` reads its settings once); `restart` is fixed at the first load of the process,
      and `restart_pending()` lists what is waiting.
    - **Loading** (`settings_sync.py`): the first load runs in `Bot.setup_hook`, before the gateway
      connects and before the interaction gate. It first copies each managed env var in as the
      starting value (once per setting, never over a stored one) and records what the chart has now.
      If Redis cannot be read, or the stored block list is invalid, core logs why and exits 1. After
      that it reloads on a pub/sub message and checks a counter every 15 seconds. One server's key
      that is not a hash is skipped with a warning and the rest loads: that server keeps the
      overrides this process last read, and has none after a restart. Any other refusal of a
      read fails the reload. A Redis that drops,
      or whose stored settings vanish, leaves the last loaded values in place (restart core to import
      the chart's again). The queue is built again after the first load, so a stored `QUEUE_MAX_SIZE`
      is used.
    - **On-change hooks** (a setting names its hook in the registry; `main.register_settings_hooks`
      says what each does): a changed block list is sent to the voice sidecar for calls in progress,
      the lanes are resized, the worker pool is topped up, the slash commands are synced. A hook
      that fails is logged and not
      retried, and one the loop awaits is stopped after 30 seconds; the two slow ones run in a task
      of their own (`main._in_background`), so they never hold the loop up.
    - **Loops**: with it on, the schedule poll and the skills tidy-up always run and check their
      switch on each tick; with it off they start only when enabled, as before. The voice bridge
      follows the chart's `VOICE_ENABLED`, never the stored switch.
    - **Slash commands**: one command tree, registered once per process. With the dashboard on,
      feature commands follow the switches without a restart (`command_sync.py`, at most one sync a
      minute): a feature's commands exist while it is on globally or for a server the bot is in, so
      joining or leaving a server can trigger a sync. `/voice` stays whenever the chart installed
      voice, so a call can always be left. The one tree-wide check (`feature_commands.refusal_check`)
      answers "switched off" for a command that is off in that server, also one Discord still lists
      while a sync is pending. With the dashboard off the commands come from the switches at startup.
    - **Feature requests**: `/features` (registered only with the dashboard on) lists what is on in
      this server, and a member with Manage Server can press Request for a feature that is off for
      the whole bot. One that is on globally and off for this server cannot be asked for.
      `feature_requests.py` stores requests in the admin namespace's `requests` key, one per server
      and feature, and the dashboard's Requests page decides them. A refusal blocks asking again
      for `REFUSAL_DAYS` (7). An approval of a feature still off reads as "approved, waiting" for
      five minutes, then as the real state.
    - **A new setting** goes in `settings_registry.SETTINGS` (with its row in
      `docs/admin-settings.md` and bounds no looser than its parser's) or in `CHART_ONLY` with the
      reason. `settings_registry_tests.py` fails until it is in one of them.

15. **The admin dashboard** (`dashboard/`, `docs/admin.md` for whoever runs it; installed by the
    chart's `dashboard.enabled`, which also sets core's `DASHBOARD_ENABLED`). A web service of its
    own, with its own image and pod: FastAPI, Jinja pages and HTMX, no build step. Its pages: the
    Discord login, the Overview, Running work, Servers (the list, a server's Settings, Personality
    and chat, Schedules and rules, Workflows, Workspace, Skills and Memories tabs), Global settings,
    Blocked users, Requests, Schedules, Audit log and Usage (`docs/admin-progress.md` says how it
    was built and where it differs from the plan).

    | Concern | Where it lives |
    |---|---|
    | Its settings, and what stops it starting | `dashboard/config.py` |
    | The app: headers, CSRF, errors, `render()` | `dashboard/app.py` |
    | Login, sessions, `require()` / `can()`, sign-in limits | `dashboard/auth.py` |
    | Reading and writing stored settings | `dashboard/settings_store.py` |
    | The Running work page and Cancel | `dashboard/views/running.py` |
    | The Schedules page, a server's schedules and rules, pause / resume / delete | `dashboard/views/schedules.py` |
    | The servers' list and the running work, as core publishes them | `dashboard/published.py` |
    | The Servers list, a server's Settings and chat tabs | `dashboard/views/servers.py` |
    | A server's Workflows tab (recent ones: `workflow_store.recent_key`) | `dashboard/views/workflow_page.py` |
    | A server's Workspace tab and its reset | `dashboard/views/workspace_page.py` |
    | A server's Skills tab | `dashboard/views/skills.py`, `skills_store.py` |
    | A server's Memories tab | `dashboard/views/memories.py`, `memory_store.py` |
    | A server's personality and chat values | `dashboard/chat_store.py` |
    | Approving and refusing feature requests | `dashboard/views/requests_page.py` |
    | The record of changes | `dashboard/audit.py`; its page: `views/audit_log.py` |
    | Usage counts | `usage_counters.py` (core writes), `views/usage_page.py` |
    | Asking core to do something | `dashboard/commands.py`; core's side: `admin_commands.py` |
    | What core tells it | `admin_status.py` (the running brain calls: `brain_runs.py`) |
    | Everything the two agree on (keys, JSON shapes, the command list) | `admin_protocol.py` (pure) |
    | Chart | `templates/dashboard*.yaml`, `redis.yaml`; render checks in `.github/scripts/check_chart.py` |

    - **It talks to Redis and to Discord's login, nothing else.** No bot token, no Docker socket, no
      LLM key, and none of the bot's runtime in its image: it imports only modules from
      `core/classes` that need none of it, and `dashboard_boundary_tests.py` fails when anything
      it reaches imports `discord`, `agents`, `docker` or `openai`. Its modules are imported as
      `dashboard.X`, and none may share a name with a module in `core/classes`.
    - **Redis is the trust boundary.** Whoever can write to it can change settings and send
      commands, so core checks everything it reads from there (`settings_registry.parse`, the
      workspace label check of runtime item 7, `admin_protocol.validate`), and the dashboard never
      trusts a stored value as HTML: every page escapes, and nothing uses `|safe`.
    - **Login** (`auth.py`): Discord's authorization-code flow with `state` (used once, and tied to
      the browser by a cookie) and PKCE; only the user's id, name and avatar are kept. A session is
      a random id in a `__Host-` cookie whose SHA-256 is the Redis key, so reading Redis gives
      nobody a session. `DASHBOARD_ADMINS` is checked on every request. `DASHBOARD_DEV_LOGIN`
      (compose and E2E) is refused off localhost.
    - **Every route calls `require(action)`**, which ends in the one `can(user, action, guild_id)`;
      `dashboard_routes_tests.py` walks the app and fails for a route without it. A route HTMX asks
      on a timer takes `poll=True`, or an open tab would never reach the idle timeout.
    - **Every request that changes something** needs the session's CSRF token (HTMX sends it as a
      header, a plain form as a field) and an `Origin` that is the configured base URL. A
      signed-out one is refused before its body is read, and no body may pass 2 MiB (`app.Guard`).
      The address always comes from `DASHBOARD_BASE_URL`, never from the request (so
      `redirect_slashes` is off: FastAPI builds that redirect from the `Host` header).
    - **Sign-in limits** (`auth.sign_in_allowed`) must never let one address lock the operators
      out (a flood from hundreds still can, for new sign-ins only; sessions keep working): a per-address limit only for a public address the proxy really passed on (IPv6 by its
      /64), else one high limit for everyone; the callback is counted only after its `state` was
      accepted. Requests to Discord's token endpoint pause after a 429 from it (its own answer
      says for how long), so a flood cannot get the address blocked there; a 429 for one
      visitor's own token pauses nobody else.
    - **The CSP allows nothing inline**: no `<script>` or `style=` in a template, no `hx-on`
      (htmx's eval is off). Styles go in `static/app.css`, behaviour is HTMX attributes.
    - **Settings are changed only through `settings_store.py`**: checked by the registry, stored in
      its canonical form, written with the origin in one atomic step that also refuses a save made
      from a stale page, then `rev` is raised and `changed` published, which is what core's
      `settings_sync` waits for. It refuses to save into a store that has lost its values (core
      would load the one field and drop the rest to the chart's). **A confirming post acts only on
      what its page showed**: an import and the chart changes' "Apply" / "Keep mine" take the
      names, stored values and chart values the form carries (`had_`, `expected_`, `had_chart_`, `chart_`), and
      anything changed meanwhile is a conflict, never applied. Removing ids from the block list
      as a side effect needs its own tick (`confirm_unblock`, whose value is those ids). Every
      change is audited, one entry per thing the operator did. A row shows what core runs with (`resolved()`, core's own
      resolution with the `chart` hash as the env step), not what the registry would accept.
    - **A server's overrides are written only by `settings_store.save_guild` / `use_global`**: a
      second atomic script, with its Python twin and pinned hash in
      `dashboard/tests/settings_script.py`. They record no origin.
    - **A server's chat values** (`dcb:<guild id>:<name>`: personality, temperature, reply chance,
      voice, speed, wake word) are read and written only through
      `chat_store.py` and `config_manager.py`, with a compare-and-set on what the page drew. These
      keys are NOT per instance, so for a server the bot is not in the tab shows nothing and saves
      are refused.
    - **Schedules and rules are only paused, resumed and deleted here**, through
      `AutomationStore.update(admin_edit={"by", "name"}, limits=...)`. That keeps `editor_id` and
      `updated_at` (runs act as the editor) and notes the operator in `admin_edit`, which is never
      shown to the model or in Discord (`automation_policy.without_admin_edit`). Never add an edit
      of the text or the timing, and never guess an admin edit from an id. A resume checks the
      minimum interval and no quota, like `/schedule resume`; it takes the server's limits from `settings_store.resolved`, never this process's env; unreadable limits
      mean no resume. An entry's text is conversation content: cut on the page, never audited.
      Actions: `schedule.pause` / `resume` / `delete` (rules too; the kind is in `detail`).
    - **Skills and memories** go through core's `SkillStore` and `UserMemory`. This process loads no
      stored settings, so restore and revert are passed the server's resolved limits. An operator is
      author `0` (`ADMIN_ACTOR`): Discord never learns who. A memory is named by a digest of its
      text, "delete all" by a digest of the stored value. Like the chat keys, these keys are not per
      instance, so for a server the bot is not in nothing is shown.
    - **Memory text is shown by one route only** (the person's page), which writes `memories.read`
      to the audit log first and shows nothing if that fails. Its buttons redirect, never redraw.
      No audit entry holds memory or skill text.
    - **A Requests form carries the request's `by` / `at` and the feature's state as drawn**.
      Approve is `save_guild` and then `feature_requests.decide(..., at=...)`, two steps, so a
      retry must stay safe.
    - **Audit actions for these**: `settings.override`, `settings.use_global`, `chat.save`,
      `requests.approve`, `requests.refuse`. A personality's old and new text are cut to 200
      characters in the entry.
    - **Usage** (`usage_counters.py`): counting is on only once `main._start_admin_tasks` has
      started it. `count` only adds in memory and never raises; one task writes every 5 s in one
      transaction, and `close()` writes the rest at a clean stop. **Each thing is counted in one
      place**: tokens and cost in `LanedModel._count` and `SideLLM._request` (so a new model call
      goes through one of them), messages and chat replies in `main.py`, other replies where a voice
      turn, an automatic run and a workflow's reply are sent, `brain_calls` in `run_brain`,
      `workflows` in `start_workflow`, `images` in `create_image`. The server is
      `current_guild` unless given. The page reads a bounded number of keys (`usage.ALL` holds
      each day's total).
    - **The audit log page** only reads, and looks at no more than `SCAN_MAX` entries a request.
      It words entries with `views/overview._what`, so a new action gets its words there.
    - **What core tells it** (`admin_status.py`, only with `DASHBOARD_ENABLED`): the `core` key
      every 10 s with a 30 s life (version, queue, brain slots, lanes, what waits for a restart,
      stored values it refused), the `guilds` hash (on ready and on join / leave / rename), one
      `guild:<id>:channels` hash of channel names per server (also on channel create / delete /
      rename; categories and threads are left out) and names in `users`. A missing `core` key is how the dashboard knows the bot is down.
    - **The `runs` hash** holds one entry per running brain call and workflow: ids of the server,
      channel and person, the request, kind, start, state, status line, turns and tokens. One writer
      (`admin_status.RunPublisher`) writes a run when it appears and ends, and every 5 s between.
      It has no expiry: it is emptied at start, after a Redis outage and at a clean stop, and
      without the `core` key the page offers no Cancel. `request` and `status` can be model or
      search text, so they are untrusted text: both are cut to 200 characters, names to 100, and
      the page draws 200 rows. `parse_run` drops an entry whose kind does not fit the shape of its
      id, because the id decides which command cancels it.
    - **Commands** (`admin_commands.py`): the dashboard adds to a Redis stream, core reads only
      what arrives after it started, drops anything older than 15 s (a command never runs late),
      checks it against `admin_protocol.COMMANDS_ALLOWED`, runs one at a time (10 s each) and
      writes the result under the command's id for 5 minutes. The dashboard waits 26 s, the sum,
      so "the bot did not answer" means it will not happen later. The commands are `user.lookup`,
      `workspace.reset`, and `brain.cancel` and `workflow.cancel`, whose argument `run` is the run's id. The last two answer
      with an outcome from `CANCEL_OUTCOMES` (what a stop does: runtime items 7 and 13): `stopped`,
      `posting` (left to finish), `finished` (no such run) or `workflow` (`brain.cancel` only: the
      job is a workflow's now, nothing was stopped). **A new command** goes in `COMMANDS_ALLOWED`
      with its argument check, gets a handler in `main.py`, and the page that sends it writes the
      audit entry.
    - **The `workspaces` hash** (`admin_status.WorkspacePublisher`) holds running, calls and a
      waiting reset per server that has any. It reads `Workspaces.states()` every second from
      outside, so the manager never waits on Redis, and is emptied like `runs`. The `core` JSON also
      carries `snapshot_max_bytes`, which the dashboard cannot work out itself (chart only).
    - **The recent-workflows index** `dcb:workflows:v1:<guild>:recent` (newest 50, scored by start)
      is written by `WorkflowStore.save` only with the dashboard on, and never fails a save. Its
      records are not per instance, so the tab leaves out another instance's or server's.
    - **`workspace.reset`** (`main.reset_workspace`) is `/workspace reset`'s own reset, run in a
      task of its own: a command is cancelled after 10 s and removing a container can take longer,
      which would leave the files behind. After 5 s it answers `started`; a clean stop waits 10 s
      for it. It answers `now`, `later`, `started`, `unknown server` or `starting` (`RESET_OUTCOMES`),
      so no answer at all may still mean a reset. It posts
      nothing in Discord, and the page asks for the server's name to be typed. The workspace's
      record and snapshot keys are in `workspace_lifecycle.py` (pure), so the dashboard can read
      the last save and the size (`STRLEN`, never the snapshot).
    - **Every press of Cancel is audited**, also when nothing was sent. Once the command is sent,
      nothing that fails afterwards may skip the entry (an answer that cannot be read is
      `unknown`); if Redis refuses the entry, the pod's log line is what is left.
    - **The cancel route calls `can()` again with the run's server** (none when the run is not
      listed or its server is not an id). A run that is not listed is still sent while the bot
      reports: only core can say it has finished.
    - **A plain post redirects with fixed outcome codes**, never with text from Redis.
    - **A part of a page that redraws on a timer and holds a confirm box needs `hx-preserve` on
      that box**, and a stable `id`: without them the next redraw closes the box while the
      operator is reading it.
    - **The image** is built from `dashboard/` with `core/` as a named build context (its modules,
      and `requirements.txt` as pip constraints), never from the repository root (which holds
      `.env` files). `release.yaml`'s job and `verify-artifacts.yaml`'s must stay the same build.
      **`core/requirements.txt` is the one pin of every package the two share**: the dashboard's
      file names them bare and pins only what core does not have, so a Dependabot bump in `/core`
      reaches the dashboard's image with no second edit (`dashboard_boundary_tests.py` keeps the
      two files in that shape).
    - **Tests**: `dashboard/tests/dashboard_*_tests.py`, run by the same bare `pytest` against a
      fake Redis (`fake_redis.py`) and Starlette's test client; the `client` fixture is signed in.

### What's New notes (write these in every feature PR)

`core/whats_new.md` holds the user-facing features of the NEXT release. Every
push to `main` is its own release (auto-tag), so the file belongs to the PR
being merged:

- **AI agents: when a PR adds or changes something a Discord user can see or
  do, REPLACE the whole file** with one `## Feature name` section per feature,
  written from the PR's contents: one or two plain sentences on what it does,
  then a `How to use:` line (the command to type or what to ask). Never append
  to the previous release's notes.
- Features only. No bug fixes, security, performance, refactors, CI or docs.
- **No user-facing features? Leave the file untouched.** Do not clear it:
  `release.yaml` diffs it against the previous tag and, when unchanged, blanks
  it in the image and leaves it off the GitHub release, so old notes are never
  re-announced. (Editing it, even for a typo, makes it this release's notes.)
- Limits are tested (`core/tests/whats_new_tests.py`): max 25 sections,
  1024 characters per section, 6000 overall.
- The version is not in the file: `release.yaml` bakes the tag into the core
  image as `APP_VERSION`. Unset (local compose, PR builds) means no
  announcement; set it in `.env` to try one.
- A changed file also goes at the top of the GitHub release page.

**/help is hand-written** (`classes/help_catalog.py`). A new brain tool
(`brain_tools.brain_tools`) or slash command (`main.register_commands`)
needs an entry there, gated with `requires` when it can be switched off;
`core/tests/help_catalog_tests.py` fails until it has one.

### Cards (every bot message that is not a chat reply)

Every status, tool, panel and system message is a Discord Components V2 card (`card_kit.py`, pure;
`card.py` sends it). Persona replies, their reasoning spoilers, the manager's quoted thread replies
and the plan's text fallback stay plain text. **To add or change one, follow `docs/cards.md`**
(recipes: a notice, a live card, a reply, a panel with buttons, files, tests, extending the kit).

- **One shape**: a small label line in plain words ("🔎 Searching the web"), an optional title, the
  body, then a small footer. Build it with a `CardSpec` (or `card_kit.info` / `done` / `heads_up` /
  `error`), never a `discord.Embed`. Items of a list are split by a `Gap`, groups by a `Divider`.
- **Colour is the state** (decided 2026-11-07): blurple active, yellow working, green done, orange
  partly / heads-up, red failed, grey over, pink waiting on someone.
- **Nothing is cut**: past 4000 characters or 40 components a card goes on in more messages
  (`card_kit.split`; the label and title only on the first, the footer on the last).
- **What only some want to see goes in rows** (`card_kit.Rows`, Discord's Collapsible): one line each,
  closed until opened. Hidden text still counts to the limits; keep a changing card's rows where they
  are. discord.py does not know them yet, so `card.py` sends and reads them itself
  (`card_rows_tests.py` fails once it does).
- **A mention in a card pings**, so `send_card` allows none unless given `mentions`.
- **Text the bot did not write** goes through `card_kit.safe` / `quote`, so it never becomes a heading.
- **History**: the container's id says what a card is (`KIND_IDS`). A `NOTICE` reads in a prompt as a
  status card, not as something the bot said; an `ANNOUNCE` is left out; a `CARD` (question, plan)
  reads as its text. Of a row it reads the line and the texts marked `keep` (a job's request and
  result), never the steps; while the card is yellow, only what does not change, so an edit never
  breaks the cached prompt.
- **Files a card shows** are sent with that message (`card.safe_filename` keeps the name Discord
  stores). Discord lists them in no `message.attachments`, only in the card: read a message's
  files with `card.files_of` (the image edit, the brain's chat files, history images do).
- Buttons that must work after a restart are `DynamicItem`s registered in `main.on_ready`
  (`WorkflowButton`, `RestoreButton`, `LeaveButton`, `RequestButton`); a panel's own buttons
  re-check permissions.

### Prompt surface

Everything the models are told lives in code. The persona sees one tool: the `ask_brain` docstring
(its whole routing rule, with one positive example per kind) and its return string,
`brain_result.tool_result_for_persona`. The brain sees `BRAIN_INSTRUCTIONS` (`brain.py`), every other
tool's `@function_tool` docstring and each tool's return strings (read at reply-writing time; these
are the ones that actually change behaviour). The persona's *system* prompt is not a lever: it is
`f"Answer as if you are {redis['dcb:{guild}:system']}"`, user-owned via `/system` and
`change_personality`. The one exception is a voice turn, which appends
`voice_policy.VOICE_INSTRUCTIONS`; `voice_policy` is also the one home of `GREETING_PROMPT` and
`HOLD_ON_PROMPT`. Each side job has one prompt of its own: `persona_voice.PROMPT` (~130 characters, a
question in the persona's voice) and `REPLY_PROMPT` (~140, a workflow manager's thread reply), `image_prompt.SYSTEM_PROMPT` (~2050, the SDXL rewrite),
`image_review.SYSTEM_PROMPT` / `VIEW_PROMPT` (~1080 / ~150, the picture check) and
`research_format.SYSTEM_PROMPT` (~780, the research brief); `brain_status.PROMPT` (~225, ceiling 300,
the status line on the brain's card).

- **One home per concept.** When adding guidance, edit its existing home rather than restating it
  nearby: a small model handed two versions of a rule follows neither reliably.
- **Prefer a positive example over a list of prohibitions.** A model given a list of things not to
  choose went on to choose items straight off the list. The prompts show the shape instead
  (`ask_brain`'s examples, the `report(...)` call in `BRAIN_INSTRUCTIONS`).
- **One safety rule** (`brain_policy.SAFETY_RULE`, ~220 characters, ceiling 250, pinned by
  `brain_tests.py`) ends the prompt of every agent that works: the brain, and a workflow's manager,
  helpers, scouts and verifier. Each builder appends it, so the sizes below leave it out. The
  content guard checks only search, links and pictures; this is what covers the rest.
- Sizes are pinned by `brain_tests.py`: `BRAIN_INSTRUCTIONS` ~2240 characters (ceiling 2300; 2500 with `WORKFLOW_INSTRUCTIONS`, ~245, put first and only in calls offered `start_workflow`),
  `ask_brain` ~1750 including its JSON schema (ceiling 1760). Re-measure before adding. Skills have
  their own homes, pinned by `skill_tools_tests.py`: `SKILLS_INSTRUCTIONS` ~270 characters (ceiling
  400, added to the brain's prompt only when skills are on), `REFLECTION_PROMPT` ~730 (ceiling
  1000, the one prompt of the after-job review) and `CURATOR_PROMPT` ~860 (ceiling 1000, the
  tidy-up's). Workflows' are pinned by `workflows_tests.py`: `MANAGER_INSTRUCTIONS` ~1395 (ceiling
  1400; every manager run: plan, review, finish; `MANAGER_IMAGE_LINE` ~100 is added when the bot can
  draw) and `SUBAGENT_INSTRUCTIONS` ~1170 (ceiling 1400, plus one `ROLE_LINES` line per helper), by
  `workflow_verify_tests.py`: `VERIFIER_INSTRUCTIONS` ~850 (ceiling 1000), `ROUTE_PROMPT` ~360
  (ceiling 500, `workflow_steering.py`), and
  by `workflow_planning_tests.py`: `SCOUT_INSTRUCTIONS` ~890 (ceiling 900) and `discover`'s docstring
  (ceiling 650), the home of "the shape, not the answers". The other workflow tools' docstrings
  (`workflow_tools.py`) and the tasks `workflows.py` and `workflow_planning.py` build are the rest of
  their surface.

### Environment variables

v3 keeps no aliases for renamed settings: an old name in the environment makes core log it with its
replacement and exit (`settings_check.py`), and an old values key fails `helm template`
(`templates/_removed.tpl`). Every rename goes in `settings_check.REMOVED`, `_removed.tpl` (values keys)
and `docs/upgrading-to-v3.md` in the same PR. `settings_docs_tests.py` checks that every env var core
reads has a row here and a line in `.env.example`, that every row is read by something, and that every
`values.yaml` key is used by a template. `settings_registry_tests.py` checks that each one is also
placed in `settings_registry.py`: managed (it can be stored in Redis, runtime item 14) or `CHART_ONLY`
with the reason. Defaults are in brackets.

| Var | Purpose |
|---|---|
| `DISCORD_TOKEN` | required; bot token. Chart: `discordToken`, or bring your own Secret via `existingSecret` (keys = env var names: `DISCORD_TOKEN`, `LLM_API_KEY`, `CONTENT_GUARD_API_KEY`, `BRAIN_LLM_API_KEY`, `IMAGE_PROMPT_LLM_API_KEY`, `IMAGE_REVIEW_LLM_API_KEY`, `RESEARCH_LLM_API_KEY`, `PERSONA_LLM_API_KEY`); `llamacpp.existingSecret` does the same for `HF_TOKEN` |
| `REDIS_HOST` | required; Redis host, read by core and the dashboard. Chart: `redisHost`, empty = this release's own Redis (`<release>-redis-service.<namespace>.svc.cluster.local`) |
| `REDIS_PASSWORD` | Redis's password, read by core and the dashboard; unset or empty = no AUTH, exactly as before. A credential, never a stored setting. Chart: `redis.password` / `redis.existingSecret` (key `REDIS_PASSWORD`) |
| `LLM_HOST` | the bot's own LLM server (core appends `/v1`), every role's fallback. Compose: the `llamacpp` service (:8081) or `http://strata:8080`. Chart: `llm.host`, empty = the in-cluster service of `llm.engine` [`http://llamacpp:8080`] |
| `LLM_API_KEY` | that server's key: a placeholder for llama.cpp (no auth, but the client needs one); the real key for Strata, which checks it (chart: `strata.apiKey` / `strata.existingSecret`, key `STRATA_API_KEY`; compose gives `strata` the same value). Chart: `llm.apiKey` for a server outside the chart |
| `LLM_EXTRA_HEADERS` | comma-separated `name=value` headers on every request to `LLM_HOST` (none), e.g. OpenCode Go's required `x-opencode-session` (E2E sets one per run). Never sent to another host; `Authorization` is skipped |
| `LLM_SLOTS` | slots of a self-hosted server whose `/props` has no `total_slots` [1]. Chart: `llm.slots`, empty = `llamacpp.parallel` or `strata.parallel` |
| `LLM_CHAT_RESERVED` | slots per self-hosted server only chat replies may use [1]. Chart: `llm.chatReserved` |
| `PERSONA_MODEL` / `PERSONA_LLM_HOST` / `PERSONA_LLM_API_KEY` | the persona's own connection; empty = `LLM_*` (the key only when the host is `LLM_HOST`). Chart: `persona.model` / `llmHost` / `apiKey` |
| `LLM_MODEL` | **required**; the model the bot requests and compose's `llamacpp` serves (`LLAMA_ARG_HF_REPO`); the chart's one `llm.model` feeds both. With Strata only the requested name (Strata serves `strata.model` / `STRATA_MODEL`) |
| `CONTENT_GUARD_API_KEY` | key for the moderation call (an OpenAI-compatible Moderations endpoint; OpenAI's is free); unset = fail-open. Chart: `contentGuard.apiKey` |
| `CONTENT_GUARD_BASE_URL` | moderation API base [`https://api.openai.com/v1`]. Chart: `contentGuard.baseUrl` |
| `CONTENT_GUARD_MODEL` | moderation model; unset = the server's default. Chart: `contentGuard.model` |
| `CONTENT_GUARD_CACHE_TTL_SECONDS` | seconds a verdict stays cached [600; 0 = off]. Chart: `contentGuard.cacheTtlSeconds` |
| `CONTENT_GUARD_MAX_RETRIES` / `CONTENT_GUARD_RETRY_BACKOFF` | retries on 429/5xx [2] and base backoff seconds, doubled per retry [2]. Chart: `contentGuard.maxRetries` / `retryBackoff` |
| `CONTENT_GUARD_ENABLED` | `0` turns the guard off [on]. Chart: `contentGuard.enabled` |
| `CONTENT_GUARD_DEBUG` | `1` logs per-request detail [off]. Chart: `contentGuard.debug` |
| `WEB_FETCH_PART_CHARS` / `WEB_FETCH_MAX_CHARS` | characters per `fetch_url` part / most kept per page [10000 / 200000]. Chart: `webFetch.partChars` / `maxChars` |
| `WEB_FETCH_MAX_BYTES` / `WEB_FETCH_TIMEOUT` | most bytes downloaded per page / seconds to wait [5000000 / 15]. Chart: `webFetch.maxBytes` / `timeout` |
| `WEB_CACHE_TTL_SECONDS` / `WEB_CACHE_VIDEO_TTL_SECONDS` / `WEB_CACHE_FAILURE_TTL_SECONDS` | Redis cache life of a page / a YouTube transcript / a failure [21600 / 2592000 / 300]. Chart: `webFetch.*TtlSeconds` |
| `BROWSER_URL` | the browser service for thin pages; empty = none. Compose: `http://browser:8000`; chart: `browser.url`, else the in-cluster service when `browser.enabled` |
| `BROWSER_MIN_CHARS` | a plain fetch with less text goes to the browser [400]. Chart: `webFetch.browserMinChars` |
| `RESEARCH_BRIEF_ENABLED` | `0`: `web_search` returns the plain results, no pages read and no brief [on]. Chart: `research.enabled` |
| `RESEARCH_PAGES` / `RESEARCH_PAGE_CHARS` | results read in full [3, max 5] and characters of each given to the brief [6000]. Chart: `research.pages` / `pageChars` |
| `RESEARCH_FETCH_TIMEOUT` / `RESEARCH_TIMEOUT` | seconds for those pages [25] and for the brief [90]. Chart: `research.fetchTimeout` / `timeout` |
| `RESEARCH_MODEL` / `RESEARCH_LLM_HOST` / `RESEARCH_LLM_API_KEY` | the brief's connection; empty = the brain's, then `LLM_*` (the key only for the same host). Chart: `research.*` |
| `BROWSER_CONCURRENCY` / `BROWSER_QUEUE_SIZE` | browser service: pages rendered at once / renders waiting before a 503 [2 / 8]. Chart: `browser.concurrency` / `queueSize` |
| `BROWSER_TIMEOUT` / `BROWSER_SETTLE_SECONDS` | browser service: seconds per render / for scripts to settle [30 / 5]; core reads both to know how long to wait. Chart: `browser.timeout` / `settleSeconds` |
| `METRICS_PORT` | Prometheus `/metrics` port [9464]; empty/`0` = off. Chart: `metrics.enabled` / `metrics.port` add a Service and a ServiceMonitor (label `release: kube-prometheus-stack`), and turn on llama.cpp's or Strata's own `/metrics` with a second ServiceMonitor |
| `LOG_LEVEL` | root log level [`INFO`]; `DEBUG` also dumps raw agent run results |
| `MSG_HISTORY_LIMIT` | messages in a (refreshed) history window, the trigger included [5]. Chart: `history.limit` |
| `MSG_HISTORY_MODE` | `sliding` [default] or `anchored` (the window's start stays fixed, for prefix reuse). Chart: `history.mode` |
| `MSG_HISTORY_REFRESH_MESSAGES` | anchored mode: new messages that move the anchor [10]. Chart: `history.refreshMessages` |
| `MSG_HISTORY_RESERVE_TOKENS` | per-slot context kept free for the system prompt, tools and answer; older history is dropped past it [12000]. Chart: `history.reserveTokens` |
| `PERSONA_REASONING_EFFORT` | the persona's `reasoning_effort` [medium]. Chart: `persona.reasoningEffort` |
| `PERSONA_MAX_TURNS` | model turns per persona reply [4]: ask the brain, maybe again, answer. An overrun is still answered. Chart: `persona.maxTurns` |
| `PERSONA_CALL_TIMEOUT_SECONDS` | wall-clock seconds per persona model call, client retries included [600], applied after the lane wait; also the per-read timeout. A per-read timeout alone never trips on a server that pads its responses (OpenRouter). Chart: `persona.callTimeout` |
| `WHATS_NEW_ENABLED` | `0` stops the automatic What's New card; `/whats_new` still works [on]. Chart: `whatsNew.enabled` |
| `APP_VERSION` | the release tag, baked into the core image by `release.yaml`; unset = no announcement |
| `BLOCKED_USER_IDS` | comma-separated Discord user ids the bot ignores completely, in every server (none): their messages, interactions (dropped before discord.py, `blocklist.gate_interactions`) and speech get nothing (the voice sidecar is told to ignore them, and they do not keep the bot in a call), schedules/rules they last edited are suspended quietly, and their messages, files and poll votes are left out of what the bot reads, the message search tools included. An entry that is not an id exits at startup. Chart: `blockedUserIds`, a list of QUOTED ids (the render fails on a number, which YAML would round); the core pod has no config checksum, so a change needs a rollout restart |
| `SHOW_THINKING` | `1` (or `true`, `yes`, `on`) sends the model's reasoning as spoiler-hidden follow-ups; anything else is off [off]. Chart: `showThinking` |
| `DOUBLE_REPLY_CHANCE` | chance of offering two short messages from one generation [0.08; 0 = off]. Chart: `doubleReply.chance` |
| `DOUBLE_REPLY_COOLDOWN_REPLIES` | replies per channel needed after a pair [10]; in-process only. Chart: `doubleReply.cooldownReplies` |
| `AUTOMATIONS_ENABLED` | `0` stops schedules and rules and hides their commands and tools; entries are kept [on]. Chart: `automations.enabled` |
| `AUTOMATIONS_TIMEZONE` | default IANA timezone for new schedules [`Europe/London`]. Chart: `automations.timezone` |
| `SCHEDULE_MIN_INTERVAL_HOURS` | minimum hours between runs of a recurring schedule [4, min 1]; one-offs are exempt. Chart: `schedules.minIntervalHours` |
| `SCHEDULE_MAX_PER_GUILD` / `RULE_MAX_PER_GUILD` | active entries per server [1 / 4; 0 blocks new ones]. Chart: `schedules.maxPerGuild` / `rules.maxPerGuild` |
| `RULE_COOLDOWN_SECONDS` | seconds before the same rule can fire again [60]. Chart: `rules.cooldownSeconds` |
| `FOLLOWUP_MAX_PER_GUILD` | follow-ups waiting at once per server [3; 0 = off]. Chart: `followups.maxPerGuild` |
| `EVENTS_ENABLED` | `0` removes the event tools [on]; the bot's role needs Create Events. Chart: `events.enabled` |
| `QUEUE_WORKERS` | queue workers [2, min 1]. Chart: `queue.workers` |
| `QUEUE_MAX_SIZE` | messages waiting on the queue [10, min 1]. Chart: `queue.maxSize` |
| `CORE_ENV_FILE` | compose only: the env file handed to core [`.env`]. A second env file (`.env.v3`) sets it to its own name, since `--env-file` alone only changes compose's own values |
| `LLAMA_CTX_SIZE` / `LLAMA_PARALLEL` / `LLAMA_CACHE_RAM_MIB` | compose `llamacpp` only: total context over all slots [80000; keep 32000+ per slot], slots [1], host-RAM prompt cache in MiB [8192]. Chart: `llamacpp.contextPerSlot` (x `parallel`), `llamacpp.parallel`, `llamacpp.cacheRamMiB` |
| `LLAMA_CACHE_TYPE_K`, `LLAMA_CACHE_TYPE_V` | compose `llamacpp` only: KV cache type [`q4_0`]. Chart: `llamacpp.cacheTypeK` / `cacheTypeV` |
| `IMAGE_GEN_ENABLED` | `0` removes `generate_image` [on]. Chart: `diffusion.enabled`, which also removes the diffusion pod and PVC |
| `DIFFUSION_URL` | the diffusion service (core appends `/generate`) [`http://diffusion:8000`]; in-cluster service in the chart |
| `IMAGE_MODEL` | HF repo for the diffusion service [`stabilityai/sd-turbo`], downloaded on first boot |
| `IMAGE_STEPS` / `IMAGE_WIDTH` / `IMAGE_HEIGHT` | generation settings [4 steps, 512x512] |
| `IMAGE_GUIDANCE` | CFG scale; unset = the pipeline's own. Pinned on distilled models. Chart: `diffusion.guidance` |
| `IMAGE_NEGATIVE_PROMPT` | baseline negative prompt, behind the rewriter's; dropped on distilled models, unused by FLUX.2. Chart: `diffusion.negativePrompt` |
| `IMAGE_QUANTIZE` | `none` [default] / `nf4`: FLUX.2 [klein] in 4-bit, to fit an 8 GB card; ignored for SD/SDXL. Chart: `diffusion.quantize` |
| `IMAGE_LONG_PROMPT` | `0` truncates prompts at 77 CLIP tokens instead of chunk-encoding them [on]. Chart: `diffusion.longPrompt` |
| `IMAGE_OFFLOAD` | `model` [default] / `sequential` (lowest VRAM, slowest) / `none` |
| `IMAGE_QUEUE_SIZE` | image requests queued before a 503 [16] |
| `IMAGE_GEN_TIMEOUT` | seconds core waits on the diffusion service [300] |
| `IMAGE_PROMPT_REWRITE_ENABLED` | `0` sends image requests verbatim [on]. Chart: `diffusion.promptRewrite.enabled` |
| `IMAGE_PROMPT_MODEL` / `IMAGE_PROMPT_LLM_HOST` / `IMAGE_PROMPT_LLM_API_KEY` / `IMAGE_PROMPT_TIMEOUT` | the rewrite's connection; empty = the brain's, then `LLM_*` (the key only for the same host); timeout [60]. Chart: `diffusion.promptRewrite.*` |
| `IMAGE_REVIEW_ENABLED` | `0` posts generated images unchecked and removes workflow helpers' `view_image` [on]. Chart: `diffusion.review.enabled` |
| `IMAGE_REVIEW_RETRIES` | extra attempts when something asked for is missing [1, max 2; 0 = check only]. Chart: `diffusion.review.retries` |
| `IMAGE_REVIEW_MODEL` / `IMAGE_REVIEW_LLM_HOST` / `IMAGE_REVIEW_LLM_API_KEY` / `IMAGE_REVIEW_TIMEOUT` | the check's connection (a vision model), falling back like `IMAGE_PROMPT_*`. Chart: `diffusion.review.*` |
| `BRAIN_MAX_TURNS` | backstop on model turns per brain call [100]. Chart: `brain.maxTurns` |
| `BRAIN_TIMEOUT` | backstop on a brain call's seconds, lane waits included [1800]. Chart: `brain.timeout` |
| `BRAIN_REPEAT_LIMIT` | loop guard: the same call this many times in a row, eight calls that bring nothing new, or the same page or search this many times in one run, warns; a second time stops the call [3, min 2]. Chart: `brain.repeatLimit` |
| `BRAIN_ASK_TIMEOUT` | seconds `ask_user` waits for the requester's answer in the channel, cut to what the call has left [120]. Chart: `brain.askTimeout` |
| `SKILLS_ENABLED` | `0`/`false` turns skills off: no skill tools for the brain, no `/skills`, no index in its task; saved skills are kept (default: on). Chart: `skills.enabled` |
| `SKILLS_MAX_PER_GUILD` / `SKILLS_MAX_VERSIONS` | live skills per server (default 100; deleted ones do not count), and versions kept per skill (default 50; past it the oldest goes). Chart: `skills.maxPerGuild` / `maxVersions` |
| `SKILLS_MAX_BYTES` / `SKILLS_MAX_BODY_CHARS` / `SKILLS_MAX_FILES` | limits on one skill: all its text together (default 65536), its steps (8000 characters), files kept with it (10). Chart: `skills.maxBytes` / `maxBodyChars` / `maxFiles` |
| `SKILLS_INDEX_MAX` | skills named in the brain's task (default 20, best ranked first); the rest are found with `search_skills`. Chart: `skills.indexMax` |
| `SKILLS_REFLECTION_ENABLED` / `SKILLS_REFLECTION_MIN_TOOL_CALLS` | after a brain job with at least this many tool calls (default 6) that ended done or partial without saving a skill, one background call decides whether to save one (default: on). Chart: `skills.reflection.enabled` / `minToolCalls` |
| `SKILLS_CURATOR_ENABLED` / `SKILLS_CURATOR_INTERVAL_HOURS` / `SKILLS_CURATOR_MIN_SKILLS` | the tidy-up: on [default], hours between passes per server [24, min 1], and live skills a server needs for one [5, min 2]. A server with no change since its last pass gets no model call. Chart: `skills.curator.enabled` / `intervalHours` / `minSkills` |
| `SKILLS_RETIRE_DAYS` | a skill neither used nor changed for this many days may be retired by the tidy-up [60, min 1]; nothing else can be. Chart: `skills.curator.retireDays` |
| `BRAIN_MAX_CONCURRENT` / `BRAIN_QUEUE_WAIT` | brain calls at once (each on a queue worker starts a spare worker), and seconds a call waits for a slot before it is told the bot is busy [3 / 120]. Chart: `brain.maxConcurrent` / `queueWait` |
| `BRAIN_TRIM_KEEP_RECENT` | tool outputs kept whole in a long brain call; older ones are cut to their first and last 400 characters [6]. Chart: `brain.trimKeepRecent` |
| `WORKSPACE_IMAGE` | the workspace's container image, pulled at startup if missing [`python:3.14-slim`]. Chart: `brain.workspace.image` |
| `WORKSPACE_IDLE_SECONDS` | seconds after the last task before a workspace is saved and stopped [900]. Chart: `brain.workspace.idleSeconds` |
| `WORKSPACE_SNAPSHOT_INTERVAL_SECONDS` | seconds between saves of a running workspace that changed; 0 = only when it stops [1800]. Chart: `brain.workspace.snapshotIntervalSeconds` |
| `WORKSPACE_MAX_WARM` | workspaces running at once per core [4]; the least recently used idle one stops first. Chart: `brain.workspace.maxWarm` |
| `WORKSPACE_JOB_RETENTION_HOURS` | job folders older than this are deleted before each save [72]. Chart: `brain.workspace.jobRetentionHours` |
| `WORKSPACE_MEMORY_LIMIT` / `WORKSPACE_CPU_LIMIT` / `WORKSPACE_PIDS_LIMIT` | per container: memory (`4g`; swap capped the same), CPUs, processes [512; 0 = none]; empty = no cap. Outside Kubernetes accounting. Chart: `brain.workspace.memoryLimit` / `cpuLimit` / `pidsLimit` |
| `WORKSPACE_INSTANCE` | label on this bot's containers, so two bots on one daemon never remove each other's [`dcb-dev`]. The chart sets `<namespace>-<release name>` |
| `DASHBOARD_ENABLED` | `1` makes core load the managed settings (`settings_registry.py`) from Redis, where they then win over the env vars; each env value is copied in once as the starting value (runtime item 14). Core then also reports its state and answers the dashboard's commands. Unset = env vars only, exactly as before [off]. Chart: `dashboard.enabled`, which also installs the dashboard (runtime item 15); core needs a restart after the switch |
| `DASHBOARD_BASE_URL` | dashboard only, required: the address the browser uses for it (`https://bot-admin.example.com`): scheme, host and port only. The Discord redirect, the cookie and the `Origin` check all come from it, never from the request. Must be https unless it is a localhost address. Chart: `dashboard.baseUrl` |
| `DASHBOARD_ADMINS` | dashboard only, required: comma-separated Discord user ids that may sign in, checked on every request (none = it does not start). Chart: `dashboard.admins`, a list of QUOTED ids |
| `DASHBOARD_DISCORD_CLIENT_ID` / `DASHBOARD_DISCORD_CLIENT_SECRET` | dashboard only: the Discord application used for the login (best one made only for it, not the bot's); required unless the dev login is set. Chart: `dashboard.discord.clientId` (quoted) / `clientSecret`, or `dashboard.existingSecret` (key `DASHBOARD_DISCORD_CLIENT_SECRET`) |
| `DASHBOARD_SESSION_IDLE_MINUTES` / `DASHBOARD_SESSION_MAX_HOURS` | dashboard only: a session ends after this long unused [720] and at this age whatever happens [168]. Chart: `dashboard.session.idleMinutes` / `maxHours` |
| `DASHBOARD_TRUSTED_PROXIES` | dashboard only: networks (CIDRs, comma or space separated) whose `X-Forwarded-For` is believed: the ingress controller's pods (none: every visitor has the connection's address, and sign-in limits count everyone together). Chart: `dashboard.trustedProxies` |
| `DASHBOARD_DEV_LOGIN` | dashboard only, local testing and E2E, never in the chart: a Discord user id (one of `DASHBOARD_ADMINS`) that `/login` signs in with no Discord round trip. The dashboard does not start with it set unless the base URL is a localhost address, and the login also refuses any other `Host` |
| `WORKSPACE_PREWARM` | start a server's workspace when the bot is about to answer there [1; 0 = off]. Chart: `brain.workspace.prewarm` |
| `BRAIN_MODEL` | the brain's model; empty = `LLM_MODEL`. Chart: `brain.model` |
| `BRAIN_LLM_HOST` | the brain's server (core appends `/v1`), e.g. `https://openrouter.ai/api`; empty = `LLM_HOST`. Chart: `brain.llmHost` |
| `BRAIN_LLM_API_KEY` | the brain's key; empty = `LLM_API_KEY`, but only when the brain's host is `LLM_HOST` (else none; startup warns). Chart: `brain.apiKey` |
| `BRAIN_REASONING_EFFORT` | the brain's `reasoning_effort` [medium]. Chart: `brain.reasoningEffort` |
| `WORKFLOW_ENABLED` | `0`/`false` removes `/task` and `start_workflow` [on]. Chart: `workflows.enabled` |
| `WORKFLOW_ASK_TIMEOUT` | seconds a workflow step's question in the thread waits for the requester [300]. Chart: `workflows.askTimeout` |
| `WORKFLOW_PLAN_APPROVAL_SECONDS` | seconds a plan waits for Approve before it is cancelled [900]. Chart: `workflows.planApprovalSeconds` |
| `WORKFLOW_PLAN_REVISIONS` | changes a plan may get before it must be approved or cancelled [3]. Chart: `workflows.planRevisions` |
| `WORKFLOW_MAX_STEPS` | steps in one plan [8]. Chart: `workflows.maxSteps` |
| `WORKFLOW_TIMEOUT` / `WORKFLOW_MAX_TURNS` / `WORKFLOW_MAX_TOKENS` | backstops on one workflow: wall-clock seconds [3600], model turns [300] and tokens in and out [4000000; 0 = off] across all its agents; out of any stops it with what exists. Chart: `workflows.timeout` / `maxTurns` / `maxTokens` |
| `WORKFLOW_MAX_COST` | dollars one workflow may cost across all its agents, as the provider reports it [0.50; 0 = off]. OpenRouter reports it; llama.cpp does not, so there only the tokens count. Raise it for a pricier model. Chart: `workflows.maxCost` |
| `WORKFLOW_MAX_PER_GUILD` | workflows running at once per server [1]. Chart: `workflows.maxPerGuild` |
| `WORKFLOW_DEV_INJECT` | local testing and E2E only, never in the chart: `!workflow <request>` starts a workflow with its plan approved at once, since a webhook cannot use `/task` or press Approve |
| `SUBAGENT_MODEL` / `SUBAGENT_LLM_HOST` / `SUBAGENT_LLM_API_KEY` | a workflow helper's connection; empty = the brain's, then `LLM_*` (the key only for the same host). Chart: `subagents.model` / `llmHost` / `apiKey` |
| `SUBAGENT_REASONING_EFFORT` / `SUBAGENT_CALL_TIMEOUT_SECONDS` | a helper's; empty = the brain's. Chart: `subagents.reasoningEffort` / `callTimeout` |
| `SUBAGENT_MAX_TURNS` | backstop on one helper's model turns [100]. Chart: `subagents.maxTurns` |
| `SUBAGENT_MAX_OUTPUT_TOKENS` | output tokens, thinking included, one helper's model call may make [32000; 0 = off]. A call that uses them all before saying anything is not asked again (`laned_model.OutputCapped`) and stops the helper at a limit, with its last report. Chart: `subagents.maxOutputTokens` |
| `SUBAGENT_RESEARCHER_REASONING_EFFORT` | a research step's `reasoning_effort` [low]; other helpers use `SUBAGENT_REASONING_EFFORT`. Chart: `subagents.researcherReasoningEffort` |
| `SUBAGENT_MAX_CONCURRENT` | researchers running at once [2], cut to the slots a self-hosted server has beside chat's; an implementer always runs alone. Chart: `subagents.maxConcurrent` |
| `WORKSPACE_SNAPSHOT_TIMEOUT_SECONDS` | seconds for one workspace save, and for all of them at shutdown [120]. Chart: `brain.workspace.snapshotTimeout` |
| `BRAIN_CALL_TIMEOUT_SECONDS` | like `PERSONA_CALL_TIMEOUT_SECONDS`, for the brain [600]. Chart: `brain.callTimeout` |
| `WORKSPACE_SNAPSHOT_MAX_BYTES` | most bytes of one saved workspace [50MB]; over it the previous save is kept and the container is stopped, not removed. Chart: `brain.workspace.snapshotMaxBytes` |
| `WORKSPACE_INPUT_MAX_BYTES` | chat files copied into a task's `in/`, all together [25MB, at most 10 files]. Chart: `brain.workspace.inputMaxBytes` |
| `WORKSPACE_SNAPSHOT_TTL_SECONDS` | how long an unused server's saved workspace lasts [604800 = 7 days]. Chart: `brain.workspace.snapshotTtlSeconds` |
| `VOICE_ENABLED` | `1` turns voice calls on [off in code]. The chart sets it from `voice.enabled` [true], which also adds the sidecar container and the speech pod |
| `VOICE_BRIDGE_URL` | the voice sidecar's WebSocket [`ws://voice:8765`; chart: `ws://127.0.0.1:<voice.bridgePort>`]. The sidecar binds `VOICE_BRIDGE_HOST` / `VOICE_BRIDGE_PORT` |
| `VOICE_BRIDGE_TOKEN` | optional shared secret the sidecar requires of a bridge connection; for compose, where the bridge listens on the whole compose network. The chart binds it to localhost and leaves it unset |
| `SPEECH_URL` | the speech service, used by the sidecar and `/voice voice`'s autocomplete [`http://speech:8000`]; chart: the in-cluster service, or `voice.speechUrl` |
| `VOICE_IDLE_LEAVE_SECONDS` | seconds the bot stays after the last person leaves [30]. Chart: `voice.idleLeaveSeconds` |
| `VOICE_HISTORY_LIMIT` / `VOICE_HISTORY_REFRESH` | clips kept in a call's prompt, and how many more before rebasing [10 / 10]. Chart: `voice.historyLimit` / `voice.historyRefresh` |
| `VOICE_FOLLOWUP_SECONDS` | after the wake phrase alone, how long that speaker's next words count as the request [8]. Chart: `voice.followupSeconds` |
| `VOICE_THINKING` | `1` lets the model think before a spoken reply [off]. Chart: `voice.thinking` |
| `VOICE_DEFAULT_VOICE` | Kokoro voice for servers that have not picked one [`af_heart`]; read by core and the speech service. Chart: `voice.defaultVoice` |
| `VOICE_SILENCE_MS` | silence that ends an utterance, read by the sidecar [800]. Chart: `voice.silenceMs` |
| `VOICE_PREFILL_MIN_SECONDS` | minimum seconds between two prefills of a call's prompt [5]. Chart: `voice.prefillMinSeconds` |
| `VOICE_DEBUG` | `1` logs every transcript and spoken sentence (core) and the voice connection's debug output (sidecar) [off: it is everything said in a call] |
| `VOICE_DEV_INJECT` | local testing only, never in the chart: `!voice_join <channel id>` / `!voice_say <text>` drive a call from text |
| `STT_MODEL` / `STT_THREADS` / `STT_CONCURRENCY` | speech service: faster-whisper model [`small.en`, int8], CPU threads per transcription [4], transcriptions at once [2]. Chart: `voice.stt*` |
| `TTS_THREADS` / `TTS_CONCURRENCY` / `SPEECH_QUEUE_SIZE` | speech service: Kokoro threads per sentence [4], sentences at once [2], requests waiting per kind before a 503 [16]. Chart: `voice.tts*`, `voice.queueSize` |

## Releasing

- Every push to `main` runs `auto-tag.yaml`, which bumps the highest `vMAJOR.MINOR` tag by one minor and
  pushes it. That tag push starts `release.yaml` (tests -> six images -> chart -> GitHub release); its
  `workflow_dispatch` trigger is only for re-running a release against an existing tag. Dependabot's
  auto-merged PRs are releases like any other.
- **A new major version** is set by `.github/release-major` (one number; the rule is
  `.github/scripts/next_tag.sh`, pinned by `release_tag_tests.py`). One more than the latest tag's
  major: the next tag is `v<major>.0` (so merging `v3` released `v3.0`, not `v2.102`); equal, the
  minor is bumped as always; anything else (smaller, a jump of two, `08`, not a number, the file
  missing) fails the job
  rather than tag a typo. Never make a major tag by hand: it races the job, which skips only a HEAD
  that is already tagged. To start v4, the PR that releases it sets the file to `4`. The tag is worked
  out in a step with no token; only the step that creates it gets `TAG_PUSH_TOKEN`.
- The chart `.tgz` is published as a GitHub release asset (`dchatbot-vX.Y.tgz`) and as an OCI artifact
  at `oci://ghcr.io/dgowing95/charts/dchatbot` (tag = the git tag), which is what ArgoCD and
  `helm install oci://...` resolve. Both carry `appVersion` = the tag, which picks the `core-<tag>` /
  `diffusion-<tag>` image tags.
- **`TAG_PUSH_TOKEN` (the `release-tag` environment secret) creates the tag**, and it expires.
  `GITHUB_TOKEN` cannot: the "Restrict Tagging" ruleset lets only repo admins create tags, and a ref
  pushed with it fires no `push` event, so `release.yaml` would never start.
- To mint a replacement: your **account** settings (not the repo's) → Developer settings → Personal
  access tokens → Fine-grained tokens → Generate new token, scoped to `dgowing95/DiscordChatBot` only,
  with **Repository permissions → Contents: Read and write** (nothing else). Store it in the **repo's**
  settings → Environments → `release-tag` → Environment secrets, as `TAG_PUSH_TOKEN`. The environment
  is restricted to the protected `main` branch.
- How Auto Tag fails tells you what is wrong: secret unset = the `gh api` step fails authentication;
  expired or revoked = a 401; a ruleset rejection on `refs/tags/<version>` = the token works but its
  owner is not a bypass actor on the tag ruleset.

## Testing

- **Framework:** `pytest`, configured in `pyproject.toml` at the repo root (`python_files = *_tests.py`,
  plus `testpaths` and `pythonpath`).
- **Prereq:** a Python 3.14 venv (what CI, the release gate and the core image use) with `pip install -r core/requirements-dev.txt -r dashboard/requirements.txt` (one call: the dashboard's file takes the versions of what it shares with core from core's pins).
- **Run** from the repo root, no arguments and no `PYTHONPATH`: `pytest`. This is exactly what CI runs
  (`tests.yaml`, and again as `release.yaml`'s gate), so a new test file is picked up with no list to
  update. ~2500 tests, roughly 45 seconds. A new setting fails it until it has an env-table row, an
  `.env.example` line and a place in `settings_registry.py`.
- The voice sidecar has its own `node:test` suite: `cd voicesidecar && npm ci && npm test` (a separate
  CI job).
- **One import name:** tests import production modules as `classes.X`, as the app does (cwd `/app`).
  Never `core.classes.X`: that is a separate module object with its own globals, so a patch on one copy
  misses the other and import-time state (metrics, lock and in-flight registries) exists twice.
  `grep -rn "core\.classes\|core\.tests" core/` should stay empty. To borrow a helper from another test
  module, import it by its bare name (`from response_filter_tests import _reasoning_item`).
- **Never write to `os.environ` in a test**; use `monkeypatch`. A leaked `REDIS_HOST` once made the whole
  suite seem to hang on Redis connect timeouts.
- Stub Redis with fixtures and `unittest.mock`. Anything worth unit-testing goes in a pure module.
- A test that needs stored settings calls `runtime_settings.load({...}, {guild_id: {...}})` itself and
  sets the server with `runtime_settings.use_guild`; `conftest.py` clears both around every test, and
  gives each test its own workspace manager. `workspace_docker_tests.py` runs the workspace manager
  against a real Docker daemon and is skipped unless `WORKSPACE_TEST_DOCKER=1`.
- Test the SDK boundary against the **real `Runner`** with `agents.testing.ScriptedModel`
  (`brain_tests.py`, `workflows_tests.py`, `max_turns_wrap_up_tests.py`) rather than mocking
  `Runner`, so an SDK upgrade that changes the boundary fails a test.
- Where the tests for the concurrency model live: `message_queue_tests.py` (also `main.py`'s
  `on_message` / `process_messages`; importing `main.py` starts nothing), `task_registry_tests.py`,
  `message_handler_tests.py` (scoped locks, image downloads) and `metrics_tests.py`. History:
  `history_policy_tests.py` and `message_history_tests.py`, whose `FakeChannel` mirrors discord.py's
  `history()` (`after=` keeps the OLDEST `limit` messages). A passing history test shows the message list
  is stable, not that llama.cpp reuses its cache; check `llamacpp:prompt_tokens_cached_total` for that.
  Answer cleaning and reasoning: `response_filter_tests.py`; the image cache: `attachment_cache_tests.py`.

### Manual/live testing via a Discord webhook

The bot can be driven end to end against a running deployment by POSTing through a Discord webhook:

```bash
curl -sS -X POST "$TEST_WEBHOOK_URL" \
  -H "Content-Type: application/json" \
  -d '{"content": "<@BOT_USER_ID> your test message here"}'
```

- The content needs a real `<@id>` mention of the bot's user ID (a plain `@botname` does nothing).
- `TEST_WEBHOOK_URL` (`.env`, local dev only) is not read by the app; it is there so it need not be
  found again each session. **Never** commit a webhook URL, and never point one at a production channel:
  a webhook post is indistinguishable from real user traffic.
- A webhook author is not a member, so `schedule_followup` refuses it.
- Watch it: `docker compose logs core -f`, or `kubectl -n <namespace> logs
  deployment/<release>-core-deployment -f`. Compose bind-mounts `./core`, so `docker compose restart
  core` picks up code edits.
- Voice without anyone speaking: `VOICE_ENABLED=1 VOICE_DEV_INJECT=1` (and `docker compose up -d speech
  voice core`), then POST `!voice_join <voice channel id>` and `!voice_say hey <name>, ...`;
  `VOICE_DEBUG=1` logs what is heard and said.

### End-to-end CI (and Dependabot auto-merge)

`.github/workflows/e2e.yaml` runs on every PR touching `core/`, `dashboard/`, `speechservice/`,
`voicesidecar/`, `diffusionservice/` or `e2e/`. It starts the PR's bot from source (`e2e/start_stack.sh`)
against a real LLM and its own CPU image service, and talks to it through a webhook in a private test
server (`e2e/run_checks.py`). Core runs with the dashboard ON (stored settings), as
production does, for every check but the last few; the stack runs the dashboard too (dev login), and
one check saves a setting through it and waits for core to load it. At the end
`e2e/restart_core.sh` starts core again with the dashboard OFF, which is how a bot runs unless the
chart switches it on, for its start, its commands and one chat reply. So tools, workflows, pictures
and voice are never run end to end with the dashboard off: that path has the unit tests. It checks
structure (a reply arrived, a fact is in Redis, a PNG was attached), never wording. `e2e/README.md` lists every check; a failure shows in the step summary and the logs are
in the `e2e-logs` artifact.

- **Runner**: `ubuntu-latest`, a VM thrown away after each job, so a PR's unreviewed dependencies never
  run on a machine that is kept. The LLM is a hosted API (named in `e2e.yaml`), not prod's model. The
  image service runs on CPU with a tiny model and the vision check off, so the CUDA/nf4 paths are never
  covered and `diffusionservice/` PRs are never auto-merged.
- **Secrets** `E2E_DISCORD_TOKEN`, `E2E_WEBHOOK_URL` and `E2E_VOICE_CHANNEL_ID` belong to a bot and
  server made only for testing. `OPENCODE_API_KEY` is NOT test-only: it is `review.yml`'s key too, by the
  owner's choice. Each run sends its own `x-opencode-session` through `LLM_EXTRA_HEADERS`. Every secret
  goes in **both** the Actions and the Dependabot secrets (a Dependabot run sees only the latter).
- **Security rules** (the repo is public and the job runs a PR's new dependencies before review):
  - Keep "Require approval for all external contributors" on (Settings → Actions). A fork edits its own
    copy of the workflow, so `runs-on:` and `if:` are not a boundary.
  - Stay on GitHub-hosted runners; the job has sudo and Docker, which is fine only because the VM is
    thrown away. Everything the job can read, the PR's code can read.
  - **The workspace runs on the runner's own Docker** (`e2e/start_stack.sh`: the default socket,
    `WORKSPACE_INSTANCE=e2e`), so the brain's code really runs there, inside the thrown-away VM. Never
    point E2E at a kept machine's Docker: a PR's code would run code on it. If the OpenCode key is ever
    misused, rotate it in both secret stores and consider a key used only here.
  - Never switch to `pull_request_target` to reach secrets.
  - One run at a time across the repo (the `concurrency` group): two bots on one token would both
    answer. A cancelled `e2e` blocks its PR until it is re-run.
- **Required checks**: both `e2e` and `e2e-changes` in "Protect main". `e2e` alone is not enough: if
  `e2e-changes` fails, `e2e` is skipped, and a skipped job counts as passing.
- **Auto-merge** (`dependabot-auto-merge.yaml`) approves a Dependabot PR and sets it to merge once the
  required checks pass. It is an **allowlist**: patch/minor, ecosystem pip or docker, directory `/core`,
  `/speechservice` or `/voicesidecar`, and ungrouped or the `core-minor` group. Everything else waits for
  a person (majors, `github_actions`, npm, `/diffusionservice`, `/dashboard`, `/`, and the `openai` / `huggingface` /
  `speech` / `voice` groups). A new ecosystem, directory or group stays manual until added there. Only
  Dependabot's own pushes are approved. When `fetch-metadata` reports no update type (single-package
  PRs), it is read from the title, plain numeric versions only, else the PR stays manual.
  - It uses `AUTOMERGE_TOKEN`, a fine-grained PAT of the code owner (Contents + Pull requests write) in
    the Dependabot secrets: "Protect main" needs a code-owner approval, and only a user token's merge
    fires the push that releases. It expires: mint it like `TAG_PUSH_TOKEN`, adding **Pull requests:
    Read and write**. If it is missing, the job leaves the PR for a person.
  - **That token can also create release tags** (its owner is an admin and a tag-ruleset bypass actor),
    which is why that job runs no third-party action and no repository code, and why bumped actions are
    never auto-merged. Auto-merge still waits for the required checks for an admin's token.
  - Merging is deploying: every merge is a release, and prod follows releases.
- **Rebase train** (`dependabot-rebase-train.yaml`): "Protect main" merges only up-to-date PRs and
  Dependabot rebases only on conflicts, so after each push to main (and every 3 hours) it posts
  `@dependabot rebase` on the oldest auto-merge PR that is behind, skipping one already nudged since its
  last commit. It never uses `gh pr update-branch`, which would void the PAT owner's approval.
- `review.yml` skips Dependabot's PRs: E2E is their check, and an open review thread would hold up
  auto-merge.

## Conventions & gotchas

- Docker is a hard requirement (runtime item 7); there is no fallback without it.
- `thread_inbox.py`: keep every mutating function free of `await`; that is what makes
  `claim_run` / `deliver` / `finalize` atomic on the one event loop. `claim_run` records the
  claiming task as the owner, so a workflow claims its thread from inside its own task.
- The free OpenAI Moderations endpoint rate-limits hard (429): `content_guard.py` retries with backoff,
  caches verdicts and fails open.
- llama.cpp has no pull API: the `llamacpp` container downloads `LLM_MODEL` on boot into its cache
  volume, so a model change needs `docker compose up -d` (not `restart`, which does not re-read `.env`)
  or `helm upgrade`. At startup `main.py` checks the model is listed on `/v1/models` (fail-soft).
- The chart's LLM volume is still named `*-pvc-ollama` / `ollama-pv-claim` on purpose, so the downloaded
  model survives upgrades. **Do not rename it.** It is rendered whatever `llm.engine` is.
- Strata (`templates/strata.yaml`) needs three things llama.cpp does not: unlimited locked memory (the
  pod gets `SYS_RESOURCE` and starts under `prlimit`, `strata.raiseLimits`); an API key (the render fails
  without `strata.apiKey` / `existingSecret`); and a clean start (the wrapper deletes its saved `docker`
  preset first). Its `/data` must be on an SSD. Kubernetes turns `$$` into `$` in `args`, so the wrapper
  avoids `$$`.
- One switch, `diffusion.enabled` (→ `IMAGE_GEN_ENABLED`), gates the diffusion pod, its PVC and the
  `generate_image` tool. The first start downloads the model (readiness allows ~15 minutes); changing
  `IMAGE_MODEL` needs a pod restart.
- Never commit `.env`; copy `.env.example` and fill it in locally.
