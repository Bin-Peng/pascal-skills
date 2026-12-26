#!/usr/bin/env bash
# Entry point for the project-scoped OpenViking pilot.
# Offline tests need no service. Live commands require OV_PILOT_ENABLED=1.
set -euo pipefail
cd "$(dirname "$0")"

# After the API-key migration, live commands can use the adapter's data key
# without exporting it on the command line. An explicit OV_PILOT_API_KEY wins.
if [ -z "${OV_PILOT_API_KEY:-}" ] && [ -z "${OV_PILOT_API_KEY_FILE:-}" ]; then
  default_key_file="$HOME/.openviking-bot-memory/backend-api-key"
  if [ -r "$default_key_file" ]; then
    export OV_PILOT_API_KEY_FILE="$default_key_file"
  fi
fi

command="${1:-offline}"
case "$command" in
  offline)
    exec python3 -m unittest discover -s tests -v
    ;;
  live)
    shift
    exec python3 acceptance.py "$@"
    ;;
  preflight)
    shift
    exec python3 ov_pilot.py preflight "$@"
    ;;
  query)
    shift
    exec python3 ov_pilot.py query "$@"
    ;;
  cleanup)
    shift
    exec python3 ov_pilot.py cleanup "$@"
    ;;
  pi)
    shift
    exec pi/run_pi_suite.sh "$@"
    ;;
  *)
    echo "usage: $0 {offline|live|preflight|query|cleanup|pi} [args...]" >&2
    exit 2
    ;;
esac
