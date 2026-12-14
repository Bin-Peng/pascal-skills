#!/bin/bash
# Restore OpenViking service/runtime configuration from a timestamped backup.

# Default is a dry run. Use --apply to restore ov.conf, launcher scripts and
# plists, restart the service, and move root/adapter key files into the backup
# directory (they are disabled without being deleted). The adapter config is
# restored too; its code supports both keyed and keyless modes. If you use an
# old pre-auth backup this returns to dev; the latest *-auth backup restores the
# current auth-mode runtime.
set -euo pipefail

HOME_DIR="${OV_BOT_MEMORY_HOME:-$HOME/.openviking-bot-memory}"
SERVICE_HOME="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
SOURCE_HOME="${OPENVIKING_SOURCE_HOME:-$HOME/src/openviking-pilot}"
UID_NUM="$(id -u)"
APPLY=0
BACKUP=""

while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1; shift ;;
    --backup) BACKUP="${2:-}"; shift 2 ;;
    -h|--help)
      echo "usage: $0 [--apply] [--backup <dir>]"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$BACKUP" ]; then
  BACKUP="$(ls -1dt "$HOME_DIR"/backups/*-auth 2>/dev/null | head -1 || true)"
fi
if [ -z "$BACKUP" ] || [ ! -d "$BACKUP" ]; then
  echo "ERROR: no *-auth backup directory found under $HOME_DIR/backups" >&2
  exit 1
fi

need=(
  "$BACKUP/service/ov.conf"
  "$BACKUP/service/openviking-run.sh"
  "$BACKUP/service/start.sh"
  "$BACKUP/service/status.sh"
  "$BACKUP/launchd/local.openviking.pilot.server.plist"
  "$BACKUP/launchd/local.openviking.pilot.ollama.plist"
  "$BACKUP/adapter/config.json"
)
for file in "${need[@]}"; do
  [ -f "$file" ] || { echo "ERROR: backup incomplete: $file" >&2; exit 1; }
done

echo "backup: $BACKUP"
echo "would restore:"
printf '  %s\n' "${need[@]}"
echo "would restart: local.openviking.pilot.server and local.openviking.bot-memory"
echo "would move key files to: $BACKUP/disabled-keys/"
if [ "$APPLY" -ne 1 ]; then
  echo "dry run only; add --apply to execute"
  exit 0
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DISABLED="$BACKUP/disabled-keys-$STAMP"
mkdir -p "$DISABLED"
chmod 700 "$DISABLED"
for key in "$SERVICE_HOME/config/root-api-key" "$HOME_DIR/backend-api-key"; do
  if [ -f "$key" ]; then
    mv "$key" "$DISABLED/$(basename "$key")"
  fi
done

cp -p "$BACKUP/service/ov.conf" "$SERVICE_HOME/config/ov.conf"
cp -p "$BACKUP/service/openviking-run.sh" "$SERVICE_HOME/launchd/openviking-run.sh"
cp -p "$BACKUP/service/start.sh" "$SOURCE_HOME/start.sh"
cp -p "$BACKUP/service/status.sh" "$SOURCE_HOME/status.sh"
cp -p "$BACKUP/launchd/local.openviking.pilot.server.plist" "$HOME/Library/LaunchAgents/local.openviking.pilot.server.plist"
cp -p "$BACKUP/launchd/local.openviking.pilot.ollama.plist" "$HOME/Library/LaunchAgents/local.openviking.pilot.ollama.plist"
cp -p "$BACKUP/adapter/config.json" "$HOME_DIR/config.json"
chmod 600 "$HOME_DIR/config.json" 2>/dev/null || true

launchctl bootout "gui/$UID_NUM/local.openviking.pilot.server" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$UID_NUM" "$HOME/Library/LaunchAgents/local.openviking.pilot.server.plist"
launchctl kickstart -k "gui/$UID_NUM/local.openviking.pilot.server"
if launchctl print "gui/$UID_NUM/local.openviking.bot-memory" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/$UID_NUM/local.openviking.bot-memory"
fi

for _ in $(seq 1 120); do
  if curl -sf --max-time 2 http://127.0.0.1:19345/health >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done
echo -n "openviking health: "
curl -s --max-time 3 http://127.0.0.1:19345/health || true
echo
echo -n "adapter health: "
curl -s --max-time 3 http://127.0.0.1:19347/health || true
echo
echo "rolled back; keys moved to $DISABLED"
