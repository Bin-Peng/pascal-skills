"""统一前置门 GATE（技术方案 §4.2/§4.3/§4.4；规格 §6/§8.2/§15.6 的单一实现）。

切片归属：S2 交付 ①–④ 的 plan 路；**S3 交付全量**（②挂起 / ③含 git 与 ER git 性 /
④基线 / ⑤建 ER / ⑥hash kill / ⑦执行 + apply 路）。

固定顺序（除参数位置外逐字；参数位置经业主确认——审批记录第 26 条）：
  ① 参数形态  —— CLI 的 check_params（maintenance.py；argparse 与路径形态）
  ② 挂起判定  —— 只读：`judges_suspend` 为真时读 ER 记录计次 → Suspended(4)，零写入、不建 ER
  ③ 前置      —— 形态 → 版本一致性 → 运行副本锁 → git 仓库 → 干净树 → 空 HEAD → ER git 性（B2）
  ④ 基线捕获  —— 只读；不可执行/不可解析 → Refused(2)（此时 ER 尚未创建）
  ⑤ 建证据根  —— 仅当 ER 不存在（`ensure_root`）；失败 → Failed(1)
  ⑥ hash kill —— 基线含 kill_condition 的 ERROR → Aborted(3)
  ⑦ 执行      —— apply 的 auto-apply / pending-approval-only，plan 的只读扫描

⑥ 的实现位置说明：规格要求 `3` 必已建证据根且写记录 + 日志（O8），而记录文件在 T4 才诞生，
故本门把 kill 判定交给 ⑦ 的 `apply.execute()`——它在 ⑤ 之后、任何库内写入之前求值，
可观察顺序与 §4.2 逐字一致（`2`/`4` 仍在建 ER 之前，`3` 在建 ER 之后）。

退出码只在本模块 `run()` 里映射一次（异常 → ExitCode 的唯一出口）。
不变式：`4` 不建 ER（② 在 ⑤ 前）、`3` 必已建 ER、`2` 零写入（①②③④ 均在写入前）。
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from lib import apply as apply_mod
from lib import baseline as baseline_mod
from lib import clock, compliance, candidates as candidates_mod
from lib import evidence, runid, skillpack, suspend
from lib.errors import (Aborted, Blocked, ExitCode, Failed, Refused, Suspended,
                        WikiparaError)

RUNTIME_COPY = compliance.RUNTIME_COPY
SUSPEND_THRESHOLD = 3                  # 规格 §8.4：连续 3 次 failed → 挂起


@dataclass
class Ctx:
    vault: Path
    vid: str
    pack: Path
    tools_pack: Path
    argv: "list[str]" = field(default_factory=list)
    er: "Path | None" = None
    run_id: str = ""
    head_before: "str | None" = None
    rel_paths: "list[str]" = field(default_factory=list)
    intent: "dict | None" = None
    as_json: bool = False
    started_at: datetime = field(default_factory=clock.now_utc)
    version_drift: bool = False
    skill_version: str = ""
    evidence_root_changed: bool = False
    evidence_root_fresh: bool = False
    previous_evidence_root: str = ""
    record: dict = field(default_factory=dict)
    record_paths: "list[str]" = field(default_factory=list)


class Operation:
    """子命令实现体；GATE 只按开关调用它。"""

    judges_suspend: bool = False
    creates_evidence_root: bool = False
    judges_hash_kill: bool = False        # 由 ⑦ 内 apply.execute 求值（见模块 docstring）

    def preflight(self, ctx: Ctx) -> None:
        raise NotImplementedError

    def baseline(self, ctx: Ctx) -> baseline_mod.Baseline:
        raise NotImplementedError

    def execute(self, ctx: Ctx, base: baseline_mod.Baseline) -> int:
        raise NotImplementedError


def run(op: Operation, ctx: Ctx) -> int:
    """① 已在 CLI 完成；此处 ②→⑦，并把异常映射成唯一退出码。"""
    try:
        if op.judges_suspend:
            check_suspended(ctx)
        op.preflight(ctx)
        base = op.baseline(ctx)
        if not op.creates_evidence_root:
            return op.execute(ctx, base)
        ctx.run_id = runid.allocate_run_id(lambda rid: _record_exists(ctx, rid))
        er_is_repo = evidence.is_git_repo(Path(ctx.er))
        evidence.acquire_run_lock(ctx)                 # D-3：同一 ER/vid 互斥
        try:
            evidence.ensure_root(ctx, adopt_empty=not er_is_repo)
            ctx.evidence_root_changed, ctx.previous_evidence_root = \
                evidence.evidence_root_status(ctx, ctx.er, ctx.vid)
            ctx.evidence_root_fresh = evidence.evidence_root_fresh(ctx, ctx.er, ctx.vid)
            ctx.record = evidence.new_record(ctx, "apply", base.as_record())
            return op.execute(ctx, base)
        finally:
            evidence.release_run_lock(ctx)
    except Refused as exc:
        _err("refused", exc)
        return int(ExitCode.REFUSED)
    except Suspended as exc:
        _err("suspended", exc)
        return int(ExitCode.SUSPENDED)
    except Aborted as exc:
        _err("aborted", exc)
        return int(ExitCode.ABORTED)
    except Blocked as exc:
        _err("blocked", exc)
        return int(ExitCode.OK)
    except Failed as exc:
        _err("failed", exc)
        return int(ExitCode.FAILED)
    except WikiparaError as exc:
        _err(f"refused[{exc.code.name}]", exc)
        return int(exc.code)


def _err(tag: str, exc: WikiparaError) -> None:
    print(f"{tag}[{exc.code.name}]: {exc}", file=__import__("sys").stderr)


def _record_exists(ctx: Ctx, rid: str) -> bool:
    if ctx.er is None or ctx.head_before is None:
        return False
    return (Path(ctx.er) / ctx.vid / str(ctx.head_before) / f"{rid}.json").exists()


# ---------------------------------------------------------------- 挂起（②）

def check_suspended(ctx: Ctx) -> None:
    """② 挂起判定（S5 起由 lib/suspend.py 承担阈值、manual-reset 生效与时区比较）。

    只读：绝不创建 ER、绝不写记录或日志（规格 §8.4 不变式「4 不建证据根」）。
    """
    if ctx.er is None:
        return
    suspend.check(ctx)


# ---------------------------------------------------------------- git 前置

def git_state(vault: Path) -> dict:
    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(vault), *args],
                              capture_output=True, text=True)
    top = git("rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise Refused("vault_not_git", "目标库不是 git 仓库（规格 §8.2：git 仓库 → 2、零写入）")
    if Path(top.stdout.strip()).resolve() != Path(vault).resolve():
        raise Refused("vault_not_git_root",
                      f"git 顶层 {top.stdout.strip()} ≠ --vault {vault}")
    head = git("rev-parse", "HEAD")
    if head.returncode != 0:
        raise Refused("empty_head", "空仓库（无提交）→ 前置拒绝（规格 §8.1）")
    porcelain = git("status", "--porcelain")
    if porcelain.returncode != 0:
        raise Refused("git_state_unreadable", porcelain.stderr.strip())
    dirty = [ln for ln in porcelain.stdout.splitlines() if ln.strip()]
    return {"toplevel": Path(top.stdout.strip()).resolve().as_posix(),
            "head": head.stdout.strip(), "dirty": dirty}


# ---------------------------------------------------------------- 子命令实现体

class _ReadonlyPreflightMixin:
    @staticmethod
    def _shape_and_version(ctx: Ctx, *, need_git: bool) -> None:
        manifest = compliance.load_manifest(ctx.pack)
        # 形态按「库自己那版清单」判（运行时副本自带的 manifest）：新版要求、库里还没有的
        # 目录属于 §15.3 的「清单差异」，要报 version_mismatch 提示先 upgrade，
        # 不能被误报成「不合规库」。真正的缺分区仍由旧版清单兜住。
        from lib import upgrade as upgrade_mod      # 延迟导入：upgrade 继承本模块的 Operation
        shape_manifest = upgrade_mod.old_manifest_of(skillpack.runtime_copy(ctx.vault)) or manifest
        compliance.check_shape(ctx.vault, shape_manifest)
        ctx.version_drift = compliance.check_version(ctx, ctx.vault, ctx.pack, manifest)
        ctx.skill_version = manifest["skill_version"]
        ctx.tools_pack = compliance.verify_runtime_copy(ctx.vault)
        if need_git:
            state = git_state(ctx.vault)
            if state["dirty"]:
                raise Refused("dirty_tree",
                              "工作树不干净（规格 §8.2：干净树 → 2、零写入）："
                              + "; ".join(state["dirty"][:5]))
            ctx.head_before = state["head"]
        if ctx.er is not None:
            evidence.check_existing_root(ctx.er, ctx.vid)   # B2（D-3：容忍初始化窗口）


class PlanOperation(Operation):
    """只读扫描：不建 ER、不判 hash、不要求 git（规格 §4.4 表）。"""

    def __init__(self, *, output: "str | None", as_json: bool,
                 judges_suspend: bool = False) -> None:
        self.output = output
        self.as_json = as_json
        self.judges_suspend = judges_suspend

    def preflight(self, ctx: Ctx) -> None:
        manifest = compliance.load_manifest(ctx.pack)
        # 形态按「库自己那版清单」判（运行时副本自带的 manifest）：新版要求、库里还没有的
        # 目录属于 §15.3 的「清单差异」，要报 version_mismatch 提示先 upgrade，
        # 不能被误报成「不合规库」。真正的缺分区仍由旧版清单兜住。
        from lib import upgrade as upgrade_mod      # 延迟导入：upgrade 继承本模块的 Operation
        shape_manifest = upgrade_mod.old_manifest_of(skillpack.runtime_copy(ctx.vault)) or manifest
        compliance.check_shape(ctx.vault, shape_manifest)
        ctx.version_drift = compliance.check_version(ctx, ctx.vault, ctx.pack, manifest)
        ctx.skill_version = manifest["skill_version"]
        ctx.tools_pack = compliance.verify_runtime_copy(ctx.vault)
        if ctx.er is not None:
            evidence.check_existing_root(ctx.er)        # 带 ER 才校验其 git 性（B2）

    def baseline(self, ctx: Ctx) -> baseline_mod.Baseline:
        return baseline_mod.capture(ctx.vault, ctx.tools_pack)

    def execute(self, ctx: Ctx, base: baseline_mod.Baseline) -> int:
        cands = candidates_mod.collect(ctx.vault, base.update_indexes, base.lint["findings"],
                                       narrowed=bool(ctx.rel_paths), paths=ctx.rel_paths)
        payload = {
            "command": "plan",
            "vault": str(ctx.vault),
            "vault_id": ctx.vid,
            "skill_version": ctx.skill_version,
            "version_drift": ctx.version_drift,
            "narrowed": bool(ctx.rel_paths),
            "candidates": [c.as_dict() for c in cands],
            "summary": candidates_mod.summarize(cands),
            "baseline": {
                "tools_pack": base.tools_pack,
                "update_indexes": {k: base.update_indexes[k] for k in ("checked", "missing", "stale")},
                "lint": {k: base.lint[k] for k in ("errors", "warnings", "findings_count")},
            },
            "stale_in_progress": (evidence.stale_unfinished(ctx.er, ctx.vid)
                                  if ctx.er is not None else []),
            "evidence_root": str(ctx.er) if ctx.er else None,
        }
        if self.output:
            Path(self.output).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if self.as_json or self.output:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for c in cands:
                print(f"{c.tier:24s} [{c.type}] {c.target}: {c.detail}")
            s = payload["summary"]
            print(f"\ncandidates={s['total']} {s['by_tier']}")
            if payload["stale_in_progress"]:
                print("stale_in_progress: " + ", ".join(payload["stale_in_progress"])
                      + "（可用 rollback --run <id> 自愈，或人工复位）")
            print("plan 只读：未写入任何文件（候选分级见规格 §5）")
        return int(ExitCode.OK)


class ApplyOperation(Operation):
    """GATE 全量 + 唯一一次 auto-apply。"""

    judges_suspend = True
    creates_evidence_root = True
    judges_hash_kill = True

    def preflight(self, ctx: Ctx) -> None:
        _ReadonlyPreflightMixin._shape_and_version(ctx, need_git=True)
        if ctx.er is None:
            raise Refused("missing_evidence_root", "apply 必须带 --evidence-root（规格 §6）")

    def baseline(self, ctx: Ctx) -> baseline_mod.Baseline:
        state = git_state(ctx.vault)
        ctx.head_before = state["head"]
        return baseline_mod.capture(ctx.vault, ctx.tools_pack,
                                    git={"head": state["head"], "clean": not state["dirty"]})

    def execute(self, ctx: Ctx, base: baseline_mod.Baseline) -> int:
        return apply_mod.execute(ctx, base)
