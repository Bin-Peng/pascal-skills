#!/bin/bash
# Stop the pilot stack now.
#
# launchd mode: bootout the two jobs (the installed plists stay in
# ~/Library/LaunchAgents, so ./start.sh can bring them back). Legacy mode:
# kill only the processes listening on 19345/19346, as before.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENTS="$HOME/Library/LaunchAgents"
UID_NUM="$(id -u)"
OLLAMA_LABEL="local.openviking.pilot.ollama"
SERVER_LABEL="local.openviking.pilot.server"
OV_PORT=19345
OLLAMA_PORT=19346

port_pid() { lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | head -1 || true; }
job_loaded() { launchctl print "gui/$UID_NUM/$1" >/dev/null 2>&1; }

stop_pid() {
  local pid="$1" name="$2"
  [ -n "$pid" ] || return 0
  kill "$pid" 2>/dev/null || true
  for _ in $(seq 1 30); do
    kill -0 "$pid" 2>/dev/null || { echo "$name: stopped"; return 0; }
    sleep 0.5
  done
  kill -9 "$pid" 2>/dev/null || true
  echo "$name: force-stopped (pid $pid)"
}

if job_loaded "$SERVER_LABEL"; then
  launchctl bootout "gui/$UID_NUM/$SERVER_LABEL" 2>/dev/null || true
  echo "openviking: launchd job booted out"
fi
if job_loaded "$OLLAMA_LABEL"; then
  launchctl bootout "gui/$UID_NUM/$OLLAMA_LABEL" 2>/dev/null || true
  echo "ollama: launchd job booted out"
fi

# bootout is asynchronous; wait for the jobs to leave the domain so a
# following ./start.sh does not race a half-removed job.
for _ in $(seq 1 70); do
  if ! job_loaded "$SERVER_LABEL" && ! job_loaded "$OLLAMA_LABEL"; then
    break
  fi
  sleep 0.5
done

# Clear any legacy listener still holding the ports.
stop_pid "$(port_pid "$OV_PORT")" "openviking (127.0.0.1:${OV_PORT})"
stop_pid "$(port_pid "$OLLAMA_PORT")" "ollama (127.0.0.1:${OLLAMA_PORT})"

rm -f "$ROOT/run/openviking.pid" "$ROOT/run/ollama.pid"
for p in "$OV_PORT" "$OLLAMA_PORT"; do
  if lsof -nP -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "WARN: port $p still has a listener" >&2
  fi
done
if [ -f "$AGENTS/${OLLAMA_LABEL}.plist" ] || [ -f "$AGENTS/${SERVER_LABEL}.plist" ]; then
  echo "Stopped. Plists remain installed; run ./start.sh to start again."
else
  echo "Stopped. launchd plists are not installed; ./start.sh will use legacy mode."
fi
