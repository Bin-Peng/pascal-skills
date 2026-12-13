"""统一前置门 GATE（技术方案 §4.2；规格 §6 / §8.2 / §15.6 的单一实现）。

切片归属：S2 交付 ①②③④ 的 plan 路（②挂起/⑤建 ER/⑥hash kill 在 S3–S5 落库）。

固定顺序（除参数位置外逐字；参数位置经业主确认——审批记录第 26 条）：
  ① 参数形态   —— argparse + CLI 的 check_params（在 maintenance.py；本模块不重复实现）
  ② 挂起判定   —— 仅 plan 带 --evidence-root / apply / upgrade（`judges_suspend`）
  ③ 前置       —— 形态 / 版本一致性 / 运行副本锁 / git / 干净树 / 空 HEAD（S2：形态+版本+锁）
  ④ 基线捕获   —— 只读；不可执行或不可解析 = Refused(2)
  ⑤ 建证据根   —— 仅 apply / upgrade，且仅当不存在（B2；S3）
  ⑥ hash kill  —— hash 类 ERROR → Aborted(3)（S5）
  ⑦ 执行
退出码只在本模块的 `run()` 里映射一次（异常 → ExitCode 的唯一出口）。

S2 已知边界（S3 收口）：
  - 版本一致性目前只做「声明 == 执行版本」，差异豁免/version_drift 计算随 lib/compliance.py 落库；
  - 形态检查暂住本模块，S3 抽到 lib/compliance.py（届时本文件只留门与顺序）。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from lib import baseline as baseline_mod
from lib import candidates as candidates_mod
from lib import clock, paths, skillpack
from lib.errors import (Aborted, Blocked, ExitCode, Failed, Refused,
                        Suspended, WikiparaError)

RUNTIME_COPY = Path(".agents") / "skills" / "wikipara"


@dataclass
class Ctx:
    vault: Path
    vid: str
    pack: Path                      # 当前执行的包根
    tools_pack: Path                # 基线/m-verify 用哪份工具（O3）
    argv: "list[str]" = field(default_factory=list)
    er: "Path | None" = None
    run_id: str = ""
    head_before: "str | None" = None
    rel_paths: "list[str]" = field(default_factory=list)
    started_at: datetime = field(default_factory=clock.now_utc)


class Operation:
    """子命令的实现体；GATE 只按开关调用它。"""

    judges_suspend: bool = False
    creates_evidence_root: bool = False
    judges_hash_kill: bool = False

    def preflight(self, ctx: Ctx) -> None:
        raise NotImplementedError

    def baseline(self, ctx: Ctx) -> baseline_mod.Baseline:
        raise NotImplementedError

    def execute(self, ctx: Ctx, base: baseline_mod.Baseline) -> int:
        raise NotImplementedError


def run(op: Operation, ctx: Ctx) -> int:
    """① 已在 CLI 完成；此处按 ②→⑦ 顺序推进，并把异常映射成唯一退出码。"""
    try:
        if op.judges_suspend:
            from lib import suspend  # noqa: WPS433  (S5 落库)
            suspend.check(ctx)          # type: ignore[attr-defined]
        op.preflight(ctx)
        base = op.baseline(ctx)
        if op.creates_evidence_root:
            from lib import evidence  # noqa: WPS433  (S3 落库)
            evidence.ensure_root(ctx)   # type: ignore[attr-defined]
        if op.judges_hash_kill:
            from lib import kill  # noqa: WPS433  (S5 落库)
            kill.check(base, ctx)       # type: ignore[attr-defined]
        return op.execute(ctx, base)
    except Refused as exc:
        print(f"refused[REFUSED]: {exc}", file=_stderr())
        return int(ExitCode.REFUSED)
    except Suspended as exc:
        print(f"refused[SUSPENDED]: {exc}", file=_stderr())
        return int(ExitCode.SUSPENDED)
    except Aborted as exc:
        print(f"aborted: {exc}", file=_stderr())
        return int(ExitCode.ABORTED)
    except Blocked as exc:
        return int(ExitCode.OK)
    except Failed as exc:
        print(f"failed: {exc}", file=_stderr())
        return int(ExitCode.FAILED)
    except WikiparaError as exc:            # 兜底：保持码表单一来源
        print(f"refused[{exc.code.name}]: {exc}", file=_stderr())
        return int(exc.code)


def _stderr():
    import sys
    return sys.stderr


# ---------------- ③ 前置（S2 版；S3 抽到 lib/compliance.py） ----------------

def load_manifest(pack: Path) -> dict:
    with open(Path(pack) / "default-manifest.json", "r", encoding="utf-8") as fh:
        return json.load(fh)


def declared_version(vault: Path, manifest: dict) -> "str | None":
    """读 AGENTS.md 的机读声明行；缺失/不可解析 → None。"""
    agents = Path(vault) / manifest["declaration"]["file"]
    if not agents.is_file():
        return None
    pattern = re.compile(manifest["declaration"]["pattern"])
    m = pattern.search(agents.read_text(encoding="utf-8"))
    return m.group(1) if m else None


def _forbidden_hits(vault: Path) -> "list[str]":
    hits: "list[str]" = []
    for rel in ("system", "docs/rules", "scripts", "runs", "maintenance-log.md"):
        if (vault / rel).exists():
            hits.append(rel)
    hits.extend(p.relative_to(vault).as_posix() for p in sorted(vault.glob("acceptance-*.md")))
    return hits


def verify_runtime_copy(vault: Path) -> Path:
    """运行副本必须存在且与其自带锁一致（规格 §4.1/§4.2；B-7 只对 plan/apply 拦）。"""
    copy = Path(vault) / RUNTIME_COPY
    if not copy.is_dir():
        raise Refused("runtime_copy_missing",
                      f"未安装运行时副本：{copy}（先执行 install）")
    lock_path = copy / "skills-lock.json"
    if not lock_path.is_file():
        raise Refused("runtime_copy_lock_missing", f"运行时副本缺 skills-lock.json：{copy}")
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    files = skillpack.locked_file_set(copy)
    if sorted(lock.get("files", {})) != sorted(files):
        raise Refused("lock_mismatch", "运行时副本锁文件集与覆盖集不一致（B1）")
    for rel in files:
        if lock["files"][rel] != skillpack.file_sha256(copy / rel):
            raise Refused("lock_mismatch", f"运行时副本内容被改动：{rel}")
    if lock.get("pack_digest") != skillpack.pack_digest(copy):
        raise Refused("lock_mismatch", "运行时副本 pack_digest 与锁不一致")
    return copy


def preflight_common(ctx: Ctx) -> None:
    """形态 → 版本一致性 → 运行副本锁（顺序显式，先撞者先报）。"""
    vault = ctx.vault
    manifest = load_manifest(ctx.pack)

    if not (vault / manifest["declaration"]["file"]).is_file():
        raise Refused("not_compliant_vault",
                      f"缺 {manifest['declaration']['file']}（规格 §3 最小形态）")
    for entry in manifest["directories"]:
        if entry.get("index") == "optional":
            continue
        d = vault / entry["path"]
        if not d.is_dir():
            raise Refused("not_compliant_vault", f"缺必需目录 {entry['path']}/（规格 §3）")
    hits = _forbidden_hits(vault)
    if hits:
        raise Refused("forbidden_path",
                      "库内出现具名规则/过程产物副本：" + ", ".join(hits) + "（规格 §3）")

    declared = declared_version(vault, manifest)
    if declared is None:
        raise Refused("declaration_unparsable",
                      "AGENTS.md 版本声明缺失或不可解析；先执行 upgrade --repair（规格 §15.3）")
    executing = manifest["skill_version"]
    if declared != executing:
        raise Refused("version_mismatch",
                      f"库声明 {declared} ≠ 执行版本 {executing}；先执行 upgrade（规格 §15.3）")

    ctx.tools_pack = verify_runtime_copy(vault)


def git_head(vault: Path) -> "str | None":
    """S3 用；S2 的 plan 不要求 git（规格 §4.4 表：plan 的 preflight 只查形态+版本+锁）。"""
    import subprocess
    try:
        proc = subprocess.run(["git", "-C", str(vault), "rev-parse", "HEAD"],
                              capture_output=True, text=True)
    except OSError:
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


# ---------------- plan 实现体 ----------------

class PlanOperation(Operation):
    judges_suspend = False          # 不带 --evidence-root 时不判挂起（规格 §6/§8.4）

    def __init__(self, *, output: "str | None", as_json: bool) -> None:
        self.output = output
        self.as_json = as_json

    def preflight(self, ctx: Ctx) -> None:
        preflight_common(ctx)

    def baseline(self, ctx: Ctx) -> baseline_mod.Baseline:
        return baseline_mod.capture(ctx.vault, ctx.tools_pack)

    def execute(self, ctx: Ctx, base: baseline_mod.Baseline) -> int:
        cands = candidates_mod.collect(
            ctx.vault, base.update_indexes, base.lint["findings"],
            narrowed=bool(ctx.rel_paths), paths=ctx.rel_paths)
        payload = {
            "command": "plan",
            "vault": str(ctx.vault),
            "vault_id": ctx.vid,
            "narrowed": bool(ctx.rel_paths),
            "candidates": [c.as_dict() for c in cands],
            "summary": candidates_mod.summarize(cands),
            "baseline": {
                "tools_pack": base.tools_pack,
                "update_indexes": {k: base.update_indexes[k] for k in ("checked", "missing", "stale")},
                "lint": {k: base.lint[k] for k in ("errors", "warnings", "findings_count")},
            },
            "stale_in_progress": [],       # S5（挂起/陈旧记录）落库后填入
            "evidence_root": str(ctx.er) if ctx.er else None,
        }
        if self.output:
            out = Path(self.output)
            out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
        if self.as_json or self.output:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for c in cands:
                print(f"{c.tier:24s} [{c.type}] {c.target}: {c.detail}")
            s = payload["summary"]
            print(f"\ncandidates={s['total']} {s['by_tier']}")
            print("plan 只读：未写入任何文件（候选分级见规格 §5）")
        return int(ExitCode.OK)
