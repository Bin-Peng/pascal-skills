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


# ---------------------------------------------------------------- 锁（S6）

RUNTIME_SUBPATH = Path(".agents") / "skills" / "wikipara"
LOCK_NAME = "skills-lock.json"
FILE_MODE = 0o444
DIR_MODE = 0o555


class LockResult(dict):
    """verify_lock 的返回（dict 子类，方便直接进 JSON 与断言）。"""

    @property
    def ok(self) -> bool:
        return not self["problems"]


def runtime_copy(vault: Path) -> Path:
    return Path(vault) / RUNTIME_SUBPATH


def read_lock(pack: Path) -> dict:
    import json
    path = Path(pack) / LOCK_NAME
    if not path.is_file():
        raise FileNotFoundError(path)
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def verify_lock(pack: Path, mode: str = "runtime") -> LockResult:
    """锁校验的唯一实现（技术方案 §9.2 / 规格 §4.2；S6 自 compliance.py 收回）。

    mode="runtime"：运行时只验证「副本内容 vs 副本内锁」——离线可查，不依赖权威源在场。
    mode="auth"：权威源/发布侧验证「包内容 vs 包内锁」，语义相同，用于 install 自检与
      发布门；两者分开只是为了让调用方写明意图，规则文件里也据此区分「谁写锁」。
    三重校验缺一不可：① 锁 files 键集 == locked_file_set()（B1 三集合同源）
    ② 逐文件 sha256 ③ 整包 pack_digest。
    """
    pack = Path(pack)
    problems: "list[str]" = []
    try:
        lock = read_lock(pack)
    except FileNotFoundError:
        return LockResult(mode=mode, pack=str(pack),
                          problems=[f"lock_missing: {pack / LOCK_NAME}"], files={}, version=None)
    except ValueError as exc:
        return LockResult(mode=mode, pack=str(pack),
                          problems=[f"lock_unparsable: {exc}"], files={}, version=None)
    files = locked_file_set(pack)
    if sorted(lock.get("files", {})) != sorted(files):
        missing = sorted(set(lock.get("files", {})) - set(files))
        extra = sorted(set(files) - set(lock.get("files", {})))
        problems.append(f"lock_set_mismatch: locked_not_in_lock={extra} lock_not_on_disk={missing}")
    else:
        for rel in files:
            src = pack / rel
            if not src.is_file():
                problems.append(f"missing_locked_file: {rel}")
            elif lock["files"][rel] != file_sha256(src):
                problems.append(f"hash_mismatch: {rel}")
    digest = pack_digest(pack)
    if lock.get("pack_digest") != digest:
        problems.append(f"pack_digest_mismatch: lock={lock.get('pack_digest')} actual={digest}")
    return LockResult(mode=mode, pack=str(pack), problems=problems,
                      files=lock.get("files", {}), version=lock.get("version"),
                      lock_digest=lock.get("pack_digest"), actual_digest=digest)


def copy_file_set(copy: Path) -> "list[str]":
    """副本里的实际文件集（含锁自身，便于「副本文件集 − 锁 == 锁键集」的同源断言）。"""
    copy = Path(copy)
    out: "list[str]" = []
    for p in sorted(copy.rglob("*")):
        if p.is_file():
            rel = p.relative_to(copy).as_posix()
            if "__pycache__" in rel.split("/") or p.name == ".DS_Store":
                continue
            out.append(rel)
    return out


# ---------------------------------------------------------------- 只读位（S6）

def chmod_readonly(root: Path) -> None:
    """副本置只读：文件 444、目录 555（规格 §4.1「受锁只读」）。自底向上，避免目录先失权限。"""
    root = Path(root)
    for p in sorted((q for q in root.rglob("*") if q.is_file()), reverse=True):
        p.chmod(FILE_MODE)
    for d in sorted((q for q in root.rglob("*") if q.is_dir()), reverse=True):
        d.chmod(DIR_MODE)
    if root.is_dir():
        root.chmod(DIR_MODE)


def chmod_writable(root: Path) -> None:
    """解锁：目录先 755（自顶向下），文件再 644——顺序反了会进不去子目录。
    install 重装、upgrade 换代、rollback 恢复副本前都必须先调它（§9.3/§6）。"""
    root = Path(root)
    if not root.exists():
        return
    if root.is_dir():
        root.chmod(0o755)
        for d in sorted((q for q in root.rglob("*") if q.is_dir())):
            d.chmod(0o755)
        for f in root.rglob("*"):
            if f.is_file():
                f.chmod(0o644)
    else:
        root.chmod(0o644)


def rmtree_writable(root: Path) -> None:
    """删掉可能带只读位的目录树：先递归解锁再 rmtree。

    S6 之后运行时副本是 444/555，直接 `shutil.rmtree` 会在只读目录里失败；
    测试与验收脚本清理 fixture 时统一走这里（生产代码里 rollback 也复用同一解锁）。
    """
    import shutil
    root = Path(root)
    if not root.exists():
        return
    chmod_writable(root)
    for sub in root.rglob("*"):
        if sub.is_dir():
            try:
                sub.chmod(0o755)
            except OSError:
                pass
    shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------- 复制（S6 定稿）

def install_copy(src: Path, dest: Path, *, readonly: bool = True) -> "list[str]":
    """把覆盖集 + 只读锁副本从 src 装到 dest。

    只写 dest（及其父目录 `.agents/skills` 的创建），返回写过的**相对 dest** 的路径。
    已存在的只读副本先 `chmod_writable` 再整体替换——否则 rmtree 直接 EACCES（§9.3 步骤 3）。
    """
    import shutil
    src, dest = Path(src), Path(dest)
    files = locked_file_set(src)
    tmp = dest.with_name(dest.name + ".tmp-install")
    if tmp.exists():
        chmod_writable(tmp)
        shutil.rmtree(tmp)
    try:
        for rel in [*files, LOCK_NAME]:
            target = tmp / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src / rel, target)
    except OSError:
        if tmp.exists():                       # 不留半成品目录（§9.3 失败面）
            chmod_writable(tmp)
            shutil.rmtree(tmp, ignore_errors=True)
        raise
    if dest.exists():
        chmod_writable(dest)
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp.replace(dest)
    if readonly:
        chmod_readonly(dest)
    return sorted([*files, LOCK_NAME])
