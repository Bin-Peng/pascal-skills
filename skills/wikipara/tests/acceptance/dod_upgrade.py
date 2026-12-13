#!/usr/bin/env python3
"""DoD 7 · 升级演练（规格 §10.6 第 1–2 步；S7 交付，第 3–8 步归 S8）。

独立可跑：`python3 tests/acceptance/dod_upgrade.py` → 0 PASS / 非 0 FAIL。
fixture 口径（规格 §10.6 前提）：① 用「旧版权威包」（version 调低 + 清单少一个分区）
install 出旧库；② 换回新版权威包；③ 库内副本仍是旧版本。

第 1 步：未升级直接 apply → 2、零写入、提示先 upgrade
第 2 步：upgrade --check → 0（有变更、待所有者批准）；影响清单写库外；
        `git -C <W> status --porcelain` 为空；两次 --check 同 impact_hash
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PACK / "scripts"))

from lib import jsonio, paths as paths_mod, skillpack, upgrade as upgrade_mod  # noqa: E402

FIX = Path(os.environ.get("WIKIPARA_FIXTURE_ROOT", "/tmp/wikipara-fixtures")) / "dod_upgrade"
W = FIX / "W"
OLD = FIX / "oldpack"
ER = FIX / "ER"
DROPPED = "raw/AIHome/Cron-Tasks"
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


def digest_map(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and ".git" not in p.relative_to(root).parts}


def build_old_fixture() -> bool:
    skillpack.rmtree_writable(OLD)
    shutil.copytree(PACK, OLD, ignore=shutil.ignore_patterns("__pycache__", ".git"))
    mpath = OLD / "default-manifest.json"
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    manifest["skill_version"] = "1.9.0"
    manifest["directories"] = [d for d in manifest["directories"] if d["path"] != DROPPED]
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    check("0a 旧包锁重算", py(str(OLD / "scripts" / "pack_tool.py"), "lock",
                              "--dir", str(OLD)).returncode == 0)
    check("0b create_vault（旧包，声明 1.9.0）",
          py(str(OLD / "scripts" / "create_vault.py"), "--vault", str(W),
             "--version", "1.9.0", "--with-snapshot").returncode == 0)
    shutil.rmtree(W / DROPPED)                       # 旧版没有这个分区
    git(W, "init", "-q")
    git(W, "add", "-A")
    git(W, "commit", "-qm", "old vault")
    check("0c 用旧包装运行时副本",
          py(str(OLD / "scripts" / "maintenance.py"), "install", "--vault", str(W),
             "--source", str(OLD)).returncode == 0)
    git(W, "add", "-A")
    git(W, "commit", "-qm", "install old runtime copy")
    lock = json.loads((skillpack.runtime_copy(W) / "skills-lock.json").read_text(encoding="utf-8"))
    check("0d 库内副本仍是旧版本", lock["version"] == "1.9.0", lock["version"])
    check("0e AGENTS.md 声明 1.9.0", "version=1.9.0" in (W / "AGENTS.md").read_text(encoding="utf-8"))
    return True


def main() -> int:
    if os.environ.get("KEEP") != "1":
        skillpack.rmtree_writable(FIX)
    FIX.mkdir(parents=True, exist_ok=True)
    if not build_old_fixture():
        return finish()

    # ---- 第 1 步：未升级直接 apply → 2、零写入 ----
    (W / "raw" / "notes" / "New-Page.md").write_text("# new\n", encoding="utf-8")
    git(W, "add", "-A")
    git(W, "commit", "-qm", "clean baseline before apply")
    before_w, before_er = digest_map(W), (files(ER) if ER.exists() else set())
    r = py(str(PACK / "scripts" / "maintenance.py"), "apply", "--vault", str(W),
           "--evidence-root", str(ER))
    check("1 未升级 apply → 2", r.returncode == 2, r.stderr.strip()[:180])
    check("1b stderr 提示先执行 upgrade", "upgrade" in r.stderr, r.stderr.strip()[:120])
    check("1c apply 零写入（库内）", digest_map(W) == before_w)
    check("1d 2 分支未建证据根", files(ER) == before_er if ER.exists() else not ER.exists(),
          str(sorted(files(ER)))[:120] if ER.exists() else "ER 不存在")

    # ---- 第 2 步：upgrade --check → 0，有变更，库内零写入 ----
    vw = digest_map(W)
    r = py(str(PACK / "scripts" / "maintenance.py"), "upgrade", "--vault", str(W),
           "--evidence-root", str(ER), "--check", "--json")
    check("2 upgrade --check → 0", r.returncode == 0, r.stderr.strip()[:200])
    if r.returncode:
        return finish()
    rep = json.loads(r.stdout)
    check("2a 标注「有变更」", rep["changed"] is True, str(rep["summary"]))
    check("2b 待新增目录 = 新版多出来的分区", rep["impact"]["add_dirs"] == [DROPPED],
          str(rep["impact"]["add_dirs"]))
    check("2c 待补 index 同步列出",
          rep["impact"]["add_indexes"] == [f"{DROPPED}/index.md"], str(rep["impact"]["add_indexes"]))
    check("2d from/to 版本对", rep["from"] == "1.9.0" and rep["to"] == "2.0.0",
          f"{rep['from']}→{rep['to']}")
    check("2e 库内零写入（git status 为空）", git(W, "status", "--porcelain").stdout.strip() == "",
          git(W, "status", "--porcelain").stdout.strip()[:120])
    check("2f 库内字节完全未变", digest_map(W) == vw)
    check("2g baseline.tools_pack = 权威源（O3）",
          rep["baseline"]["tools_pack"] == str(PACK.resolve()), rep["baseline"]["tools_pack"])

    # 影响清单落位与 hash 稳定性
    vid, head = paths_mod.vault_id(W), git(W, "rev-parse", "HEAD").stdout.strip()
    expected = ER / vid / head / f"upgrade-impact-{rep['impact_hash']}.json"
    check("3a 清单落 <ER>/<vid>/<head_before>/upgrade-impact-<hash>.json",
          expected.is_file(), str(expected))
    check("3b 清单内容 == 被 hash 的字节（无尾随换行）",
          expected.read_bytes() == jsonio.dumps_canonical(
              upgrade_mod.normalize_numbers(rep["impact"])))
    check("3c 清单过 impact.schema.json",
          upgrade_mod.check_impact_schema(rep["impact"]) == [])
    r2 = py(str(PACK / "scripts" / "maintenance.py"), "upgrade", "--vault", str(W),
            "--evidence-root", str(ER), "--check", "--json")
    rep2 = json.loads(r2.stdout)
    check("3d 两次 --check 同 impact_hash", rep2["impact_hash"] == rep["impact_hash"],
          f"{rep['impact_hash'][:12]} vs {rep2['impact_hash'][:12]}")
    check("3e ER 只有影响清单，没有记录/日志",
          sorted(files(ER)) and all(f.startswith("upgrade-impact-") for f in files(ER)),
          str(sorted(files(ER)))[:160])
    check("3f ER 工作树干净", git(ER, "status", "--porcelain").stdout.strip() == "")

    # 无差异库（同版本同清单）
    W2 = FIX / "W2"
    ER2 = FIX / "ER2"
    check("4a 新版库 install", py(str(PACK / "scripts" / "create_vault.py"), "--vault", str(W2))
          .returncode == 0 and py(str(PACK / "scripts" / "maintenance.py"), "install",
                                  "--vault", str(W2), "--source", str(PACK)).returncode == 0)
    git(W2, "init", "-q")
    git(W2, "add", "-A")
    git(W2, "commit", "-qm", "new vault")
    r3 = py(str(PACK / "scripts" / "maintenance.py"), "upgrade", "--vault", str(W2),
            "--evidence-root", str(ER2), "--check", "--json")
    check("4b 同版本同清单 → 0 且「无变更」",
          r3.returncode == 0 and json.loads(r3.stdout)["changed"] is False,
          json.loads(r3.stdout)["summary"] if r3.stdout else r3.stderr[:120])
    check("4c 无差异时除清单外不写其他文件",
          all(f.startswith("upgrade-impact-") for f in files(ER2)), str(sorted(files(ER2)))[:120])

    if os.environ.get("KEEP") != "1":
        skillpack.rmtree_writable(FIX)
    return finish()


def files(root: Path) -> "set[str]":
    return {p.name for p in root.rglob("*") if p.is_file() and ".git" not in p.parts}


def finish() -> int:
    print("\n== dod_upgrade (S7 第 1–2 步):", "PASS" if not FAILURES else f"FAIL ({len(FAILURES)})")
    for f in FAILURES:
        print("   -", f)
    print("   注：§10.6 第 3–8 步（令牌拒绝矩阵、--approve 执行与换代、失败回滚、"
          "--repair 四子场景）归 S8。")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
