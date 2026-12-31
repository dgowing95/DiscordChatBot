#!/usr/bin/env bash
# Starts the bot and the services it needs from the checked-out source, for
# e2e/run_checks.py. Each runs in the background, logging to e2e/logs/, and
# e2e/stop_stack.sh stops them. Linux only (the CI runner).
#
# Started here: Redis (empty, local, with a password made for the run), the
# speech service, the voice sidecar, the admin dashboard, core itself and, with
# E2E_LOCAL_DIFFUSION=1 (what CI always uses), the PR's image service on the
# CPU with a tiny model. The LLM is the real one at
# E2E_LLM_HOST; an image service of your own can be given as
# E2E_DIFFUSION_URL instead of the local one.
#
# Required: E2E_DISCORD_TOKEN, E2E_LLM_HOST, E2E_MODEL, and E2E_DIFFUSION_URL
# unless E2E_LOCAL_DIFFUSION=1.
# Optional: CORE_PYTHON / SPEECH_PYTHON / DIFFUSION_PYTHON / DASHBOARD_PYTHON
# (interpreters for each service's venv; default python3), E2E_CACHE (model + package caches),
# E2E_TINY_IMAGE_MODEL, E2E_LLM_API_KEY (for an LLM that checks a key, such
# as a hosted API or Strata; empty = core's placeholder),
# E2E_LLM_EXTRA_HEADERS (core's LLM_EXTRA_HEADERS: name=value,... sent with
# every LLM request; OpenCode Go needs a session id).
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
LOGS="$ROOT/e2e/logs"
WORK="$ROOT/.e2e"
CACHE="${E2E_CACHE:-$HOME/.cache/e2e}"
# Fresh venvs every run: a reused one would keep packages from an earlier
# run, so a dependency a PR forgets to add (or removes) would go unnoticed.
rm -rf "$WORK"
mkdir -p "$LOGS" "$WORK" "$CACHE/hf"
: > "$LOGS/pids"

for var in E2E_DISCORD_TOKEN E2E_LLM_HOST E2E_MODEL; do
  if [ -z "${!var:-}" ]; then echo "$var is not set" >&2; exit 1; fi
done
if [ "${E2E_LOCAL_DIFFUSION:-0}" != 1 ] && [ -z "${E2E_DIFFUSION_URL:-}" ]; then
  echo "E2E_DIFFUSION_URL is not set (or set E2E_LOCAL_DIFFUSION=1)" >&2; exit 1
fi
# The test bot's credentials go to core only. Kept in an unexported variable,
# so nothing else started here (the other services, pip, npm) inherits them.
DISCORD_TOKEN_VALUE="$E2E_DISCORD_TOKEN"
LLM_API_KEY_VALUE="${E2E_LLM_API_KEY:-}"
unset E2E_DISCORD_TOKEN E2E_WEBHOOK_URL E2E_VOICE_CHANNEL_ID E2E_LLM_API_KEY
# Redis has a password, so that core's and the dashboard's REDIS_PASSWORD are
# exercised. A new one each run, given to those two only; run_checks.py and
# stop_stack.sh read it from the file. Never printed.
unset REDIS_PASSWORD
REDIS_PASSWORD_VALUE=$(openssl rand -hex 16)
(umask 077; printf '%s' "$REDIS_PASSWORD_VALUE" > "$WORK/redis-password")

# start NAME DIR COMMAND...: run in the background, log to logs/NAME.log.
start() {
  local name=$1 dir=$2; shift 2
  (cd "$dir" && exec setsid "$@" > "$LOGS/$name.log" 2>&1) &
  echo "$name $!" >> "$LOGS/pids"
}

# wait_http NAME URL SECONDS: until URL answers 200 (models download on the
# first run, so the timeouts are long).
wait_http() {
  local name=$1 url=$2 deadline=$((SECONDS + $3))
  until curl -fsS -o /dev/null "$url"; do
    if [ $SECONDS -ge $deadline ]; then
      echo "$name did not become healthy at $url" >&2
      tail -n 50 "$LOGS/$name.log" >&2 || true
      exit 1
    fi
    sleep 3
  done
  echo "$name is up"
}

venv() {  # venv NAME PYTHON REQUIREMENTS...
  local dir="$WORK/$1" python=$2; shift 2
  "$python" -m venv "$dir"
  "$dir/bin/pip" install --quiet --upgrade pip
  "$dir/bin/pip" install --quiet "$@"
}

# -- Redis: empty for every run, on loopback only
if ! command -v redis-server > /dev/null; then
  sudo apt-get update -qq && sudo apt-get install -y -qq redis-server > /dev/null
  # The package starts a service of its own on 6379, with no password.
  sudo systemctl stop redis-server 2> /dev/null || true
fi
redis-server --port 6379 --bind 127.0.0.1 --save "" --appendonly no \
  --requirepass "$REDIS_PASSWORD_VALUE" --daemonize yes --logfile "$LOGS/redis.log"
# A server already on the port would keep ours from starting, and the run
# would use that one: check the one answering is ours.
deadline=$((SECONDS + 30))
until REDISCLI_AUTH="$REDIS_PASSWORD_VALUE" redis-cli -h 127.0.0.1 ping 2>&1 | grep -qx PONG \
  && redis-cli -h 127.0.0.1 ping 2>&1 | grep -q NOAUTH; do
  if [ $SECONDS -ge $deadline ]; then
    echo "Redis with this run's password is not answering on 127.0.0.1:6379" >&2
    tail -n 20 "$LOGS/redis.log" >&2 || true
    exit 1
  fi
  sleep 1
done

# -- Speech service (speech-to-text and text-to-speech, CPU)
venv speech "${SPEECH_PYTHON:-python3}" -r "$ROOT/speechservice/requirements.txt"
HF_HOME="$CACHE/hf" start speech "$ROOT/speechservice" \
  "$WORK/speech/bin/python" -m uvicorn main:app --host 127.0.0.1 --port 8002

# -- Voice sidecar (Discord voice I/O)
BRIDGE_TOKEN=$(head -c 24 /dev/urandom | base64 | tr -d '/+=')
(cd "$ROOT/voicesidecar" && npm ci --omit=dev --ignore-scripts --no-audit --no-fund --silent)
VOICE_BRIDGE_HOST=127.0.0.1 VOICE_BRIDGE_PORT=8765 VOICE_BRIDGE_TOKEN="$BRIDGE_TOKEN" \
  SPEECH_URL=http://127.0.0.1:8002 VOICE_DEBUG=1 \
  start voice "$ROOT/voicesidecar" node src/index.js

# -- Image service: the PR's own copy on the CPU, only when it changed
DIFFUSION_URL="${E2E_DIFFUSION_URL:-}"
if [ "${E2E_LOCAL_DIFFUSION:-0}" = 1 ]; then
  # Same torch release as the image (its Dockerfile), CPU build.
  torch=$(grep -oE 'torch==[0-9][0-9.]*' "$ROOT/diffusionservice/Dockerfile" | head -n 1)
  venv diffusion "${DIFFUSION_PYTHON:-python3}" "$torch" --index-url https://download.pytorch.org/whl/cpu
  "$WORK/diffusion/bin/pip" install --quiet -r "$ROOT/diffusionservice/requirements.txt"
  HF_HOME="$CACHE/hf" IMAGE_MODEL="${E2E_TINY_IMAGE_MODEL:-hf-internal-testing/tiny-stable-diffusion-xl-pipe}" \
    IMAGE_STEPS=2 IMAGE_WIDTH=128 IMAGE_HEIGHT=128 \
    start diffusion "$ROOT/diffusionservice" \
    "$WORK/diffusion/bin/python" -m uvicorn main:app --host 127.0.0.1 --port 8001
  DIFFUSION_URL=http://127.0.0.1:8001
fi

# -- Admin dashboard: run from the repository root, with core/ on the path for
# `classes.X`. It signs in with the dev login (a made-up id; localhost only), so
# no secret is needed. Same Redis and instance label as core.
venv dashboard "${DASHBOARD_PYTHON:-python3}" -r "$ROOT/dashboard/requirements.txt" \
  -c "$ROOT/core/requirements.txt"
(
  export REDIS_PASSWORD="$REDIS_PASSWORD_VALUE"
  export REDIS_HOST=127.0.0.1 WORKSPACE_INSTANCE=e2e PYTHONPATH="$ROOT:$ROOT/core"
  export DASHBOARD_BASE_URL=http://127.0.0.1:8010
  export DASHBOARD_ADMINS=123456789012345678 DASHBOARD_DEV_LOGIN=123456789012345678
  start dashboard "$ROOT" "$WORK/dashboard/bin/python" -m uvicorn dashboard.app:app \
    --host 127.0.0.1 --port 8010 --no-proxy-headers
)
wait_http dashboard http://127.0.0.1:8010/healthz 60

# -- Core: the bot itself, with the PR's code and dependencies
venv core "${CORE_PYTHON:-python3}" -r "$ROOT/core/requirements.txt"
wait_http speech http://127.0.0.1:8002/health 900
if [ "${E2E_LOCAL_DIFFUSION:-0}" = 1 ]; then
  wait_http diffusion http://127.0.0.1:8001/health 900
fi
(
  # A subshell, so only core gets these settings, under core's own names.
  # Nobody is in the voice channel during a test, so the idle leave must
  # outlast the whole voice case.
  export DISCORD_TOKEN="$DISCORD_TOKEN_VALUE"
  export REDIS_HOST=127.0.0.1 REDIS_PASSWORD="$REDIS_PASSWORD_VALUE"
  # The checks run with the dashboard on, as production does, so with stored
  # settings: core copies the values below into Redis when it starts.
  # restart_core.sh starts it again with the dashboard off for the last checks.
  export DASHBOARD_ENABLED=1
  # A crash in native code (glibc's "double free") prints every thread's
  # Python stack to core.log instead of dying with one line.
  export PYTHONFAULTHANDLER=1
  # Settings v3 renamed or removed make core refuse to start
  # (classes/settings_check.py), so none may leak in from the runner's
  # environment. The list comes from core itself, so it never drifts.
  # (An assignment, so set -e stops here if the list cannot be read, rather
  # than a `for` over an empty list skipping the unsets.)
  removed=$("$WORK/core/bin/python" -I -c "import sys; sys.path.insert(0, sys.argv[1]); from classes.settings_check import REMOVED; print(' '.join(REMOVED))" "$ROOT/core")
  for name in $removed; do unset "$name"; done
  export LLM_HOST="$E2E_LLM_HOST" LLM_MODEL="$E2E_MODEL" DIFFUSION_URL="$DIFFUSION_URL"
  # Always set, so a LLM_API_KEY in the caller's environment never reaches
  # the E2E server; empty means core's placeholder.
  export LLM_API_KEY="$LLM_API_KEY_VALUE"
  export LLM_EXTRA_HEADERS="${E2E_LLM_EXTRA_HEADERS:-}"
  # A tiny model draws noise, so the vision check would rightly say the
  # picture is missing everything, and the model would then call the tool
  # again. Off on this path only; core PRs test it against the real service.
  if [ "${E2E_LOCAL_DIFFUSION:-0}" = 1 ]; then export IMAGE_REVIEW_ENABLED=0; fi
  # The workspace runs on the runner's own Docker (default socket; core
  # pulls WORKSPACE_IMAGE at startup), labelled apart from anything else there.
  export WORKSPACE_INSTANCE=e2e CONTENT_GUARD_ENABLED=0 WHATS_NEW_ENABLED=0
  export DOUBLE_REPLY_CHANCE=0 PERSONA_REASONING_EFFORT=low METRICS_PORT=9464 LOG_LEVEL=INFO
  # No check answers the brain's questions (ask_user), so one it asks anyway
  # only delays that check; kept short. (15 s is the least ask_user waits.)
  export BRAIN_ASK_TIMEOUT=20
  # A workflow may not outlast the job. Nobody answers a step's question in
  # its thread, so that stays short.
  export WORKFLOW_TIMEOUT=900 WORKFLOW_ASK_TIMEOUT=20
  # A webhook cannot use /task or press the plan's Approve, and the brain's
  # own hand-off is the model's choice, so the workflow check starts one with
  # `!workflow`, whose plan is approved at once.
  export WORKFLOW_DEV_INJECT=1
  export VOICE_ENABLED=1 VOICE_DEV_INJECT=1 VOICE_DEBUG=1 VOICE_IDLE_LEAVE_SECONDS=1800
  export VOICE_BRIDGE_URL=ws://127.0.0.1:8765 VOICE_BRIDGE_TOKEN="$BRIDGE_TOKEN"
  export SPEECH_URL=http://127.0.0.1:8002
  # For restart_core.sh: this environment, credentials included, so only its
  # owner may read it. stop_stack.sh deletes it.
  (umask 077; export -p > "$WORK/core-env")
  start core "$ROOT/core" "$WORK/core/bin/python" -W ignore -u main.py
)
echo "Stack started; logs in $LOGS"
