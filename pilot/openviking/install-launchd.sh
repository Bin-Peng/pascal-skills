#!/bin/bash
# Install or upgrade the user-level launchd jobs for the pilot stack.
#
# Canonical plists live in ./launchd/; this script copies them into
# ~/Library/LaunchAgents, reloads the two jobs, and waits for health/ready.
# It touches only local.openviking.pilot.* labels and ports 19345/19346.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_HOME="${OPENVIKING_SOURCE_HOME:-$HOME/src/openviking-pilot}"
DATA_DIR="${OPENVIKING_DATA_DIR:-$SOURCE_HOME/data}"
SUPPORT="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
AGENTS="$HOME/Library/LaunchAgents"
UID_NUM="$(id -u)"
OLLAMA_LABEL="local.openviking.pilot.ollama"
SERVER_LABEL="local.openviking.pilot.server"
OLLAMA_PLIST="$ROOT/launchd/${OLLAMA_LABEL}.plist"
SERVER_PLIST="$ROOT/launchd/${SERVER_LABEL}.plist"
OV_PORT=19345
OLLAMA_PORT=19346

mkdir -p "$AGENTS" "$SOURCE_HOME/logs" "$SOURCE_HOME/run" "$SUPPORT"/{config,launchd,logs,run}
chmod 0755 "$ROOT/launchd/openviking-run.sh" "$SUPPORT/launchd/openviking-run.sh"

render_plist() {
  sed \
    -e "s|__HOME__|$HOME|g" \
    -e "s|__SUPPORT__|$SUPPORT|g" \
    -e "s|__SOURCE_HOME__|$SOURCE_HOME|g" \
    -e "s|__DATA_DIR__|$DATA_DIR|g" \
    "$1"
}

RENDER_DIR="$(mktemp -d)"
RENDERED_OLLAMA="$RENDER_DIR/${OLLAMA_LABEL}.plist"
RENDERED_SERVER="$RENDER_DIR/${SERVER_LABEL}.plist"
cleanup_render_dir() {
  rm -f "$RENDERED_OLLAMA" "$RENDERED_SERVER"
  rmdir "$RENDER_DIR" 2>/dev/null || true
}
trap cleanup_render_dir EXIT
render_plist "$OLLAMA_PLIST" > "$RENDERED_OLLAMA"
render_plist "$SERVER_PLIST" > "$RENDERED_SERVER"
plutil -lint "$RENDERED_OLLAMA" "$RENDERED_SERVER" >/dev/null
chmod 0644 "$RENDERED_OLLAMA" "$RENDERED_SERVER"

port_pid() { lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | head -1 || true; }
job_loaded() { launchctl print "gui/$UID_NUM/$1" >/dev/null 2>&1; }

# Refuse to install over an unmanaged listener: launchd would loop on bind
# errors and the old process would keep serving stale state.
for pair in "$OLLAMA_PORT:$OLLAMA_LABEL" "$OV_PORT:$SERVER_LABEL"; do
  port="${pair%%:*}"
  label="${pair#*:}"
  pid="$(port_pid "$port")"
  if [ -n "$pid" ] && ! job_loaded "$label"; then
    echo "ERROR: 127.0.0.1:$port is held by pid $pid outside launchd." >&2
    echo "       Stop the legacy pilot first (./stop.sh), then rerun this script." >&2
    exit 1
  fi
done

install -m 0644 "$RENDERED_OLLAMA" "$AGENTS/${OLLAMA_LABEL}.plist"
install -m 0644 "$RENDERED_SERVER" "$AGENTS/${SERVER_LABEL}.plist"

# Reload both jobs so the plists on disk are exactly what launchd runs.
launchctl bootout "gui/$UID_NUM/$OLLAMA_LABEL" 2>/dev/null || true
launchctl bootout "gui/$UID_NUM/$SERVER_LABEL" 2>/dev/null || true
for _ in $(seq 1 70); do
  if ! job_loaded "$OLLAMA_LABEL" && ! job_loaded "$SERVER_LABEL"; then
    break
  fi
  sleep 0.5
done
for _ in $(seq 1 30); do
  if [ -z "$(port_pid "$OLLAMA_PORT")" ] && [ -z "$(port_pid "$OV_PORT")" ]; then
    break
  fi
  sleep 0.5
done
if [ -n "$(port_pid "$OLLAMA_PORT")" ] || [ -n "$(port_pid "$OV_PORT")" ]; then
  echo "ERROR: pilot ports did not become free after bootout." >&2
  exit 1
fi

launchctl enable "gui/$UID_NUM/$OLLAMA_LABEL" 2>/dev/null || true
launchctl enable "gui/$UID_NUM/$SERVER_LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$UID_NUM" "$AGENTS/${OLLAMA_LABEL}.plist"
launchctl bootstrap "gui/$UID_NUM" "$AGENTS/${SERVER_LABEL}.plist"

wait_for() {
  local url="$1" name="$2" tries="$3"
  for _ in $(seq 1 "$tries"); do
    if curl -sf --max-time 3 "$url" >/dev/null; then
      echo "$name: up"
      return 0
    fi
    sleep 1
  done
  echo "ERROR: $name did not become ready at $url" >&2
  return 1
}

wait_for "http://127.0.0.1:${OLLAMA_PORT}/api/version" "ollama" 60 || exit 1
wait_for "http://127.0.0.1:${OV_PORT}/health" "openviking /health" 90 || exit 1
wait_for "http://127.0.0.1:${OV_PORT}/ready" "openviking /ready" 120 || exit 1

echo
echo "launchd jobs installed:"
echo "  $OLLAMA_LABEL -> $AGENTS/${OLLAMA_LABEL}.plist"
echo "  $SERVER_LABEL -> $AGENTS/${SERVER_LABEL}.plist"
echo "Runtime mirror: $SUPPORT"
echo "Logs: $SUPPORT/logs/*.launchd.*.log (legacy source logs remain at $SOURCE_HOME/logs)"
echo "Permanent disable: $ROOT/rollback-launchd.sh"
