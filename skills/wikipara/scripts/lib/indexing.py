"""索引引擎（唯一实现，被 update_indexes.py 与 maintenance.py 的 auto-apply 共用）。

切片归属：S1（技术方案 §7；规格 §5/§7）。写入副作用仅此一处（§2.4 纪律）。

设计要点（逐条对应方案）：
  - **作用域化**：所有函数首参 `vault: Path`，模块级不留任何 vault 根常量；
    标题覆盖表来自 `<pack>/templates/index-titles.json`（唯一来源，不硬编码目录名）。
  - **raw/secret/index.md 永不重建**（三层拦截，本文件承载前两层）：
      ① 单一写入口 `write_index()` 首行 `is_secret_index` → 抛 ProgrammingError；
      ② `scan()` 不把 raw/secret 子树纳入重建集，`check()` 仍检测其 missing/stale
         但输出到独立的 `secret_index` 字段（供 plan 产出 advisory，不参与 auto-apply）。
    第三层（记录写入前 assert_no_secret_index）归 S3 的 lib/evidence.py。
  - **算法复用**：AUTO-INDEX 双标记、父索引回链、inbox 不索引、Unsorted 深层不索引、
    quote() 链接转义、标题解析优先级（既有 H1 > 标题表 > 目录名派生）逐条保留；
    **删除**旧脚本对 raw/secret 的 chmod 600/700 副作用（新模型下 secret 权限归库所有者）。
  - 输出文本与旧工具兼容：`MISSING` / `STALE` / `indexes checked=…` / `indexes updated=…`。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from lib import paths as _paths

START = "<!-- AUTO-INDEX:START -->"
END = "<!-- AUTO-INDEX:END -->"
IGNORED_DIR_NAMES = {"__pycache__"}
FORBIDDEN_PARTS = IGNORED_DIR_NAMES
TITLES_FILE = "templates/index-titles.json"
FM_PREFIX = "---\n"


class ProgrammingError(Exception):
    """实现不变式被违反（例如往 raw/secret/index.md 写入）——不是用户错误，是 bug。"""


def is_secret_index(rel: str) -> bool:
    """唯一判定点（§7.3）：库内相对路径是否属于 raw/secret 子树。"""
    parts = Path(rel).parts
    return len(parts) >= 2 and parts[0] == "raw" and parts[1] == "secret"


def pack_root() -> Path:
    """当前执行的包根（`scripts/lib/indexing.py` → `<pack>`）。不缓存，避免装错树。"""
    return Path(__file__).resolve().parents[2]


def load_titles(templates_dir: Path | None = None) -> "dict[str, str]":
    """目录名 → 标题覆盖表。键为库内 POSIX 相对路径，`.` 表示库根。"""
    path = (templates_dir or (pack_root() / "templates")) / Path(TITLES_FILE).name
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def _rel(vault: Path, directory: Path) -> str:
    rel = directory.relative_to(vault).as_posix()
    return "." if rel == "." else rel


def _is_inbox(rel_parts: "tuple[str, ...]") -> bool:
    return rel_parts[:2] == ("raw", "inbox")


def _is_hidden_or_junk(rel_parts: "tuple[str, ...]") -> bool:
    return any(p.startswith(".") or p in IGNORED_DIR_NAMES for p in rel_parts)


def _scope_ok(rel_parts: "tuple[str, ...]", scopes: "list[tuple[tuple[str, ...], bool]] | None") -> bool:
    """`--path` 收窄：给定相对路径本身与子树；路径是文件时额外带上其父目录。"""
    if not scopes:
        return True
    for scope, is_dir in scopes:
        if rel_parts[: len(scope)] == scope:      # 子树（含自身）
            return True
        if not is_dir and len(rel_parts) == len(scope) - 1 and scope[: len(rel_parts)] == rel_parts:
            return True                            # 文件路径 → 其所在目录（index 列表要更新）
    return False


def _scopes(vault: Path, paths: "list[str] | None") -> "list[tuple[tuple[str, ...], bool]] | None":
    if not paths:
        return None
    return [(tuple(Path(p).parts), (Path(vault) / p).is_dir()) for p in paths]


def scan(vault: Path, paths: "list[str] | None" = None) -> "list[Path]":
    """需要 index.md 的目录集合（不含 raw/secret 子树；§7.3 第二层）。

    例外沿用旧工具：`raw/inbox/` 整棵不索引；`raw/inbox/Unsorted` 只索引集合根，
    其下 3 层以上（导入的整包站点/报告）不索引；隐藏目录与 __pycache__ 跳过。
    """
    vault = Path(vault)
    scopes = _scopes(vault, paths)
    out: "list[Path]" = [vault]
    # D-1：不跟随目录符号链接，且跳过任何解析后落在 raw/secret/** 的项
    for path, is_dir in _paths.walk_tree(vault, skip_names=IGNORED_DIR_NAMES):
        if not is_dir:
            continue
        rel = path.relative_to(vault)
        parts = rel.parts
        if _is_hidden_or_junk(parts):
            continue
        if parts[:2] == ("raw", "secret"):
            continue
        if _is_inbox(parts):
            continue
        if parts[:3] == ("raw", "inbox", "Unsorted") and len(parts) > 4:
            continue
        if not _scope_ok(parts, scopes):
            continue
        out.append(path)
    return sorted(out, key=lambda p: (len(p.relative_to(vault).parts), str(p)))


def secret_dirs(vault: Path) -> "list[Path]":
    """raw/secret 子树里实际存在的目录（只用于 check 的独立字段；永不重建）。"""
    root = Path(vault) / "raw" / "secret"
    if not root.is_dir():
        return []
    return [root] + sorted(p for p in root.rglob("*") if p.is_dir())


def title_for(vault: Path, directory: Path, titles: "dict[str, str] | None" = None) -> str:
    titles = load_titles() if titles is None else titles
    rel = _rel(Path(vault), Path(directory))
    if rel in titles:
        return titles[rel]
    name = Path(directory).name.replace("-", " ").replace("_", " ").strip()
    return f"{name} Index"


def _read_index_safely(vault: Path, index: Path) -> str:
    """读既有 index.md 的守卫（D-1）。

    拒绝任何**解析后落在 `raw/secret/**`** 的读取，唯一例外是
    `<W>/raw/secret/index.md` 本身——它的 stale 判定必须读它（规格 §10.1 组 2 第 4 步），
    这是 D-4 记录在案的规格内部张力；其余 secret 内容一律不读。
    """
    resolved = Path(index).resolve()
    secret_index = (Path(vault).resolve() / "raw" / "secret" / "index.md")
    if _paths.is_secret_parts(resolved.parts) and resolved != secret_index:
        raise ProgrammingError(f"refusing to read index that resolves into raw/secret: {index}")
    return Path(index).read_text(encoding="utf-8")


def existing_title(index: Path, fallback: str, vault: "Path | None" = None) -> str:
    if index.exists():
        for line in _read_index_safely(vault or index.parent, index).splitlines():
            if line.startswith("# "):
                return line[2:].strip()
    return fallback


def parent_line(vault: Path, directory: Path, titles: "dict[str, str] | None" = None) -> "str | None":
    vault = Path(vault)
    directory = Path(directory)
    rel = directory.relative_to(vault)
    if rel == Path("."):
        return None
    parent = directory.parent
    parent_index = parent / "index.md"
    label = existing_title(parent_index, title_for(vault, parent, titles))
    if parent == vault:
        label = "Home"
    target = parent_index.relative_to(vault).with_suffix("").as_posix()
    return f"> 上级索引：[[{target}|{label}]]"


def link(label: str, target: str) -> str:
    return f"- [{label}](<{target}>)"


def auto_block(vault: Path, directory: Path) -> str:
    vault = Path(vault)
    directory = Path(directory)
    def _eligible(child: Path) -> bool:
        """D-1：指向 raw/secret 的符号链接（文件或目录）一律不进索引条目。

        索引只写**名字**，但 dirlink/index.md 这样的条目会把读者引到 secret 里，
        而且 stale 判定会顺着它去渲染——所以从入口处就不列。
        """
        if child.name.startswith(".") or child.name in IGNORED_DIR_NAMES:
            return False
        if child.is_symlink() and _paths.resolves_into_secret(vault, child):
            return False
        return True

    dirs = sorted(
        [p for p in directory.iterdir()
         if p.is_dir() and not p.is_symlink() and _eligible(p)],
        key=lambda p: p.name.casefold(),
    )
    files = sorted(
        [p for p in directory.iterdir()
         if p.is_file() and p.name != "index.md" and _eligible(p)],
        key=lambda p: p.name.casefold(),
    )
    lines = [START, "## Directory Contents", ""]
    if dirs:
        lines.extend(["### Subdirectories", ""])
        for child in dirs:
            child_rel = child.relative_to(vault).parts
            # inbox 子树没有 index.md，链接到目录本身
            target = f"{quote(child.name)}/" if child_rel[:2] == ("raw", "inbox") else f"{quote(child.name)}/index.md"
            lines.append(link(child.name, target))
        lines.append("")
    if files:
        lines.extend(["### Files", ""])
        for file in files:
            display = file.stem if file.suffix == ".md" else file.name
            lines.append(link(display, quote(file.name)))
        lines.append("")
    if not dirs and not files:
        lines.extend(["- 暂无条目。", ""])
    lines.append(END)
    return "\n".join(lines)


def _strip_template_comments(text: str) -> str:
    """去掉模板文件头部的编辑说明注释（S0 交付时写在模板里，不应进生成物）。"""
    return re.sub(r"\A(?:\s*<!--.*?-->\s*)+", "", text, flags=re.S)


def _fill_template(vault: Path, directory: Path, titles: "dict[str, str]") -> str:
    root_tpl = pack_root() / "templates" / "index-root.md"
    section_tpl = pack_root() / "templates" / "index-section.md"
    rel = _rel(vault, directory)
    title = title_for(vault, directory, titles)
    if rel == ".":
        text = _strip_template_comments(root_tpl.read_text(encoding="utf-8"))
        return text.replace("{title}", title).replace("{parent_line}", "")
    text = _strip_template_comments(section_tpl.read_text(encoding="utf-8"))
    parent = directory.parent
    parent_index = parent / "index.md"
    label = existing_title(parent_index, title_for(vault, parent, titles))
    if parent == vault:
        label = "Home"
    target = parent_index.relative_to(vault).with_suffix("").as_posix()
    return (text.replace("{title}", title)
                .replace("{parent_path}", target)
                .replace("{parent_label}", label))


def render(vault: Path, directory: Path, titles: "dict[str, str] | None" = None) -> str:
    """生成目录 index.md 的规范文本（纯函数：同一状态必得同一字节）。"""
    vault = Path(vault)
    directory = Path(directory)
    titles = load_titles() if titles is None else titles
    index = directory / "index.md"
    if index.exists():
        text = _read_index_safely(vault, index).rstrip()
    else:
        text = _fill_template(vault, directory, titles).rstrip()

    rel = directory.relative_to(vault)
    # wiki/ 兼容导航页保留旧工具的 frontmatter 生成行为（已有则不重复加）
    if rel.parts and rel.parts[0] == "wiki" and not text.startswith(FM_PREFIX):
        title = title_for(vault, directory, titles)
        from datetime import date
        today = date.today().isoformat()
        text = (
            f"---\ntitle: {title}\ntype: index\nstatus: active\n"
            f"created: {today}\nupdated: {today}\ntags:\n  - meta\n  - index\n---\n\n" + text
        )

    lines = text.splitlines()
    if not any(line.startswith("# ") for line in lines):
        lines = [f"# {title_for(vault, directory, titles)}", "", *lines]

    parent = parent_line(vault, directory, titles)
    parent_positions = [i for i, line in enumerate(lines) if line.startswith("> 上级索引：")]
    if parent is None:
        lines = [line for line in lines if not line.startswith("> 上级索引：")]
    elif parent_positions:
        lines[parent_positions[0]] = parent
        for i in reversed(parent_positions[1:]):
            lines.pop(i)
    else:
        h1 = next(i for i, line in enumerate(lines) if line.startswith("# "))
        lines[h1 + 1:h1 + 1] = ["", parent]

    text = "\n".join(lines).rstrip()
    block = auto_block(vault, directory)
    if START in text and END in text:
        before = text.split(START, 1)[0].rstrip()
        after = text.split(END, 1)[1].lstrip("\n")
        text = before + "\n\n" + block + ("\n\n" + after if after else "")
    else:
        headings = [i for i, line in enumerate(text.splitlines()) if line.startswith("## ")]
        if headings:
            lines = text.splitlines()
            pos = headings[0]
            text = "\n".join(lines[:pos]).rstrip() + "\n\n" + block + "\n\n" + "\n".join(lines[pos:]).rstrip()
        else:
            text = text + "\n\n" + block
    return text.rstrip() + "\n"


def write_index(vault: Path, directory: Path, text: str) -> str:
    """全仓唯一 index.md 写入口（§7.3 第一层）。raw/secret/** 一律拒绝。"""
    rel = _rel(Path(vault), Path(directory))
    if is_secret_index(rel if rel != "." else ""):
        raise ProgrammingError(
            f"refusing to write index under raw/secret: {rel!r}（规格 §5：secret 索引永不重建）")
    index = Path(directory) / "index.md"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text(text, encoding="utf-8")
    return f"{rel}/index.md" if rel != "." else "index.md"


@dataclass
class CheckResult:
    checked: int = 0
    missing: "list[str]" = field(default_factory=list)
    stale: "list[str]" = field(default_factory=list)
    secret_missing: "list[str]" = field(default_factory=list)
    secret_stale: "list[str]" = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.missing and not self.stale

    def as_dict(self) -> dict:
        return {
            "checked": self.checked,
            "missing": list(self.missing),
            "stale": list(self.stale),
            "secret_index": {
                "missing": list(self.secret_missing),
                "stale": list(self.secret_stale),
                "scope": "whole-vault",
                "tier": "pending-approval/advisory",
            },
        }


def check(vault: Path, paths: "list[str] | None" = None) -> CheckResult:
    """只读检查。raw/secret 的 missing/stale 只进 `secret_index` 字段、永不算 missing/stale。

    注意：secret 子树**不受 --path 收窄**（规格 §5/§6 R13 的口径延伸：secret 恒全库评估）。
    """
    vault = Path(vault)
    titles = load_titles()
    result = CheckResult()
    for directory in scan(vault, paths):
        result.checked += 1
        index = directory / "index.md"
        expected = render(vault, directory, titles)
        rel = _rel(vault, directory)
        index_rel = "index.md" if rel == "." else f"{rel}/index.md"
        if not index.exists():
            result.missing.append(index_rel)
        elif _read_index_safely(vault, index) != expected:
            result.stale.append(index_rel)
    for directory in secret_dirs(vault):
        index = directory / "index.md"
        index_rel = index.relative_to(vault).as_posix()
        if not index.exists():
            result.secret_missing.append(index_rel)
        elif index.read_text(encoding="utf-8") != render(vault, directory, titles):
            result.secret_stale.append(index_rel)
    return result


def rebuild(vault: Path, paths: "list[str] | None" = None) -> "list[str]":
    """执行重建，返回**实际发生内容改写**的库内相对路径（已排序；不含 secret）。

    §7.4：唯一调用者是 apply 的 auto-apply（以及 rollback 的收尾重建）；
    `indexes_rebuilt` 的语义因此无歧义。
    """
    vault = Path(vault)
    titles = load_titles()
    changed: "list[str]" = []
    for directory in scan(vault, paths):
        index = directory / "index.md"
        expected = render(vault, directory, titles)
        if index.exists() and _read_index_safely(vault, index) == expected:
            continue
        changed.append(write_index(vault, directory, expected))
    return sorted(changed)
