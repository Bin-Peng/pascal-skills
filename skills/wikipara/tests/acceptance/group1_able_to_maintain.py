#!/usr/bin/env python3
"""验收组 1 · 能维护（规格 §10.1 全五步；技术方案 §11.2）。

独立可跑：`python3 tests/acceptance/group1_able_to_maintain.py` → 0 PASS / 非 0 FAIL。
只用标准库；产物写 `${WIKIPARA_FIXTURE_ROOT:-/tmp/wikipara-fixtures}/group1`，
`KEEP=1` 保留现场。

五步：
 1 骨架助手生成 <W>（断言无 system/）+ git init 并提交
 2 捕获基线（文件清单 + HEAD + update_indexes --check + lint）
 3 plan → 0，且目标库 git status 与文件清单不变（零写入）
 4 apply → 0，只发生 auto-apply 档的索引重建；verify 等价：复跑 --check 与 lint 无回归
 5 库外记录合法 JSON、evidence_surface 三键齐全、record_path 绝对；库内无过程产物
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fixture import fresh_root  # noqa: E402  (D-5：每进程独立 fixture 根)
sys.path.insert(0, str(PACK / "scripts"))
sys.path.insert(0, str(PACK / "tests" / "unit"))

from lib import paths as paths_mod, schema, skillpack  # noqa: E402

FIX = fresh_root("group1")
FAILURES: "list[str]" = []


def purge(root: Path) -> None:
    """fixture 里有只读运行时副本（S6），必须先解锁再删。"""
    skillpack.rmtree_writable(root)


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(label)


def run(argv: "list[str]", env: "dict | None" = None) -> subprocess.CompletedProcess:
    e = dict(os.environ)
    e.update(env or {})
    return subprocess.run([sys.executable, *argv], capture_output=True, text=True, env=e)


def git(w: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(w), "-c", "user.name=accept",
                           "-c", "user.email=accept@example.com", *args],
                          capture_output=True, text=True)


def snapshot(root: Path) -> "dict[str, tuple[int, str]]":
    out: "dict[str, tuple[int, str]]" = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and ".git" not in p.relative_to(root).parts:   # git 自更新 .git/index，非库内容
            st = p.stat()
            out[p.relative_to(root).as_posix()] = (st.st_mtime_ns,
                                                   hashlib.sha256(p.read_bytes()).hexdigest())
    return out


def main() -> int:
    if os.environ.get("KEEP") != "1":
        purge(FIX)
    FIX.mkdir(parents=True, exist_ok=True)
    w = FIX / "W"
    er = FIX / "ER"

    # ---- 步骤 1：骨架助手 + git 基线 ----
    r = run([str(PACK / "scripts" / "create_vault.py"), "--vault", str(w), "--with-snapshot"])
    check("1a create_vault 退出 0", r.returncode == 0, r.stderr.strip())
    check("1b 目标库无 system/", not (w / "system").exists())
    check("1c 无 docs/rules/", not (w / "docs" / "rules").exists())
    check("1d 无库内 scripts/", not (w / "scripts").exists())
    for d in ("inbox", "notes", "projects", "archive", "assets", "AIHome"):
        check(f"1e raw/{d}/index.md 存在", (w / "raw" / d / "index.md").is_file())
    check("1f raw/AIHome/Roles/index.md", (w / "raw" / "AIHome" / "Roles" / "index.md").is_file())
    check("1g raw/AIHome/Cron-Tasks/index.md",
          (w / "raw" / "AIHome" / "Cron-Tasks" / "index.md").is_file())
    check("1h raw/secret/index.md 不生成（可选）", not (w / "raw" / "secret" / "index.md").exists())
    git(w, "init", "-q")
    git(w, "add", "-A")
    check("1i git commit 基线", git(w, "commit", "-qm", "baseline").returncode == 0)

    # ---- install 运行时副本（§9.3 顺序：装完必须提交）----
    r = run([str(PACK / "scripts" / "maintenance.py"), "install", "--vault", str(w),
             "--source", str(PACK), "--json"])
    check("1j install 退出 0", r.returncode == 0, r.stderr.strip())
    git(w, "add", "-A")
    git(w, "commit", "-qm", "install runtime copy")

    # ---- 步骤 2：基线 ----
    head0 = git(w, "rev-parse", "HEAD").stdout.strip()
    snap0 = snapshot(w)
    ci = run([str(PACK / "scripts" / "update_indexes.py"), "--vault", str(w), "--check", "--json"])
    cl = run([str(PACK / "scripts" / "lint_content.py"), "--vault", str(w), "--json"])
    check("2a 基线 update_indexes 退出 0", ci.returncode == 0, ci.stdout.strip())
    check("2b 基线 lint 无 ERROR", cl.returncode == 0, cl.stdout[:200])

    # 使索引 stale（新内容页），但保持工作树干净
    (w / "raw" / "notes" / "New-Page.md").write_text("# New Page\n", encoding="utf-8")
    (w / "raw" / "projects" / "New-Project.md").write_text("# New Project\n", encoding="utf-8")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "add content pages")
    head1 = git(w, "rev-parse", "HEAD").stdout.strip()
    ci2 = run([str(PACK / "scripts" / "update_indexes.py"), "--vault", str(w), "--check", "--json"])
    check("2c 新页使 --check 报 stale（退出 1）", ci2.returncode == 1, ci2.stdout.strip())

    # ---- 步骤 3：plan 零写入 ----
    before_plan = snapshot(w)
    r = run([str(PACK / "scripts" / "maintenance.py"), "plan", "--vault", str(w),
             "--evidence-root", str(er), "--json"])
    check("3a plan 退出 0", r.returncode == 0, r.stderr.strip())
    check("3b plan 后目标库文件清单与 mtime 不变", snapshot(w) == before_plan)
    check("3c plan 后 git status 仍干净", git(w, "status", "--porcelain").stdout.strip() == "")
    check("3d plan 未创建证据根", not er.exists(), "规格 §6：plan 不创建、不 git init")
    if r.returncode == 0:
        payload = json.loads(r.stdout)
        tiers = {c["tier"] for c in payload["candidates"]}
        check("3e plan 候选含 auto-apply 索引重建", "auto-apply" in tiers, str(payload["summary"]))

    # ---- 步骤 4：apply ----
    before_apply = snapshot(w)
    r = run([str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(w),
             "--evidence-root", str(er), "--json"])
    check("4a apply 退出 0", r.returncode == 0, r.stderr.strip())
    vid = paths_mod.vault_id(w)
    hits = sorted((er / vid).glob("*/*.json")) if (er / vid).is_dir() else []
    check("4b 记录恰好一份", len(hits) == 1, str([str(h) for h in hits]))
    if not hits:
        return finish()
    rec = json.loads(hits[0].read_text(encoding="utf-8"))
    expected_rec = er / vid / head1 / f"{rec['run_id']}.json"
    check("4c 记录路径 = <ER>/<vault_id>/<head_before>/<run_id>.json",
          hits[0].resolve() == expected_rec.resolve(), str(hits[0]))
    check("4d 记录可被 json.tool 解析",
          subprocess.run([sys.executable, "-m", "json.tool", str(hits[0])],
                         capture_output=True).returncode == 0)
    s_rec = schema.load_schema(PACK / "schemas" / "record.schema.json")
    errs = schema.validate(s_rec, rec)
    check("4e 记录过 record.schema.json", not errs, str(errs[:3]))
    check("4f outcome=succeeded 且 status=finished",
          rec["outcome"] == "succeeded" and rec["status"] == "finished", rec["outcome"])

    snap_after = snapshot(w)
    changed = [name for name, val in snap_after.items() if before_apply.get(name) != val]
    rebuilt = rec["evidence_surface"]["indexes_rebuilt"]
    check("4g indexes_rebuilt == 实际改写的 index.md 集合", sorted(changed) == sorted(rebuilt),
          f"changed={changed} rebuilt={rebuilt}")
    check("4h 只改写 index.md（无正文/无库内过程产物）",
          all(p.endswith("index.md") for p in changed), str(changed))
    check("4i raw/secret/index.md 未被创建或改写",
          "raw/secret/index.md" not in rebuilt and not (w / "raw" / "secret" / "index.md").exists())

    # verify 等价（S4 未落库，此处按 §8.1 口径复跑两工具比对基线）
    ci3 = run([str(PACK / "scripts" / "update_indexes.py"), "--vault", str(w), "--check", "--json"])
    cl3 = run([str(PACK / "scripts" / "lint_content.py"), "--vault", str(w), "--json"])
    check("4j apply 后 --check 回到干净（退出 0）", ci3.returncode == 0, ci3.stdout.strip())
    check("4k apply 后 lint 无 ERROR（不新增回归）", cl3.returncode == 0, cl3.stdout[:200])
    check("4l 目标库未被 skill 提交（HEAD 不变）",
          git(w, "rev-parse", "HEAD").stdout.strip() == head1, "R3：commit 权归库所有者")

    # ---- 步骤 5：证据面 ----
    surf = rec["evidence_surface"]
    check("5a evidence_surface 三键齐全",
          set(surf) == {"record_path", "log_appended", "indexes_rebuilt"}, str(sorted(surf)))
    check("5b record_path 为库外绝对路径",
          os.path.isabs(surf["record_path"]) and not surf["record_path"].startswith(str(w)),
          surf["record_path"])
    check("5c 证据根在库外", not str(er).startswith(str(w)))
    log = er / vid / "maintenance-log.md"
    check("5d 维护日志已追加且 Evidence 行恰 1 条", log.is_file() and
          len([l for l in log.read_text(encoding="utf-8").splitlines()
               if l.startswith("- Evidence:")]) == 1)
    check("5e 日志条目指向本 run_id",
          log.is_file() and rec["run_id"] in log.read_text(encoding="utf-8"))
    for bad in ("runs", "maintenance-log.md"):
        check(f"5f 库内无 {bad}", not (w / bad).exists())
    check("5g 库内无 acceptance-*", not list(w.glob("acceptance-*.md")))
    check("5h 证据根是 git 仓库（由 apply 创建）", (er / ".git").is_dir())
    lg = git(er, "log", "--oneline").stdout.strip().splitlines()
    check("5i 证据根有初始空提交 + 本次运行提交", len(lg) == 2 and
          "init evidence root" in lg[-1] and rec["run_id"] in lg[0], str(lg))
    check("5j 证据根工作树干净", git(er, "status", "--porcelain").stdout.strip() == "")
    check("5k 提交身份为 wikipara-evidence",
          "wikipara-evidence" in git(er, "log", "-1", "--format=%an <%ae>").stdout)

    # 记录里的基线/后置与命令可追溯
    check("5l baseline.tools_pack 指向运行时副本",
          rec["baseline"]["tools_pack"] == str((w / ".agents" / "skills" / "wikipara").resolve()),
          rec["baseline"]["tools_pack"])
    check("5m commands[] 可追溯每步退出码", len(rec["commands"]) >= 4, str(len(rec["commands"])))
    check("5n post_check 无回归", rec["post_check"]["regressions"] == [],
          str(rec["post_check"]["regressions"]))
    check("5o vault_id = sha256(resolve(W))[:12]",
          rec["vault_id"] == hashlib.sha256(str(w.resolve()).encode()).hexdigest()[:12])

    if os.environ.get("KEEP") != "1":
        purge(FIX)
    return finish()


def finish() -> int:
    print("\n== group1:", "PASS" if not FAILURES else f"FAIL ({len(FAILURES)})")
    for f in FAILURES:
        print("   -", f)
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
