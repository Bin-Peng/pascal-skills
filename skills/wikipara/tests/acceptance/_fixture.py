"""验收 fixture 根分配（D-5：进程隔离，绝不共用写死的根）。

派工单 §1 的 fixture 约定（create_vault → git → install → commit → 注入）不变，
本模块只负责**每进程一份**根目录：

    FIX = fresh_root("group2")      # → <WIKIPARA_FIXTURE_ROOT 或系统临时目录>/group2-<随机>

`KEEP=1` 只表示「跑完不删」，**不复用**上一次的目录——共用与复用都会让并发/重跑
互相删现场（测试报告 §5 D-5 的复现）。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

FIXTURE_ROOT_ENV = "WIKIPARA_FIXTURE_ROOT"


def fresh_root(name: str) -> Path:
    base = Path(os.environ.get(FIXTURE_ROOT_ENV) or tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{name}-", dir=str(base)))


def keep() -> bool:
    return os.environ.get("KEEP") == "1"
