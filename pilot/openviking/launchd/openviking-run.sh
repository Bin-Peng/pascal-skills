#!/bin/bash
# Foreground entry point for the launchd job.
#
# launchd starts the Ollama and OpenViking jobs at the same time, so wait for
# the pilot Ollama before starting the server. The final `exec` keeps the
# server PID identical to the job PID: launchd supervises the real foreground
# process, not a detached wrapper.
set -euo pipefail

ROOT="${OPENVIKING_SOURCE_HOME:-$HOME/src/openviking-pilot}"
SUPPORT="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
OV_PORT="${OV_PORT:-19345}"
OLLAMA_PORT="${OLLAMA_PORT:-19346}"
EMBED_MODEL="${EMBED_MODEL:-qwen3-embedding:0.6b}"
MAGPIE_URL="${MAGPIE_URL:-http://127.0.0.1:3425/v1}"

log() { printf '%s [launchd-wrapper] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }

# Root API key is read from a 0600 file, never from the plist or command line.
KEY_FILE="${OPENVIKING_ROOT_API_KEY_FILE:-$SUPPORT/config/root-api-key}"
if [ ! -r "$KEY_FILE" ]; then
  log "ERROR: root API key file is missing or unreadable: $KEY_FILE"
  exit 1
fi
KEY_MODE="$(stat -f %Lp "$KEY_FILE" 2>/dev/null || stat -c %a "$KEY_FILE" 2>/dev/null || true)"
case "$KEY_MODE" in
  600|400) ;;
  *) log "ERROR: root API key file must be mode 0600 or 0400, got ${KEY_MODE:-unknown}"; exit 1 ;;
esac
export OPENVIKING_ROOT_API_KEY="$(cat "$KEY_FILE")"

ready=0
for i in $(seq 1 120); do
  if curl -sf --max-time 2 "http://127.0.0.1:${OLLAMA_PORT}/api/version" >/dev/null; then
    ready=1
    break
  fi
  if [ "$i" -eq 1 ]; then
    log "waiting up to 120s for ollama on 127.0.0.1:${OLLAMA_PORT}"
  fi
  sleep 1
done
if [ "$ready" -ne 1 ]; then
  log "ERROR: ollama did not become ready; exiting so launchd can retry"
  exit 1
fi

# Warm the embedding model once per server start. With OLLAMA_KEEP_ALIVE=-1 it
# stays resident, avoiding the reload hang seen on this host.
if ! curl -sf --max-time 120 "http://127.0.0.1:${OLLAMA_PORT}/api/embed" \
  -H 'Content-Type: application/json' \
  -d "{\"model\":\"${EMBED_MODEL}\",\"input\":\"launchd warmup\"}" >/dev/null; then
  log "WARN: embedding warmup failed; /ready will report the real state"
fi

# Magpie is the user-owned summary/extraction endpoint. Warn only: OpenViking
# must still start when Magpie is down so read-only retrieval keeps working.
if ! curl -sf --max-time 3 "${MAGPIE_URL}/models" >/dev/null; then
  log "WARN: Magpie is not answering at ${MAGPIE_URL}; summaries/extraction will fail until it runs"
fi

export OPENVIKING_DATA_DIR="${OPENVIKING_DATA_DIR:-$ROOT/data}"
export OPENVIKING_CONFIG_FILE="$SUPPORT/config/ov.conf"
export MAGPIE_API_KEY="${MAGPIE_API_KEY:-local-loopback-no-key}"

log "starting openviking-server on 127.0.0.1:${OV_PORT}"
exec "$SUPPORT/venv/bin/openviking-server" --host 127.0.0.1 --port "$OV_PORT"
