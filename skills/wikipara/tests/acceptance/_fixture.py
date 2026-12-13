"""acceptance fixture 建立约定（派工单 §1；本文件是 S0 占位，构造器在 S1 落地）。

约定的权威文本（每片验收脚本共用，写散即漂移）：

1. `create_vault.py --vault <FIX>/W --with-snapshot`
   （§3 最小形态 + 一份带 sha256 的不可变快照；<FIX> = ${WIKIPARA_FIXTURE_ROOT:-/tmp/wikipara-fixtures}）
2. `git -C <FIX>/W init && git -C <FIX>/W add -A && git -C <FIX>/W commit -qm baseline`
3. `maintenance.py install --vault <FIX>/W --source <AUTH_PACK>`，
   再 `git -C <FIX>/W add -A && git -C <FIX>/W commit -qm "install runtime copy"`
   —— 必须提交，否则紧随的 apply 撞「干净树 → 2」（技术方案 §9.3 操作顺序约束）
4. 每轮注入前先 `git -C <FIX>/W commit --allow-empty -qm "clean baseline"`
   （保证不同 head_before，且注入前基线干净）

红线：验收产物只落 <FIX> 与 <ER>，绝不写真实库；secret canary 只做路径断言。
"""
from __future__ import annotations

import os
from pathlib import Path

FIX = Path(os.environ.get("WIKIPARA_FIXTURE_ROOT", "/tmp/wikipara-fixtures"))
AUTH_PACK = Path(__file__).resolve().parents[2]


def build(*args, **kwargs):
    raise NotImplementedError("fixture 构造器在 S1 落地（create_vault 可用之后）")
