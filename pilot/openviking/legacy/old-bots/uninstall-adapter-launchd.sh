#!/bin/bash
# Remove the per-bot memory adapter LaunchAgent. Keeps config, tokens and code.
set -euo pipefail

HOME_DIR="${OV_BOT_MEMORY_HOME:-$HOME/.openviking-bot-memory}"
LABEL="local.openviking.bot-memory"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
UID_NUM="$(id -u)"

launchctl bootout "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
rm -f "$PLIST"
echo "adapter LaunchAgent removed: $LABEL"
if lsof -nP -iTCP:19347 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "WARNING: port 19347 is still held by another process" >&2
fi
