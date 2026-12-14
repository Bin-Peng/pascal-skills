#!/bin/bash
# Show adapter health and each bot's registration without printing tokens.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="${OV_BOT_MEMORY_HOME:-$HOME/.openviking-bot-memory}"
CONFIG="${OV_BOT_MEMORY_CONFIG:-$HOME_DIR/config.json}"
PID_FILE="$HOME_DIR/run/adapter.pid"
HOST="${OV_BOT_MEMORY_HOST:-127.0.0.1}"
PORT="${OV_BOT_MEMORY_PORT:-19347}"
SERVICE_RUNTIME="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
PYTHON="${OV_BOT_MEMORY_PYTHON:-$SERVICE_RUNTIME/venv/bin/python}"

echo "== adapter launchd =="
LABEL="local.openviking.bot-memory"
if launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -q 'state = running'; then
  echo "$LABEL: running"
  launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -E 'pid = |runs = |last exit code' | head -4
else
  echo "$LABEL: not running"
fi
echo "== adapter process =="
if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  echo "nohup running (pid $(cat "$PID_FILE"))"
else
  echo "nohup not running"
fi
echo "== adapter health =="
curl -s --max-time 2 "http://$HOST:$PORT/health" || true
echo
echo "== openviking =="
curl -s --max-time 2 http://127.0.0.1:19345/health || true
echo
echo
"$PYTHON" "$ROOT/provision.py" status --home "$HOME_DIR" --config "$CONFIG"
