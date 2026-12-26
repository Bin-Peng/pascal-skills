#!/bin/bash
# Quick status for the pilot stack (launchd state, ports, health, ready).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUPPORT="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
UID_NUM="$(id -u)"
export OPENVIKING_CLI_CONFIG_FILE="$SUPPORT/config/ovcli.conf"

echo "== launchd =="
for label in local.openviking.pilot.ollama local.openviking.pilot.server; do
  if launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1; then
    echo "$label: loaded"
    launchctl print "gui/$UID_NUM/$label" \
      | awk -F'\t' 'NF==2 && $2 ~ /^(state|pid|last exit code|runs) = / {print "  "$2}'
  else
    echo "$label: not loaded"
  fi
done

echo "== existing tunnel (must stay untouched) =="
if launchctl print "gui/$UID_NUM/local.openviking.ssh-tunnel" >/dev/null 2>&1; then
  echo "local.openviking.ssh-tunnel: loaded"
  launchctl print "gui/$UID_NUM/local.openviking.ssh-tunnel" \
    | awk -F'\t' 'NF==2 && $2 ~ /^(state|pid|last exit code) = / {print "  "$2}'
else
  echo "local.openviking.ssh-tunnel: not loaded"
fi
lsof -nP -iTCP:1934 -sTCP:LISTEN 2>/dev/null | awk 'NR==1 || /LISTEN/ {print $1, $2, $9}'

echo "== ports =="
lsof -nP -iTCP:19345 -iTCP:19346 -sTCP:LISTEN 2>/dev/null | awk 'NR==1 || /LISTEN/ {print $1, $2, $9}'
echo "== openviking health =="
curl -s --max-time 5 http://127.0.0.1:19345/health || echo "down"
echo
echo "== openviking ready =="
curl -s --max-time 5 http://127.0.0.1:19345/ready || echo "down"
echo
echo "== ollama =="
curl -s --max-time 5 http://127.0.0.1:19346/api/version || echo "down"
echo
echo "== magpie (VLM/extraction endpoint) =="
curl -s -o /dev/null -w "%{http_code}\n" --max-time 5 http://127.0.0.1:3425/v1/models || true
echo "== disk used by pilot =="
du -sh "${OPENVIKING_SOURCE_HOME:-$HOME/src/openviking-pilot}" "$SUPPORT" 2>/dev/null
df -h /System/Volumes/Data | tail -1
