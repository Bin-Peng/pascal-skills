"""skill 包集合与 digest（技术方案 §9.2；§2.4 归属 S0(digest) → S6）。

S0 交付：`locked_file_set()`（唯一集合源）与 `pack_digest()`（规格 §4.2 逐字算法）。
S6 交付：`verify_lock` 两模式、`install_copy`、`chmod_writable`、只读位与副本比较。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

# 规格 §4 硬约束 2 的锁覆盖集：SKILL.md + 四目录（递归）+ 包根 default-manifest.json。
LOCKED_ROOT_FILES = ("SKILL.md", "default-manifest.json")
LOCKED_DIRS = ("rules", "schemas", "templates", "scripts")

# 方案 §2.1 B1-4：这些一律不入锁、不入 digest、不随 install 复制。
EXCLUDED_NAMES = {"skills-lock.json", "__pycache__", ".DS_Store"}


def _walk(base: Path, prefix: str = "") -> "list[str]":
    out: "list[str]" = []
    for entry in sorted(base.iterdir()):
        if entry.name in EXCLUDED_NAMES:
            continue
        rel = f"{prefix}{entry.name}"
        if entry.is_dir():
            out.extend(_walk(entry, rel + "/"))
        elif entry.is_file():
            out.append(rel)
    return out


def locked_file_set(pack: Path) -> "list[str]":
    """唯一集合源（§9.2）：skills-lock 的键集、digest 输入集、install 复制集
    三者全部由它派生。`<pack>/tests/` 与 `<pack>/LICENSE` 不在覆盖集内
    （B1：测试目录与仓库级文件不随包分发）。返回按 POSIX 相对路径 codepoint 升序。"""
    pack = Path(pack)
    files: "list[str]" = []
    for name in LOCKED_ROOT_FILES:
        if (pack / name).is_file():
            files.append(name)
    for d in LOCKED_DIRS:
        sub = pack / d
        if sub.is_dir():
            files.extend(_walk(sub, d + "/"))
    return sorted(files)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def pack_digest(pack: Path) -> str:
    """规格 §4.2 写死算法：对每个覆盖集文件取 f"{relpath}\\0{sha256(bytes)}\\n"
    拼接成字节串（UTF-8、无 BOM、无额外尾随换行），整串再 sha256，小写 hex。"""
    pack = Path(pack)
    h = hashlib.sha256()
    for rel in locked_file_set(pack):
        data = (pack / rel).read_bytes()
        h.update(f"{rel}\0{hashlib.sha256(data).hexdigest()}\n".encode("utf-8"))
    return h.hexdigest()


def file_hashes(pack: Path) -> "dict[str, str]":
    pack = Path(pack)
    return {rel: file_sha256(pack / rel) for rel in locked_file_set(pack)}


def read_manifest_version(pack: Path) -> str:
    import json
    with open(Path(pack) / "default-manifest.json", "r", encoding="utf-8") as fh:
        return json.load(fh)["skill_version"]


# ---- S6 起实现 ----

def verify_lock(pack: Path, mode: str = "runtime") -> dict:
    """锁校验（两模式 runtime/auth）。归属 S6。"""
    raise NotImplementedError("S6: verify_lock")


def install_copy(src: Path, dest: Path) -> "list[str]":
    """只写 dest、复制覆盖集 + 锁副本、置只读。归属 S6（S1 有最小版）。"""
    raise NotImplementedError("S6: install_copy")


def chmod_writable(path: Path) -> None:
    """换代/回滚前解锁（444/555 → 644/755）。归属 S6。"""
    raise NotImplementedError("S6: chmod_writable")
