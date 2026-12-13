#!/usr/bin/env python3
"""update_indexes.py — 目录索引重建 / 校验的薄 CLI（技术方案 §7 / 规格 §8.1）。

实现全在 lib/indexing.py（唯一引擎；maintenance.py 的 auto-apply 直接 import 它，
不 shell 出去——避免「重建」与「检查」两套实现漂移）。

用法：
  python3 scripts/update_indexes.py --vault <W> [--path P]...            # 重建（写）
  python3 scripts/update_indexes.py --vault <W> [--path P]... --check    # 只读校验
  python3 scripts/update_indexes.py --vault <W> --check --json           # 机器可读

退出码：0 无 missing/stale（secret_index 仅为 advisory，不影响退出码）；1 有 missing/stale；
        2 参数/库根非法（Refused，零写入）。
输出与旧工具兼容：`MISSING …` / `STALE …` / `indexes checked=… missing=… stale=…`。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import indexing, paths  # noqa: E402
from lib.errors import WikiparaError  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="update_indexes.py",
        description="重建/校验按 WikiPARA 规则建立的库的目录索引（raw/secret 永不重建）")
    ap.add_argument("--vault", required=True, help="目标库根（绝对路径，无默认）")
    ap.add_argument("--path", action="append", default=[],
                    help="只重建/校验该库内相对路径（可重复；目录=子树，文件=其所在目录）")
    ap.add_argument("--check", action="store_true", help="只校验、不写入")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args(argv)

    try:
        vault = paths.resolve_vault(args.vault)
        rel = [paths.normalize_relpath(vault, p) for p in args.path]
        if args.check:
            result = indexing.check(vault, rel)
            if args.json:
                print(json.dumps(result.as_dict(), ensure_ascii=False))
            else:
                for p in result.missing:
                    print(f"MISSING {p}")
                for p in result.stale:
                    print(f"STALE {p}")
                for p in result.secret_missing:
                    print(f"SECRET_INDEX_MISSING {p}")
                for p in result.secret_stale:
                    print(f"SECRET_INDEX_STALE {p}")
                print(f"indexes checked={result.checked} missing={len(result.missing)} "
                      f"stale={len(result.stale)} "
                      f"secret_missing={len(result.secret_missing)} "
                      f"secret_stale={len(result.secret_stale)}")
            return 0 if result.ok else 1
        changed = indexing.rebuild(vault, rel)
        total = len(indexing.scan(vault, rel))
        if args.json:
            print(json.dumps({"checked": total, "changed": changed}, ensure_ascii=False))
        else:
            print(f"changed={len(changed)}")
            print(f"indexes updated={total}")
        return 0
    except WikiparaError as e:
        print(f"refused[{e.code.name}]: {e}", file=sys.stderr)
        return int(e.code)


if __name__ == "__main__":
    sys.exit(main())
