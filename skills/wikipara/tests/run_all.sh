#!/usr/bin/env bash
# wikipara 统一自检入口（派工单 §2；S0 只有 unit 层，acceptance 随 S1+ 逐片补齐）。
#   tests/run_all.sh --fast   只跑 compileall + 单测（S0 全部判据在此）
#   tests/run_all.sh          追加已存在的验收脚本
set -u
PACK="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FAST=0
[ "${1:-}" = "--fast" ] && FAST=1
FAIL=0
T0=$(date +%s)

echo "== compileall scripts/"
python3 -m compileall -q "$PACK/scripts" || FAIL=1

echo "== unittest discover tests/unit"
( cd "$PACK" && PYTHONPATH="$PACK/scripts" python3 -m unittest discover -s tests/unit -p 'test_*.py' ) || FAIL=1

if [ "$FAST" -eq 0 ]; then
  # group*（规格 §10.1 三组）+ dod_*（DoD 4/5/7）+ route_check（§10.5 机械部分）
  for t in "$PACK"/tests/acceptance/group*.py "$PACK"/tests/acceptance/dod_*.py \
           "$PACK"/tests/acceptance/route_check.py; do
    [ -e "$t" ] || continue
    echo "== acceptance: $(basename "$t")"
    python3 "$t" || FAIL=1
  done
fi

echo "== parawiki repo must stay clean"
PW="${PARAWIKI_REPO:-}"
if [ -n "$PW" ] && [ -d "$PW/.git" ]; then
  git -C "$PW" status --porcelain | grep . && { echo "FAIL: parawiki dirty"; FAIL=1; }
else
  echo "(skip: set PARAWIKI_REPO=/path/to/parawiki to enable this gate)"
fi

echo "== $([ $FAIL -eq 0 ] && echo PASS || echo FAIL)  ($(( $(date +%s) - T0 ))s)"
exit $FAIL
