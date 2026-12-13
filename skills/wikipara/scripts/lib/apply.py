"""auto-apply 执行 + T4–T9 时序 + m-verify 回归判定（技术方案 §5.1/§6.1；规格 §7/§8.2）。

切片归属：S3。

写边界：只写两类东西——`<W>` 内的 `index.md`（一律经 `indexing.write_index` 唯一入口，
`raw/secret/index.md` 在那一层就被拒）与 `<ER>` 内的记录/日志。**绝不 commit 目标库**
（R3：commit 权归库所有者）；库内零过程产物（规格 §7）。

时序（§5.1，与判据逐条对应）：
  T4 write_record(v1: status=in_progress, outcome=null)
  T5 逐个 index.md：先移入 files_changed 并原子替换记录 → 再写文件 → 再替换记录
     （§6.1：进程被杀也留下「可能已写」路径，rollback 按 changed ∪ planned 处理）
  T6 m-verify（复跑两个工具，相对基线判回归；WARN 棘轮只记录）
  T7 write_record(终态) → T8 append_log（单次写）→ T9 commit_root（显式路径，O7/R15）
三条终态分支（succeeded / pending-approval-only / failed / aborted-kill-condition）同序（O8）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

from lib import baseline as baseline_mod
from lib import candidates as candidates_mod
from lib import clock, evidence, indexing
from lib.errors import Aborted, Failed

CRASH_AFTER_ENV = evidence.CRASH_AFTER_ENV
_DEFAULT_KILL = {"hash"}          # 规格 §5 不变式：hash 类 ERROR 必须是 kill 来源


def _dir_of_index(rel: str) -> Path:
    parts = Path(rel).parts
    return Path(*parts[:-1]) if len(parts) > 1 else Path(".")


def _crash_after():
    raw = os.environ.get(CRASH_AFTER_ENV, "")
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _load_lint_module(ctx):
    """从**实际执行的那份工具**读注册表（O3 口径）。

    先置 `sys.dont_write_bytecode`：否则 importlib 会在运行时副本里写
    `scripts/__pycache__/` —— 那是库内过程产物，规格 §7 明令禁止。
    """
    script = Path(ctx.tools_pack) / "scripts" / "lint_content.py"
    if not script.is_file():
        return None
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("wikipara_lint_registry", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None
    finally:
        sys.dont_write_bytecode = saved


def kill_categories(ctx) -> "set[str]":
    """kill 判定不看类别名字面，看注册表的 `kill_condition`（§8.1）。
    读不到注册表时退回规格不变式（hash），绝不静默放过。"""
    mod = _load_lint_module(ctx)
    reg = getattr(mod, "CATEGORY_REGISTRY", None) if mod else None
    if isinstance(reg, dict):
        return {c for c, v in reg.items()
                if isinstance(v, dict) and v.get("kill_condition") is True}
    return set(_DEFAULT_KILL)


def registered_categories(ctx) -> "set[str]":
    mod = _load_lint_module(ctx)
    reg = getattr(mod, "CATEGORY_REGISTRY", None) if mod else None
    return set(reg) if isinstance(reg, dict) else set()


def index_targets(ctx, ui: dict) -> "list[str]":
    """基线 update_indexes 报出的 missing/stale（secret 条目在引擎侧已分离，不会进来）。
    `--path` 只收窄 auto-apply（规格 §6 R13）。"""
    targets = list(ui.get("missing", [])) + list(ui.get("stale", []))
    if ctx.rel_paths:
        targets = [t for t in targets if candidates_mod.in_scope(t, ctx.rel_paths)]
    return sorted(set(targets))


def _log_entry(ctx, outcome: str, exit_code: int, record_path: Path,
               rebuilt: "list[str]", note: str = "") -> str:
    lines = [
        f"## {ctx.run_id} · {outcome}",
        f"- When: {clock.iso_utc(clock.now_utc())}",
        f"- Vault: {ctx.vault} (vault_id={ctx.vid})",
        f"- Head: {ctx.head_before}",
        f"- Evidence: {record_path}",
        f"- Exit: {exit_code}",
        f"- Indexes rebuilt: {', '.join(rebuilt) if rebuilt else '(none)'}",
    ]
    if note:
        lines.append(f"- Note: {note}")
    return "\n".join(lines) + "\n"


def finish(ctx, outcome: str, exit_code: int, note: str = "") -> Path:
    """T7 → T8 → T9。日志追加失败或 ER 提交失败 → 改判 failed（证据不一致）。"""
    rec = ctx.record
    rebuilt = list(rec["evidence_surface"]["indexes_rebuilt"])
    evidence.assert_no_secret_index(rebuilt)                    # O2 守卫
    evidence.mark_finished(ctx, rec, outcome, exit_code)
    rp = evidence.write_record(ctx, rec)
    logged = evidence.append_log(ctx, _log_entry(ctx, outcome, exit_code, rp, rebuilt, note))
    rec["evidence_surface"]["log_appended"] = logged
    if not logged:
        evidence.mark_finished(ctx, rec, "failed", int(Failed.code))
        evidence.write_record(ctx, rec)
        raise Failed("log_append_failed",
                     f"维护日志追加失败：{evidence.log_path(ctx.er, ctx.vid)}")
    rec["evidence_commit"] = "ok"
    evidence.write_record(ctx, rec)                             # 同一份文件，不新增（规格 §7）
    try:
        evidence.commit_root(ctx, f"run: {ctx.run_id} {rec['outcome']}", ctx.record_paths)
    except Failed as exc:
        rec["evidence_commit"] = "failed"
        evidence.mark_finished(ctx, rec, "failed", int(Failed.code))
        evidence.write_record(ctx, rec)
        try:                                  # 尽力把失败证据也归档（§5.3）
            evidence.commit_root(ctx, f"run: {ctx.run_id} failed", ctx.record_paths)
        except Failed:
            pass
        raise Failed("evidence_commit_failed", str(exc))
    return rp


def m_verify(ctx, base) -> "tuple[dict, list[str]]":
    """复跑两个工具，相对基线判回归（§8.1）：新增 ERROR / missing / stale → failed；WARN 只记录。"""
    post = baseline_mod.capture(ctx.vault, ctx.tools_pack, git=base.git)

    def keys(lint: dict, sev: str) -> "set[tuple[str, str]]":
        return {(f.get("category", ""), f.get("path", ""))
                for f in lint.get("findings", []) if f.get("severity") == sev}

    regressions: "list[str]" = []
    new_errors = sorted(keys(post.lint, "ERROR") - keys(base.lint, "ERROR"))
    if new_errors:
        regressions.append("新增 ERROR: " + ", ".join("/".join(k) for k in new_errors))
    for key in ("missing", "stale"):
        grew = set(post.update_indexes.get(key, [])) - set(base.update_indexes.get(key, []))
        if grew:
            regressions.append(f"新增 {key}: " + ", ".join(sorted(grew)))
    new_warns = sorted(keys(post.lint, "WARN") - keys(base.lint, "WARN"))     # 棘轮：只记录

    post_check = {
        "tools_pack": post.tools_pack,
        "captured_at": post.captured_at,
        "update_indexes": post.update_indexes,
        "lint": {k: v for k, v in post.lint.items() if k != "findings"},
        "regressions": regressions,
        "new_warnings": ["/".join(k) for k in new_warns],
    }
    for run in post.tools:
        ctx.record["commands"].append({"argv": run.argv, "exit_code": run.exit_code})
    return post_check, regressions


def _report(ctx, rp: Path, code: int) -> int:
    rec = ctx.record
    if ctx.as_json:
        print(json.dumps(rec, ensure_ascii=False, indent=2))
    else:
        print(f"outcome={rec['outcome']} run_id={ctx.run_id} exit={code}")
        print(f"record={rp}")
        for c in rec["candidates"]:
            print(f"  {c['tier']:24s} {c['type']:20s} {c['target']}")
        if rec["blocking"]:
            print("blocking 归口（需库所有者审批，规格 §5）：")
            for b in rec["blocking"]:
                print(f"  {b['tier']} {b['type']} {b['target']}")
    return code


def blocking_split(ctx) -> "tuple[list, list]":
    """R1 + §4.1 语义 2：拆出真正的 blocking，secret 目标归 advisory。
    只有 blocking 非空才触发 pending-approval-only（规格 §5 不变式 B1）。"""
    if not getattr(ctx, "intent", None):
        return [], []
    cands = candidates_mod.blocking_candidates(ctx.intent["kind"], ctx.intent["paths"])
    return ([c for c in cands if c.tier == candidates_mod.TIER_BLOCKING],
            [c for c in cands if c.tier != candidates_mod.TIER_BLOCKING])


def execute(ctx, base) -> int:
    """⑦ apply 执行体。GATE 已通过，从这里才开始有任何写入。"""
    ui = dict(base.update_indexes)
    blocking, advisory_from_intent = blocking_split(ctx)
    cands = candidates_mod.collect(ctx.vault, ui, base.lint.get("findings", []),
                                   narrowed=bool(ctx.rel_paths), paths=ctx.rel_paths)
    cands = candidates_mod._dedupe(cands + advisory_from_intent)
    rec = ctx.record
    rec["candidates"] = [c.as_dict() for c in cands]
    rec["commands"] = [{"argv": r.argv, "exit_code": r.exit_code} for r in base.tools]
    rec["blocking"] = [c.as_dict() for c in blocking]
    if ctx.er is not None:
        rec["stale_in_progress"] = evidence.stale_unfinished(ctx.er, ctx.vid)

    registry = registered_categories(ctx)
    if registry:
        rec["unknown_categories"] = sorted(
            {f["category"] for f in base.lint.get("findings", [])
             if f.get("severity") == "ERROR" and f.get("category") not in registry})

    evidence.write_record(ctx, rec)                              # T4

    # ---- ⑥ hash 类 ERROR → Aborted(3)（写记录 + 日志 + ER 提交，O8）----
    kills = kill_categories(ctx)
    kill_hits = [f for f in base.lint.get("findings", [])
                 if f.get("severity") == "ERROR" and f.get("category") in kills]
    if kill_hits:
        rec["evidence_surface"]["indexes_rebuilt"] = []
        rec["applied"] = [{"action": "none", "target": "", "planned": [], "files_changed": []}]
        note = "kill condition: " + ", ".join(sorted({f.get("path", "") for f in kill_hits}))
        try:
            finish(ctx, "aborted-kill-condition", int(Aborted.code), note=note)
        except Failed:
            pass
        raise Aborted("hash_kill_condition", note)

    # ---- 阻断型内容写入请求 → pending-approval-only（库内零写入，规格 §5/§8.2）----
    if rec["blocking"]:
        rec["applied"] = [{"action": "none", "target": "", "planned": [], "files_changed": []}]
        rec["evidence_surface"]["indexes_rebuilt"] = []          # 阻断型恒 []
        rp = finish(ctx, "pending-approval-only", 0,
                    note="正文/删除/移动/归档需库所有者审批（规格 §5）")
        return _report(ctx, rp, 0)

    # ---- auto-apply：唯一一次索引重建（T5）----
    targets = index_targets(ctx, ui)
    applied = {"action": "rebuild-index", "target": "index.md",
               "planned": list(targets), "files_changed": []}
    rec["applied"] = [applied]
    evidence.write_record(ctx, rec)                              # 带 planned 的 T4 修订版

    crash_at = _crash_after()
    for i, rel in enumerate(targets, start=1):
        directory = ctx.vault / _dir_of_index(rel)
        text = indexing.render(ctx.vault, directory)
        applied["planned"] = [p for p in applied["planned"] if p != rel]
        applied["files_changed"].append(rel)
        evidence.write_record(ctx, rec)                           # 先记账，再落盘（§6.1）
        try:
            indexing.write_index(ctx.vault, directory, text)
        except OSError as exc:
            # 写失败 → failed；剩余目标留在 planned 里，使 rollback 可按 changed ∪ planned 处理
            applied["planned"] = [p for p in targets[i:]]
            rec["evidence_surface"]["indexes_rebuilt"] = sorted(applied["files_changed"])
            try:
                rp = finish(ctx, "failed", int(Failed.code),
                            note=f"index write failed on {rel}: {exc.strerror or exc}")
            except Failed:
                raise
            return _report(ctx, rp, int(Failed.code))
        evidence.write_record(ctx, rec)
        if crash_at is not None and i >= crash_at:
            os._exit(70)                                          # 测试注入：停在 in_progress

    rebuilt = sorted(applied["files_changed"])
    rec["evidence_surface"]["indexes_rebuilt"] = rebuilt          # 与实际改写集合同源
    post_check, regressions = m_verify(ctx, base)
    rec["post_check"] = post_check
    if rec["unknown_categories"]:
        regressions = regressions + ["未知 ERROR 类别: " + ", ".join(rec["unknown_categories"])]
    if regressions:
        rp = finish(ctx, "failed", int(Failed.code), note="; ".join(regressions))
        return _report(ctx, rp, int(Failed.code))
    note = f"candidates={len(cands)}" + (" version_drift" if ctx.version_drift else "")
    rp = finish(ctx, "succeeded", 0, note=note)
    return _report(ctx, rp, 0)
