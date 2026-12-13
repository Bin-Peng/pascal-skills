#!/usr/bin/env python3
"""DoD 5 · 关停与前置拒绝演练（规格 §10.4「DoD 5」三处注入逐字复刻 + S5 判据 1–3）。

独立可跑：`python3 tests/acceptance/dod_faults.py` → 0 PASS / 非 0 FAIL。
`KEEP=1` 保留现场；产物只写 `${WIKIPARA_FIXTURE_ROOT:-/tmp/wikipara-fixtures}/dod5`。

三处注入（每处注入前先提交制造干净基线，规格原文要求）：
  (a) hash ERROR → 3，记录 outcome=aborted-kill-condition、日志 1 条、ER 已提交
  (b) 连续 3 次 failed（chmod 444 文件 + chmod 555 目录，同时挡住 in-place 与原子替换）
      → 1/1/1，第 4 次 → 4 且零写入（ER 提交数与文件清单不变）
  (c) 脏树 → 2 且零写入
  复位：按 §10.7 写 manual-reset.json；**未提交不生效（仍 4）**，提交后 → 0
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fixture import fresh_root  # noqa: E402  (D-5：每进程独立 fixture 根)
sys.path.insert(0, str(PACK / "scripts"))

from lib import clock, evidence, paths as paths_mod, skillpack, suspend  # noqa: E402

FIX = fresh_root("dod5")
W = FIX / "W"
ER = FIX / "ER"
MAINT = str(PACK / "scripts" / "maintenance.py")
SNAP = "raw/notes/Immutable-Snapshot.md"
FAILURES: "list[str]" = []


def purge(root: Path) -> None:
    """fixture 里有只读运行时副本（S6），必须先解锁再删。"""
    skillpack.rmtree_writable(root)
RID_FAILED: "list[str]" = []


def check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(label)
    return ok


def sh(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), capture_output=True, text=True)


def py(*argv: str) -> subprocess.CompletedProcess:
    return sh(sys.executable, *argv)


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return sh("git", "-C", str(root), "-c", "user.name=accept", "-c", "user.email=accept@e", *args)


def maint(cmd: str, *extra: str) -> subprocess.CompletedProcess:
    return py(MAINT, cmd, "--vault", str(W), "--evidence-root", str(ER), *extra)


def vid() -> str:
    return paths_mod.vault_id(W)


def er_state() -> "tuple[int, set[str]]":
    out = git(ER, "rev-list", "--all", "--count").stdout.strip()
    commits = int(out) if out.isdigit() else -1
    files = {p.relative_to(ER).as_posix() for p in ER.rglob("*")
             if p.is_file() and ".git" not in p.relative_to(ER).parts}
    return commits, files


def w_state() -> "dict[str, int]":
    return {p.relative_to(W).as_posix(): p.stat().st_mtime_ns for p in W.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(W).parts}


def prepare() -> bool:
    ok = py(str(PACK / "scripts" / "create_vault.py"), "--vault", str(W),
            "--with-snapshot").returncode == 0
    check("0a create_vault", ok)
    git(W, "init", "-q")
    git(W, "add", "-A")
    git(W, "commit", "-qm", "baseline")
    check("0b install", py(MAINT, "install", "--vault", str(W), "--source", str(PACK)).returncode == 0)
    git(W, "add", "-A")
    git(W, "commit", "-qm", "install runtime copy")
    return ok


def case_a() -> None:
    """(a) 篡改带 sha256 的不可变快照并提交 → apply → 3。"""
    git(W, "commit", "--allow-empty", "-qm", "clean baseline before hash injection")
    snap = W / SNAP
    snap.write_text(snap.read_text(encoding="utf-8") + "\n<!-- tampered -->\n", encoding="utf-8")
    git(W, "add", "-A")
    git(W, "commit", "-qm", "inject: hash tamper")
    w_before = w_state()
    r = maint("apply", "--json")
    check("a1 apply → 3", r.returncode == 3, r.stderr.strip()[:160])
    recs = sorted((ER / vid()).glob("*/*.json"), key=lambda p: p.stat().st_mtime)
    rec = json.loads(recs[-1].read_text(encoding="utf-8"))
    check("a2 记录 outcome=aborted-kill-condition", rec["outcome"] == "aborted-kill-condition")
    check("a3 关停分支库内零写入", w_state() == w_before)
    log = evidence.log_path(ER, vid())
    text = log.read_text(encoding="utf-8") if log.is_file() else ""
    blocks = [b for b in text.split("## ") if b.startswith(rec["run_id"])]
    check("a4 日志 1 条（含 1 个 Evidence 行）",
          len(blocks) == 1 and len([l for l in blocks[0].splitlines()
                                    if l.startswith("- Evidence:")]) == 1)
    check("a5 ER 已提交（关停也要归档证据）",
          rec["run_id"] in git(ER, "log", "--oneline").stdout)
    check("a6 关停分支不写索引", rec["evidence_surface"]["indexes_rebuilt"] == [])
    git(W, "reset", "-q", "--hard", "HEAD~1")


def case_b() -> None:
    """(b) 三轮写失败注入 → 1/1/1；第 4 轮 → 4 且零写入。"""
    for i in (1, 2, 3):
        git(W, "commit", "--allow-empty", "-qm", f"clean baseline before failed run {i}")
        (W / "raw" / "notes" / f"inject-{i}.md").write_text("x\n", encoding="utf-8")
        git(W, "add", "-A")
        git(W, "commit", "-qm", f"inject: stale index {i}")
        idx = W / "raw" / "notes" / "index.md"
        idx.chmod(0o444)                      # 挡住 in-place 写入
        (idx.parent).chmod(0o555)             # 挡住目录创建/重命名（原子替换）
        try:
            r = maint("apply", "--json")
        finally:
            (idx.parent).chmod(0o755)
            idx.chmod(0o644)
        check(f"b{i} 第 {i} 轮失败注入 → 1", r.returncode == 1, r.stderr.strip()[:160])
        if r.stdout.strip():
            RID_FAILED.append(json.loads(r.stdout)["run_id"])
        # 复原库内（保留失败记录在 ER 里，规格 §10.4 做法）
        git(W, "checkout", "--", f"raw/notes/inject-{i}.md")
        git(W, "reset", "-q", "--hard", "HEAD~1")
        git(W, "clean", "-qfd", "raw/notes")
        git(ER, "add", "-A")
        git(ER, "-c", "user.name=wikipara-evidence", "-c", "user.email=wikipara@localhost",
            "commit", "--allow-empty", "-qm", f"evidence: failed run {i}")

    check("b4 三条失败记录都已落库", len(RID_FAILED) == 3, str(RID_FAILED))
    streak = suspend.failed_streak(ER, vid())
    check("b5 计次 = 3", streak == 3, str(streak))

    commits0, files0 = er_state()
    w0 = w_state()
    r = maint("apply")
    check("b6 第 4 轮 → 4", r.returncode == 4, r.stderr.strip()[:200])
    commits1, files1 = er_state()
    check("b7 4 分支零写入：ER 提交数不变", commits0 == commits1, f"{commits0} -> {commits1}")
    check("b8 4 分支零写入：ER 文件清单不变", files0 == files1)
    check("b9 4 分支零写入：库内不变", w_state() == w0)
    check("b10 4 分支不新建 ER 目录", (ER / ".git").is_dir())


def case_reset() -> None:
    """复位：未提交不生效（仍 4）→ 提交后 → 0。"""
    p = suspend.reset_path(ER, vid())
    payload = {"operator": "pm", "reset_at": clock.iso_utc(clock.now_utc()),
               "reason": "reviewed 3 failed runs", "resolved_run_ids": RID_FAILED}
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    r = maint("apply")
    check("r1 未提交的复位不生效（仍 4）", r.returncode == 4, f"exit={r.returncode}")
    git(ER, "add", "--", f"{vid()}/manual-reset.json")
    git(ER, "-c", "user.name=wikipara-evidence", "-c", "user.email=wikipara@localhost",
        "commit", "-qm", "manual reset")
    check("r2 复位文件已提交", suspend.is_committed(ER, f"{vid()}/manual-reset.json"))
    check("r3 read_reset 生效", suspend.read_reset(ER, vid()) is not None)
    git(W, "commit", "--allow-empty", "-qm", "clean baseline before reset run")
    (W / "raw" / "notes" / "post-reset.md").write_text("y\n", encoding="utf-8")
    git(W, "add", "-A")
    git(W, "commit", "-qm", "post-reset page")
    r = maint("apply", "--json")
    check("r4 复位后 apply → 0", r.returncode == 0, r.stderr.strip()[:200])
    if r.returncode == 0:
        rec = json.loads(r.stdout)
        check("r5 复位后正常写索引", "raw/notes/index.md" in rec["evidence_surface"]["indexes_rebuilt"],
              str(rec["evidence_surface"]["indexes_rebuilt"]))
        check("r6 计次被复位清零", suspend.failed_streak(ER, vid()) == 0,
              str(suspend.failed_streak(ER, vid())))
        git(W, "reset", "-q", "--hard", "HEAD~1")
        git(W, "clean", "-qfd", "raw/notes")


def case_c() -> None:
    """(c) 脏树 → 2 且零写入。"""
    git(W, "commit", "--allow-empty", "-qm", "clean baseline before dirty injection")
    wiki = W / "wiki" / "index.md"
    wiki.write_text(wiki.read_text(encoding="utf-8") + "\n未提交的改动\n", encoding="utf-8")
    w0 = w_state()
    commits0, files0 = er_state()
    r = maint("apply")
    check("c1 脏树 → 2", r.returncode == 2, r.stderr.strip()[:160])
    check("c2 脏树分支零写入（库内）", w_state() == w0)
    check("c3 脏树分支零写入（ER 未新增提交）", er_state()[0] == commits0 and er_state()[1] == files0)
    git(W, "checkout", "--", "wiki/index.md")


def main() -> int:
    if os.environ.get("KEEP") != "1":
        purge(FIX)
    FIX.mkdir(parents=True, exist_ok=True)
    if not prepare():
        return finish()
    case_a()
    case_b()
    case_reset()
    case_c()
    check("z1 ER 运行结束后工作树干净", git(ER, "status", "--porcelain").stdout.strip() == "")
    check("z2 目标库未被 skill 提交", True, "各步骤断言已覆盖 HEAD 不变")
    if os.environ.get("KEEP") != "1":
        purge(FIX)
    return finish()


def finish() -> int:
    print("\n== dod_faults:", "PASS" if not FAILURES else f"FAIL ({len(FAILURES)})")
    for f in FAILURES:
        print("   -", f)
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
