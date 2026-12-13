"""S2 起的合规样本库构造器（由 tests/unit 复用；S3 起与 tests/acceptance/_fixture.py 对齐）。

顺序按技术方案 §9.3 的操作顺序约束：create_vault → git init/commit → install →
再 commit（否则紧随的 apply/plan 前置会撞「脏树/未安装副本」）。
产物只落 mkdtemp，绝不写真实库。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import _factories as F

PACK = F.PACK_ROOT


def run(argv: "list[str]") -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *argv], capture_output=True, text=True)


def git(w: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(w), "-c", "user.name=test",
                    "-c", "user.email=test@example.com", *args],
                   capture_output=True, text=True, check=True)


def build(*, with_snapshot: bool = True, install: bool = True,
          commit: bool = True) -> Path:
    """建一个合规库并返回其路径（调用方负责 cleanup）。

    每个用例一个独立 fixture 根：共享 /tmp/wikipara-fixtures 会让并行或顺序跑的
    用例互相踩脏工作树（一个用例留下的未提交 index 会让下一个 apply 直接撞 2）。
    """
    root = Path(tempfile.mkdtemp(prefix="wp-s2-"))
    w = root / "W"
    argv = [str(PACK / "scripts" / "create_vault.py"), "--vault", str(w)]
    if with_snapshot:
        argv.append("--with-snapshot")
    r = run(argv)
    if r.returncode != 0:
        raise AssertionError(f"create_vault failed: {r.stderr}")
    git(w, "init", "-q")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "baseline")
    if install:
        r = run([str(PACK / "scripts" / "maintenance.py"), "install",
                 "--vault", str(w), "--source", str(PACK), "--json"])
        if r.returncode != 0:
            raise AssertionError(f"install failed: {r.stderr}")
        git(w, "add", "-A")
        git(w, "commit", "-qm", "install runtime copy")
    if commit:
        git(w, "commit", "--allow-empty", "-qm", "ready")
    return w


def cleanup(w: Path) -> None:
    """S6 起运行时副本是 444/555，必须先解锁再删（rmtree 对只读目录会失败）。"""
    from lib import skillpack
    skillpack.rmtree_writable(w.parent)


def snapshot(root: Path) -> dict:
    """全量文件清单 + mtime（零写入断言用）。"""
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = p.stat().st_mtime_ns
    return out


def digest_map(root: Path) -> dict:
    import hashlib
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def write_secret(w: Path, name: str = "canary.md", body: str = "TOP-SECRET-BODY\n") -> Path:
    p = w / "raw" / "secret" / name
    p.write_text(body, encoding="utf-8")
    return p


def age_file(p: Path, days: int = 30) -> None:
    import os
    import time
    ts = time.time() - days * 86400
    os.utime(p, (ts, ts))


def plan(w: Path, *extra: str) -> subprocess.CompletedProcess:
    return run([str(PACK / "scripts" / "maintenance.py"), "plan",
                "--vault", str(w), *extra])


def lint(w: Path, *extra: str) -> subprocess.CompletedProcess:
    return run([str(PACK / "scripts" / "lint_content.py"), "--vault", str(w), *extra])


# --------------------------------------------------- 升级 fixture（S7/S8 共用）

DROPPED_PARTITION = "raw/AIHome/Cron-Tasks"


def make_old_pack(old_dir: Path, *, version: str = "1.9.0",
                  drop: str = DROPPED_PARTITION) -> Path:
    """复制权威包 → 降版本 + 清单少一个分区 + 重算锁（等价于「上一发布版本」）。"""
    import shutil
    if old_dir.exists():
        shutil.rmtree(old_dir, ignore_errors=True)
    shutil.copytree(PACK, old_dir, ignore=shutil.ignore_patterns("__pycache__", ".git"))
    mpath = old_dir / "default-manifest.json"
    m = json.loads(mpath.read_text(encoding="utf-8"))
    m["skill_version"] = version
    m["directories"] = [d for d in m["directories"] if d["path"] != drop]
    mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    run([str(old_dir / "scripts" / "pack_tool.py"), "lock", "--dir", str(old_dir)])
    return old_dir


def build_old_vault(root: Path, *, old_pack: Path, version: str = "1.9.0",
                    drop: str = DROPPED_PARTITION, commit: bool = True) -> Path:
    """用旧包装出一个「停在旧版本」的库：声明=旧版、副本=旧版、缺新分区。"""
    import shutil
    w = root / "W"
    run([str(old_pack / "scripts" / "create_vault.py"), "--vault", str(w),
         "--version", version, "--with-snapshot"])
    shutil.rmtree(w / drop, ignore_errors=True)
    git(w, "init", "-q")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "old vault")
    run([str(old_pack / "scripts" / "maintenance.py"), "install", "--vault", str(w),
         "--source", str(old_pack)])
    git(w, "add", "-A")
    git(w, "commit", "-qm", "install old runtime copy")
    return w


def init_er(er: Path) -> Path:
    """把证据根预先建成 git 仓库（等价于「之前跑过 apply」）。

    所有者侧要往 `<ER>/<vid>/` 写令牌/撤销记录，而规格 §2/§6 + B2 规定
    「ER 一旦存在必须是 git 仓库」，否则 plan/apply/upgrade 一律 2。
    """
    er = Path(er)
    er.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(er)], capture_output=True)
    subprocess.run(["git", "-C", str(er), "-c", "user.name=wikipara-evidence",
                    "-c", "user.email=wikipara@localhost", "commit", "--allow-empty",
                    "-qm", "init evidence root"], capture_output=True)
    return er


def upgrade_cli(pack: Path, mode: str, w: Path, er: Path, *extra: str):
    """mode ∈ {check, approve, repair}；approve/repair 的第一个 extra 是令牌路径。

    CLI 形态按规格 §6：`upgrade --vault W --evidence-root ER --approve <token>`。
    """
    argv = [str(pack / "scripts" / "maintenance.py"), "upgrade",
            "--vault", str(w), "--evidence-root", str(er)]
    if mode == "check":
        argv.append("--check")
        argv += list(extra)
    elif mode == "approve":
        argv += ["--approve", str(extra[0])] + list(extra[1:])
    elif mode == "repair":
        argv += ["--repair", "--approve", str(extra[0])] + list(extra[1:])
    else:
        raise AssertionError(f"unknown upgrade mode {mode}")
    return run(argv)


def manifest() -> dict:
    return json.loads((PACK / "default-manifest.json").read_text(encoding="utf-8"))
