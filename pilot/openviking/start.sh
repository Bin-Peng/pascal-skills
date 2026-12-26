#!/bin/bash
# Start the pilot stack.
#
# If the launchd jobs are installed, use launchctl (bootstrap missing jobs and
# restart unhealthy ones). Otherwise fall back to the pre-launchd nohup mode so
# rollback remains usable without editing this script.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Data/models live in ROOT; the launchd runtime image is Application Support.
SOURCE_HOME="${OPENVIKING_SOURCE_HOME:-$HOME/src/openviking-pilot}"
DATA_DIR="${OPENVIKING_DATA_DIR:-$SOURCE_HOME/data}"
SUPPORT="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
UID_NUM="$(id -u)"
AGENTS="$HOME/Library/LaunchAgents"
OLLAMA_LABEL="local.openviking.pilot.ollama"
SERVER_LABEL="local.openviking.pilot.server"
OV_PORT=19345
OLLAMA_PORT=19346

port_pid() { lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | head -1 || true; }
job_loaded() { launchctl print "gui/$UID_NUM/$1" >/dev/null 2>&1; }

wait_url() {
  local url="$1" tries="$2"
  for _ in $(seq 1 "$tries"); do
    curl -sf --max-time 3 "$url" >/dev/null && return 0
    sleep 1
  done
  return 1
}

if [ -f "$AGENTS/${OLLAMA_LABEL}.plist" ] || [ -f "$AGENTS/${SERVER_LABEL}.plist" ]; then
  if [ ! -f "$AGENTS/${OLLAMA_LABEL}.plist" ] || [ ! -f "$AGENTS/${SERVER_LABEL}.plist" ]; then
    echo "ERROR: incomplete launchd install; run ./install-launchd.sh" >&2
    exit 1
  fi

  # A legacy listener outside launchd would cause a restart loop.
  for pair in "$OLLAMA_PORT:$OLLAMA_LABEL" "$OV_PORT:$SERVER_LABEL"; do
    port="${pair%%:*}"
    label="${pair#*:}"
    pid="$(port_pid "$port")"
    if [ -n "$pid" ] && ! job_loaded "$label"; then
      echo "ERROR: 127.0.0.1:$port is held by pid $pid outside launchd." >&2
      echo "       Run ./stop.sh to clear the legacy process, then retry." >&2
      exit 1
    fi
  done

  if ! job_loaded "$OLLAMA_LABEL"; then
    launchctl enable "gui/$UID_NUM/$OLLAMA_LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$UID_NUM" "$AGENTS/${OLLAMA_LABEL}.plist"
  fi
  if ! job_loaded "$SERVER_LABEL"; then
    launchctl enable "gui/$UID_NUM/$SERVER_LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$UID_NUM" "$AGENTS/${SERVER_LABEL}.plist"
  fi

  # Let RunAtLoad (or the bootstrap above) start the job before forcing a
  # restart. This keeps an already-healthy stack untouched.
  if wait_url "http://127.0.0.1:${OLLAMA_PORT}/api/version" 45; then
    echo "ollama: up on 127.0.0.1:${OLLAMA_PORT}"
  else
    echo "ollama: restarting via launchd"
    launchctl kickstart -k "gui/$UID_NUM/$OLLAMA_LABEL"
    wait_url "http://127.0.0.1:${OLLAMA_PORT}/api/version" 60 \
      || { echo "ERROR: ollama did not become ready" >&2; exit 1; }
  fi

  if wait_url "http://127.0.0.1:${OV_PORT}/health" 90; then
    echo "openviking: up on 127.0.0.1:${OV_PORT}"
  else
    echo "openviking: restarting via launchd"
    launchctl kickstart -k "gui/$UID_NUM/$SERVER_LABEL"
    wait_url "http://127.0.0.1:${OV_PORT}/health" 90 \
      || { echo "ERROR: openviking /health did not become ready" >&2; exit 1; }
  fi

  if ! wait_url "http://127.0.0.1:${OV_PORT}/ready" 60; then
    echo "openviking: /ready not green; restarting once"
    launchctl kickstart -k "gui/$UID_NUM/$SERVER_LABEL"
    wait_url "http://127.0.0.1:${OV_PORT}/health" 90 \
      || { echo "ERROR: openviking /health did not become ready" >&2; exit 1; }
    wait_url "http://127.0.0.1:${OV_PORT}/ready" 120 \
      || { echo "ERROR: openviking /ready did not become ready" >&2; exit 1; }
  fi
  echo -n "health: "; curl -s --max-time 5 "http://127.0.0.1:${OV_PORT}/health"; echo
  exit 0
fi

# --- Legacy nohup mode (use after ./rollback-launchd.sh) ---
mkdir -p "$DATA_DIR" "$SOURCE_HOME/models/ollama" "$SUPPORT"/{config,logs,run}

if curl -sf --max-time 2 "http://127.0.0.1:${OLLAMA_PORT}/api/version" >/dev/null; then
  echo "ollama: already up on 127.0.0.1:${OLLAMA_PORT}"
else
  if [ -n "$(port_pid "$OLLAMA_PORT")" ]; then
    echo "ERROR: port ${OLLAMA_PORT} is held by pid $(port_pid "$OLLAMA_PORT"), not starting" >&2
    exit 1
  fi
  OLLAMA_HOST="127.0.0.1:${OLLAMA_PORT}" \
  OLLAMA_MODELS="$SOURCE_HOME/models/ollama" \
  OLLAMA_KEEP_ALIVE=-1 \
  OLLAMA_NUM_PARALLEL=2 \
    nohup /usr/local/bin/ollama serve >> "$SUPPORT/logs/ollama.log" 2>&1 &
  echo $! > "$SUPPORT/run/ollama.pid"
  for _ in $(seq 1 40); do
    curl -sf --max-time 2 "http://127.0.0.1:${OLLAMA_PORT}/api/version" >/dev/null && break
    sleep 0.5
  done
  curl -sf --max-time 2 "http://127.0.0.1:${OLLAMA_PORT}/api/version" >/dev/null \
    || { echo "ERROR: ollama did not become ready; see $SUPPORT/logs/ollama.log" >&2; exit 1; }
  echo "ollama: started on 127.0.0.1:${OLLAMA_PORT} (pid $(cat "$SUPPORT/run/ollama.pid"))"
fi

curl -sf --max-time 60 "http://127.0.0.1:${OLLAMA_PORT}/api/embed" \
  -d '{"model":"qwen3-embedding:0.6b","input":"warmup"}' >/dev/null || true

if ! curl -sf --max-time 3 "http://127.0.0.1:3425/v1/models" >/dev/null; then
  echo "WARN: Magpie is not answering on 127.0.0.1:3425; summaries/extraction will fail until it runs." >&2
fi

if curl -sf --max-time 2 "http://127.0.0.1:${OV_PORT}/health" >/dev/null; then
  echo "openviking: already up on 127.0.0.1:${OV_PORT}"
else
  if [ -n "$(port_pid "$OV_PORT")" ]; then
    echo "ERROR: port ${OV_PORT} is held by pid $(port_pid "$OV_PORT"), not starting" >&2
    exit 1
  fi
  KEY_FILE="${OPENVIKING_ROOT_API_KEY_FILE:-$SUPPORT/config/root-api-key}"
  if [ ! -r "$KEY_FILE" ]; then
    echo "ERROR: root API key file is missing or unreadable: $KEY_FILE" >&2
    exit 1
  fi
  KEY_MODE="$(stat -f %Lp "$KEY_FILE" 2>/dev/null || stat -c %a "$KEY_FILE" 2>/dev/null || true)"
  case "$KEY_MODE" in
    600|400) ;;
    *) echo "ERROR: root API key file must be mode 0600 or 0400, got ${KEY_MODE:-unknown}" >&2; exit 1 ;;
  esac
  export OPENVIKING_DATA_DIR="$DATA_DIR"
  export OPENVIKING_CONFIG_FILE="$SUPPORT/config/ov.conf"
  export OPENVIKING_ROOT_API_KEY="$(cat "$KEY_FILE")"
  export MAGPIE_API_KEY="${MAGPIE_API_KEY:-local-loopback-no-key}"
  nohup "$SUPPORT/venv/bin/openviking-server" --host 127.0.0.1 --port "$OV_PORT" \
    >> "$SUPPORT/logs/openviking.log" 2>&1 &
  echo $! > "$SUPPORT/run/openviking.pid"
  for _ in $(seq 1 60); do
    curl -sf --max-time 2 "http://127.0.0.1:${OV_PORT}/health" >/dev/null && break
    sleep 1
  done
  curl -sf --max-time 2 "http://127.0.0.1:${OV_PORT}/health" >/dev/null \
    || { echo "ERROR: openviking did not become ready; see $SUPPORT/logs/openviking.log" >&2; exit 1; }
  echo "openviking: started on 127.0.0.1:${OV_PORT} (pid $(cat "$SUPPORT/run/openviking.pid"))"
fi

echo -n "health: "; curl -s --max-time 5 "http://127.0.0.1:${OV_PORT}/health"; echo
