"""JSON 读写：原子写 + 规范化序列化（技术方案 §5.1 / §15.4）。

切片归属：S0。

原子写（规格 §8.1 注入约定「同时挡住 in-place 与原子替换」的实现侧）：
  写 `<path>.tmp.<pid>` → flush + fsync → `os.replace` → 目录 fsync（尽力）。
同一路径多次原子替换 = 「恰好一份记录」的实现基础（规格 §7）。
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def dumps(obj: object) -> str:
    """普通序列化（人读，键序保留插入序）。证据面文件用这个。"""
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def dumps_canonical(obj: object) -> "bytes":
    """影响清单规范化字节（规格 §15.4）：键名字母序递归排序、紧凑分隔符、
    ensure_ascii=False、UTF-8、无 BOM、无尾随换行。数值规范化由调用方先做
    （lib.upgrade.normalize_numbers，S7）。"""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def write_atomic(path: Path, text: str) -> Path:
    """tmp + os.replace 原子写；自动建父目录；返回 path。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=path.name + ".tmp.", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def write_json(path: Path, obj: object) -> Path:
    return write_atomic(path, dumps(obj))


def read_json(path: Path) -> object:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def create_exclusive(path: Path, text: str) -> bool:
    """O_EXCL 首次创建（R12：run_id 同秒碰撞时失败而非覆盖）。
    成功 True；文件已存在 False。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    return True


def append_once(path: Path, block: str) -> Path:
    """日志单块写（§5.1 T8）：一次 write() 落一整块，避免半条记录。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not block.endswith("\n"):
        block += "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(block)
        fh.flush()
        os.fsync(fh.fileno())
    return path
