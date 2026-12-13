#!/usr/bin/env bash
# Repeatable entry for the isolated Pi active-recall pilot.
# Default is off: no case means no run. Live cases require OV_PILOT_ENABLED=1.
set -euo pipefail
cd "$(dirname "$0")"
exec python3 run_pi_recall.py "$@"
