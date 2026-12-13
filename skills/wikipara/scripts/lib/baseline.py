"""基线捕获（技术方案 §8.1 / §2.3；规格 §8.1）。

切片归属：S2。

定义（规格 §8.1 原文，逐条落码）：
  - 基线 = 两个随包工具的**只读**调用结果：
      `<tools>/update_indexes.py --vault <W> --check --json`
      `<tools>/lint_content.py --vault <W> --json`
  - **捕获失败** = 命令无法执行（不存在 / 无权限 / 环境错误）或输出不可解析 → Refused(2)；
    **非零退出码、以及工具报出的 ERROR / stale 计数本身不构成捕获失败**（按关停/执行阶段处理）。
  - `tools_pack` 写进基线（O3）：plan/apply/verify/rollback = 运行时副本；upgrade = `<AUTH_PACK>`。
  - 子进程一律 `python3 -B`：绝不在目标库副本里留 `__pycache__`（运行时副本只读 + plan 零写入）。

返回结构与 record.schema.json 的 `baseline` 字段一致（tools_pack/captured_at/git/
update_indexes/lint），供 S3 直接落记录。
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from lib import clock
from lib.errors import Refused


@dataclass
class ToolRun:
    argv: "list[str]"
    exit_code: int
    stdout: str
    stderr: str


@dataclass
class Baseline:
    tools_pack: str
    captured_at: str
    update_indexes: dict = field(default_factory=dict)
    lint: dict = field(default_factory=dict)
    git: dict = field(default_factory=dict)
    tools: "list[ToolRun]" = field(default_factory=list)

    def as_record(self) -> dict:
        """写进运行记录的形状（commands[] 由调用方另行拼接）。"""
        return {
            "tools_pack": self.tools_pack,
            "captured_at": self.captured_at,
            "git": self.git,
            "update_indexes": self.update_indexes,
            "lint": self.lint,
        }


def _digest(obj: object) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def parse_update_indexes(stdout: str) -> dict:
    """解析 update_indexes --check --json 输出。不可解析 → Refused（捕获失败，非 Failed）。"""
    try:
        payload = json.loads(stdout)
    except (ValueError, TypeError) as exc:
        raise Refused("baseline_unparsable", f"update_indexes 输出不可解析：{exc}")
    if not isinstance(payload, dict) or "checked" not in payload:
        raise Refused("baseline_unparsable", "update_indexes 输出缺 checked 字段")
    secret = payload.get("secret_index") or {}
    if not isinstance(secret, dict):
        raise Refused("baseline_unparsable", "update_indexes 输出 secret_index 形态非法")
    for key in ("missing", "stale"):
        if not isinstance(payload.get(key, []), list):
            raise Refused("baseline_unparsable", f"update_indexes 输出 {key} 不是数组")
    return {
        "checked": int(payload["checked"]),
        "missing": list(payload.get("missing", [])),
        "stale": list(payload.get("stale", [])),
        "secret_index": {
            "missing": list(secret.get("missing", [])),
            "stale": list(secret.get("stale", [])),
            "tier": secret.get("tier", "pending-approval/advisory"),
            "scope": secret.get("scope", "whole-vault"),
        },
    }


def parse_lint(stdout: str) -> dict:
    """解析 lint --json。形状固定 {errors:int, warnings:int, findings:[...]}（+categories additive）。"""
    try:
        payload = json.loads(stdout)
    except (ValueError, TypeError) as exc:
        raise Refused("baseline_unparsable", f"lint 输出不可解析：{exc}")
    if not isinstance(payload, dict):
        raise Refused("baseline_unparsable", "lint 输出不是 JSON 对象")
    for key in ("errors", "warnings"):
        if not isinstance(payload.get(key), int) or isinstance(payload.get(key), bool):
            raise Refused("baseline_unparsable", f"lint 输出 {key} 不是整数")
    findings = payload.get("findings")
    if not isinstance(findings, list):
        raise Refused("baseline_unparsable", "lint 输出 findings 不是数组")
    for f in findings:
        if not isinstance(f, dict) or "severity" not in f or "category" not in f:
            raise Refused("baseline_unparsable", "lint findings 元素缺 severity/category")
    categories = payload.get("categories")
    if not isinstance(categories, dict):
        categories = {}
        for f in findings:
            cat = f["category"]
            categories[cat] = categories.get(cat, 0) + 1
    return {
        "exit_code": 0,  # 由 run_tool 覆写
        "errors": payload["errors"],
        "warnings": payload["warnings"],
        "findings_count": len(findings),
        "categories": categories,
        "findings_digest": _digest(findings),
        "findings": findings,
    }


def parse(kind: str, stdout) -> dict:
    """统一入口（方案 §11.3 O6 的单测注入点）：不可解析 → Refused(2)，不是 Failed(1)。"""
    if isinstance(stdout, (bytes, bytearray)):
        try:
            stdout = stdout.decode("utf-8", "replace")
        except Exception as exc:                    # pragma: no cover
            raise Refused("baseline_unparsable", f"输出无法解码：{exc}")
    if kind == "update_indexes":
        return parse_update_indexes(stdout)
    if kind == "lint":
        return parse_lint(stdout)
    raise Refused("baseline_unknown_tool", f"未知基线工具 {kind!r}")


def run_tool(tools_pack: Path, script: str, vault: Path, extra: "list[str] | None" = None) -> ToolRun:
    """跑一个随包工具。命令不可执行 / 环境错误 → Refused（捕获失败）。"""
    entry = Path(tools_pack) / "scripts" / script
    if not entry.is_file():
        raise Refused("baseline_tool_missing", f"基线工具不存在：{entry}")
    argv = [sys.executable, "-B", str(entry), "--vault", str(Path(vault).resolve()), *(extra or [])]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused("baseline_tool_error", f"{script} 无法执行：{exc}")
    return ToolRun(argv=argv, exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def capture(vault: Path, tools_pack: Path, *, git: "dict | None" = None) -> Baseline:
    """捕获基线。零写入（子进程 -B，两个工具本身只读）。"""
    vault = Path(vault)
    tools_pack = Path(tools_pack)
    ui_run = run_tool(tools_pack, "update_indexes.py", vault, ["--check", "--json"])
    lint_run = run_tool(tools_pack, "lint_content.py", vault, ["--json"])
    try:
        ui = parse_update_indexes(ui_run.stdout)
    except Refused as exc:
        raise Refused(getattr(exc, "reason", "baseline_unparsable"),
                      f"{exc}；stderr={ui_run.stderr.strip()[:400]!r}")   # 保留原始 stderr
    ui["exit_code"] = ui_run.exit_code          # 规格 §8.1：基线含退出码
    try:
        lt = parse_lint(lint_run.stdout)
    except Refused as exc:
        raise Refused(getattr(exc, "reason", "baseline_unparsable"),
                      f"{exc}；stderr={lint_run.stderr.strip()[:400]!r}")
    lt["exit_code"] = lint_run.exit_code
    base = Baseline(
        tools_pack=str(tools_pack.resolve()),
        captured_at=clock.iso_utc(clock.now_utc()),
        update_indexes=ui,
        lint=lt,
        git=git or {},
        tools=[ui_run, lint_run],
    )
    return base
