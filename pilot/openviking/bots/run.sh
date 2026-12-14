#!/bin/bash
# Start the per-bot memory adapter on loopback. Idempotent.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="${OV_BOT_MEMORY_HOME:-$HOME/.openviking-bot-memory}"
CONFIG="${OV_BOT_MEMORY_CONFIG:-$HOME_DIR/config.json}"
SERVICE_RUNTIME="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
PYTHON="${OV_BOT_MEMORY_PYTHON:-$SERVICE_RUNTIME/venv/bin/python}"
LOG="$HOME_DIR/logs/adapter.log"
PID_FILE="$HOME_DIR/run/adapter.pid"
HOST="${OV_BOT_MEMORY_HOST:-127.0.0.1}"
PORT="${OV_BOT_MEMORY_PORT:-19347}"

mkdir -p "$HOME_DIR"/{logs,run}
chmod 700 "$HOME_DIR" 2>/dev/null || true

LABEL="local.openviking.bot-memory"
if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  echo "adapter: managed by launchd ($LABEL); use launchctl kickstart -k instead"
  curl -s --max-time 2 "http://$HOST:$PORT/health" || true
  echo
  exit 0
fi

if [ ! -f "$CONFIG" ]; then
  echo "ERROR: adapter config not found: $CONFIG" >&2
  echo "Run: python3 $ROOT/provision.py apply" >&2
  exit 1
fi

if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  echo "adapter: already running (pid $(cat "$PID_FILE"))"
else
  if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "ERROR: port $PORT is already in use by another process" >&2
    exit 1
  fi
  nohup "$PYTHON" "$ROOT/memory_adapter.py" --config "$CONFIG" --host "$HOST" --port "$PORT" \
    >> "$LOG" 2>&1 &
  echo $! > "$PID_FILE"
  for _ in $(seq 1 40); do
    if curl -sf --max-time 1 "http://$HOST:$PORT/health" >/dev/null 2>&1; then
      break
    fi
    sleep 0.25
  done
  if ! curl -sf --max-time 2 "http://$HOST:$PORT/health" >/dev/null 2>&1; then
    echo "ERROR: adapter did not become ready; see $LOG" >&2
    tail -20 "$LOG" >&2 || true
    exit 1
  fi
  echo "adapter: started on $HOST:$PORT (pid $(cat "$PID_FILE"))"
fi

echo -n "health: "
curl -s --max-time 2 "http://$HOST:$PORT/health"
echo
