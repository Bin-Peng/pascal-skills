"""**仅测试用**：模拟库所有者签发 / 撤销升级审批令牌。

规格 §15.1 与 §15.5 把令牌的写入权限判给「库所有者（协调者可代记）」，
执行升级的 agent 只读——因此 **生产代码里不存在任何铸造/签发能力**
（`lib/upgrade.py` 只读令牌与撤销记录）。这个文件是验收 fixture：它做的正是
「另一个主体在库外签一份 JSON」，等价于所有者用自己的编辑器手写令牌。

`test_token.py::test_no_minting_capability_in_production_code` 断言生产侧没有对应能力；
真机发布流程的令牌由所有者侧产出，不经过本文件。
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from lib import clock


def mint(er: Path, vid: str, *, from_version: str, to_version: str, impact_hash: str,
         approver: str = "vault-owner", status: str = "valid",
         expires_in_days: int = 7, decision: str = "approved",
         approval_id: "str | None" = None, approved_at: "str | None" = None,
         expires_at: "str | None" = None) -> Path:
    """写 `<ER>/<vid>/upgrade-approval-<from>-to-<to>.json`，返回路径。"""
    now = clock.now_utc()
    payload = {
        "approval_id": approval_id or f"appr-{now.strftime('%Y%m%d')}-0001",
        "approver": approver,
        "approved_at": approved_at or clock.iso_utc(now),
        "from": from_version,
        "to": to_version,
        "impact_hash": impact_hash,
        "status": status,
        "expires_at": expires_at or clock.iso_utc(now + timedelta(days=expires_in_days)),
        "decision": decision,
    }
    p = Path(er) / vid / f"upgrade-approval-{from_version}-to-{to_version}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def revoke(er: Path, vid: str, approval_id: str, *, operator: str = "vault-owner") -> Path:
    """往 `<ER>/<vid>/upgrade-revocations.json` 追加一条撤销（append-only）。"""
    p = Path(er) / vid / "upgrade-revocations.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    entries = []
    if p.is_file():
        try:
            entries = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            entries = []
        if not isinstance(entries, list):
            entries = []
    entries.append({"approval_id": approval_id,
                    "revoked_at": clock.iso_utc(clock.now_utc()),
                    "operator": operator})
    p.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def read(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def rewrite(path: Path, obj: dict) -> None:
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
