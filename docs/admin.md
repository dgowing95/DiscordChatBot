# The admin dashboard

A web page for the bot's operators: the bot's limits and feature switches, the block list, and what
the bot is doing, behind a Discord login. It is its own small service (`dashboard/`), installed by
the chart when `dashboard.enabled` is true. With it off, nothing about the bot changes.

This guide is for whoever runs the bot. It covers signing in and every page: the Overview, the
running work, the servers with all their tabs, the global settings, the blocked users, the feature
requests, the schedules, the audit log and the usage.

## What it can and cannot reach

- The dashboard talks to **Redis** and to **Discord's login**. Nothing else.
- It has **no bot token, no Docker socket and no LLM keys**. It never talks to Discord as the bot:
  when it needs something from the bot (a user's name, say), it leaves a request in Redis and the
  bot answers it.
- Settings that guard the host stay in the chart and cannot be changed from the dashboard:
  credentials, hosts and models, the workspace's image and limits, the Redis address.
- **Whoever can sign in can change how the bot behaves** in every server: its limits, its feature
  switches and who it ignores. Give access to people you would give the chart to.

## Before you switch it on

You need four things.

1. **A Discord application for the login.** In the Discord developer portal, create a new
   application (best a separate one made only for this, not the bot's own: a client secret can do
   more than a login, and this keeps the bot's out of the dashboard). Under OAuth2, copy the
   **client id** and the **client secret**, and add the redirect
   `https://<your address>/auth/callback`.
2. **An address** people will open, with HTTPS (say `https://bot-admin.example.com`), and something
   that brings that address to the dashboard's Service: an Ingress (the chart can make one), or
   your own proxy. The chart installs no ingress controller and no certificates.
3. **The Discord user ids of the operators.** In Discord, turn on Developer Mode, right-click a
   user, Copy User ID.
4. **A password for Redis.** The chart will not install the dashboard without one (see "Redis"
   below for why). Any long random string: `openssl rand -hex 24`.

## Switching it on

```yaml
dashboard:
  enabled: true
  baseUrl: https://bot-admin.example.com      # exactly what the browser shows, no path
  admins: ["123456789012345678"]              # quoted, or YAML rounds them
  discord:
    clientId: "234567890123456789"            # quoted too
    clientSecret: "..."                       # or existingSecret, below
  ingress:
    enabled: true
    className: nginx
    hosts:
      - host: bot-admin.example.com
        paths: [{path: /, pathType: Prefix}]
    tls:
      - secretName: bot-admin-tls
        hosts: [bot-admin.example.com]
  trustedProxies: "10.42.3.17/32"             # every proxy in front of it; see "Behind a proxy"

redis:
  password: "..."                             # required with the dashboard; see "Redis" below
```

Then:

1. `helm upgrade` (or let your GitOps tool sync).
2. **Check that Redis and core restarted.** Adding the password changes both pods, so they
   restart by themselves, and the bot is away for a minute. Nothing stored is lost: the password
   does not touch the data. With `redis.existingSecret`, make the Secret **before** this step: the
   old Redis stops first, and the new one waits until the Secret exists. If the dashboard says the bot is not reporting, restart core:
   `kubectl rollout restart deploy/<release>-core-deployment -n <namespace>`.
   (A later change of the password alone restarts nothing: restart Redis, core and the dashboard
   together then.)
3. Open the address and sign in with Discord.

The chart refuses to render when something is missing or unsafe (no address, an address that is not
HTTPS, no operators, an id that is not quoted, no client secret, no Redis password), and says which.

To keep the client secret out of your values, make a Secret yourself with the key
`DASHBOARD_DISCORD_CLIENT_SECRET` and name it in `dashboard.existingSecret`.

### What happens to the chart's settings

On its first start with the dashboard on, the bot copies the chart's value of every managed setting
into Redis. From then on **the stored value is what the bot uses**, and the chart's value is only
where a setting started.

- **Changing a managed setting in the chart no longer changes the bot.** This includes
  `blockedUserIds`: add someone there and they are not blocked until you apply it. The dashboard
  shows "chart changed" on the setting and on the Overview, and the **Chart changes** panel lets
  you choose, for each one or for all: **Apply** (take the chart's value) or **Keep mine**.
- **Use chart value** on a setting copies the chart's current value in, once.
- A setting a later release adds is copied in at the bot's next start, like the first time.

`values.yaml` marks every setting the dashboard manages. Everything else is changed in the chart,
as before.

### Switching it off again

Set `dashboard.enabled: false`, upgrade, and restart core. The bot reads the chart's values again,
exactly as before the dashboard. The stored values stay in Redis and are used again if you switch
it back on.

## Signing in and out

- **Sign in with Discord.** The dashboard asks Discord only who you are. If your id is in
  `dashboard.admins` you are in; anyone else sees a plain page saying the account has no access,
  and the attempt is recorded.
- A session ends after 12 hours without use, and after 7 days whatever happens
  (`dashboard.session.idleMinutes` / `maxHours`). **Sign out** ends it at once.
- **Removing someone** from `dashboard.admins` (and upgrading) ends their access at their next
  click. There is nothing else to revoke.

## The pages

### Overview

Whether the bot is running and what version, how many servers it is in, what is waiting on its
queue, and how busy the brain and the LLM server are. Below that, what needs your attention:

| Warning | What to do |
|---|---|
| Settings saved but waiting for a restart | Restart core when it suits you |
| The chart's value changed | Open Global settings and choose Apply or Keep mine |
| A stored value is not valid | Fix it on Global settings, or on the server's Settings tab for a server's own value; until then the bot uses the value below it (the global one, the chart's or the default) |
| Feature requests are waiting | Answer them on Requests |
| The content guard is off | Turn it back on unless you meant it: searches, links and pictures are unchecked |
| Redis has no password | Set `redis.password` (see "Redis" below) |
| The bot is not reporting | Changes are still saved, and apply when it is back |

**Running now** says how many brain calls and workflows are running and how long the longest has
been going, with a link to Running work.

**Upcoming schedules** lists the next five runs, without those that wait because schedules are
switched off (see "Schedules").

The last few changes made in the dashboard are listed at the bottom, with a link to the Audit log.

### Running work

Every brain call (the bot doing a job for a reply) and workflow (a big job in its own thread)
running now, in every server, the longest running first. The list refreshes every 5 seconds. It
shows the 200 longest-running and says how many more there are.

Each one shows:

- The server and the channel (the channel's id, not its name yet).
- Who asked: their id, or their name if the bot looked it up in the last day. **automatic** means
  nobody is named.
- What kind it is (chat, automatic, voice call or workflow) and its state.
- The request, shortened.
- How long it has been running, and its turns and tokens so far.
- For a brain call, a line on what it is doing now, when there is one.

**The request is not always a person's words.** For a brain call it is what the bot asked its
brain to do, written by the model. For a workflow it is the brain's text, or what someone typed
after `/task`. The line on what it is doing is written by a model too, or comes from a search.

**Cancel** stops one of them. Press **Cancel**, then **Yes, stop it**.

| What it is doing | What Cancel does |
|---|---|
| A brain call that is still waiting for a free slot or the workspace, or reading files from the chat | Ends it at once. Nothing was done |
| A brain call that is working, or waiting for an answer in Discord | Stops it. What it made so far is posted, and its question is closed |
| A brain call that is posting its files | Nothing: it is left to finish |
| A brain call that handed its job to a workflow | Nothing: cancel the workflow's own row |
| A workflow | Stops it, whether it is planning, waiting or working. The files it made are kept |

**What the server sees.** It is told that an admin stopped it, never who.

- For a brain call the bot still replies, and is told to say an admin stopped it. If the
  "Working on it" card was up, it turns into **Stopped** with "An admin stopped it."
- For a workflow the plan in the thread reads **Cancelled**, a last card says "It was stopped:
  an admin stopped it." with what was found so far, its files are copied to the channel that
  asked, and the bot replies there.

After a press the page says what happened, and for which server:

| Message | What it means, and what to do |
|---|---|
| Stopped | It is being stopped. The row goes once it has tidied up |
| It is already posting its files, so it was left to finish | Nothing to do: it ends by itself |
| It had already finished | Nothing to do |
| It had already handed the job to a workflow, which was not stopped | Cancel the workflow's row if you want the job stopped |
| The bot did not answer | This press will not take effect later. Look at the list and check that core is running; if the row is still there, press again |
| The bot could not stop it | Look at core's log, then press again |
| The bot is not reporting, so nothing was sent | See "The bot is not reporting" below |
| The answer could not be read, so it may have been stopped | Look at the list: if the row is still there after a few seconds, press again |

### Servers

Every server the bot is in, with its member count, how many settings it has of its own
(overrides) and how much work is running there now (a link to Running work). A server marked
**left** still has something stored, but the bot no longer reports it. Open a server for its tabs.

**Settings** lists the settings a server can have its own value of.

- A setting **uses global** until you give the server its own value with **Override**. After
  that, **Save** changes it and **Use global** removes it.
- A feature can be on for one server while it is off globally, or off for one server while it is
  on globally.
- A feature the chart did not install (voice calls, pictures) shows as Off and cannot be changed.
- A feature switch applies in the bot within seconds (voice: from the next call). Its slash
  commands can take about a minute to appear or go in Discord.
- A server with schedules and rules switched off keeps them (see "Schedules" for what waits).

**Personality and chat** holds what the server's own slash commands change. Nothing is posted in
Discord when you save. An empty box goes back to the bot's default.

| Field | Allowed | A change applies |
|---|---|---|
| Personality | up to 6000 characters | to the next reply |
| Temperature | 0 to 2 | to the next reply |
| Reply chance | a whole number from 0 to 50 (percent) | to the next message |
| Voice | a voice, or a blend of up to four; only the shape is checked, not that the voice exists | to the next voice call, or when someone uses a `/voice` command during one |
| Speaking speed | 0.5 to 2 | the same as Voice |
| Wake phrase | what `/voice wake_word` accepts (a short phrase of plain words); empty means "hey" and the bot's name | the same as Voice |
| Live progress | on or off | to the next task |

If someone else changed a field while you had the page open, your save is refused. For a server
the bot has left, no chat values are shown and none can be saved.

### A server's Schedules and rules

A server's **Schedules and rules** tab lists its schedules, follow-ups and rules: state, when they
run, the next run, the last result, who created them and who last edited them. Threads show as
their id.

- You can **pause**, **resume** and **delete**. You cannot change what an entry does or when: an
  automatic run acts as the member who last edited it, so that stays in Discord.
- Your change does not make you the editor. The tab notes that it was changed from the dashboard,
  by whom and when. Discord is told nothing.
- **Resume** works as `/schedule resume` does: a repeating schedule takes its next time from now,
  so a missed run is not made up, and a one-off whose time has passed cannot be resumed. It is
  checked against the server's minimum interval. The count limits apply to new entries only: a
  paused one already counts.
- A **suspended** entry says why. If the member who last edited it left, or lost access to the
  channel, resuming from here does not help: it is suspended again at its next run.
- A run that had already started may still finish after a pause or a delete.

### A server's Workflows

The server's big jobs: those **running** now, and the newest 50 **recent** ones. Each shows its
title, state, who asked, when it started, how many of its steps have run, its turns, tokens and
cost (when the provider reports one). Steps and cost are as of the last finished step.

Only workflows from the time the dashboard was switched on are in the recent list, and one is kept
for 30 days. **Not running** means it never said how it ended, and it is not running now.

**Cancel** on a running one does the same as on Running work (above), with the same messages.

### A server's Workspace

The workspace is where the bot runs code and keeps files for the server. The tab shows whether it
is running, how many calls are using it, when it was last saved, and how big the save is against
the limit (`brain.workspace.snapshotMaxBytes`). A workspace left running from before a restart
reads as **Stopped**, with a line saying its container is kept.

**Reset the workspace** deletes every file in it, including what was kept in `shared/`. **It cannot
be brought back.** Type the server's name exactly (its id if no name is known), then press
**Yes, delete every file**. It does what `/workspace reset` does, but posts nothing in Discord.

| Message | What it means, and what to do |
|---|---|
| The workspace was reset | Done. The next task starts empty |
| The workspace is in use, so it resets as soon as it is free | Nothing to do. The tab says **Reset waiting** |
| The reset has started and is still running | Nothing to do. It finishes by itself |
| The bot is not in this server | Nothing was reset |
| That is not what was asked for | The name or id was mistyped. Nothing was reset |
| The server's name changed since the page was drawn | Check the new name and type it |
| The bot is still starting | Nothing was reset. Press again in a moment |
| The bot did not answer, so it may have been reset | The reset may have run, or still be running. Look at the tab and check that core is running before pressing again |
| The bot could not reset it | Look at core's log, then press again |
| The bot is not reporting, so nothing was sent | See "The bot is not reporting" below |
| The answer could not be read, so it may have been reset | Look at the tab before pressing again |

### A server's Skills

The **Skills** tab lists how the bot has solved recurring jobs there, with how often each was
used and worked, and how many versions it has. Deleted ones are listed too. Open one for its steps,
its files and its history; a version number shows that version's text.

- **Delete** stops the bot using a skill. It can be **restored**. A restore is refused when the
  server is at its limit of skills.
- **Revert to this** saves an old version again as the newest.
- The daily tidy-up leaves a skill you restored or reverted alone for a while, as it does after
  someone uses `/skills`.
- In Discord, `/skills history` shows a revert as made "by an admin", never by whom.
- **Export** downloads one skill, or all of the server's, as the zip `/skills export` gives. One
  download holds at most about 20 MB of stored skills (history included); above that, export
  them one at a time.
- If someone changed the skill while you had the page open, nothing is done and the page says so.

### A server's Memories

The **Memories** tab lists the people with saved memories there and how many each has, never
what they say. Memories are personal.

- Opening a person's memories is **recorded in the audit log** every time, before they are shown.
  If it cannot be recorded, they are not shown.
- **Delete** removes one memory. **Delete all** removes all of that person's, only if they are
  still what the page showed. Neither can be undone.

Neither the Skills nor the Memories tab posts anything in Discord. For a server the bot is not in, both show nothing.

### Global settings

Every setting the dashboard manages, in groups, with its plain name, the variable's name, and where
its current value comes from (set here and by whom, from the chart, or the bot's default).

- **Save** changes one setting. A value outside its allowed range is refused with the reason.
- A row shows the value the bot is running with, even when that is a chart value the dashboard
  could not store itself (the row says so).
- Each setting says **when a change applies**: at once, to work started after it, to the next voice
  call, or after a restart of core.
- If someone else changed the same setting while you had the page open, your save is refused and
  the page shows their value: nothing is overwritten silently.
- **Use chart value** copies the chart's current value in. It does not make the setting follow
  the chart afterwards.
- The **chart changes** panel appears when the chart's value moved for settings you had set here.
- **Export** downloads the stored values as JSON. **Import** reads such a file, shows what would
  change and what it refuses, and changes nothing until you confirm. It applies only what the
  preview showed: if someone changed a setting in between, that one is left alone and you are
  told.
- Anything that would **unblock** someone as a side effect (an import, or applying a changed
  chart list) names who, and asks first.
- A feature with its own pods (voice calls, pictures) can only be switched on here if the chart
  installed it.
- Turning the **content guard** off asks you to confirm, and the Overview warns for as long as it
  is off.

### Blocked users

The users the bot ignores completely, in every server, without ever telling them. Add one by
Discord user id, with a note saying why; remove one with the button on its row. A change applies
within seconds, and no restart is needed. Names are looked up by the bot and may take a moment to
appear.

A block list that was edited by hand in Redis into something that is not a list of ids is never
applied: the bot keeps the list it had. The page shows what is stored and offers no changes until
it is fixed, by hand or by importing a settings file on the Global settings page.

### Requests

In Discord, `/features` shows which features are on in a server. A member with Manage Server can
press **Request** for one that is off for the whole bot. The open requests are listed here, oldest
first, and the Overview says how many are waiting.

- **Approve** switches the feature on for that server.
- **Refuse** closes the request. The server cannot ask for that feature again for 7 days.
- The server is not told either way. `/features` shows the answer the next time someone looks.
- A request for a feature the server already has shows as **already on**. **Close as approved**
  closes it and changes no setting.
- A feature that is on globally but switched off for a server cannot be requested.

Switching big jobs off for a server also stops a plan that is waiting there from being approved.
It can still be cancelled.

### Schedules

**Schedules** lists the next runs in every server, the soonest first, up to 100 and then how many
more there are. Times are in each schedule's own timezone. **Waiting** means schedules are switched
off for that server or for the whole bot: a schedule that comes due then waits, and runs once when
they are switched back on. A schedule also waits while the bot is in a voice call in its server,
which this page does not show. Rules have no set time, so they are only on each server's page.

### Audit log

Everything in the record of changes (see below), newest first: who, what, when, from which address,
in which server, and under **Details** the old and new value. Fifty to a page.

- **Filter** by who (part of a name, or a whole user id), action (`settings` covers every
  `settings.` action), server and dates (UTC).
- One page looks at no more than a thousand entries. When a filter has few matches, the page says
  so and offers **Look further back**, which goes on from there.
- **Refused sign-ins** are in a list of their own at the bottom. The filters do not apply to them.
- Nothing on the page can change or clear the log.

### Usage

What the bot did per server and per day, over the last 7, 30 or 90 days: the servers first, then
all of them together day by day. A server's name opens its own days. It is never shown in Discord.

| Column | Counts |
|---|---|
| Messages | Messages the bot took on to answer: mentions and chance replies |
| Replies | Answers sent: to messages, in voice calls, by schedules and rules, and after workflows |
| Brain calls | Calls of the brain, refused and failed ones included |
| Workflows | Workflows started |
| Images | Pictures made (a retry of the same picture is not counted again) |
| Tokens in / out | Every model call, as the model server reported it |
| Reported cost | Dollars, as the provider reported them. "not reported" where none did (llama.cpp never does) |

- **Days are UTC.** Counts are kept for 90 days.
- **Only while the dashboard is on.** Nothing is counted before that, or after it is switched off.
- The bot writes the counts every few seconds. A crash loses the last few seconds; a Redis outage
  loses nothing unless it is very long.
- Voice replies are streamed, and the bot only asks OpenAI's own API for the token count of a
  stream. With another model server their tokens are counted only if it sends them unasked.
- **No server** holds work no server could be told for.
- Bots that share one Redis also share these counts.
- A page shows fewer servers on a longer range (5 at a time for 90 days).

## The record of changes

Every change made in the dashboard is recorded with who made it, when, and the old and new value:
in Redis (the newest ten thousand or so) and as a line in the dashboard pod's log, so your log
collector has it too:

```
kubectl logs deploy/<release>-dashboard-deployment -n <namespace> | grep audit
```

Refused sign-ins are kept in a short list of their own, so a flood of them cannot push real changes
out.

Every press of **Cancel** on Running work is in the record, as `brain.cancel` or
`workflow.cancel`: who pressed it, when, the run's id, server, kind, channel and user, and what it
came to (`stopped`, `posting`, `finished`, `workflow`, `no answer`, `failed`, `not sent` or
`unknown`). The request's text is not recorded.

A press of **Cancel** on a server's Workflows tab is recorded the same way. Every reset of a
workspace is in the record as `workspace.reset`: who, when, the server and what it came to (`now`,
`later`, `started`, `unknown server`, `starting`, `no answer`, `failed`, `not sent` or `unknown`).

Every look at a person's memories (`memories.read`), every memory deleted (`memories.delete`,
`memories.delete_all`) and every skill deleted, restored or reverted (`skills.delete`,
`skills.restore`, `skills.revert`) is in the record too, without any of the text.

A server's own settings, its personality and chat values and the answers to feature requests are
in the record too. Of a long personality only the first 200 characters of the old and new text
are kept.

## Redis

Redis is where the settings live, so **whoever can write to Redis can change them** without
signing in to anything.

- **A password is required with the dashboard on** (`redis.password`, or `redis.existingSecret`
  with the key `REDIS_PASSWORD`), and worth setting even without it: the same Redis holds the
  bot's memories, skills and schedules. Core and the dashboard both use it. After changing it,
  restart Redis, core and the dashboard together. `redis.allowNoPassword: true` installs the
  dashboard on an open Redis anyway; the Overview then warns for as long as it is open.
- With the dashboard on, the chart adds a NetworkPolicy that lets only core and the dashboard reach
  the Redis pod (`redis.networkPolicy.enabled`). It does nothing unless your cluster's network
  plugin enforces NetworkPolicy. Anything else you had pointing at this Redis (another release, a
  backup job) is cut off until you list it in `redis.networkPolicy.extraFrom`.
- **The brain's workspaces can reach Redis.** They are not pods: they are containers on the node's
  own Docker network. Checked on a real cluster (2026-12-30, with no NetworkPolicy on Redis): a
  container started the way a workspace is could open a connection to Redis, both at its Service
  address and at the pod's own. So a Discord user who talks the brain into running a command can
  reach an open Redis. A pod NetworkPolicy does not reliably stop this either: on many network
  plugins a Docker container's traffic looks like the node's own and is let through.
  **The password is what closes it**: a workspace never has it. Set one before you rely on the
  dashboard's login to protect the settings.
- With a password, `redis-cli` needs it too (`REDISCLI_AUTH=... redis-cli`).

## Behind a proxy

- `dashboard.trustedProxies` lists the addresses whose `X-Forwarded-For` the dashboard believes.
  **List every proxy between the visitor and the dashboard**: the ingress controller's pods, and
  a CDN's address ranges if one is in front. Use the narrowest ranges that cover them.
  - With none listed, every visitor looks like the proxy, and the sign-in limits count everyone
    together.
  - With a CDN in front and only the ingress listed, everyone coming through one CDN edge shares
    one small limit, and a few dozen requests from a stranger keep you from signing in.
  - With a range wider than the proxies themselves (a whole pod network, say), a visitor may be
    able to choose the address the dashboard sees, which dodges the limits and puts a false
    address in the record of changes.
- `dashboard.networkPolicy.ingressFrom` says which pods may reach the dashboard. Empty means any
  pod in the cluster. An ingress controller on the node's network, or a NodePort or LoadBalancer
  Service, needs an `ipBlock` entry there.
- A Redis outside the chart needs an entry in `dashboard.networkPolicy.extraEgress`.
- The dashboard only works at the root of its address (`https://bot-admin.example.com/`), not
  under a path.

## Running it locally

`docker compose up -d redis dashboard` starts it on <http://localhost:8010>, published on this
machine only. Locally there is no Discord login: `DASHBOARD_DEV_LOGIN` signs you in as the id it
names. The dashboard refuses to start with that set unless its address is a localhost one, and it
is never in the chart.

For the bot to use what you save there, give core `DASHBOARD_ENABLED=1` in your env file and
restart it.

## When something is wrong

| What you see | Why, and what to do |
|---|---|
| The pod does not start | Its log's last line says which setting is missing or refused |
| "This account has no access" | Your Discord id is not in `dashboard.admins` (quoted?) |
| Discord says the redirect is invalid | Add `<baseUrl>/auth/callback` to the login application, exactly |
| Signed out straight after signing in | The address in the browser is not `dashboard.baseUrl`, or it is not HTTPS |
| "The bot is not reporting" | Core is down, was not restarted after the switch, or cannot reach Redis |
| Running work says its list is out of date, and has no Cancel | The bot is not reporting, so nothing can be cancelled from here. See the row above |
| A job does not stop: "already posting its files" | It is left to finish, so that its files arrive. It ends by itself |
| Saved, but the bot did not change | Look at when the setting applies; a restart one waits for core's next start |
| Core exits at startup after a change made with `redis-cli` | A settings key must stay a hash: `HSET`, never `SET`. Delete the key you made and restart core |
| One server has lost its own settings, and core's log says it is ignoring a key | That server's key is not a hash. The bot keeps the server's own values it last loaded until it restarts, then the server has none. Delete the key and set them again |
| A slash command is still listed after you switched its feature off | Discord has not caught up yet. Using it answers that it is switched off |
| `/voice` is still listed with voice calls off | It stays while the chart has voice, so a running call can be left. Only `/voice leave` works |
| Everything was reset to the chart's values | Redis lost its data. The dashboard refuses to save into an emptied store: restart core, which copies the chart's values in again |
