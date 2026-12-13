"""挂起计次与人工复位生效判定（技术方案 §11.1 suspend 组 / §10.7；规格 §8.4）。

切片归属：S5。

规格 §8.4 原文逐条落码：
  - **阈值**：同一目标库连续 3 次 `outcome: failed` → 挂起；`apply` / `upgrade` /
    带 `--evidence-root` 的 `plan` 返回 **4、零写入、不建证据根**（② 在任何写入之前）。
  - **计次时点**：每次运行开始时统计；第 3 次失败本身仍返回 1 并写 failed 记录，
    **其后的运行**才返回 4（本模块只读，不写任何文件）。
  - **扫描范围**：`<ER>/<vid>/*/*.json`；`manual-reset.json` 在 `<vid>/` 根层、天然不匹配；
    **显式排除** `upgrade-*` 命名的升级证据与影响清单（`upgrade-impact-*`）。
  - **未终结记录（B6）**：跳过——既不计入连续失败，也不清零已有计数。
  - **复位生效条件**：`manual-reset.json` 必须**已提交**（`git ls-files --error-unmatch` 成功
    且该路径 `status --porcelain` 为空）；未提交视为不存在。
  - **比较口径**：只计 `recorded_at` **按解析后的时刻（含时区）晚于最近 `reset_at`** 的记录；
    `run_id ∈ resolved_run_ids` 的记录排除。**禁止字符串比较**（规格 §8.4 明写）。
  - 复位文件本身即证据：回滚不删除（rollback 只改记录，不碰 `<vid>/` 根层）。
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from lib import clock, evidence
from lib.errors import Refused, Suspended

SUSPEND_THRESHOLD = 3                  # 规格 §8.4：连续 3 次 failed → 挂起
RESET_NAME = "manual-reset.json"


@dataclass
class Reset:
    """一条已生效的人工复位。"""

    operator: str
    reset_at: datetime
    reason: str = ""
    resolved_run_ids: "frozenset[str]" = field(default_factory=frozenset)
    path: "Path | None" = None


def _git(er: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(er), *args], capture_output=True, text=True)


def reset_path(er: Path, vid: str) -> Path:
    return Path(er) / vid / RESET_NAME


def is_committed(er: Path, rel: str) -> bool:
    """「已提交」判定（§10.7）：在索引里 **且** 该路径无未提交改动。"""
    if _git(er, "ls-files", "--error-unmatch", "--", rel).returncode != 0:
        return False
    return _git(er, "status", "--porcelain", "--", rel).stdout.strip() == ""


def read_reset(er: Path, vid: str) -> "Reset | None":
    """读复位文件；不存在 / 未提交 / 内容非法 → None（视为不存在，不报错）。

    非法内容不生效是刻意的：宁可持续挂起并让运维看到原因，也不要把一份损坏的
    复位当成放行凭据（挂起门是安全边界）。
    """
    p = reset_path(er, vid)
    if not p.is_file():
        return None
    if not is_committed(er, f"{vid}/{RESET_NAME}"):
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        reset_at = clock.parse_iso(raw["reset_at"], field="reset_at")
        resolved = raw.get("resolved_run_ids") or []
        if not isinstance(resolved, list):
            return None
        return Reset(operator=str(raw.get("operator") or ""),
                     reset_at=reset_at,
                     reason=str(raw.get("reason") or ""),
                     resolved_run_ids=frozenset(str(x) for x in resolved),
                     path=p)
    except (Refused, ValueError, KeyError, OSError):
        return None


def _record_time(record: dict) -> "datetime | None":
    raw = record.get("recorded_at") or record.get("started_at") or ""
    try:
        return clock.parse_iso(raw)
    except Refused:
        return None


def eligible_records(er: Path, vid: str, reset: "Reset | None" = None) -> "list[dict]":
    """参与计次的记录：已终结、非升级、晚于最近 reset_at、不在 resolved_run_ids 里。"""
    out: "list[dict]" = []
    for p in evidence.iter_records(er, vid):
        rec = evidence.read_record(p)
        if not rec:
            continue
        if rec.get("kind") == "upgrade":
            continue                                   # 升级失败不计（§8.4）
        rid = rec.get("run_id") or ""
        if reset and rid in reset.resolved_run_ids:
            continue
        when = _record_time(rec)
        if when is None:
            continue                                   # 时间戳不可解析 → 不参与比较
        if reset and when <= reset.reset_at:
            continue                                   # 解析后比较，不用字符串
        out.append(rec)
    out.sort(key=lambda r: _record_time(r) or clock.now_utc())
    return out


def failed_streak(er: Path, vid: str, now: "datetime | None" = None,
                  reset: "Reset | None" = None) -> int:
    """自最近一次非 failed 终态（或最近生效复位）起，连续 `outcome: failed` 的次数。

    未终结记录跳过：既不计入，也不清零（B6）。
    """
    reset = read_reset(er, vid) if reset is None else reset
    streak = 0
    for rec in reversed(eligible_records(er, vid, reset)):
        if rec.get("status") != "finished":
            continue                                   # B6：不计也不清零
        if rec.get("outcome") == "failed":
            streak += 1
            continue
        break                                          # 非 failed 终态打断连续性
    return streak


def is_suspended(er: Path, vid: str, now: "datetime | None" = None) -> "tuple[bool, int, Reset | None]":
    if er is None or not Path(er).is_dir():
        return False, 0, None
    reset = read_reset(er, vid)
    streak = failed_streak(er, vid, now, reset)
    return streak >= SUSPEND_THRESHOLD, streak, reset


def check(ctx) -> None:
    """GATE ②：已挂起 → Suspended(4)。只读，绝不创建证据根、绝不写任何文件。"""
    er = getattr(ctx, "er", None)
    if er is None:
        return
    suspended, streak, reset = is_suspended(Path(er), ctx.vid)
    if not suspended:
        return
    hint = "需库所有者/协调者写入并 **提交** manual-reset.json 后才能再跑"
    if reset:
        hint += f"（现有复位 {reset.path} 未覆盖这 {streak} 次失败）"
    raise Suspended(
        "vault_suspended",
        f"同一库连续 {streak} 次 failed（阈值 {SUSPEND_THRESHOLD}）已挂起：{hint}（规格 §8.4）")
