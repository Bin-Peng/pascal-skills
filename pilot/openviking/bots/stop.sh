#!/bin/bash
# Stop the per-bot memory adapter started by run.sh.
set -euo pipefail

HOME_DIR="${OV_BOT_MEMORY_HOME:-$HOME/.openviking-bot-memory}"
PID_FILE="$HOME_DIR/run/adapter.pid"
PORT="${OV_BOT_MEMORY_PORT:-19347}"

if [ ! -f "$PID_FILE" ]; then
  echo "adapter: no pid file"
  exit 0
fi

PID="$(cat "$PID_FILE")"
if kill -0 "$PID" 2>/dev/null; then
  kill "$PID"
  for _ in $(seq 1 40); do
    kill -0 "$PID" 2>/dev/null || break
    sleep 0.25
  done
  if kill -0 "$PID" 2>/dev/null; then
    echo "adapter: pid $PID did not stop" >&2
    exit 1
  fi
  echo "adapter: stopped (pid $PID)"
else
  echo "adapter: pid $PID was not running"
fi
rm -f "$PID_FILE"
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "WARNING: port $PORT is still held by another process" >&2
fi
