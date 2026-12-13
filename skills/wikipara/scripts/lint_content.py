#!/usr/bin/env python3
"""lint_content.py — 内容级只读 lint（规格 §5 report-only / §8.1 基线；技术方案 §8）。

切片归属：S2（从 parawiki `system/scripts/lint_content.py` 移植，作用域改 `--vault`）。

移植修正（技术方案 §8.2）：
  - `ALLOWED_ROOT_DIRS` 从 `{raw, system, wiki}` 改为 `{raw, wiki}`：新模型无 `system/`，
    出现即 `root-layout` ERROR；`.agents/skills/**` 整棵子树因点开头而天然豁免。
  - 知识层（frontmatter / long / contested / orphans 等页面类检查）取自
    `default-manifest.json.knowledge_roots`（R9 定案 raw/notes + raw/projects）；
    `wiki/` **不再当知识层**，只做导航一致性（`wiki-nav`：未登记页、转向目标缺失、孤儿转向页），
    不因长度/重合被判。
  - **hash 类 ERROR 保留且是唯一 kill 来源**（规格 §5 不变式）：类别注册表里
    `hash.kill_condition = True`，kill 判定只看注册表、不看类别名字面。
  - **raw/secret/** 全程不 open**：`walk_md()` 直接排除该子树（`read_text()` 是唯一读入口，
    单测用 mock 断言从未被 secret 路径调用）；secret 的路径级登记在 candidates.py。
  - 类别数量不写死：输出按实际出现的 category 汇总，规则只引用 CATEGORY_REGISTRY。

用法：
  python3 scripts/lint_content.py --vault <W> [--json] [--quiet] [--strict]
                                  [--roots a,b] [--check <category>] [--hash <path>]
退出码：0 无 ERROR；1 有 ERROR；2 参数/库根非法（Refused，零写入）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import indexing, paths  # noqa: E402
from lib.errors import Refused, WikiparaError  # noqa: E402

PACK = Path(__file__).resolve().parents[1]

# ---- 类别注册表（数据化；规则文件只引用它，不列数字）----
CATEGORY_REGISTRY = {
    "frontmatter":       {"label": "frontmatter",       "default_sev": "WARN"},
    "index":             {"label": "index",             "default_sev": "ERROR"},
    "root-layout":       {"label": "root-layout",       "default_sev": "ERROR"},
    "hash":              {"label": "hash",              "default_sev": "ERROR", "kill_condition": True},
    "links":             {"label": "links",             "default_sev": "WARN"},
    "ambiguous-links":   {"label": "ambiguous-links",   "default_sev": "WARN"},
    "duplicate-names":   {"label": "duplicate-names",   "default_sev": "WARN"},
    "wiki-nav":          {"label": "wiki-nav",          "default_sev": "WARN"},
    "long":              {"label": "long",              "default_sev": "WARN"},
    "inbox":             {"label": "inbox",             "default_sev": "WARN"},
    "contested":         {"label": "contested",         "default_sev": "INFO"},
    "broken-link":       {"label": "broken-link",       "default_sev": "WARN"},
    "orphans":           {"label": "orphans",           "default_sev": "INFO"},
}

ALLOWED_ROOT_DIRS = {"raw", "wiki"}
IGNORED_ROOT_DIRS = {".git", ".obsidian", ".obsidian-pc", ".idea", ".vscode", ".smart-env",
                     "__pycache__", "node_modules", ".agents"}
SKIP_DIR_NAMES = {"__pycache__", "node_modules", "attachment"}
WIKI_NAV_FILES = {"index.md", "home.md", "log.md", "backlog.md", "README.md"}
STRUCTURAL_BASENAMES = {"index", "README"}
SOURCE_FIELDS = ("source_path", "source_kind", "ingested", "sha256", "retention")
MAX_LINES = 200
INBOX_DAYS = 7

LINK_W = re.compile(r"\[\[([^\]]+)\]\]")
LINK_MD = re.compile(r"(?<!\!)\[[^\]]*\]\(([^)]+)\)")
FM = re.compile(r"^---\n(.*?)\n---\n", re.S)


# ---- 唯一读入口（raw/secret 永不经过这里；单测据 mock 断言）----
def read_text(p: Path) -> str:
    """唯一读入口（D-1 守卫）：解析后落在 `raw/secret/**` 的文件一律拒绝读取。

    遍历层已经不产出这类路径；这里是第二道闸——任何将来新增的读取点都会在
    读到 secret 之前抛错，而不是把内容带进 findings。
    """
    p = Path(p)
    if paths.resolves_into_secret(p.parent, p) or paths.is_secret_parts(p.resolve().parts):
        raise RuntimeError(f"refused to read raw/secret content: {p}")
    return p.read_text(encoding="utf-8", errors="ignore")


def rel(vault: Path, p: Path) -> str:
    return Path(p).relative_to(vault).as_posix()


def split_fm(text: str):
    m = FM.match(text)
    if not m:
        return {}, text
    fm = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip()
    return fm, text[m.end():]


def sha_body(text: str) -> str:
    """与 spec/规则同一口径：frontmatter 之后正文 lstrip("\\n") 的 sha256。"""
    _, body = split_fm(text)
    return hashlib.sha256(body.lstrip("\n").encode("utf-8")).hexdigest()


def strip_code(t: str) -> str:
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"`[^`\n]*`", " ", t)
    return t


def _rp(vault: Path, p: Path) -> str:
    """相对化但不抛异常（链接可能指向库外）。"""
    try:
        return Path(p).relative_to(vault).as_posix()
    except ValueError:
        return Path(p).as_posix()


def is_secret_rel(rp: str) -> bool:
    parts = Path(rp).parts
    return len(parts) >= 2 and parts[0] == "raw" and parts[1] == "secret"


def walk_md(vault: Path) -> "list[Path]":
    """所有要读的 Markdown：跳过隐藏目录 / __pycache__，以及 **raw/secret 整棵子树**。

    D-1：遍历走 `paths.walk_tree()`——**不跟随目录符号链接**，并跳过任何
    解析后落在 `raw/secret/**` 的项（库内任意位置指向 secret 的链接都不例外）。
    """
    vault = Path(vault)
    out: "list[Path]" = []
    for path, is_dir in paths.walk_tree(vault, skip_names=SKIP_DIR_NAMES):
        if is_dir:
            continue
        rel = path.relative_to(vault)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if path.suffix != ".md" or is_secret_rel(rel.as_posix()):
            continue
        out.append(path)
    return sorted(out)


def knowledge_roots(vault: Path, override: "str | None" = None) -> "tuple[str, ...]":
    if override:
        return tuple(r.strip().strip("/") for r in override.split(",") if r.strip())
    import json as _json
    with open(PACK / "default-manifest.json", "r", encoding="utf-8") as fh:
        return tuple(_json.load(fh)["knowledge_roots"])


def lint(vault: Path, *, roots: "tuple[str, ...]", strict: bool = False,
         only: "str | None" = None) -> "list[dict]":
    """返回 findings 列表（severity/category/path/message）。纯只读。"""
    vault = Path(vault)
    all_files = walk_md(vault)
    texts: "dict[Path, str]" = {}
    unreadable: "dict[Path, OSError]" = {}
    for p in all_files:
        try:
            texts[p] = read_text(p)
        except OSError as exc:
            # D-9：断链/循环/无权限的符号链接不得让整次 lint 崩掉（否则 plan/apply/verify
            # 全部退化成 baseline_unparsable，库彻底无法维护）。降级为 report-only finding。
            unreadable[p] = exc
    files = [p for p in all_files if p in texts]
    findings: "list[dict]" = []

    def add(sev: str, cat: str, path, msg: str) -> None:
        assert cat in CATEGORY_REGISTRY, f"未注册类别：{cat}"
        findings.append({"severity": sev, "category": cat,
                         "path": rel(vault, path) if path else "", "message": msg})

    if only in (None, "broken-link"):
        for p, exc in sorted(unreadable.items()):
            add("WARN", "broken-link", p,
                f"无法读取（断链 / 循环链接 / 权限）：{type(exc).__name__}")

    def on(cat: str) -> bool:
        return only is None or cat == only

    nav_names = {name.casefold() for name in WIKI_NAV_FILES}

    def is_knowledge(p: Path) -> bool:
        rp = rel(vault, p)
        return (any(rp.startswith(r + "/") for r in roots)
                and p.name.casefold() not in nav_names)

    knowledge_pages = [p for p in files if is_knowledge(p)]
    wiki_pages = [p for p in files
                  if rel(vault, p).startswith("wiki/") and p.name.casefold() not in nav_names]

    # 1 frontmatter：只检查「已声明来源元数据」的知识页（raw 快照契约）；wiki 不套知识页字段
    if on("frontmatter"):
        for p in knowledge_pages:
            fm, _ = split_fm(texts[p])
            if not (set(fm) & set(SOURCE_FIELDS)):
                continue
            sev = "ERROR" if strict else "WARN"
            if not fm:
                add(sev, "frontmatter", p, "来源快照缺少 frontmatter")
                continue
            for k in SOURCE_FIELDS:
                if k not in fm or not fm[k].strip():
                    add(sev, "frontmatter", p, f"来源快照缺少字段 {k}")

    # 2 links + ambiguous-links（raw 内断链降为 INFO：证据层不逐字维护链接）
    by_name: "dict[str, list[Path]]" = {}
    for p in files:
        by_name.setdefault(p.stem.casefold(), []).append(p)

    if on("links") or on("ambiguous-links"):
        for p in files:
            t = strip_code(texts[p])
            raw_page = rel(vault, p).startswith("raw/")
            for m in LINK_W.finditer(t):
                target = m.group(1).split("|")[0].strip()
                target = target.split("#")[0].strip()
                if not target or any(ch in target for ch in "{}()$") or target in ("...", "…"):
                    continue
                has_path = "/" in target or "\\" in target
                cands = [] if has_path else by_name.get(Path(target).stem.casefold(), [])
                if len(cands) > 1 and Path(target).stem.casefold() not in {x.casefold() for x in STRUCTURAL_BASENAMES}:
                    if on("ambiguous-links"):
                        add("WARN", "ambiguous-links", p,
                            f"[[{target}]] 有 {len(cands)} 个同名目标：" + "; ".join(rel(vault, q) for q in cands))
                    continue
                if not on("links"):
                    continue
                if Path(target).suffix and Path(target).suffix != ".md":
                    if (vault / target).exists():
                        continue
                cand = vault / (target if target.endswith(".md") else target + ".md")
                if cand.exists() or by_name.get(Path(target).stem.casefold()):
                    continue
                d = vault / target
                if d.is_dir() and (d / "index.md").exists():
                    continue
                # raw/secret/index.md 是「若存在才检查」的可选文件且永不重建（规格 §3/§5），
                # 因此指向它的链接不算断链；只做路径判定，不 open 任何 secret 文件。
                if is_secret_rel(_rp(vault, d if d.is_dir() else cand)):
                    continue
                sev = "ERROR" if strict else ("INFO" if raw_page else "WARN")
                add(sev, "links", p, f"断链 [[{target}]]")
            if not on("links"):
                continue
            for m in LINK_MD.finditer(t):
                href = m.group(1).strip().strip("<>")
                if href.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                tgt = (p.parent / href.split("#")[0]).resolve()
                if tgt.suffix and tgt.suffix != ".md":
                    continue
                if not tgt.exists() and not (tgt.parent / (tgt.name + ".md")).exists():
                    if is_secret_rel(_rp(vault, tgt)):
                        continue
                    sev = "INFO" if raw_page else ("ERROR" if strict else "WARN")
                    add(sev, "links", p, f"md 链接可能断裂 ({href})")

    # 3 duplicate markdown basenames
    if on("duplicate-names"):
        structural = {x.casefold() for x in STRUCTURAL_BASENAMES}
        for stem, candidates in sorted(by_name.items()):
            if len(candidates) <= 1 or stem in structural:
                continue
            add("WARN", "duplicate-names", candidates[0],
                f"同名 Markdown 文件 {len(candidates)} 个：" + "; ".join(rel(vault, q) for q in candidates))

    # 4 index：目录缺 index（secret 子树降为 INFO）+ 知识页未登记
    if on("index"):
        for directory in indexing.scan(vault):
            if not (directory / "index.md").exists():
                add("ERROR", "index", directory, "目录缺少 index.md")
        for directory in indexing.secret_dirs(vault):
            if not (directory / "index.md").exists():
                add("INFO", "index", directory,
                    "raw/secret 目录缺少 index.md（仅登记型，不阻断）")
        for p in knowledge_pages:
            idx = p.parent / "index.md"
            if not idx.exists():
                continue
            if p.stem not in read_text(idx):
                add("WARN", "index", p, f"未登记进 {rel(vault, idx)}")

    # 5 long：只约束知识页；已声明来源快照（raw 完整来源）与导航文件豁免
    if on("long"):
        for p in knowledge_pages:
            fm, _ = split_fm(texts[p])
            if set(fm) & set(SOURCE_FIELDS):
                continue
            n = texts[p].count("\n")
            if n > MAX_LINES:
                add("WARN", "long", p, f"{n} 行 > {MAX_LINES}，考虑拆分")

    # 6 hash（不变式：保留该类 ERROR；kill 判定只看注册表标记）
    if on("hash"):
        for p in files:
            rp = rel(vault, p)
            if not rp.startswith("raw/"):
                continue
            fm, _ = split_fm(texts[p])
            want_h = fm.get("sha256", "").strip()
            if not want_h:
                continue
            if sha_body(texts[p]) != want_h:
                add("ERROR", "hash", p, "sha256 不匹配（来源被改过或元数据被改动）")

    # 7 inbox：滞留 > 7 天
    if on("inbox"):
        inbox = vault / "raw" / "inbox"
        if inbox.exists():
            cutoff = time.time() - INBOX_DAYS * 86400
            for p in sorted(inbox.rglob("*.md")):
                try:
                    mtime = p.stat().st_mtime
                except OSError:
                    continue                      # D-9：断链/不可 stat 的项跳过
                if mtime < cutoff:
                    add("WARN", "inbox", p, f"滞留超过 {INBOX_DAYS} 天")

    # 8 contested / stale / low-confidence（知识页）
    if on("contested"):
        for p in knowledge_pages:
            fm, _ = split_fm(texts[p])
            if fm.get("contested", "").lower() == "true":
                add("INFO", "contested", p, "contested: true（待裁定）")
            if fm.get("status", "").lower() == "stale":
                add("INFO", "contested", p, "status: stale")
            if fm.get("confidence", "").lower() == "low":
                add("INFO", "contested", p, "confidence: low")

    # 9 orphans（知识页无入链；只做登记型提示）
    if on("orphans"):
        inbound = {p: 0 for p in knowledge_pages}
        for p in files:
            for m in LINK_W.finditer(texts[p]):
                stem = Path(m.group(1).split("|")[0].strip()).stem.casefold()
                for q in knowledge_pages:
                    if q.stem.casefold() == stem and q != p:
                        inbound[q] += 1
        for p, n in inbound.items():
            if n == 0:
                add("INFO", "orphans", p, "无入链（孤儿页）")

    # 10 wiki-nav：兼容导航一致性（未登记页 / 转向目标缺失 / 孤儿转向页）
    if on("wiki-nav"):
        wiki_index = vault / "wiki" / "index.md"
        idx_text = read_text(wiki_index) if wiki_index.exists() else ""
        inbound_wiki = {p: 0 for p in wiki_pages}
        for p in wiki_pages:
            t = strip_code(texts[p])
            for m in LINK_W.finditer(t):
                stem = Path(m.group(1).split("|")[0].strip()).stem.casefold()
                for q in wiki_pages:
                    if q.stem.casefold() == stem and q != p:
                        inbound_wiki[q] += 1
            for m in LINK_MD.finditer(t):
                href = m.group(1).strip().strip("<>")
                if href.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                tgt = (p.parent / href.split("#")[0]).resolve()
                if tgt.suffix and tgt.suffix != ".md":
                    continue
                if not tgt.exists() and not (tgt.parent / (tgt.name + ".md")).exists():
                    add("WARN", "wiki-nav", p, f"兼容转向目标不存在 ({href})")
            if wiki_index.exists() and p.stem not in idx_text and p.name != "index.md":
                add("WARN", "wiki-nav", p, f"未登记进 wiki/index.md")
            if inbound_wiki[p] == 0 and p.stem not in idx_text:
                add("INFO", "wiki-nav", p, "孤儿转向页（无入链且未登记）")

    # 11 root-layout：根级内容目录必须恰为 {raw, wiki}（.agents/skills/** 因点开头豁免）
    if on("root-layout"):
        root_dirs = {
            p.name for p in vault.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name not in IGNORED_ROOT_DIRS
        }
        for name in sorted(root_dirs - ALLOWED_ROOT_DIRS):
            add("ERROR", "root-layout", vault / name,
                f"根级目录不在允许清单 {sorted(ALLOWED_ROOT_DIRS)} 中（规格 §3 具名黑名单）")
        for name in sorted(ALLOWED_ROOT_DIRS - root_dirs):
            add("ERROR", "root-layout", vault / name, "缺少根级内容目录")

    order = {"ERROR": 0, "WARN": 1, "INFO": 2}
    findings.sort(key=lambda f: (order[f["severity"]], f["category"], f["path"]))
    return findings


def summarize(findings: "list[dict]") -> dict:
    errors = sum(1 for f in findings if f["severity"] == "ERROR")
    warns = sum(1 for f in findings if f["severity"] == "WARN")
    categories: "dict[str, int]" = {}
    for f in findings:
        categories[f["category"]] = categories.get(f["category"], 0) + 1
    return {
        "errors": errors,
        "warnings": warns,
        "findings": findings,
        "categories": categories,       # additive（§8.2），不破坏前三键
        "findings_count": len(findings),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="lint_content.py",
        description="内容级只读 lint（知识层来自 default-manifest.json；raw/secret 永不读取）")
    ap.add_argument("--vault", required=True, help="目标库根（绝对路径，无默认）")
    ap.add_argument("--quiet", action="store_true", help="只显示 WARN/ERROR")
    ap.add_argument("--json", action="store_true", help="机器可读 {errors,warnings,findings,categories}")
    ap.add_argument("--check", default=None, help="只跑一个类别（见 CATEGORY_REGISTRY）")
    ap.add_argument("--roots", default=None,
                    help="覆盖知识层根目录（逗号分隔；默认读 default-manifest.json.knowledge_roots）")
    ap.add_argument("--hash", dest="hash_file", default=None, help="打印某文件正文的 sha256")
    ap.add_argument("--strict", action="store_true",
                    help="frontmatter 缺失与断链按 ERROR 处理（默认非 strict，WARN 棘轮）")
    args = ap.parse_args(argv)

    try:
        vault = paths.resolve_vault(args.vault)
        if args.hash_file:
            p = Path(args.hash_file)
            if not p.is_absolute():
                p = vault / p
            print(sha_body(read_text(p)))
            return 0
        if args.check and args.check not in CATEGORY_REGISTRY:
            raise Refused("unknown_category", f"未知类别 {args.check!r}（见 CATEGORY_REGISTRY）")
        roots = knowledge_roots(vault, args.roots)
        findings = lint(vault, roots=roots, strict=args.strict, only=args.check)
        payload = summarize(findings)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=1))
        else:
            shown = [f for f in findings if not args.quiet or f["severity"] != "INFO"]
            for f in shown:
                print(f"{f['severity']:5s} [{f['category']:15s}] {f['path']}: {f['message']}")
            if not shown:
                print("clean: 0 findings")
            print(f"\n合计: {payload['errors']} errors / {payload['warnings']} warnings / "
                  f"{payload['findings_count']} findings（roots={','.join(roots)}）")
        return 1 if payload["errors"] else 0
    except WikiparaError as e:
        print(f"refused[{e.code.name}]: {e}", file=sys.stderr)
        return int(e.code)


if __name__ == "__main__":
    sys.exit(main())
