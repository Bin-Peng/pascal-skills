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
import shutil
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
    """归档同步（技术方案 §9.4）：把权威源的覆盖集 + 锁刷进归档副本。

    本片只负责「实现 + 测通」；对 `<ARCHIVE_PACK>`（parawiki/skills/wikipara）的
    实际写入由发布岗位执行——那会改 parawiki 仓库，本轮零改动是硬约束。
    只写覆盖集与锁，不动目标里别人放的东西（除同名文件被覆盖）。
    """
    src, dst = Path(args.a_dir), Path(args.b_dir)
    if not src.is_dir():
        print(f"missing source: {src}", file=sys.stderr)
        return 2
    # 先用权威源自己的锁验一遍，坏包不得外发
    lock_check = skillpack.verify_lock(src, mode="auth")
    if not lock_check.ok:
        print("source lock invalid: " + "; ".join(lock_check["problems"]), file=sys.stderr)
        return 2
    files = skillpack.locked_file_set(src)
    skillpack.chmod_writable(dst)
    if dst.is_dir():
        for stale in skillpack.locked_file_set(dst):
            if stale not in files:
                (dst / stale).unlink()
    else:
        dst.mkdir(parents=True)
    for rel in files:
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src / rel, target)
    shutil.copyfile(src / "skills-lock.json", dst / "skills-lock.json")
    # 包本地的 .gitignore 不入锁、不随 install 分发，但归档要求与权威源「逐字一致」
    # （规格 §4.2），所以一并镜像，省得发布证据里再解释一条差异。
    extra = []
    for name in (".gitignore",):
        if (src / name).is_file():
            shutil.copyfile(src / name, dst / name)
            extra.append(name)
        elif (dst / name).is_file():
            (dst / name).unlink()
    print(f"synced {len(files)} files + lock"
          + (f" + {', '.join(extra)}" if extra else "") + f": {src} -> {dst}")
    return 0


def cmd_diff(args) -> int:
    """`diff -r` 语义的逐文件比较（规格 §4.2 归档一致性），输出差异清单。"""
    a, b = Path(args.a_dir), Path(args.b_dir)
    diffs: "list[str]" = []
    seen = set(skillpack.locked_file_set(a)) | set(skillpack.locked_file_set(b))
    for rel in sorted(seen):
        pa, pb = a / rel, b / rel
        if not pa.is_file():
            diffs.append(f"only-in-b {rel}")
        elif not pb.is_file():
            diffs.append(f"only-in-a {rel}")
        elif skillpack.file_sha256(pa) != skillpack.file_sha256(pb):
            diffs.append(f"differs {rel}")
    for name in (".gitignore",):
        pa, pb = a / name, b / name
        if pa.is_file() != pb.is_file():
            diffs.append(f"{name} presence differs")
        elif pa.is_file() and skillpack.file_sha256(pa) != skillpack.file_sha256(pb):
            diffs.append(f"differs {name}")
    la, lb = a / "skills-lock.json", b / "skills-lock.json"
    if la.is_file() != lb.is_file():
        diffs.append("skills-lock.json presence differs")
    elif la.is_file() and skillpack.file_sha256(la) != skillpack.file_sha256(lb):
        diffs.append("differs skills-lock.json")
    for d in diffs:
        print(d)
    print(f"compared {len(seen)} files; differences={len(diffs)}")
    return 1 if diffs else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="pack_tool.py", description="wikipara pack 发布工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn, help_ in (
        ("digest", cmd_digest, "输出覆盖集 pack digest（JSON：version/digest/files）"),
        ("lock", cmd_lock, "按规格 §4.2 算法生成/重算 skills-lock.json"),
        ("verify", cmd_verify, "对照锁校验包内容（逐文件 hash + digest）"),
        ("sync-archive", cmd_sync_archive, "归档同步：权威源覆盖集 + 锁 → 归档副本"),
        ("diff", cmd_diff, "两个包根的覆盖集逐文件比较（diff -r 语义）"),
    ):
        p = sub.add_parser(name, help=help_)
        if name in ("sync-archive", "diff"):
            p.add_argument("--from", dest="a_dir", required=True, help="源包根")
            p.add_argument("--to", dest="b_dir", required=True, help="目标包根")
        else:
            p.add_argument("--dir", default=".", help="包根（默认当前目录）")
        if name == "lock":
            p.add_argument("--stdout", action="store_true", help="只打印、不写文件")
        p.set_defaults(func=fn)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
