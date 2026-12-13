#!/usr/bin/env python3
"""DoD 4 · 回滚演练（规格 §10.4「DoD 4」命令块逐字复刻 + S4 判据 1–4）。

独立可跑：`python3 tests/acceptance/dod_rollback_idempotent.py` → 0 PASS / 非 0 FAIL。
只用标准库；产物写 `${WIKIPARA_FIXTURE_ROOT:-/tmp/wikipara-fixtures}/dod4`；`KEEP=1` 保留现场。

断言链：
  apply → 0 → 记录寻址恰好 1 条 → `json.tool` 通过 → rollback → 0 → 再 rollback → 0
  且日志行数不变、`git status` 不变（幂等）→ `rolled_back is True` 且
  `rollback_result == "succeeded"` 且 `outcome` 未被改写；两类恢复（已有 → restore、
  新建 → rm）各自命中；只读副本（444/555）下 rollback 仍 0；回滚后 verify 一致。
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

from lib import evidence, jsonio, paths as paths_mod, skillpack  # noqa: E402

FIX = fresh_root("dod4")
W = FIX / "W"
ER = FIX / "ER"
MAINT = str(PACK / "scripts" / "maintenance.py")
FAILURES: "list[str]" = []


def purge(root: Path) -> None:
    """fixture 里有只读运行时副本（S6），必须先解锁再删。"""
    skillpack.rmtree_writable(root)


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


def files(root: Path) -> "set[str]":
    return {p.relative_to(root).as_posix() for p in root.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(root).parts}


def vid() -> str:
    return paths_mod.vault_id(W)


def log_lines() -> int:
    log = evidence.log_path(ER, vid())
    return len(log.read_text(encoding="utf-8").splitlines()) if log.is_file() else 0


def maintenance(cmd: str, *extra: str) -> subprocess.CompletedProcess:
    """rollback / verify 的 run_id 一律走 `--run`（规格 §6 的 CLI 形态）。"""
    return py(MAINT, cmd, "--vault", str(W), "--evidence-root", str(ER), *extra)


def prepare() -> None:
    check("0a create_vault 成功",
          py(str(PACK / "scripts" / "create_vault.py"), "--vault", str(W),
             "--with-snapshot").returncode == 0)
    git(W, "init", "-q")
    git(W, "add", "-A")
    git(W, "commit", "-qm", "baseline")
    check("0b install 成功",
          py(MAINT, "install", "--vault", str(W), "--source", str(PACK)).returncode == 0)
    git(W, "add", "-A")
    git(W, "commit", "-qm", "install runtime copy")
    # 两类改写都要出现：已有 index 变 stale + 新目录缺 index
    (W / "raw" / "notes" / "Extra.md").write_text("# extra\n", encoding="utf-8")
    (W / "raw" / "projects" / "Sub").mkdir(parents=True)
    (W / "raw" / "projects" / "Sub" / "Deep.md").write_text("# deep\n", encoding="utf-8")
    git(W, "add", "-A")
    git(W, "commit", "-qm", "clean baseline before rollback drill")


def main() -> int:
    if os.environ.get("KEEP") != "1":
        purge(FIX)
    FIX.mkdir(parents=True, exist_ok=True)
    prepare()

    # ---- apply ----
    r = maintenance("apply", "--json")
    if not check("1 apply → 0", r.returncode == 0, r.stderr.strip()[:200]):
        return finish()
    rec = json.loads(r.stdout)
    rid = rec["run_id"]
    rebuilt = rec["evidence_surface"]["indexes_rebuilt"]
    check("1b 一次运行同时产生「已有 index」与「新建 index」两类改写",
          "raw/notes/index.md" in rebuilt and "raw/projects/Sub/index.md" in rebuilt, str(rebuilt))

    # ---- 记录寻址（规格原断言写法）----
    VID = sh(sys.executable, "-c",
             "import hashlib,pathlib,sys;"
             "print(hashlib.sha256(str(pathlib.Path(sys.argv[1]).resolve()).encode()).hexdigest()[:12])",
             str(W)).stdout.strip()
    check("2a vault_id 与 §2 算法一致", VID == vid(), VID)
    hits = sorted(p for p in (ER / VID).rglob(f"{rid}.json"))
    check("2b 记录寻址命中恰好 1 条", len(hits) == 1, str([str(h) for h in hits]))
    if not hits:
        return finish()
    rec_path = hits[0]
    check("2c python3 -m json.tool 通过", sh(sys.executable, "-m", "json.tool", str(rec_path)).returncode == 0)
    check("2d 路径 = <ER>/<vid>/<head_before>/<run_id>.json",
          rec_path.parent.name == rec["head_before"] and rec_path.parent.parent.name == VID)
    head_before = rec["head_before"]

    # ---- rollback 第一次 ----
    er_files_before = files(ER)
    r = maintenance("rollback", "--run", rid, "--json")
    check("3 rollback → 0", r.returncode == 0, r.stderr.strip()[:200])
    rep = json.loads(r.stdout) if r.stdout.strip() else {}
    check("3a 已有 index 走 git restore", "raw/notes/index.md" in rep.get("restored", []),
          str(rep.get("restored")))
    check("3b 新建 index 走 rm", "raw/projects/Sub/index.md" in rep.get("removed", []),
          str(rep.get("removed")))
    # 规格 §8.3：index.md 是派生物，正确性由 --check 判定，不参与逐字节比对；
    # 逐字节比对适用于非派生文件——这里再造一条 AGENTS.md 改写记录来钉 restore 语义。
    agents = W / "AGENTS.md"
    agents_before = git(W, "show", f"{head_before}:AGENTS.md").stdout
    agents.write_text(agents_before + "\n<!-- rewritten by the run -->\n", encoding="utf-8")
    doc0 = json.loads(rec_path.read_text(encoding="utf-8"))
    doc0["rolled_back"] = None
    doc0["rollback_result"] = None
    doc0["applied"].append({"action": "probe", "target": "AGENTS.md",
                            "planned": [], "files_changed": ["AGENTS.md"]})
    jsonio.write_json(rec_path, doc0)
    rb = maintenance("rollback", "--run", rid, "--json")
    check("3c 非派生文件 restore 后逐字节等于 head_before",
          rb.returncode == 0 and agents.read_text(encoding="utf-8") == agents_before,
          (rb.stderr or "")[:120])
    after = json.loads(rec_path.read_text(encoding="utf-8"))
    check("3d rolled_back is True", after.get("rolled_back") is True)
    check("3e rollback_result == succeeded", after.get("rollback_result") == "succeeded")
    check("3f outcome 未被改写", after.get("outcome") == rec["outcome"],
          f"{rec['outcome']} -> {after.get('outcome')}")
    check("3g status / exit_code / recorded_at 未被改写",
          after.get("status") == rec["status"] and after.get("exit_code") == rec["exit_code"]
          and after.get("recorded_at") == rec["recorded_at"])
    check("3h 回滚后 --check 不新增 missing/stale（收尾重建生效）",
          py(str(PACK / "scripts" / "update_indexes.py"), "--vault", str(W), "--check").returncode == 0)

    # ---- 残留清除（非 index 的新建文件必须真消失）----
    stray = W / "wiki" / "Stray-Redirect.md"
    stray.write_text("# half written\n", encoding="utf-8")
    doc = json.loads(rec_path.read_text(encoding="utf-8"))
    doc["rolled_back"] = None
    doc["rollback_result"] = None
    doc["applied"].append({"action": "probe", "target": "wiki/Stray-Redirect.md",
                           "planned": [], "files_changed": ["wiki/Stray-Redirect.md"]})
    jsonio.write_json(rec_path, doc)
    r = maintenance("rollback", "--run", rid, "--json")
    check("4 rm 路径不留残留（非派生文件消失）",
          r.returncode == 0 and not stray.exists(), str(json.loads(r.stdout).get("removed")))

    # ---- rollback 第二次（幂等）----
    st1 = git(W, "status", "--porcelain").stdout
    lines1 = log_lines()
    er2 = files(ER)
    r = maintenance("rollback", "--run", rid)
    check("5 重复 rollback → 0", r.returncode == 0, r.stderr.strip()[:200])
    check("5a 报 already rolled back", "already rolled back" in r.stdout)
    check("5b 日志行数不变（无第二条）", log_lines() == lines1, f"{lines1} -> {log_lines()}")
    check("5c git status 不变", git(W, "status", "--porcelain").stdout == st1)
    check("5d 证据根文件集合不变（不新增证据文件）", files(ER) == er2)
    check("5e 证据根 porcelain 为空", git(ER, "status", "--porcelain").stdout.strip() == "")
    check("5f 证据根含回滚提交", f"rollback: {rid}" in git(ER, "log", "--oneline").stdout,
          git(ER, "log", "--oneline").stdout.strip().splitlines()[0])
    blocks = [b for b in [l for l in evidence.log_path(ER, vid()).read_text(encoding="utf-8").splitlines()
              if l.startswith("## ")] if b.startswith(f"## {rid}")]
    ev_ok = True
    text = evidence.log_path(ER, vid()).read_text(encoding="utf-8")
    cur, groups = None, []
    for line in text.splitlines():
        if line.startswith("## "):
            cur = [line]
            groups.append(cur)
        elif cur is not None:
            cur.append(line)
    mine = [g for g in groups if g[0].startswith(f"## {rid}")]
    ev_ok = bool(mine) and all(len([l for l in g if l.startswith("- Evidence:")]) == 1 for g in mine)
    check("5g 每条本 run 日志条目内 Evidence 行恰 1 条", ev_ok, f"{len(mine)} 条目")

    # ---- 只读副本（判据 4）----
    # apply 要求干净树：回滚后由调用者提交（R3——skill 不代 commit 目标库）
    git(W, "add", "-A")
    git(W, "commit", "-qm", "owner commits post-rollback indexes")
    r = maintenance("apply", "--json")
    if check("6 第二轮 apply → 0", r.returncode == 0, r.stderr.strip()[:200]):
        rid2 = json.loads(r.stdout)["run_id"]
        copy = W / ".agents" / "skills" / "wikipara"
        for f in list(copy.rglob("*")) + [copy]:
            f.chmod(0o444 if f.is_file() else 0o555)
        try:
            r2 = maintenance("rollback", "--run", rid2)
            check("6a 副本 444/555 下 rollback → 0", r2.returncode == 0, r2.stderr.strip()[:200])
        finally:
            for f in list(copy.rglob("*")) + [copy]:
                f.chmod(0o755 if f.is_dir() else 0o644)

    # ---- verify 与回滚后现状 ----
    r = maintenance("verify", "--run", rid, "--json")
    ok = r.returncode == 0 and json.loads(r.stdout)["verify_result"] == "consistent"
    check("7 verify 回滚后的库 → 一致（0）", ok, r.stdout[:120] if r.stdout else r.stderr[:120])
    check("8 ER 内无 install-* 记录（install 不写 ER）",
          not list(ER.rglob("install-*.json")))

    if os.environ.get("KEEP") != "1":
        purge(FIX)
    return finish()


def finish() -> int:
    print("\n== dod_rollback_idempotent:", "PASS" if not FAILURES else f"FAIL ({len(FAILURES)})")
    for f in FAILURES:
        print("   -", f)
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
