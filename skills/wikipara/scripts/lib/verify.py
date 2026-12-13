"""verify — 记录基线 vs 现状的回归比对（技术方案 §5.4/§6；规格 §6/§8.1）。

切片归属：S4。

语义（规格 §6 表）：
  0  与基线一致且无回归
  1  回归 / 不一致（含命中未终结记录 → `verify_result: incomplete-run`，§5.4 B6）
  2  参数非法 / 记录不存在 / 记录歧义（记录寻址两类文件名合计 0 或 >1）

不建证据根、不判挂起、不要求干净树、不查版本一致性（规格 §6「已挂起写死」：
verify 只读比对，不因挂起阻断）。比对基准一律取**记录里的 `baseline`**——
`post_check.regressions` 只是当次运行的判定结果，不复用为基线。
WARN 走棘轮口径：新增 WARN 只记录、不阻塞（规格 §8.1）。
"""
from __future__ import annotations

import json
from pathlib import Path

from lib import baseline as baseline_mod
from lib import evidence, paths as paths_mod, pipeline
from lib.errors import Refused


def _keys(lint: dict, severity: str) -> "set[tuple[str, str]]":
    return {(f.get("category", ""), f.get("path", ""))
            for f in (lint or {}).get("findings", []) if f.get("severity") == severity}


def compare(record: dict, current: baseline_mod.Baseline) -> dict:
    """返回 {regressions, new_warnings}。regressions 为空 = 相对记录基线无回归。"""
    base_ui = (record.get("baseline") or {}).get("update_indexes") or {}
    base_lint = (record.get("baseline") or {}).get("lint") or {}
    regressions: "list[str]" = []
    new_errors = sorted(_keys(current.lint, "ERROR") - _keys(base_lint, "ERROR"))
    if new_errors:
        regressions.append("新增 ERROR: " + ", ".join("/".join(k) for k in new_errors))
    for key in ("missing", "stale"):
        grew = sorted(set(current.update_indexes.get(key, [])) - set(base_ui.get(key, [])))
        if grew:
            regressions.append(f"新增 {key}: " + ", ".join(grew))
    new_warnings = sorted(_keys(current.lint, "WARN") - _keys(base_lint, "WARN"))
    return {"regressions": regressions,
            "new_warnings": ["/".join(k) for k in new_warnings]}


def evidence_consistency(record: dict, er: Path, vid: str) -> "list[str]":
    """「不一致」的可机检部分：记录文件在位；本 run 的日志条目块内 `- Evidence:` 行恰 1 条。

    注意：回滚会追加**第二条**回滚条目（规格 §8.3），它同样带 `- Evidence:` 行；
    因此按条目块（`## <run_id> · …`）逐块判定，而不是全文件计数。
    """
    problems: "list[str]" = []
    surface = record.get("evidence_surface") or {}
    rp = surface.get("record_path") or ""
    if not rp or not Path(rp).is_file():
        problems.append(f"record_path 不在位：{rp!r}")
    log = evidence.log_path(er, vid)
    if not log.is_file():
        problems.append("维护日志缺失")
    else:
        rid = record.get("run_id", "")
        blocks: "list[list[str]]" = []
        current: "list[str] | None" = None
        for line in log.read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                current = [line]
                blocks.append(current)
            elif current is not None:
                current.append(line)
        mine = [b for b in blocks if rid and b[0].startswith(f"## {rid}")]
        if not mine:
            problems.append(f"日志里没有本 run 的条目：{rid}")
        for b in mine:
            ev = [l for l in b if l.startswith("- Evidence:")]
            if len(ev) != 1:
                problems.append(f"条目 {b[0]!r} 的 Evidence 行应有 1 条，实得 {len(ev)}")
    return problems


def verify(vault: Path, er: Path, vid: str, run_id: str, tools_pack: Path) -> dict:
    """只读比对，返回报告 dict（含 verify_result / exit_code）。记录问题抛 Refused(2)。"""
    rec_path = paths_mod.find_record(er, vid, run_id)
    record = evidence.read_record(rec_path)
    if record is None:
        raise Refused("record_unparsable", f"记录不可解析：{rec_path}")

    base = record.get("baseline") or {}
    report = {
        "command": "verify",
        "run_id": run_id,
        "vault": str(vault),
        "vault_id": vid,
        "record_path": str(rec_path),
        "kind": record.get("kind"),
        "status": record.get("status"),
        "outcome": record.get("outcome"),
        "rolled_back": record.get("rolled_back"),
        "verify_result": None,
        "exit_code": None,
        "regressions": [],
        "new_warnings": [],
        "evidence_problems": [],
        "notes": [],
        "baseline_excerpt": {
            "head_before": record.get("head_before"),
            "tools_pack": base.get("tools_pack"),
            "update_indexes": {k: v for k, v in (base.get("update_indexes") or {}).items()
                               if k in ("checked", "missing", "stale")},
            "lint": {k: v for k, v in (base.get("lint") or {}).items()
                     if k in ("errors", "warnings", "findings_count", "categories")},
        },
    }

    if record.get("status") == "in_progress" and record.get("rolled_back") is not True:
        report["verify_result"] = "incomplete-run"
        report["exit_code"] = 1
        report["notes"].append(
            "记录未终结（进程被杀/崩溃）：判定不完整；可用 rollback --run 自愈，或人工复位")
        report["known"] = {"applied": record.get("applied"),
                           "post_check": record.get("post_check")}
        return report

    current = baseline_mod.capture(vault, tools_pack)
    verdict = compare(record, current)
    problems = evidence_consistency(record, er, vid)
    report["current"] = {
        "tools_pack": current.tools_pack,
        "update_indexes": {k: current.update_indexes[k] for k in ("checked", "missing", "stale")},
        "lint": {k: current.lint[k] for k in ("errors", "warnings", "findings_count")},
    }
    report["regressions"] = verdict["regressions"]
    report["new_warnings"] = verdict["new_warnings"]
    report["evidence_problems"] = problems
    if record.get("rolled_back") is True:
        report["notes"].append("记录已回滚（rolled_back=true）：比对反映回滚后的现状")
    if problems:
        report["verify_result"] = "inconsistent"
        report["exit_code"] = 1
    elif verdict["regressions"]:
        report["verify_result"] = "regressions"
        report["exit_code"] = 1
    else:
        report["verify_result"] = "consistent"
        report["exit_code"] = 0
    return report


class VerifyOperation(pipeline.Operation):
    """GATE 开关全 False：不判挂起、不建 ER、不判 hash（规格 §6 / 方案 §4.4 表）。"""

    judges_suspend = False
    creates_evidence_root = False
    judges_hash_kill = False

    def __init__(self, run_id: str, as_json: bool) -> None:
        self.run_id = run_id
        self.as_json = as_json
        self.report: dict = {}

    def preflight(self, ctx) -> None:
        if ctx.er is None:
            raise Refused("missing_evidence_root", "verify 必须带 --evidence-root（规格 §6）")
        if not Path(ctx.er).is_dir():
            raise Refused("evidence_root_missing", f"证据根不存在：{ctx.er}")
        evidence.check_existing_root(ctx.er, ctx.vid)              # 一旦存在必须是 git 仓库
        if not Path(ctx.tools_pack).is_dir():
            raise Refused("runtime_copy_missing", f"运行时副本不存在：{ctx.tools_pack}")
        ctx.head_before = None                            # verify 不改库，也不用回滚锚点

    def baseline(self, ctx):
        return None                                       # 基线取自记录，不在此捕获

    def execute(self, ctx, base) -> int:
        self.report = verify(ctx.vault, ctx.er, ctx.vid, self.run_id, ctx.tools_pack)
        if self.as_json:
            print(json.dumps(self.report, ensure_ascii=False, indent=2))
        else:
            print(f"verify_result={self.report['verify_result']} run_id={self.run_id}")
            print(f"record={self.report['record_path']}")
            for r in self.report["regressions"]:
                print(f"REGRESSION {r}")
            for p in self.report["evidence_problems"]:
                print(f"EVIDENCE {p}")
            for w in self.report["new_warnings"][:10]:
                print(f"new-warn {w}")
            for n in self.report["notes"]:
                print(f"note: {n}")
        return int(self.report["exit_code"])
