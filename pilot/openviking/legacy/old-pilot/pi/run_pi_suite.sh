#!/usr/bin/env bash
# Run the full isolated Pi active-recall matrix against the fixed synthetic scope.
# Default is off: requires OV_PILOT_ENABLED=1. Artifacts stay under ../artifacts/pi-recall.
set -uo pipefail
cd "$(dirname "$0")"

if [ "${OV_PILOT_ENABLED:-}" != "1" ]; then
  echo "Pi recall pilot is off by default. Set OV_PILOT_ENABLED=1 to run the suite." >&2
  exit 3
fi

python3 seed_recall.py || exit $?
rc=0
for case in enabled no-rule unrelated disabled unreachable; do
  echo "=== $case"
  if ! OV_PILOT_ENABLED=1 python3 run_pi_recall.py --case "$case" --brief; then
    rc=1
  fi
done
exit "$rc"
