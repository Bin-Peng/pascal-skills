#!/bin/bash
set -euo pipefail
ROOT="${OPENVIKING_SOURCE_HOME:-$HOME/src/openviking-pilot}"
SUPPORT="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
mkdir -p "$SUPPORT/run" "$SUPPORT/logs"
if curl -sf --max-time 2 http://127.0.0.1:19346/api/version >/dev/null; then
  echo "ollama: already up"
  exit 0
fi
export OLLAMA_HOST=127.0.0.1:19346
export OLLAMA_MODELS="${OLLAMA_MODELS:-$ROOT/models/ollama}"
export OLLAMA_KEEP_ALIVE=-1
export OLLAMA_NUM_PARALLEL=2
exec /usr/local/bin/ollama serve
