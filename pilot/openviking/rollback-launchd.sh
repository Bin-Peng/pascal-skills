#!/bin/bash
# Disable launchd supervision and return the pilot to manual mode.
#
# Removes only the two local.openviking.pilot.* jobs and their LaunchAgents
# copies. Config, data, models, logs and the existing SSH tunnel are untouched.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUPPORT="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
AGENTS="$HOME/Library/LaunchAgents"
UID_NUM="$(id -u)"
LABELS=(local.openviking.pilot.server local.openviking.pilot.ollama)

for label in "${LABELS[@]}"; do
  launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
  rm -f "$AGENTS/${label}.plist"
  echo "$label: removed"
done

# bootout is asynchronous; wait for both jobs to leave the domain.
for _ in $(seq 1 70); do
  alive=0
  for label in "${LABELS[@]}"; do
    if launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1; then
      alive=1
    fi
  done
  if [ "$alive" -eq 0 ]; then
    break
  fi
  sleep 0.5
done

rm -f "$ROOT/run/openviking.pid" "$ROOT/run/ollama.pid" "$SUPPORT/run/openviking.pid" "$SUPPORT/run/ollama.pid"

# bootout is asynchronous: give the jobs up to ExitTimeOut (30s) to release
# their ports before reporting. Do not kill unknown listeners here.
for _ in $(seq 1 70); do
  if [ -z "$(lsof -nP -iTCP:19345 -sTCP:LISTEN -t 2>/dev/null | head -1)" ] \
     && [ -z "$(lsof -nP -iTCP:19346 -sTCP:LISTEN -t 2>/dev/null | head -1)" ]; then
    break
  fi
  sleep 0.5
done

for p in 19345 19346; do
  pid="$(lsof -nP -iTCP:"$p" -sTCP:LISTEN -t 2>/dev/null | head -1 || true)"
  if [ -n "$pid" ]; then
    echo "WARN: 127.0.0.1:$p still has listener pid $pid" >&2
  fi
done

echo
echo "launchd supervision disabled; data/config/models/logs were not changed."
echo "Manual fallback: ./start.sh  (uses the legacy nohup path)"
echo "Manual stop:     ./stop.sh"
