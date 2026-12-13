#!/usr/bin/env python3
"""pack_tool.py — 发布侧工具（技术方案 §9.2/§9.4；规格 §4.2 digest 算法）。

切片归属：S0 交付 `digest` / `lock` / `verify` 三个子命令（锁由本工具算法
生成，S6 定稿只读位与副本比较、S9 归档同步时最后重算一次）。
`sync-archive` 归 S9 的发布 worker。

digest 算法（规格 §4.2 写死）：文件清单按库内相对路径字典序；每个文件取
`f"{relpath}\\0{sha256(bytes)}\\n"` 拼接成字节串（UTF-8、无 BOM、无额外尾随
换行），整串 sha256 取小写 hex。覆盖集 = lib.skillpack.locked_file_set()
（`tests/`、`skills-lock.json` 自身、`__pycache__`、`.DS_Store` 均不在内）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import skillpack  # noqa: E402
from lib import jsonio  # noqa: E402


def _pack_dir(args) -> Path:
    return Path(args.dir).resolve()


def cmd_digest(args) -> int:
    pack = _pack_dir(args)
    files = skillpack.locked_file_set(pack)
    print(json.dumps({
        "version": skillpack.read_manifest_version(pack),
        "digest": skillpack.pack_digest(pack),
        "files": len(files),
    }, ensure_ascii=False))
    return 0


def cmd_lock(args) -> int:
    pack = _pack_dir(args)
    lock = {
        "skill": "wikipara",
        "version": skillpack.read_manifest_version(pack),
        "pack_digest": skillpack.pack_digest(pack),
        "files": skillpack.file_hashes(pack),
    }
    out = pack / "skills-lock.json"
    if getattr(args, "stdout", False):
        print(json.dumps(lock, ensure_ascii=False, indent=2) + "\n", end="")
        return 0
    jsonio.write_json(out, lock)
    print(f"wrote {out} (files={len(lock['files'])}, pack_digest={lock['pack_digest']})")
    return 0


def cmd_verify(args) -> int:
    """逐文件 hash + 整包 digest 对照锁文件；不一致 → 非 0（发布门用）。"""
    pack = _pack_dir(args)
    lock_path = pack / "skills-lock.json"
    if not lock_path.is_file():
        print(f"missing lock: {lock_path}", file=sys.stderr)
        return 2
    lock = jsonio.read_json(lock_path)
    current = skillpack.file_hashes(pack)
    problems: "list[str]" = []
    for rel in sorted(set(lock["files"]) | set(current)):
        if rel not in lock["files"]:
            problems.append(f"extra (unlocked) file: {rel}")
        elif rel not in current:
            problems.append(f"missing locked file: {rel}")
        elif lock["files"][rel] != current[rel]:
            problems.append(f"hash mismatch: {rel}")
    digest_now = skillpack.pack_digest(pack)
    if digest_now != lock.get("pack_digest"):
        problems.append(f"pack_digest mismatch: lock={lock.get('pack_digest')} now={digest_now}")
    if problems:
        for p in problems:
            print(f"FAIL: {p}", file=sys.stderr)
        print(json.dumps({"ok": False, "problems": len(problems)}))
        return 1
    print(json.dumps({"ok": True, "files": len(current), "pack_digest": digest_now,
                      "version": lock.get("version")}, ensure_ascii=False))
    return 0


def cmd_sync_archive(args) -> int:
    raise NotImplementedError("sync-archive 归 S9（发布 worker，技术方案 §9.4）")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="pack_tool.py", description="wikipara pack 发布工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn, help_ in (
        ("digest", cmd_digest, "输出覆盖集 pack digest（JSON：version/digest/files）"),
        ("lock", cmd_lock, "按规格 §4.2 算法生成/重算 skills-lock.json"),
        ("verify", cmd_verify, "对照锁校验包内容（逐文件 hash + digest）"),
        ("sync-archive", cmd_sync_archive, "归档同步（S9）"),
    ):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--dir", default=".", help="包根（默认当前目录）")
        if name == "lock":
            p.add_argument("--stdout", action="store_true", help="只打印、不写文件")
        p.set_defaults(func=fn)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
