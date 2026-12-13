#!/usr/bin/env python3
"""create_vault.py — 最小骨架助手（规格 §9 / 技术方案 §9.5）。

切片归属：S1。**不**复用 `parawiki/bootstrap/init_vault.py`（它把整个 system/
复制进目标库，属旧模型；本轮登记退役、零代码共享）；也**不**产生 system/。

产出（严格 §3 最小形态）：
  AGENTS.md               薄标记 + 机读版本声明行（templates/agents-thin.md）
  index.md                根导航
  raw/                    七分区 inbox/notes/projects/archive/assets/secret/AIHome
                          （各带 index.md；raw/secret/index.md **默认不生成**，可选）
  raw/AIHome/Roles/       index.md
  raw/AIHome/Cron-Tasks/  index.md
  wiki/index.md           仅兼容转向与导航，不承载正文

`--with-snapshot`：额外生成一份带 sha256 的不可变快照（S2 的 hash 检出 fixture，
sha 口算法与 lint 的 `sha_body` 逐字一致：frontmatter 之后正文 lstrip("\\n") 的 sha256）。
`--variant second`：第二异构库（B8/组 3 用）——多一层主题子目录、可选扩展、不同密度。
`--no-index`：调试用，不生成任何 index.md。

返回码：0 成功 / 2 前置拒绝（vault 非空、路径非法、模板缺）/ 1 写入失败。
不做 git init（由调用者按 §9.3 的顺序执行）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import indexing  # noqa: E402
from lib.errors import Refused, WikiparaError  # noqa: E402

PACK = Path(__file__).resolve().parents[1]
PARTITIONS = ("inbox", "notes", "projects", "archive", "assets", "secret", "AIHome")
AIHOME_CHILDREN = ("Roles", "Cron-Tasks")

SNAPSHOT_BODY = (
    "# Immutable Source Snapshot\n\n"
    "This is a fixture snapshot with `retention: immutable`.\n"
    "Its sha256 is pinned in the frontmatter; any body edit must trip lint's hash category.\n"
)


def sha_body(text: str) -> str:
    """与 lint 的 sha_body 同口径：frontmatter 之后正文 lstrip("\\n") 的 sha256。"""
    fm_stripped = text.split("\n---\n", 1)[1] if text.startswith("---\n") else text
    return hashlib.sha256(fm_stripped.lstrip("\n").encode("utf-8")).hexdigest()


def _manifest_version() -> str:
    with open(PACK / "default-manifest.json", "r", encoding="utf-8") as fh:
        return json.load(fh)["skill_version"]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_dirs(vault: Path) -> "list[Path]":
    made: "list[Path]" = []
    targets = [vault, vault / "raw", *(vault / "raw" / p for p in PARTITIONS),
               *(vault / "raw" / "AIHome" / c for c in AIHOME_CHILDREN), vault / "wiki"]
    for d in targets:
        if not d.is_dir():
            d.mkdir(parents=True)
            made.append(d)
    return made


def snapshot_note() -> str:
    body = SNAPSHOT_BODY
    digest = hashlib.sha256(body.lstrip("\n").encode("utf-8")).hexdigest()
    return (
        "---\n"
        "source_path: sources/example-immutable.md\n"
        "source_kind: doc\n"
        "ingested: 2025-12-13\n"
        f"sha256: {digest}\n"
        "retention: immutable\n"
        "---\n"
        + body
    )


def variant_second_pages() -> "dict[str, str]":
    """第二异构库的内容页（可选扩展 + 更深主题层，验证「可选扩展不违规」）。"""
    return {
        "raw/notes/Learning/Index-Design.md":
            "---\ntitle: Index Design\nstatus: active\ncreated: 2025-12-01\n"
            "updated: 2025-12-02\ntags: [meta]\n---\n# Index Design\n\nOptional extension topic page.\n",
        "raw/projects/Alpha/Plan.md":
            "---\ntitle: Alpha Plan\nstatus: active\ncreated: 2025-12-01\n"
            "updated: 2025-12-03\ntags: [project]\n---\n# Alpha Plan\n\nProject page under a themed subdirectory.\n",
        "raw/AIHome/Roles/Reviewer.md":
            "---\ntitle: Reviewer\nstatus: active\ncreated: 2025-12-01\n"
            "updated: 2025-12-01\ntags: [role]\n---\n# Reviewer\n\nRole page.\n",
        "wiki/index.md": "# Wiki Index\n\nCompatibility redirects only.\n",
        "wiki/Old-Notes.md":
            "---\ntitle: Old Notes\ntype: overview\nstatus: active\ncreated: 2025-12-01\n"
            "updated: 2025-12-01\ntags: [meta]\n---\n# Old Notes\n\nCompatibility page (redirect target placeholder).\n",
    }


def create(vault: Path, *, version: str, with_snapshot: bool, no_index: bool,
           variant: str) -> "list[str]":
    """建库；返回写过的库内相对路径（排序）。"""
    written: "list[str]" = []
    build_dirs(vault)

    today = date.today().isoformat()
    agents_tpl = (PACK / "templates" / "agents-thin.md").read_text(encoding="utf-8")
    agents = agents_tpl.replace("{version}", version).replace("{date}", today)
    _write(vault / "AGENTS.md", agents)
    written.append("AGENTS.md")

    if variant == "second":
        for rel, text in variant_second_pages().items():
            _write(vault / rel, text)
            written.append(rel)

    if with_snapshot:
        _write(vault / "raw" / "notes" / "Immutable-Snapshot.md", snapshot_note())
        written.append("raw/notes/Immutable-Snapshot.md")

    if not no_index:
        # 规格 §3/§10.4 Q1：七分区各带 index.md —— inbox 也必须有；但引擎按旧口径
        # 不管理 inbox（临时暂存区不重建），所以由骨架助手直接生成一次。
        inbox = vault / "raw" / "inbox"
        written.append(indexing.write_index(vault, inbox, indexing.render(vault, inbox)))
        written.extend(indexing.rebuild(vault))
    return sorted(set(written))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="create_vault.py",
        description="生成符合规格 §3 的最小 WikiPARA 库骨架（无 system/）")
    ap.add_argument("--vault", required=True, help="目标库根（必须不存在或为空目录）")
    ap.add_argument("--version", default=None,
                    help="写进 AGENTS.md 声明的 skill 版本（默认取 default-manifest.json）")
    ap.add_argument("--with-snapshot", action="store_true",
                    help="额外生成带 sha256 的不可变快照（hash 检出 fixture 用）")
    ap.add_argument("--no-index", action="store_true", help="不生成 index.md（调试）")
    ap.add_argument("--variant", choices=["default", "second"], default="default",
                    help="second = 第二异构库（可选扩展 + 更深的主题层，B8 用）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    try:
        if not args.vault or not Path(args.vault).is_absolute():
            raise Refused("bad_vault", "--vault 必须是绝对路径（无默认、无环境变量回退）")
        vault = Path(args.vault).resolve()
        if vault.exists() and (not vault.is_dir() or any(vault.iterdir())):
            print(f"refused: --vault 必须不存在或为空目录：{vault}", file=sys.stderr)
            return 2
        version = args.version or _manifest_version()
        written = create(vault, version=version, with_snapshot=args.with_snapshot,
                         no_index=args.no_index, variant=args.variant)
        if args.json:
            print(json.dumps({"vault": str(vault), "version": version,
                              "variant": args.variant, "files_written": written},
                             ensure_ascii=False, indent=2))
        else:
            print(f"created {vault} (version={version} variant={args.variant} "
                  f"files={len(written)})")
        return 0
    except WikiparaError as e:
        print(f"refused[{e.code.name}]: {e}", file=sys.stderr)
        return int(e.code)
    except OSError as e:
        print(f"failed: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
