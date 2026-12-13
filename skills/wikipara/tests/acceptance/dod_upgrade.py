#!/usr/bin/env python3
"""DoD 7 · 升级演练（规格 §10.6 全八步；S8 收口）。

独立可跑：`python3 tests/acceptance/dod_upgrade.py` → 0 PASS / 非 0 FAIL。
只用标准库；产物写 `${WIKIPARA_FIXTURE_ROOT:-/tmp/wikipara-fixtures}/dod_upgrade`；`KEEP=1` 保留现场。

令牌由**测试侧模拟库所有者**签发（`tests/unit/_owner.py`）——生产代码没有任何铸造能力
（规格 §15.1/§15.5「执行者不得自签」，`test_token.py` 有断言）。

八步：1 未升级 apply→2；2 --check→0 库内零写入；3 无效令牌矩阵→2；
4 有效令牌 --approve→0；5 断言目录/声明/副本/记录；6 失败注入→1 + rollback→0；
7 声明改坏 → apply 2 / --repair 无令牌 2 / 带令牌 0 / apply 0；
8 仅登记型不拦（canary）+ 篡改副本仍可运行 + `--intent` 拦 2。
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
sys.path.insert(0, str(PACK / "tests" / "unit"))

from lib import jsonio, paths as paths_mod, skillpack, upgrade as upgrade_mod  # noqa: E402
import _owner as OWNER  # noqa: E402  仅测试用：模拟库所有者签发令牌

FIX = fresh_root("dod_upgrade")
DROPPED = "raw/AIHome/Cron-Tasks"
MAINT = str(PACK / "scripts" / "maintenance.py")
FAILURES: "list[str]" = []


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


def dmap(root: Path) -> "dict[str, str]":
    import hashlib
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()
            and ".git" not in p.relative_to(root).parts}


def init_er(er: Path) -> Path:
    er.mkdir(parents=True, exist_ok=True)
    git(er, "init", "-q")
    git(er, "-c", "user.name=wikipara-evidence", "-c", "user.email=wikipara@localhost",
        "commit", "--allow-empty", "-qm", "init evidence root")
    return er


def build_old_vault(root: Path, name: str = "W") -> "tuple[Path, Path, Path]":
    """旧版库（声明 1.9.0 + 副本 1.9.0 + 缺新分区）；返回 (库, 旧包, ER)。"""
    old = FIX / "oldpack"
    if not old.exists():
        shutil.copytree(PACK, old, ignore=shutil.ignore_patterns("__pycache__", ".git"))
        mpath = old / "default-manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["skill_version"] = "1.9.0"
        m["directories"] = [d for d in m["directories"] if d["path"] != DROPPED]
        mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        py(str(old / "scripts" / "pack_tool.py"), "lock", "--dir", str(old))
    w = root / name
    py(str(old / "scripts" / "create_vault.py"), "--vault", str(w), "--version", "1.9.0",
       "--with-snapshot")
    shutil.rmtree(w / DROPPED, ignore_errors=True)
    git(w, "init", "-q")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "old vault")
    py(str(old / "scripts" / "maintenance.py"), "install", "--vault", str(w), "--source", str(old))
    git(w, "add", "-A")
    git(w, "commit", "-qm", "install old runtime copy")
    return w, old, init_er(root / f"ER-{name}")


def up(mode: str, w: Path, er: Path, *extra: str) -> subprocess.CompletedProcess:
    argv = [MAINT, "upgrade", "--vault", str(w), "--evidence-root", str(er)]
    if mode == "check":
        argv.append("--check")
    elif mode == "approve":
        argv += ["--approve", str(extra[0])]
        extra = extra[1:]
    elif mode == "repair":
        argv += ["--repair", "--approve", str(extra[0])]
        extra = extra[1:]
    argv += list(extra)
    return py(*argv)


def apply(w: Path, er: Path, *extra: str) -> subprocess.CompletedProcess:
    return py(MAINT, "apply", "--vault", str(w), "--evidence-root", str(er), *extra)


def rollback(w: Path, er: Path, rid: str) -> subprocess.CompletedProcess:
    return py(MAINT, "rollback", "--vault", str(w), "--evidence-root", str(er), "--run", rid)


def records(er: Path, vid: str) -> "list[Path]":
    return sorted(p for p in (er / vid).glob("*/upgrade-*.json")
                  if not p.name.startswith("upgrade-impact-"))


def main() -> int:
    # 每次运行都重建自己的现场（KEEP=1 只保留「跑完之后的」现场，不复用上一次的：
    # 复用会让第 1 步「未升级 apply」之类的前置断言必然失真）
    for sub in ("W", "oldpack", "ER-W", "case6", "case7"):
        skillpack.rmtree_writable(FIX / sub)
    FIX.mkdir(parents=True, exist_ok=True)
    w, old, er = build_old_vault(FIX)
    vid = paths_mod.vault_id(w)
    auth_digest = skillpack.pack_digest(PACK)

    # ---- 第 1 步：未升级直接 apply → 2 ----
    (w / "raw" / "notes" / "New-Page.md").write_text("# new\n", encoding="utf-8")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "clean baseline")
    before = dmap(w)
    r = apply(w, er)
    check("1 未升级 apply → 2", r.returncode == 2, r.stderr.strip()[:150])
    check("1b 提示先 upgrade", "upgrade" in r.stderr)
    check("1c 库内零写入", dmap(w) == before)
    check("1d ER 未被创建", not (er / vid).exists())

    # ---- 第 2 步：--check → 0，有变更 ----
    vw = dmap(w)
    r = up("check", w, er, "--json")
    check("2 --check → 0", r.returncode == 0, r.stderr.strip()[:200])
    if r.returncode:
        return finish()
    rep = json.loads(r.stdout)
    check("2a 标注有变更", rep["changed"] is True and rep["impact"]["add_dirs"] == [DROPPED],
          str(rep["impact"]["add_dirs"]))
    check("2b 影响清单写库外", Path(rep["impact_list_path"]).is_file()
          and not str(rep["impact_list_path"]).startswith(str(w)))
    check("2c git status 为空", git(w, "status", "--porcelain").stdout.strip() == "")
    check("2d 库内字节未变", dmap(w) == vw)
    h = rep["impact_hash"]
    check("2e 清单名 = upgrade-impact-<hash>.json",
          Path(rep["impact_list_path"]).name == f"upgrade-impact-{h}.json")

    # ---- 第 3 步：无效令牌矩阵 → 2 ----
    cases: "dict[str, str]" = {}
    cases["缺失"] = str(er / vid / "upgrade-approval-1.9.0-to-2.0.0.json") + ".missing"
    p_bad = er / vid / "bad-token.json"
    p_bad.parent.mkdir(parents=True, exist_ok=True)
    p_bad.write_text("{oops", encoding="utf-8")
    cases["非法JSON"] = str(p_bad)
    cases["status=revoked"] = str(OWNER.mint(er, vid, from_version="1.9.0", to_version="2.0.0",
                                             impact_hash=h, status="revoked"))
    p_rev = OWNER.mint(er, vid, from_version="1.9.0", to_version="2.0.0", impact_hash=h,
                       approval_id="appr-20251213-5555")
    OWNER.revoke(er, vid, "appr-20251213-5555")
    cases["已撤销"] = str(p_rev)
    from datetime import timedelta
    from lib import clock
    cases["过期"] = str(OWNER.mint(er, vid, from_version="1.9.0", to_version="2.0.0",
                                  impact_hash=h,
                                  expires_at=clock.iso_utc(clock.now_utc() - timedelta(minutes=5))))
    cases["from不符"] = str(OWNER.mint(er, vid, from_version="1.5.0", to_version="2.0.0",
                                      impact_hash=h))
    cases["to非权威版"] = str(OWNER.mint(er, vid, from_version="1.9.0", to_version="3.0.0",
                                        impact_hash=h))
    cases["hash不符"] = str(OWNER.mint(er, vid, from_version="1.9.0", to_version="2.0.0",
                                       impact_hash="a" * 64))
    er_files_before = {p for p in er.rglob("*") if p.is_file() and ".git" not in p.parts}
    for label, path in cases.items():
        r = up("approve", w, er, path)
        ok = r.returncode == 2
        check(f"3 {label} → 2", ok, r.stderr.strip()[:110] if not ok else "")
    check("3x 无效令牌全部零写入（库内）", dmap(w) == vw)
    check("3y 无效令牌未新增证据文件",
          {p for p in er.rglob("*") if p.is_file() and ".git" not in p.parts} == er_files_before,
          str(sorted(p.name for p in er.rglob("*.json") if ".git" not in p.parts))[:160])

    # ---- 第 4 步：有效令牌 --approve → 0 ----
    tok = OWNER.mint(er, vid, from_version="1.9.0", to_version="2.0.0", impact_hash=h)
    (w / "raw" / "notes" / "Learning").mkdir(exist_ok=True)      # 可选扩展，升级必须保留
    (w / "raw" / "notes" / "Learning" / "note.md").write_text("# keep\n", encoding="utf-8")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "optional extension")
    c2 = up("check", w, er, "--json")
    check("4a 二次 --check 仍可运行（清单随库状态更新）", c2.returncode == 0, c2.stderr[:160])
    h2 = json.loads(c2.stdout)["impact_hash"]
    tok2 = OWNER.mint(er, vid, from_version="1.9.0", to_version="2.0.0", impact_hash=h2)
    r = up("approve", w, er, str(tok2), "--json")
    check("4 有效令牌 --approve → 0", r.returncode == 0, r.stderr.strip()[:220])
    if r.returncode:
        return finish()
    rep = json.loads(r.stdout)

    # ---- 第 5 步：升级后断言 ----
    check("5a 新目录与 index.md 到位", (w / DROPPED / "index.md").is_file())
    check("5b AGENTS.md 声明 == to", f"version={rep['to']}" in (w / "AGENTS.md").read_text(),
          rep["declared_after"])
    check("5c 副本版本 == to", rep["copy_version"] == "2.0.0")
    check("5d 副本 digest == 权威 release digest",
          rep["upgrade_evidence"]["pack_digest_after"] == auth_digest,
          rep["upgrade_evidence"]["pack_digest_after"][:12])
    check("5e 可选扩展仍在", (w / "raw" / "notes" / "Learning" / "note.md").is_file())
    ev = rep["upgrade_evidence"]
    rec_p = Path(rep["record_path"]).resolve()
    check("5f 记录在库外且命名 upgrade-<run_id>.json",
          str(rec_p).startswith(str(er.resolve())) and rec_p.name
          == f"upgrade-{rep['run_id']}.json", f"{rec_p.name} @ {rec_p.parent}")
    check("5g upgrade_evidence 齐全",
          all(k in ev and ev[k] for k in ("impact_list_path", "impact_hash", "token_path",
                                          "token_sha256", "pack_digest_before",
                                          "pack_digest_after", "from", "to"))
          and "files_changed" in ev)
    check("5h 令牌 hash 对得上", ev["token_sha256"] == skillpack.file_sha256(tok2))
    check("5i 记录过 record.schema（kind=upgrade）", _record_valid(rep["record_path"]))
    check("5j 目标库未被 skill 提交", rep["outcome"] == "succeeded"
          and git(w, "status", "--porcelain").stdout.strip() != "",
          "apply/upgrade 不代 commit（R3）：库内有待所有者提交的变更")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "owner commits upgrade")

    # ---- 第 5 步补充：成功升级本身可回滚（规格 §15.7）----
    w5, _o5, er5 = build_old_vault(FIX / "case5", name="W")
    vid5 = paths_mod.vault_id(w5)
    c5 = up("check", w5, er5, "--json")
    t5 = OWNER.mint(er5, vid5, from_version="1.9.0", to_version="2.0.0",
                    impact_hash=json.loads(c5.stdout)["impact_hash"])
    a5 = up("approve", w5, er5, str(t5), "--json")
    check("5k 前置：case5 升级成功", a5.returncode == 0, a5.stderr[:150])
    if a5.returncode == 0:
        rep5 = json.loads(a5.stdout)
        changed5 = rep5["upgrade_evidence"]["files_changed"]
        check("5l 记录含 AGENTS.md / 新 index / 副本文件（技术方案 §6.2）",
              "AGENTS.md" in changed5 and f"{DROPPED}/index.md" in changed5
              and any(c.startswith(".agents/skills/wikipara/") for c in changed5),
              f"{len(changed5)} 项")
        rb = rollback(w5, er5, rep5["run_id"])
        check("5m rollback --run <成功升级 run_id> → 0", rb.returncode == 0, rb.stderr[:180])
        rec5 = json.loads(Path(rep5["record_path"]).read_text(encoding="utf-8"))
        check("5n 回滚不改写 outcome", rec5["outcome"] == "succeeded"
              and rec5["rolled_back"] is True and rec5["rollback_result"] == "succeeded",
              f"{rec5['outcome']}/{rec5['rolled_back']}")
        check("5o 回滚复原 AGENTS.md 声明与副本版本",
              "version=1.9.0" in (w5 / "AGENTS.md").read_text(encoding="utf-8")
              and json.loads((skillpack.runtime_copy(w5) / "skills-lock.json")
                             .read_text(encoding="utf-8"))["version"] == "1.9.0",
              "声明回到 from、副本 restore 回旧版（head_before 已跟踪）")
        # 规格 §6.2：回滚只删文件不删目录，收尾又按 §8.3.3 重建索引——
        # 空目录会被重新派生出 index.md，这是设计后果，不是残留半成品。断言 --check 干净。
        ci = py(str(PACK / "scripts" / "update_indexes.py"), "--vault", str(w5), "--check")
        check("5o2 回滚后 --check 不新增 missing/stale（§8.3.3 口径）", ci.returncode == 0,
              ci.stdout.strip()[:150])
        check("5p 清单/令牌/记录均保留（§15.7 不得删证据）",
              Path(rep5["record_path"]).is_file()
              and any(q.name.startswith("upgrade-impact-") for q in er5.rglob("*.json"))
              and t5.is_file())

    # ---- 第 6 步：失败注入 → 1，rollback 可达，证据保留 ----
    w6, _old6, er6 = build_old_vault(FIX / "case6", name="W")
    vid6 = paths_mod.vault_id(w6)
    chk6 = json.loads(up("check", w6, er6, "--json").stdout)
    tok6 = OWNER.mint(er6, vid6, from_version="1.9.0", to_version="2.0.0",
                      impact_hash=chk6["impact_hash"])
    (w6 / "raw" / "AIHome").chmod(0o555)          # 新目录的父级不可写
    r = up("approve", w6, er6, str(tok6), "--json")
    (w6 / "raw" / "AIHome").chmod(0o755)
    check("6 失败注入 → 1", r.returncode == 1, (r.stderr or r.stdout).strip()[:180])
    recs = records(er6, vid6)
    check("6b 升级记录已写库外", len(recs) == 1, str([p.name for p in recs]))
    if recs:
        bad = json.loads(recs[0].read_text(encoding="utf-8"))
        check("6c outcome=failed 未被回滚改写", bad["outcome"] == "failed", bad["outcome"])
        rr = rollback(w6, er6, bad["run_id"])
        check("6d rollback --run <升级 run_id> → 0", rr.returncode == 0, rr.stderr.strip()[:160])
        after = json.loads(recs[0].read_text(encoding="utf-8"))
        check("6e 回滚后 outcome 仍是 failed", after["outcome"] == "failed")
        check("6f 回滚置 rolled_back", after["rolled_back"] is True
              and after["rollback_result"] == "succeeded")
    check("6g 影响清单与令牌均保留",
          any(p.name.startswith("upgrade-impact-") for p in er6.rglob("*.json"))
          and tok6.is_file() and recs[0].is_file())

    # ---- 第 7 步：声明改坏 → apply 2 / --repair 无令牌 2 / 带令牌 0 / apply 0 ----
    # fixture 用第 5 步升级完成后的库（结构已到位，只是声明被改坏），
    # 这才是 §10.6 第 7 步「声明损坏修复」的适用面；结构落后的库必须先走 --approve。
    agents = w / "AGENTS.md"
    agents.write_text("\n".join(l for l in agents.read_text(encoding="utf-8").splitlines()
                                if not l.startswith("<!-- wikipara:")) + "\n", encoding="utf-8")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "break declaration")
    r = apply(w, er)
    check("7a 声明损坏 apply → 2", r.returncode == 2, r.stderr.strip()[:150])
    er_before = {q.name for q in er.rglob("*") if q.is_file() and ".git" not in q.parts}
    r = up("repair", w, er, str(er / "no-such-token.json"))
    check("7b --repair 无有效令牌 → 2", r.returncode == 2, r.stderr.strip()[:150])
    check("7c 2 分支未新增证据文件",
          {q.name for q in er.rglob("*") if q.is_file() and ".git" not in q.parts} == er_before)
    emp = upgrade_mod.empty_impact("2.0.0", "2.0.0")     # from 基线 = 副本版本（B7 降级）
    tok7 = OWNER.mint(er, vid, from_version="2.0.0", to_version="2.0.0",
                      impact_hash=upgrade_mod.impact_hash(emp))
    r = up("repair", w, er, str(tok7), "--json")
    check("7d --repair 带令牌 → 0", r.returncode == 0, r.stderr.strip()[:200])
    if r.returncode == 0:
        rep7 = json.loads(r.stdout)
        check("7e 声明修复为 to", rep7["declared_after"] == "2.0.0")
        check("7f 副本 digest == 权威",
              rep7["upgrade_evidence"]["pack_digest_after"] == auth_digest)
        check("7g repair 未新建目录", (w / DROPPED / "index.md").is_file()
              and rep7["dirs_created"] == [], str(rep7["dirs_created"]))
        git(w, "add", "-A")
        git(w, "commit", "-qm", "owner commits repair")
        r = apply(w, er)
        check("7h repair 后 apply → 0", r.returncode == 0, r.stderr.strip()[:160])
    else:
        check("7e 声明修复为 to", False, "repair 未成功")

    # ---- 第 8 步：仅登记型不拦 / 篡改副本可运行 / --intent 拦 ----
    canary = w / "raw" / "secret" / "canary.md"
    canary.write_text("SECRET-CANARY-CONTENT\n", encoding="utf-8")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "canary")
    before8 = dmap(w)
    r = up("check", w, er, "--json")
    check("8a canary 存在时 --check 仍 0", r.returncode == 0, r.stderr.strip()[:160])
    h8 = json.loads(r.stdout)["impact_hash"] if r.returncode == 0 else ""
    c8b = up("check", w, er, "--json")
    check("8b canary 未影响 impact_hash 稳定性",
          c8b.returncode == 0 and h8 == json.loads(c8b.stdout)["impact_hash"],
          c8b.stderr[:160])
    check("8c 输出不含 canary 内容",
          "SECRET-CANARY" not in json.dumps(json.loads(r.stdout), ensure_ascii=False)
          if r.returncode == 0 else False)
    # 篡改副本：upgrade --check 仍可运行（B-7 只拦 plan/apply）
    copy = skillpack.runtime_copy(w)
    skillpack.chmod_writable(copy)
    victim = copy / "rules" / "index-rules.md"
    victim.write_text(victim.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "tamper runtime copy")
    r = apply(w, er)
    check("8d 篡改副本时 apply → 2", r.returncode == 2, (r.stderr or "")[:140])
    r = up("check", w, er, "--json")
    check("8e 同状态下 upgrade --check 仍可运行", r.returncode == 0, r.stderr.strip()[:200])
    if r.returncode == 0:
        h9 = json.loads(r.stdout)["impact_hash"]
        emp9 = upgrade_mod.empty_impact(json.loads(r.stdout)["to"], json.loads(r.stdout)["to"])
        rt = OWNER.mint(er, paths_mod.vault_id(w), from_version="2.0.0", to_version="2.0.0",
                        impact_hash=upgrade_mod.impact_hash(emp9))
        r2 = up("repair", w, er, str(rt), "--json")
        check("8f 同状态下 --repair 可运行并修复副本", r2.returncode == 0, r2.stderr.strip()[:200])
        if r2.returncode == 0:
            check("8g 副本重新与锁一致", skillpack.verify_lock(
                skillpack.runtime_copy(w), mode="runtime").ok)
    # --intent 拦 upgrade
    r = up("check", w, er, "--intent", "edit", "--path", "raw/notes/New-Page.md")
    check("8h --intent 时 upgrade → 2 零写入", r.returncode == 2 and dmap(w) == before8,
          (r.stderr or "")[:140])
    del h8, h9

    if os.environ.get("KEEP") != "1":
        skillpack.rmtree_writable(FIX)
    return finish()


def _record_valid(path: str) -> bool:
    try:
        sys.path.insert(0, str(PACK / "scripts"))
        from lib import schema
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
        s = schema.load_schema(PACK / "schemas" / "record.schema.json")
        errs = schema.validate(s, rec)
        if errs:
            print("   record.schema:", errs[:3])
        return not errs
    except Exception as exc:      # pragma: no cover
        print("   record.schema error:", exc)
        return False


def finish() -> int:
    print("\n== dod_upgrade (S8 全八步):", "PASS" if not FAILURES else f"FAIL ({len(FAILURES)})")
    for f in FAILURES:
        print("   -", f)
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
