#!/usr/bin/env bash
# Restarts core with the dashboard on (DASHBOARD_ENABLED=1), for the one check
# that needs it. Every check before it ran with the dashboard off, which is how
# a bot runs unless the chart switches the dashboard on. Called by
# run_checks.py; uses what start_stack.sh left in .e2e/ and e2e/logs/.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$ROOT/.e2e"
LOGS="$ROOT/e2e/logs"

pid=$(awk '$1 == "core" { pid = $2 } END { print pid }' "$LOGS/pids")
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
  # The environment start_stack.sh gave core, credentials included.
  set +u
  . "$WORK/core-env"
  set -u
  export DASHBOARD_ENABLED=1
  cd "$ROOT/core" && exec setsid "$WORK/core/bin/python" -W ignore -u main.py >> "$LOGS/core.log" 2>&1
) &
echo "core $!" >> "$LOGS/pids"
echo "core restarted with the dashboard on"
