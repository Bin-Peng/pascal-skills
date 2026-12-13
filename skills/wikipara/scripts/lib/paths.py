"""路径与寻址：vault 解析、vault_id、--path 校验、记录寻址（技术方案 §2.3 / §11.1）。

切片归属：S0。所有函数纯读、零写入。

红线（规格 §4 硬约束 5、§6）：
  - `--vault` 只看显式入参：无默认路径、无环境变量回退、无记忆路径；
  - `--evidence-root` 必填且绝对（plan 可选；给定时也必须绝对）；
  - 证据根不得位于 `<W>` 内。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from lib.errors import Refused

RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")


def resolve_vault(raw: str) -> Path:
    """`--vault` → 规范化绝对路径。不存在 / 不是目录 / 相对路径 → Refused(2)。"""
    if not raw:
        raise Refused("missing_vault", "--vault 必填，无默认路径与环境变量回退（规格 §4 硬约束 5）")
    p = Path(raw)
    if not p.is_absolute():
        raise Refused("relative_vault", f"--vault 必须是绝对路径：{raw!r}")
    if not p.exists():
        raise Refused("vault_missing", f"库根不存在：{p}")
    if not p.is_dir():
        raise Refused("vault_not_dir", f"库根不是目录：{p}")
    return p.resolve()


def vault_id(vault: Path) -> str:
    """规格 §2 唯一算法：resolve() 规范化后取字符串 sha256 前 12 位小写 hex。

    resolve() 已解析符号链接、去尾斜杠与 `..`，故同一库的四种输入形态同值。
    不读库内标记，不用原样输入路径。
    """
    normalized = str(Path(vault).resolve())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def normalize_relpath(vault: Path, raw: str) -> str:
    """`--path` 写死（规格 §6）：必须为 `<W>` 内相对路径。

    拒绝：空串、绝对路径、含 `..` 越界、解析后不存在、逃逸到 `<W>` 外、指向 `<ER>`。
    返回库内 POSIX 相对路径。
    """
    vault = Path(vault).resolve()
    if raw is None or raw.strip() == "":
        raise Refused("empty_path", "--path 不能为空串")
    p = Path(raw)
    if p.is_absolute():
        raise Refused("absolute_path", f"--path 必须是库内相对路径：{raw!r}")
    if ".." in p.parts:
        raise Refused("dotdot_path", f"--path 含 .. 越界：{raw!r}")
    candidate = (vault / p)
    if not candidate.exists():
        raise Refused("path_missing", f"--path 解析后不存在：{raw!r}")
    resolved = candidate.resolve()
    if resolved != vault and vault not in resolved.parents:
        raise Refused("path_escape", f"--path 解析后逃逸出库根：{raw!r}")
    return resolved.relative_to(vault).as_posix()


def evidence_root(vault: Path, raw: str, *, required: bool) -> "Path | None":
    """`--evidence-root` 校验（GATE ①，规格 §6）：绝对路径、不在 `<W>` 内。

    plan / install 可选（plan 只校验形态，不创建、不要求已存在）；
    apply / verify / rollback / upgrade 必填，缺省即 Refused（无任何回退，规格 §2/§6）。
    """
    if raw is None or raw == "":
        if required:
            raise Refused("missing_evidence_root", "--evidence-root 必填（绝对路径），不允许配置/环境变量/记忆回退")
        return None
    p = Path(raw)
    if not p.is_absolute():
        raise Refused("relative_evidence_root", f"--evidence-root 必须是绝对路径：{raw!r}")
    rp = p.resolve()
    v = Path(vault).resolve()
    if rp == v or v in rp.parents:
        raise Refused("evidence_root_inside_vault", f"证据根不得位于库内：{raw!r}")
    if p.is_file():
        raise Refused("evidence_root_is_file", f"证据根路径是普通文件：{raw!r}")
    return rp


def record_candidates(er: Path, vid: str, run_id: str) -> "list[Path]":
    """两类文件名合计扫描（规格 §6 记录寻址）：
    `<ER>/<vid>/*/<run_id>.json` 与 `<ER>/<vid>/*/upgrade-<run_id>.json`。
    """
    if not RUN_ID_RE.match(run_id):
        raise Refused("bad_run_id", f"run_id 形态非法：{run_id!r}")
    base = Path(er) / vid
    if not base.is_dir():
        return []
    hits: "list[Path]" = []
    for sub in sorted(base.iterdir()):
        if not sub.is_dir():
            continue
        for name in (f"{run_id}.json", f"upgrade-{run_id}.json"):
            f = sub / name
            if f.is_file():
                hits.append(f)
    return sorted(hits)


def find_record(er: Path, vid: str, run_id: str) -> Path:
    """命中恰好 1 条才返回；0 条或 >1 条 → Refused(2)（规格 §6）。"""
    hits = record_candidates(er, vid, run_id)
    if not hits:
        raise Refused("record_not_found", f"记录不存在：<ER>/{vid}/*/{run_id}.json（含 upgrade- 前缀）")
    if len(hits) > 1:
        joined = " ".join(str(h) for h in hits)
        raise Refused("record_ambiguous", f"记录歧义（命中 {len(hits)} 条）：{joined}")
    return hits[0]

# ---------------------------------------------------------------- 安全遍历（D-1）

SECRET_DIR = ("raw", "secret")


def is_secret_parts(parts: "tuple[str, ...] | list[str]") -> bool:
    """路径分量里是否出现 `raw/secret` 连续段（用于相对路径与绝对路径两种形态）。"""
    parts = tuple(parts)
    for i in range(len(parts) - 1):
        if parts[i] == SECRET_DIR[0] and parts[i + 1] == SECRET_DIR[1]:
            return True
    return False


def is_secret_rel(rel: str) -> bool:
    return is_secret_parts(Path(rel).parts)


def resolves_into_secret(vault: Path, p: Path) -> bool:
    """p 解析符号链接后是否落在 `<W>/raw/secret/**`（含从库内任一路径进入）。

    只用 `Path.resolve(strict=False)` 做**判定**；对 secret 区内的 symlink 本函数不会
    被调用（那边一律 lstat-only，不解析目标）。
    """
    try:
        resolved = Path(p).resolve()
    except OSError:
        return False
    if is_secret_parts(resolved.parts):
        return True
    try:
        rel = resolved.relative_to(Path(vault).resolve())
    except (OSError, ValueError):
        return False
    return is_secret_rel(rel.as_posix())


def walk_tree(vault: Path, start: "Path | None" = None, *, skip_names: "set[str] | None" = None):
    """安全遍历：`os.scandir` 递归、**不跟随目录符号链接**、跳过解析后落在
    `raw/secret/**` 的项（无论从哪个路径进入）。

    yield `(path, is_dir)`。调用方自己决定跳过隐藏项与否（`skip_names` 供隐藏/垃圾名用）。
    """
    import os

    vault = Path(vault)
    skip = set(skip_names or ())
    stack = [Path(start) if start is not None else vault]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError:
            continue
        dirs: "list[Path]" = []
        for entry in entries:
            if entry.name in skip:
                continue
            path = Path(entry.path)
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_link = entry.is_symlink()
            except OSError:
                continue
            if is_link and resolves_into_secret(vault, path):
                continue                      # 指向 secret 的链接：不跟随、不产出
            if is_secret_parts(path.relative_to(vault).parts):
                continue                      # secret 子树整体不进入（只留 lstat 枚举给 candidates）
            if is_dir:
                dirs.append(path)
            yield path, False if not is_dir else True
        # 后进先出，保证父目录先于子目录被看到
        stack.extend(sorted(dirs, reverse=True))

