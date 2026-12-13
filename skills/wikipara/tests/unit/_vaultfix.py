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


def manifest() -> dict:
    return json.loads((PACK / "default-manifest.json").read_text(encoding="utf-8"))
