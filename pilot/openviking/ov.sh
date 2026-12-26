#!/bin/bash
# ov wrapper bound to this pilot's CLI config (never ~/.openviking).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUPPORT="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
export OPENVIKING_CLI_CONFIG_FILE="$SUPPORT/config/ovcli.conf"
export OPENVIKING_SOURCE_HOME="${OPENVIKING_SOURCE_HOME:-$HOME/src/openviking-pilot}"
exec "$SUPPORT/venv/bin/ov" "$@"
