"""rollback — 两类恢复（restore / rm）+ 幂等 + 未终结记录自愈（技术方案 §6；规格 §8.3）。

切片归属：S4。

依据：库外记录的 `head_before` + `applied[].files_changed ∪ applied[].planned`
（§6.1：先记 planned 再落盘，故崩溃残留也在恢复集里；`planned` 按「可能已写」对待是安全的
——`git restore` 与 `rm -f` 对未改动/不存在文件都是 no-op）。

语义（规格 §8.3，逐条）：
  1. 路径在 head_before 中存在 → `git restore --source=<head_before> --worktree -- <path>`
  2. 不存在（本次新建）→ 删除该文件；**只删文件不递归删目录**（避免误删用户空目录）
  3. 处理完重建索引（同样不写 raw/secret/index.md），使 `--check` 相对基线不新增 missing/stale
  4. 记录改写：置 `rolled_back`、写 `rollback_result`，**不改写 status/outcome/exit_code**；
     日志追加一条回滚条目；**只改写既有记录文件，不新增任何证据文件**
  5. 幂等：`rolled_back is True and rollback_result == "succeeded"` → 直接返回 0，
     零写入、不追加第二条日志
  6. 失败：`rolled_back=false`、`rollback_result="failed"`、退出 1、输出差异清单、转人工

不受挂起阻断、不要求干净树、不要求版本一致（规格 §6「已挂起写死」段）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from lib import evidence, indexing, jsonio, paths as paths_mod, pipeline
from lib.errors import Failed, Refused

RUNTIME_PREFIX = ".agents/skills/"


def _vault_git(vault: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(vault), *args], capture_output=True, text=True)


def _unlock_if_runtime_copy(vault: Path, rel: str) -> None:
    """升级记录会把运行时副本文件列入 files_changed；副本是 444/555，
    不解软链式地把权限放开就 restore 不动（实测 EACCES）。
    S6 定稿后改调 skillpack.chmod_writable（届时删除本函数）。"""
    if not rel.startswith(RUNTIME_PREFIX):
        return
    target = vault / rel
    if not target.exists():
        return
    try:
        os.chmod(target.parent, 0o755)
        os.chmod(target, 0o644)
    except OSError:
        pass


def restore_targets(vault: Path, head_before: str, targets: "list[str]") -> dict:
    """逐一恢复。返回 {restored, removed, failures}（都是库内相对路径）。"""
    restored: "list[str]" = []
    removed: "list[str]" = []
    failures: "list[dict]" = []
    for rel in targets:
        _unlock_if_runtime_copy(vault, rel)
        exists = _vault_git(vault, "cat-file", "-e", f"{head_before}:{rel}").returncode == 0
        if exists:
            proc = _vault_git(vault, "restore", f"--source={head_before}", "--worktree", "--", rel)
            if proc.returncode != 0:
                failures.append({"path": rel, "op": "restore",
                                 "error": proc.stderr.strip() or f"exit {proc.returncode}"})
            else:
                restored.append(rel)
            continue
        target = vault / rel
        try:
            target.unlink(missing_ok=True)          # 只删文件，不删目录（§6 末条）
            removed.append(rel)
        except OSError as exc:
            failures.append({"path": rel, "op": "rm", "error": str(exc)})
    return {"restored": restored, "removed": removed, "failures": failures}


def targets_of(record: dict) -> "list[str]":
    """恢复集 = files_changed ∪ planned（§6.1），去重排序。"""
    out: "set[str]" = set()
    for entry in record.get("applied") or []:
        out.update(entry.get("files_changed") or [])
        out.update(entry.get("planned") or [])
    return sorted(out)


def _log_entry(record: dict, result: str, detail: dict, rec_path: Path) -> str:
    lines = [
        f"## {record.get('run_id')} · rollback {result}",
        f"- Evidence: {rec_path}",
        f"- Head: {record.get('head_before')}",
        f"- Restored: {len(detail['restored'])} ({', '.join(detail['restored']) or '无'})",
        f"- Removed: {len(detail['removed'])} ({', '.join(detail['removed']) or '无'})",
        f"- Re-indexed: {len(detail.get('rebuilt') or [])} "
        f"({', '.join(detail.get('rebuilt') or []) or '无'})",
    ]
    if detail["failures"]:
        lines.append("- Failed: " + "; ".join(f"{f['op']}:{f['path']}" for f in detail["failures"]))
    lines.append(f"- Exit: {0 if result == 'succeeded' else 1}")
    return "\n".join(lines) + "\n"


class _RecordCtx:
    """从记录字段重建写证据所需的最小 ctx。

    刻意不用 `evidence.write_record`：它会刷新 `recorded_at`，而回滚改写不应改动
    原运行的时间戳（挂起计次按 recorded_at 与 reset_at 比较，刷新会让旧失败复活）。
    路径派生仍复用 `evidence.record_path`。
    """

    def __init__(self, er: Path, vid: str, record: dict):
        self.er = Path(er)
        self.vid = vid
        self.head_before = record.get("head_before")
        self.run_id = record.get("run_id")
        self.record_paths: "list[str]" = []


def rewrite_record(rec_ctx: _RecordCtx, record: dict, result: str) -> Path:
    """改写既有记录文件（同一份、不新增），只加 rolled_back / rollback_result。"""
    path = evidence.record_path(rec_ctx)
    if not path.is_file():
        raise Refused("record_missing_on_rewrite", f"记录文件不在位：{path}")
    record["rolled_back"] = True if result == "succeeded" else False
    record["rollback_result"] = result
    jsonio.write_json(path, record)
    rec_ctx.record_paths.append(str(path))
    return path


def rollback(vault: Path, er: Path, vid: str, run_id: str) -> dict:
    """执行回滚。返回报告 dict（含 exit_code）。记录问题抛 Refused(2)。"""
    rec_path = paths_mod.find_record(er, vid, run_id)
    record = evidence.read_record(rec_path)
    if record is None:
        raise Refused("record_unparsable", f"记录不可解析：{rec_path}")

    report = {"command": "rollback", "run_id": run_id, "vault": str(vault), "vault_id": vid,
              "record_path": str(rec_path), "kind": record.get("kind"),
              "outcome": record.get("outcome"), "status": record.get("status"),
              "rolled_back": record.get("rolled_back"),
              "rollback_result": record.get("rollback_result"), "exit_code": None,
              "restored": [], "removed": [], "rebuilt": [], "failures": [], "notes": []}

    # ---- 幂等：已回滚成功的记录不再动任何东西（规格 §8.3 / 判据 1）----
    if record.get("rolled_back") is True and record.get("rollback_result") == "succeeded":
        report["exit_code"] = 0
        report["notes"].append("already rolled back")
        return report

    head_before = record.get("head_before")
    if not head_before:
        raise Refused("no_head_before", "记录缺 head_before，无法回滚（规格 §8.3）")
    if _vault_git(vault, "rev-parse", "--show-toplevel").returncode != 0:
        raise Refused("vault_not_git", "目标库不是 git 仓库，无法按 head_before 恢复")

    targets = targets_of(record)
    detail = restore_targets(vault, head_before, targets)
    report.update({"restored": detail["restored"], "removed": detail["removed"],
                   "failures": detail["failures"]})

    # ---- 收尾重建索引（不写 raw/secret/index.md；引擎层已拦）----
    try:
        rebuilt = indexing.rebuild(vault)
        evidence.assert_no_secret_index(rebuilt)
    except (OSError, Failed) as exc:
        detail["failures"].append({"path": "(re-index)", "op": "rebuild-index", "error": str(exc)})
        rebuilt = []
    report["rebuilt"] = rebuilt
    detail["rebuilt"] = rebuilt

    result = "failed" if detail["failures"] else "succeeded"
    rec_ctx = _RecordCtx(er, vid, record)
    written = rewrite_record(rec_ctx, record, result)
    report["rolled_back"] = record["rolled_back"]
    report["rollback_result"] = result
    report["exit_code"] = 0 if result == "succeeded" else int(Failed.code)

    logged = evidence.append_log(rec_ctx, _log_entry(record, result, detail, written))
    if logged:
        evidence.commit_root(rec_ctx, f"rollback: {run_id} {result}", rec_ctx.record_paths)
    report["log_appended"] = logged
    if detail["failures"]:
        report["notes"].append("回滚失败转人工：差异清单见 failures")
    return report


class RollbackOperation(pipeline.Operation):
    """不判挂起、不建 ER、不要求干净树/版本一致（规格 §6/§8.3）。"""

    judges_suspend = False
    creates_evidence_root = False
    judges_hash_kill = False

    def __init__(self, run_id: str, as_json: bool) -> None:
        self.run_id = run_id
        self.as_json = as_json
        self.report: dict = {}

    def preflight(self, ctx) -> None:
        if ctx.er is None:
            raise Refused("missing_evidence_root", "rollback 必须带 --evidence-root（规格 §6）")
        if not Path(ctx.er).is_dir():
            raise Refused("evidence_root_missing", f"证据根不存在：{ctx.er}")
        evidence.check_existing_root(ctx.er)
        ctx.head_before = None                        # 回滚锚点取记录字段，不重新 rev-parse

    def baseline(self, ctx):
        return None                                   # 回滚不捕获基线（§4.4 表）

    def execute(self, ctx, base) -> int:
        self.report = rollback(ctx.vault, ctx.er, ctx.vid, self.run_id)
        if self.as_json:
            print(json.dumps(self.report, ensure_ascii=False, indent=2))
        else:
            print(f"rollback_result={self.report['rollback_result']} run_id={self.run_id}")
            print(f"record={self.report['record_path']}")
            print(f"restored={self.report['restored']}")
            print(f"removed={self.report['removed']}")
            print(f"re-indexed={self.report['rebuilt']}")
            for f in self.report["failures"]:
                print(f"FAILED {f['op']} {f['path']}: {f['error']}")
            for n in self.report["notes"]:
                print(f"note: {n}")
            if self.report["exit_code"] == 1:
                print("转人工（规格 §8.3）", file=sys.stderr)
        return int(self.report["exit_code"])
