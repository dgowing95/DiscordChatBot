# Workflows (big jobs)

Some jobs are too big to finish inside one reply: a report built from many sources, or a small
program with several files. The bot runs those as a **workflow** in a thread of its own. It plans the
job, you approve the plan, and it works through the steps while the channel carries on as normal.

## Starting one

- **Just ask.** When a request has many parts, the bot hands it to a workflow by itself and tells you
  where the thread is.
- **`/task <request>`** starts one straight away. Put every detail in the request.

One workflow runs per server at a time. If one is already running, the bot says where it is.
While the bot is in a voice call in the server, `/task` says so and starts nothing; a workflow already
running carries on in its thread.

## Before the plan

The bot tells you a plan is coming, so you know to look in the thread. For most jobs it follows
within a minute. Before writing it the bot may:

- **Look at how the job is laid out.** It sends up to two quick scouts to see what sources or data
  exist and what shape they are in, so each step's brief is exact. They do not do the work: asked for
  populations, a scout finds the table and its columns, and a step collects the figures later. The
  thread says when this happens.
- **Ask you what changes the plan.** Up to three questions, one at a time, each with buttons, an
  **Answer…** box and **You decide**. Writing in the thread answers too. With no answer in 5 minutes
  it stops asking, decides for itself and says so in the plan.

Anything else you write in the thread meanwhile goes into the plan.

## The plan

The bot posts its plan in the thread and pings you: the goal, what you will get, and the steps. Only
the person who asked can answer it:

| | What it does |
|---|---|
| **Approve** | Starts the work |
| **Edit**, or just write in the thread | Say what to change. The bot writes a new plan (up to 3 times) |
| **Cancel** | Stops it before anything runs |

With no answer in 15 minutes the plan is cancelled: nothing runs that nobody approved. Schedules,
rules and follow-ups cannot start a workflow, since nobody is there to approve its plan; they do what
one brain call can.

## While it works

- Each step is done by a helper. Research steps that do not depend on each other run side by side,
  two at a time. Once approved, the plan's card shows a line per step: its state (▫️ waiting,
  ⏳ running, ✅ done) and what it is doing or found. Click a step to open it and see everything it did.
  The full log is attached there when the job ends. Files and pictures a step makes are posted in the
  thread.
- Write in the thread to steer it. Your message gets 📨 and goes to the steps it is about: "make the
  graph green" reaches the step making the graph, not the one writing the report. A helper already
  working sees it the next time it thinks (in a long command, when that ends). The bot answers it
  before the next step, changing the remaining steps if you ask. Anyone in the server can write there,
  but only the person who asked can change the steps or reach the helpers.
- If a helper needs to know something, it asks you in the thread, the same way as before the plan.
- A helper near the end of its turns or time is told to wrap up, and one that is stopped still hands
  on what it found, so the next steps can use it. Tokens and cost work the same way: one step can use
  only its share, so the steps after it, the check and the final report always have some left.
- Say just **stop** in the thread, or press **Cancel** on the plan, to stop it. Files made so far
  are kept.

## The check

When the steps are done, a helper that did not do the work compares the result with what you asked
for: it opens the files, counts what can be counted and tries a few links. If something is wrong, the
step that can fix it runs once more, then every step that was built on it, and the work is checked
again. If it is still wrong, the job ends as partly done and says what the check found.

What the researchers found is also checked before a later step builds on it, so a wrong figure is
fixed before it goes into a file. A researcher that got something wrong runs once more straight away.

It looks at charts and pictures too, through the same model that checks the bot's generated images.
With `IMAGE_REVIEW_ENABLED=0`, or a model that cannot see, it says "picture not viewed", and a pass
then only covers the file and the data behind it.

## When it ends

The thread gets a closing message (done, partly done, failed or cancelled), the files are posted in
the channel you asked in, and the bot replies to you there.

Ask about the result in the thread afterwards ("make the chart bigger") and the bot works on the
same files.

A restart of the bot stops a running workflow; its thread says so. Ask again to start over.

## For server owners

| Setting | Default | What it does |
|---|---|---|
| `WORKFLOW_ENABLED` | on | Off removes `/task`, and the bot never starts a workflow |
| `WORKFLOW_PLAN_APPROVAL_SECONDS` | 900 | How long the plan waits for an answer before it is cancelled |
| `WORKFLOW_TIMEOUT` / `WORKFLOW_MAX_TURNS` | 1 h / 300 | Caps one workflow (the biggest job tried took 62 min) |
| `WORKFLOW_MAX_TOKENS` | 4000000 (0 = off) | Caps the tokens one workflow uses, in and out, across all its helpers. The steps stop 600000 short of it (a fifth of a smaller cap), which is kept for the check and the final report |
| `WORKFLOW_MAX_COST` | 0.50 (0 = off) | Caps what one workflow costs in dollars, as the LLM provider reports it (OpenRouter does; a self-hosted llama.cpp does not, so only the token cap applies there). A fifth is kept for the check and the final report. Raise it for a pricier model |
| `WORKFLOW_ASK_TIMEOUT` | 300 | How long a question waits for an answer, in seconds |
| `WORKFLOW_MAX_PER_GUILD` | 1 | Workflows running at once in one server |
| `SUBAGENT_MAX_OUTPUT_TOKENS` | 32000 (0 = off) | Caps what one helper's model call may write, thinking included. A call that uses it all stops that step, which still hands on what it found |
| `SUBAGENT_RESEARCHER_REASONING_EFFORT` | low | How hard research steps think (low / medium / high). Other steps use `SUBAGENT_REASONING_EFFORT` |
| `SUBAGENT_MAX_CONCURRENT` | 2 | Research steps at once, cut to the LLM slots beside chat's |
| `SUBAGENT_MODEL` / `SUBAGENT_LLM_HOST` / `SUBAGENT_LLM_API_KEY` | the brain's | The helpers' model |

Workflows are the heaviest load the bot has. On a server with one LLM slot, chat still comes first.
