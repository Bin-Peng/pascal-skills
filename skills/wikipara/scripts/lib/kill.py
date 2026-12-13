"""关停条件判定（技术方案 §8.1 / §11.1 kill 组，回应 O4；规格 §5 R9 不变式 / §8.4）。

切片归属：S5。

两条独立规则，都只看**随包 lint 的注册表**，不看类别名字面：
  1. **kill**：基线 findings 里凡 `severity == ERROR` 且注册表该项 `kill_condition is True`
     → `Aborted(3)`。目前只有 `hash` 带该标记；新增关停类别只改注册表，不改本模块。
     规格 §5 R9 的不变式「保留 hash 类 ERROR 检出」由 `test_invariants` 从
     「注册表 + 行为」两端钉住。
  2. **未知类别兜底（O4）**：findings 出现注册表外的 category 时——
     ERROR 级 **不 kill**，但必须写进记录的 `unknown_categories` 并让 m-verify 判 `Failed(1)`；
     WARN/INFO 级只记录。**不得 KeyError、不得静默放过**（工具回退/输出漂移要看得见）。

`3` 的时序前提由调用方保证：本模块的 `check()` 在 GATE ⑤ 建证据根之后调用
（规格 §8.4 不变式：`3` 必已建证据根；`4` 不建证据根由 lib/suspend.py 负责）。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from lib.errors import Aborted

DEFAULT_KILL = frozenset({"hash"})      # 规格 §5 R9 不变式：hash 必须是 kill 来源
DEFAULT_REGISTRY = frozenset()


def load_registry(tools_pack: Path) -> "dict[str, dict]":
    """读**实际执行的那份工具**的 CATEGORY_REGISTRY（O3 同口径）。

    先置 `sys.dont_write_bytecode`：importlib 否则会在只读的运行时副本里写
    `scripts/__pycache__/`——那是库内过程产物（规格 §7）。
    """
    script = Path(tools_pack) / "scripts" / "lint_content.py"
    if not script.is_file():
        return {}
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("wikipara_lint_registry", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        reg = getattr(mod, "CATEGORY_REGISTRY", None)
        return dict(reg) if isinstance(reg, dict) else {}
    except Exception:
        return {}
    finally:
        sys.dont_write_bytecode = saved


def kill_categories(registry: "dict[str, dict]") -> "set[str]":
    """注册表里标了 kill_condition 的类别；读不到注册表时退回规格不变式（hash）。"""
    if not registry:
        return set(DEFAULT_KILL)
    return {c for c, v in registry.items()
            if isinstance(v, dict) and v.get("kill_condition") is True}


def error_findings(lint: dict) -> "list[dict]":
    return [f for f in (lint or {}).get("findings", []) if f.get("severity") == "ERROR"]


def kill_findings(lint: dict, kills: "set[str]") -> "list[dict]":
    return [f for f in error_findings(lint) if f.get("category") in kills]


def unknown_error_categories(lint: dict, registry: "dict[str, dict]") -> "list[str]":
    """注册表外的 ERROR 类别（O4）。注册表读不到时不判定（避免把全部类别误报为未知）。"""
    if not registry:
        return []
    return sorted({f.get("category", "") for f in error_findings(lint)
                   if f.get("category") not in registry})


def check(base_lint: dict, tools_pack: Path) -> "tuple[list, list]":
    """⑥ 判定。返回 (kill_hits, unknown_categories)；命中 kill 时抛 Aborted(3)。

    调用方负责在此之前写好记录，并在 Aborted 分支补写记录 + 日志 + ER 提交（O8）。
    """
    registry = load_registry(tools_pack)
    kills = kill_categories(registry)
    hits = kill_findings(base_lint, kills)
    unknown = unknown_error_categories(base_lint, registry)
    if hits:
        detail = ", ".join(sorted({f"{f.get('category')}:{f.get('path')}" for f in hits}))
        raise Aborted("hash_kill_condition", f"基线含关停级 ERROR（kill_condition）：{detail}")
    return hits, unknown
