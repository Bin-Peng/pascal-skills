"""run_id 生成（技术方案 R12 / 规格 §2）。

切片归属：S0。

`<run_id>` = `YYYYMMDD-HHMMSS-<4位短随机串>`（小写 hex），如 `20251207-143201-a3f9`。
同秒碰撞防护：记录文件用 jsonio.create_exclusive 创建，失败则重生成随机串，
最多 3 次（R12）；3 次仍碰撞 → Failed(1)。
"""
from __future__ import annotations

import re
from datetime import datetime
from secrets import token_hex

from lib.errors import Failed

RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")

MAX_TRIES = 3


def new_run_id(now: "datetime | None" = None) -> str:
    """生成一个形态合法的 run_id（不带落盘冲突检查）。"""
    ts = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"{ts}-{token_hex(2)}"


def candidate_run_ids(now: "datetime | None" = None, tries: int = MAX_TRIES) -> "list[str]":
    """按时间戳 + tries 个不同随机后缀生成候选 run_id（去重）。"""
    seen: "set[str]" = set()
    out: "list[str]" = []
    for _ in range(tries):
        rid = new_run_id(now)
        if rid not in seen:
            seen.add(rid)
            out.append(rid)
    return out


def allocate_run_id(exists) -> str:
    """exists(run_id) -> bool 由调用方提供（通常是记录路径存在性检查）。
    最多试 MAX_TRIES 个后缀；全部命中 → Failed(1)。"""
    for rid in candidate_run_ids():
        if not exists(rid):
            return rid
    raise Failed("run_id_collision", f"连续 {MAX_TRIES} 个 run_id 后缀均与既有记录冲突")
