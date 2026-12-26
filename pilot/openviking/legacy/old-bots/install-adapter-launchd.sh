#!/bin/bash
# Install the per-bot memory adapter as a user LaunchAgent, from a stable path.
#
# The repository stays the source. This copies memory_adapter.py to
# ~/.openviking-bot-memory/app/ and points launchd there, so removing or moving
# the repo worktree does not break the running adapter.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="${OV_BOT_MEMORY_HOME:-$HOME/.openviking-bot-memory}"
CONFIG="${OV_BOT_MEMORY_CONFIG:-$HOME_DIR/config.json}"
APP_DIR="$HOME_DIR/app"
KEY_FILE="${OV_BOT_MEMORY_BACKEND_KEY_FILE:-$HOME_DIR/backend-api-key}"
SERVICE_RUNTIME="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
PYTHON="${OV_BOT_MEMORY_PYTHON:-$SERVICE_RUNTIME/venv/bin/python}"
LABEL="local.openviking.bot-memory"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
UID_NUM="$(id -u)"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP="$HOME_DIR/backups/$STAMP-launchd"

if [ ! -f "$CONFIG" ]; then
  echo "ERROR: adapter config not found: $CONFIG" >&2
  exit 1
fi
if [ ! -r "$KEY_FILE" ]; then
  echo "ERROR: backend API key file not readable: $KEY_FILE" >&2
  exit 1
fi
MODE="$(stat -f %Lp "$KEY_FILE" 2>/dev/null || stat -c %a "$KEY_FILE" 2>/dev/null || true)"
case "$MODE" in
  600|400) ;;
  *) echo "ERROR: backend API key file must be mode 0600 or 0400, got ${MODE:-unknown}" >&2; exit 1 ;;
esac
if [ ! -x "$PYTHON" ]; then
  echo "ERROR: adapter Python not found: $PYTHON" >&2
  exit 1
fi

mkdir -p "$APP_DIR" "$HOME_DIR/logs" "$HOME_DIR/run" "$BACKUP"
chmod 700 "$APP_DIR" "$HOME_DIR" 2>/dev/null || true
cp "$ROOT/memory_adapter.py" "$APP_DIR/memory_adapter.py"
chmod 644 "$APP_DIR/memory_adapter.py"
"$PYTHON" -m py_compile "$APP_DIR/memory_adapter.py"
ADAPTER_SHA="$(shasum -a 256 "$APP_DIR/memory_adapter.py" | awk '{print $1}')"

if [ -f "$PLIST" ]; then
  cp -p "$PLIST" "$BACKUP/"
fi
cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>$LABEL</string>
	<key>ProgramArguments</key>
	<array>
		<string>$PYTHON</string>
		<string>$APP_DIR/memory_adapter.py</string>
		<string>--config</string>
		<string>$CONFIG</string>
	</array>
	<key>WorkingDirectory</key>
	<string>$APP_DIR</string>
	<key>EnvironmentVariables</key>
	<dict>
		<key>HOME</key>
		<string>$HOME</string>
		<key>PATH</key>
		<string>/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
		<key>LANG</key>
		<string>en_US.UTF-8</string>
		<key>PYTHONUNBUFFERED</key>
		<string>1</string>
		<key>OV_BOT_MEMORY_HOME</key>
		<string>$HOME_DIR</string>
		<key>OV_BOT_MEMORY_CONFIG</key>
		<string>$CONFIG</string>
	</dict>
	<key>RunAtLoad</key>
	<true/>
	<key>KeepAlive</key>
	<true/>
	<key>ThrottleInterval</key>
	<integer>5</integer>
	<key>ExitTimeOut</key>
	<integer>10</integer>
	<key>StandardOutPath</key>
	<string>$HOME_DIR/logs/adapter.launchd.out.log</string>
	<key>StandardErrorPath</key>
	<string>$HOME_DIR/logs/adapter.launchd.err.log</string>
</dict>
</plist>
PLIST_EOF
chmod 644 "$PLIST"
plutil -lint "$PLIST" >/dev/null

# Remove the nohup fallback first, then replace any earlier LaunchAgent.
"$ROOT/stop.sh" >/dev/null 2>&1 || true
launchctl bootout "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$UID_NUM" "$PLIST"
launchctl enable "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
launchctl kickstart -k "gui/$UID_NUM/$LABEL"

for _ in $(seq 1 60); do
  if curl -sf --max-time 1 http://127.0.0.1:19347/health >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done
HEALTH="$(curl -s --max-time 3 http://127.0.0.1:19347/health || true)"
echo "$HEALTH" | grep -q '"status": "ok"\|"status":"ok"' || {
  echo "ERROR: adapter did not become healthy; see $HOME_DIR/logs/adapter.launchd.err.log" >&2
  exit 1
}
echo "adapter LaunchAgent: $LABEL"
echo "stable path: $APP_DIR/memory_adapter.py (sha256 $ADAPTER_SHA)"
echo "config: $CONFIG"
echo "health: $HEALTH"
