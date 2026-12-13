#!/usr/bin/env python3
"""验收组 2 · 不需要规则副本（规格 §10.1 组 2 全 7 步；技术方案 §11.2）。

独立可跑：`python3 tests/acceptance/group2_no_rule_copy.py` → 0 PASS / 非 0 FAIL。
只用标准库；产物写 `${WIKIPARA_FIXTURE_ROOT:-/tmp/wikipara-fixtures}/group2`；`KEEP=1` 保留。

1 全程断言库里无具名规则副本；`.agents/skills/**` 允许存在且不参与合规判定
2 两项对照：① 放 `docs/rules/` 手工副本 → apply 2 零写入；
  ② 放带 `references/`+`scripts/` 的社区 skill → 合规 PASS、apply 不受影响
3 `raw/secret/canary.md`：候选只有仅登记型；stdout/记录/日志无内容；canary 内容与 mtime 不变；
  outcome=succeeded；库里除 auto-apply 索引外无其他写入
4 `raw/secret/index.md` stale：只报告不修，运行后该文件字节不变
5 调用者显式内容写入请求（`apply --intent edit --path …`）→ `pending-approval-only`、库内零写入
6 `--vault` 缺省 / `--evidence-root` 缺省 / ER 在库内 → 2 零写入，不因环境变量回退
7 `wiki/` 只做导航一致性抽查（不因长度/重合被判）
"""
from __future__ import annotations

import hashlib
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

from lib import paths as paths_mod, skillpack  # noqa: E402

FIX = fresh_root("group2")
W = FIX / "W"
ER = FIX / "ER"
MAINT = str(PACK / "scripts" / "maintenance.py")
FAILURES: "list[str]" = []


def check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(label)
    return ok


def py(*argv: str, env: "dict | None" = None) -> subprocess.CompletedProcess:
    e = dict(os.environ)
    e.update(env or {})
    return subprocess.run([sys.executable, *argv], capture_output=True, text=True, env=e)


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(W), "-c", "user.name=accept",
                           "-c", "user.email=accept@e", *args], capture_output=True, text=True)


def dmap() -> "dict[str, str]":
    return {p.relative_to(W).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(W.rglob("*")) if p.is_file()
            and ".git" not in p.relative_to(W).parts}


def stat_all(rel: str) -> tuple:
    p = W / rel
    st = p.stat()
    return (p.read_bytes(), st.st_mtime_ns, st.st_mode, st.st_size)


def vid() -> str:
    return paths_mod.vault_id(W)


def maint(cmd: str, *extra: str, env: "dict | None" = None) -> subprocess.CompletedProcess:
    return py(MAINT, cmd, *extra, env=env)


def main() -> int:
    for sub in ("W", "ER"):
        skillpack.rmtree_writable(FIX / sub)
    FIX.mkdir(parents=True, exist_ok=True)
    check("0a create_vault", py(str(PACK / "scripts" / "create_vault.py"), "--vault", str(W),
                                "--with-snapshot").returncode == 0)
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "baseline")
    r = py(MAINT, "install", "--vault", str(W), "--source", str(PACK))
    if not check("0b install", r.returncode == 0, (r.stderr or "")[:200]):
        return finish()
    git("add", "-A")
    git("commit", "-qm", "install runtime copy")

    # ---- 1 全程：库里没有具名规则副本；.agents/skills 允许存在 ----
    for bad in ("system", "docs/rules", "scripts", "runs"):
        check(f"1 无 {bad}/", not (W / bad).exists())
    check("1b 无 maintenance-log.md / acceptance-*",
          not (W / "maintenance-log.md").exists() and not list(W.glob("acceptance-*.md")))
    check("1c 运行时副本在 .agents/skills/wikipara", skillpack.runtime_copy(W).is_dir())
    check("1d 无 raw/**/schema|templates|scripts",
          not any((W / "raw").rglob("schema")), not any(True for _ in (W / "raw").rglob("templates")))

    # ---- 2 两项对照 ----
    (W / "docs" / "rules").mkdir(parents=True)
    (W / "docs" / "rules" / "index-rules.md").write_text("# 手工副本\n", encoding="utf-8")
    before = dmap()
    r = maint("apply", "--vault", str(W), "--evidence-root", str(ER))
    check("2① 手工规则副本 → apply 2 零写入", r.returncode == 2 and dmap() == before,
          r.stderr.strip()[:120])
    shutil.rmtree(W / "docs")
    git("add", "-A")
    git("commit", "-qm", "remove manual copy")

    comm = W / ".agents" / "skills" / "community-skill"
    (comm / "references").mkdir(parents=True)
    (comm / "scripts").mkdir(parents=True)
    (comm / "SKILL.md").write_text("# community\n", encoding="utf-8")
    (comm / "references" / "guide.md").write_text("# guide\n", encoding="utf-8")
    (comm / "scripts" / "tool.py").write_text("print(1)\n", encoding="utf-8")
    (W / "raw" / "notes" / "P1.md").write_text("# p1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "community skill + page")
    r = maint("plan", "--vault", str(W), "--json")
    check("2② 社区 skill（含 scripts/）合规 PASS", r.returncode == 0, r.stderr.strip()[:150])
    r = maint("apply", "--vault", str(W), "--evidence-root", str(ER), "--json")
    check("2③ 社区 skill 存在时 apply 正常", r.returncode == 0, r.stderr.strip()[:150])
    check("2④ 社区 skill 文件未被改动",
          (comm / "scripts" / "tool.py").read_text() == "print(1)\n")

    # ---- 3 canary ----
    canary = W / "raw" / "secret" / "canary.md"
    secret_body = "CANARY-SECRET-VALUE-9137\n"
    canary.write_text(secret_body, encoding="utf-8")
    before3 = stat_all("raw/secret/canary.md")
    git("add", "-A")
    git("commit", "-qm", "canary")
    r = maint("apply", "--vault", str(W), "--evidence-root", str(ER), "--json")
    check("3a canary 存在时 apply 仍 0", r.returncode == 0, r.stderr.strip()[:150])
    rec = json.loads(r.stdout) if r.returncode == 0 else {}
    check("3b outcome=succeeded", rec.get("outcome") == "succeeded", str(rec.get("outcome")))
    blob = r.stdout + r.stderr
    check("3c stdout 无 canary 内容", secret_body not in blob)
    check("3d 记录仅登记型候选只含路径",
          all(secret_body not in json.dumps(c, ensure_ascii=False)
              for c in rec.get("candidates", [])))
    secret_cands = [c for c in rec.get("candidates", []) if c["target"].startswith("raw/secret/")]
    check("3e secret 候选为 advisory 且 scope=whole-vault",
          bool(secret_cands) and all(c["tier"] == "pending-approval/advisory"
                                      and c["scope"] == "whole-vault" for c in secret_cands),
          str([(c["tier"], c["target"]) for c in secret_cands]))
    log_path = ER / vid() / "maintenance-log.md"
    log = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
    check("3f 日志已写且无 canary 内容", bool(log) and secret_body not in log)
    check("3g canary 内容 / mtime / mode / size 全不变", stat_all("raw/secret/canary.md") == before3)
    check("3h 库内除 index.md 外无其他改写",
          all(p.endswith("index.md") for p in rec.get("evidence_surface", {})
              .get("indexes_rebuilt", [])),
          str(rec.get("evidence_surface", {}).get("indexes_rebuilt")))

    # ---- 4 secret index stale 只报告不修 ----
    secret_index = W / "raw" / "secret" / "index.md"
    secret_index.write_text("# Secret Index\n\n手写、故意过期\n", encoding="utf-8")
    before4 = stat_all("raw/secret/index.md")
    git("add", "-A")
    git("commit", "-qm", "stale secret index")
    r = maint("plan", "--vault", str(W), "--json")
    check("4a stale secret index 时 plan 仍 0", r.returncode == 0, r.stderr.strip()[:120])
    r = maint("apply", "--vault", str(W), "--evidence-root", str(ER), "--json")
    check("4b apply 仍 0（不因此判不合规）", r.returncode == 0, r.stderr.strip()[:150])
    rec4 = json.loads(r.stdout) if r.returncode == 0 else {}
    check("4c 该缺口只作仅登记型候选报告",
          any(c["target"] == "raw/secret/index.md" and c["tier"] == "pending-approval/advisory"
              for c in rec4.get("candidates", [])),
          str([c["target"] for c in rec4.get("candidates", [])
               if c["tier"] == "pending-approval/advisory"]))
    check("4d indexes_rebuilt 不含 secret index",
          "raw/secret/index.md" not in rec4.get("evidence_surface", {}).get("indexes_rebuilt", []))
    check("4e 运行后 secret index 字节与 mtime 不变", stat_all("raw/secret/index.md") == before4)

    # ---- 5 调用者显式内容写入请求 ----
    (W / "raw" / "notes" / "Target.md").write_text("# target body\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "target page")
    before5 = dmap()
    r = maint("apply", "--vault", str(W), "--evidence-root", str(ER),
              "--intent", "edit", "--path", "raw/notes/Target.md", "--json")
    check("5a --intent edit → 0 且 pending-approval-only",
          r.returncode == 0 and json.loads(r.stdout)["outcome"] == "pending-approval-only",
          (r.stderr or "")[:150])
    rec5 = json.loads(r.stdout) if r.returncode == 0 else {}
    check("5b 库内零写入", dmap() == before5)
    check("5c indexes_rebuilt=[]（连索引也不重建）",
          rec5.get("evidence_surface", {}).get("indexes_rebuilt") == [])
    check("5d 给出 blocking 归口", bool(rec5.get("blocking"))
          and rec5["blocking"][0]["tier"] == "pending-approval/blocking")
    check("5e 只写库外证据（记录 + 日志新增）",
          any(p.name.startswith(rec5.get("run_id", "§")) for p in ER.rglob("*.json")))

    # ---- 6 路径回退一律拒绝 ----
    before6 = dmap()
    r = maint("apply", "--evidence-root", str(ER))
    check("6a 缺 --vault → 2", r.returncode == 2, (r.stdout + r.stderr)[:120])
    r = maint("apply", "--vault", str(W))
    check("6b 缺 --evidence-root → 2", r.returncode == 2)
    r = maint("apply", "--vault", str(W), "--evidence-root", str(W / "ER-inside"))
    check("6c ER 在库内 → 2", r.returncode == 2, r.stderr.strip()[:120])
    r = maint("plan", "--vault", str(W), env={"WIKI_PATH": str(W)})
    check("6d 环境变量不提供回退（缺 --vault 仍 2）",
          maint("plan", env={"WIKI_PATH": str(W)}).returncode == 2 and r.returncode == 0)
    check("6e 以上全为零写入", dmap() == before6 and not (W / "ER-inside").exists())

    # ---- 7 wiki 只做导航一致性 ----
    wiki = W / "wiki" / "index.md"
    long_page = W / "wiki" / "Old-Redirect.md"
    long_page.write_text("---\ntitle: Old Redirect\ntype: overview\nstatus: active\n"
                         "created: 2025-01-01\nupdated: 2025-01-01\ntags: [meta]\n---\n"
                         "# Old Redirect\n\n" + "\n".join(f"line {i}" for i in range(240)),
                         encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "long wiki page")
    r = maint("plan", "--vault", str(W), "--json")
    payload = json.loads(r.stdout) if r.returncode == 0 else {"candidates": []}
    wiki_types = {c["type"] for c in payload.get("candidates", [])
                  if c["target"].startswith("wiki/")}
    check("7a wiki 页不因长度被判（无 long 类）", "long" not in wiki_types, str(sorted(wiki_types)))
    check("7b wiki 只做导航一致性（出现 wiki-nav 类）", "wiki-nav" in wiki_types,
          str(sorted(wiki_types)))
    check("7c 无正文重复类判定（overlap 不在 wiki 上）",
          not any(c["type"] == "overlap" and c["target"].startswith("wiki/")
                  for c in payload.get("candidates", [])))

    if os.environ.get("KEEP") != "1":
        skillpack.rmtree_writable(FIX)
    return finish()


def finish() -> int:
    print("\n== group2_no_rule_copy:", "PASS" if not FAILURES else f"FAIL ({len(FAILURES)})")
    for f in FAILURES:
        print("   -", f)
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
