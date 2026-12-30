#!/usr/bin/env bash
# Restarts core with the dashboard on (DASHBOARD_ENABLED=1), for the one check
# that needs it. Every check before it ran with the dashboard off, which is how
# a bot runs unless the chart switches the dashboard on. Called by
# run_checks.py; uses what start_stack.sh left in .e2e/ and e2e/logs/.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$ROOT/.e2e"
LOGS="$ROOT/e2e/logs"

pid=""
if [ -f "$LOGS/pids" ]; then
  pid=$(awk '$1 == "core" { pid = $2 } END { print pid }' "$LOGS/pids")
fi
if [ -z "$pid" ] || [ ! -f "$WORK/core-env" ]; then
  echo "core was not started by start_stack.sh" >&2; exit 1
fi

# Two bots on one token would both answer, so the first must be gone before
# the second starts. Core saves its workspaces on the way out (up to
# WORKSPACE_SNAPSHOT_TIMEOUT_SECONDS), so this can take a while.
kill -TERM -- "-$pid" 2> /dev/null || kill -TERM "$pid" 2> /dev/null || true
deadline=$((SECONDS + 180))
while kill -0 "$pid" 2> /dev/null; do
  if [ $SECONDS -ge $deadline ]; then
    echo "core did not stop in 180 s; killing it" >&2
    kill -KILL -- "-$pid" 2> /dev/null || kill -KILL "$pid" 2> /dev/null || true
    sleep 2
    break
  fi
  sleep 1
done

# run_checks.py reads the log from this line on.
printf '\n=== core restarted with the dashboard on ===\n' >> "$LOGS/core.log"
(
  # The environment start_stack.sh gave core, credentials included, and
  # nothing else (env -i): a setting v3 removed that the caller still has
  # exported was taken out there, and would stop core here.
  # shellcheck disable=SC2016
  exec env -i "$BASH" -c '. "$1" && export DASHBOARD_ENABLED=1 && cd "$2" && exec setsid "$3" -W ignore -u main.py' \
    restart_core "$WORK/core-env" "$ROOT/core" "$WORK/core/bin/python" >> "$LOGS/core.log" 2>&1
) &
echo "core $!" >> "$LOGS/pids"
echo "core restarted with the dashboard on"
