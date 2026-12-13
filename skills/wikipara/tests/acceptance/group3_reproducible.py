#!/usr/bin/env python3
"""验收组 3 · 可复核（规格 §10.1 组 3 全三条；技术方案 §11.2 / §11.6 B8）。

独立可跑：`python3 tests/acceptance/group3_reproducible.py` → 0 PASS / 非 0 FAIL。
只用标准库；`KEEP=1` 保留现场。

(a) 每条命令的 argv / 退出码 / stdout / stderr 落
    `<ER>/<vid>/<head_before>/acceptance-<run_id>.md`——plan/verify/rollback 自己不写记录，
    它们的输出由本脚本捕获（规格 §10.4 组 3 第 1 条「捕获主体与落点」）
(b) 只用「证据 + 库副本」复算判定，断言 pass/fail 不变（模拟独立 worker 复跑）
(c) 第二异构库（`create_vault --variant second`：多一层主题子目录、可选扩展、
    缺 `raw/secret/index.md`、不同内容密度）复用同一个包与同一份锁跑通主链，
    并把迁移成本（步骤数、人工决策点、耗时、失败重试）写进验收报告
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fixture import fresh_root  # noqa: E402  (D-5：每进程独立 fixture 根)
sys.path.insert(0, str(PACK / "scripts"))

from lib import paths as paths_mod, schema, skillpack  # noqa: E402

FIX = fresh_root("group3")
MAINT = str(PACK / "scripts" / "maintenance.py")
FAILURES: "list[str]" = []


def check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(label)
    return ok


def py(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *argv], capture_output=True, text=True)


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=accept",
                           "-c", "user.email=accept@e", *args], capture_output=True, text=True)


class Runner:
    """把每条命令的原始输出记进验收证据（规格 §10.1 组 3 第 1 条）。"""

    def __init__(self, w: Path, er: Path, name: str):
        self.w, self.er, self.name = w, er, name
        self.entries: "list[dict]" = []
        self.retries = 0

    def run(self, label: str, *argv: str, expect: int = 0) -> subprocess.CompletedProcess:
        t0 = time.monotonic()
        proc = py(*argv)
        ms = int((time.monotonic() - t0) * 1000)
        self.entries.append({"label": label, "argv": list(argv), "exit": proc.returncode,
                             "stdout": proc.stdout, "stderr": proc.stderr, "ms": ms,
                             "expect": expect})
        if proc.returncode != expect and expect != 2:
            self.retries += 1
        check(f"{self.name} · {label} → {proc.returncode}", proc.returncode == expect,
              (proc.stderr or proc.stdout).strip()[:140] if proc.returncode != expect
              else f"{ms}ms")
        return proc

    def write_report(self, run_id: str, head: str, manual_decisions: int) -> Path:
        tpl = (PACK / "templates" / "acceptance-report.md").read_text(encoding="utf-8")
        vid = paths_mod.vault_id(self.w)
        out = self.er / vid / head / f"acceptance-{run_id}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        head_block = (tpl.split("## 命令序列")[0]
                      .replace("{run_id}", run_id).replace("{vault}", str(self.w))
                      .replace("{vault_id}", vid).replace("{evidence_root}", str(self.er))
                      .replace("{pack_path}", str(PACK)).replace("{skill_version}", "2.0.0")
                      .replace("{head_before}", head)
                      .replace("{date}", time.strftime("%Y-%m-%dT%H:%M:%S%z")))
        blocks = []
        for i, en in enumerate(self.entries, start=1):
            blocks.append(
                f"### {i}. `{' '.join(en['argv'])}`\n\n"
                f"- argv: {en['argv']}\n- exit: {en['exit']}（期望 {en['expect']}）\n"
                f"- 耗时: {en['ms']} ms\n- stdout:\n\n```text\n{en['stdout'].strip()[:1200]}\n```\n"
                f"- stderr:\n\n```text\n{en['stderr'].strip()[:500]}\n```\n"
                f"- 判定: {'PASS' if en['exit'] == en['expect'] else 'FAIL'}（依据规格 §10.1 组 3）\n")
        total_ms = sum(x["ms"] for x in self.entries)
        tail = ("\n## 逐命令原始输出\n\n" + "\n".join(blocks)
                + "\n## 迁移成本（组 3 第 3 条 / B8）\n\n"
                + f"- 步骤数: {len(self.entries)}\n"
                + f"- 需人工决策点: {manual_decisions}\n"
                + f"- 耗时: {total_ms} ms\n"
                + f"- 失败重试次数: {self.retries}\n"
                + "\n## 人工签注位（不可机检项）\n\n"
                + "- A1 parawiki 仓库零改动：______\n"
                + "- A2 交付物路径全在 raw/projects/ai-company/ 下：______\n"
                + "- A3 路由判定（全新 agent 只读 description，第一栏 ≥5/6）：______\n"
                + "- A4 令牌写者确为库所有者（签发 dispatch ≠ 执行 dispatch）：______\n"
                + "- A5 `wiki/` 正文抽查（只是转向/导航）：______\n"
                + "- A6 归档同步 `diff -r` 一致性：______\n")
        out.write_text(head_block.rstrip() + tail, encoding="utf-8")
        git(self.er, "add", "--", str(out.relative_to(self.er)))
        git(self.er, "-c", "user.name=wikipara-evidence", "-c", "user.email=wikipara@localhost",
            "commit", "-qm", f"acceptance: {run_id}")
        return out


def recompute(w: Path, er: Path, run_id: str) -> dict:
    """只用「证据 + 库副本」复算判定——不改 pass/fail 是规格 §10.1 组 3 第 2 条。"""
    rec_path = paths_mod.find_record(er, paths_mod.vault_id(w), run_id)
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    log = er / paths_mod.vault_id(w) / "maintenance-log.md"
    rebuilt = rec["evidence_surface"]["indexes_rebuilt"]
    ci = py(str(PACK / "scripts" / "update_indexes.py"), "--vault", str(w), "--check")
    v = {
        "outcome": rec["outcome"],
        "record_absolute": bool(rec["evidence_surface"]["record_path"].startswith("/")),
        "log_evidence_lines": len([l for l in (log.read_text(encoding="utf-8").splitlines()
                                               if log.is_file() else [])
                                   if l.startswith("- Evidence:") and run_id in l]) == 1,
        "rebuilt_all_index_md": all(r.endswith("index.md") for r in rebuilt),
        "check_clean_after_run": ci.returncode == 0,
        "no_vault_artifacts": (not (w / "runs").exists()
                               and not (w / "maintenance-log.md").exists()
                               and not list(w.glob("acceptance-*.md"))),
        "secret_index_absent_from_rebuilt": "raw/secret/index.md" not in rebuilt,
    }
    v["pass"] = (all(v[k] for k in v if k != "outcome") and v["outcome"] == "succeeded")
    return v


def flow(root: Path, name: str, *, variant: str = "default", manual: int = 0) -> dict:
    """组 1 主链 + 证据落盘：create → git → install → commit → plan → apply → verify。"""
    skillpack.rmtree_writable(root)
    root.mkdir(parents=True, exist_ok=True)
    w, er = root / "W", root / "ER"
    rn = Runner(w, er, name)
    argv = [str(PACK / "scripts" / "create_vault.py"), "--vault", str(w), "--with-snapshot"]
    if variant != "default":
        argv += ["--variant", variant]
    if not check(f"{name} create_vault", py(*argv).returncode == 0):
        return {}
    git(w, "init", "-q")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "baseline")
    if rn.run("install", MAINT, "install", "--vault", str(w), "--source", str(PACK)).returncode:
        return {}
    git(w, "add", "-A")
    git(w, "commit", "-qm", "install runtime copy")
    head0 = git(w, "rev-parse", "HEAD").stdout.strip()
    (w / "raw" / "notes" / "Added-Note.md").write_text("# added\n", encoding="utf-8")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "content page")
    head = git(w, "rev-parse", "HEAD").stdout.strip()
    rn.run("plan（带 ER，零写入）", MAINT, "plan", "--vault", str(w),
           "--evidence-root", str(er), "--json")
    r = rn.run("apply", MAINT, "apply", "--vault", str(w), "--evidence-root", str(er), "--json")
    run_id = ""
    if r.returncode == 0:
        rec = json.loads(r.stdout)
        run_id = rec["run_id"]
        errs = schema.validate(schema.load_schema(PACK / "schemas" / "record.schema.json"), rec)
        check(f"{name} 记录过 record.schema", not errs, str(errs)[:150])
        check(f"{name} 记录路径含本次 head_before",
              (er / paths_mod.vault_id(w) / rec["head_before"] / f"{run_id}.json").is_file())
        rn.run("verify", MAINT, "verify", "--vault", str(w), "--evidence-root", str(er),
               "--run", run_id, "--json")
    report = rn.write_report(run_id or head0[:12], head or head0, manual)
    return {"w": w, "er": er, "run_id": run_id, "report": report, "runner": rn}


def main() -> int:
    FIX.mkdir(parents=True, exist_ok=True)
    primary = flow(FIX / "primary", "主库", manual=1)
    if not check("a1 主链跑通并产出验收证据", bool(primary.get("run_id"))
                 and Path(primary.get("report", "/none")).is_file()):
        return finish()
    text = Path(primary["report"]).read_text(encoding="utf-8")
    check("a2 证据含每条命令的 argv / 退出码 / stdout / stderr",
          all(k in text for k in ("maintenance.py", "- argv:", "- exit:", "- stdout:",
                                  "- stderr:", "## 逐命令原始输出")))
    check("a3 证据落 <ER>/<vid>/<head_before>/acceptance-<run_id>.md",
          Path(primary["report"]).name == f"acceptance-{primary['run_id']}.md",
          Path(primary["report"]).name)
    v = recompute(primary["w"], primary["er"], primary["run_id"])
    check("b1 仅凭「证据 + 库副本」即可复算 pass", v["pass"], str(v))
    check("b2 复算不改判定（独立 worker 口径）", v["outcome"] == "succeeded")
    check("b3 证据根已提交且工作树干净", git(primary["er"], "status", "--porcelain").stdout.strip() == "")
    check("b4 验收证据在库外（库里无 acceptance-*）", not list(primary["w"].glob("acceptance-*.md")))

    second = flow(FIX / "second", "异构库", variant="second", manual=2)
    if not check("c1 同一个包在第二异构库上跑通主链", bool(second.get("run_id"))):
        return finish()
    w2 = second["w"]
    check("c2 异构特征齐备（更深主题层 + 可选扩展 + 缺 secret index + wiki 兼容页）",
          (w2 / "raw" / "notes" / "Learning" / "Index-Design.md").is_file()
          and (w2 / "raw" / "projects" / "Alpha" / "Plan.md").is_file()
          and not (w2 / "raw" / "secret" / "index.md").exists()
          and (w2 / "wiki" / "Old-Notes.md").is_file())
    v2 = recompute(w2, second["er"], second["run_id"])
    check("c3 异构库的证据同样可复算", v2["pass"], str(v2))
    cost = Path(second["report"]).read_text(encoding="utf-8")
    check("c4 迁移成本写进报告（步骤数 / 人工决策点 / 耗时 / 重试）",
          "## 迁移成本" in cost and "需人工决策点: 2" in cost
          and "耗时:" in cost and "失败重试次数" in cost)
    check("c5 两库共用同一包与同一份锁（副本 digest 相等且 == 权威）",
          skillpack.pack_digest(skillpack.runtime_copy(primary["w"]))
          == skillpack.pack_digest(skillpack.runtime_copy(w2))
          == skillpack.pack_digest(PACK))
    check("c6 可选扩展在主链运行后仍保留（不被索引/升级逻辑删除）",
          (w2 / "raw" / "notes" / "Learning" / "index.md").is_file()
          and (w2 / "raw" / "projects" / "Alpha" / "Plan.md").is_file())

    if os.environ.get("KEEP") != "1":
        skillpack.rmtree_writable(FIX)
    return finish()


def finish() -> int:
    print("\n== group3_reproducible:", "PASS" if not FAILURES else f"FAIL ({len(FAILURES)})")
    for f in FAILURES:
        print("   -", f)
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
