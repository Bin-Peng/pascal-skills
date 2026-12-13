"""证据面：记录 / 日志 / 证据根 git / 记录计次读取（技术方案 §5；规格 §7/§8.4）。

切片归属：S3（`suspend.py` 的挂起阈值与复位归 S5，本文件只提供记录扫描原语）。

写入时序（§5.1，一次 apply）：
  T4 write_record(v1: status=in_progress, outcome=null)
  T5 逐个 index.md：planned → 原子替换记录 → 写文件 → 移入 files_changed → 原子替换记录
  T7 write_record(vN: status=finished, outcome, exit_code, post_check, evidence_surface…)
  T8 append_log（单次 write，块内 `- Evidence:` 恰 1 条）
  T9 commit_root（固定身份 + **显式路径** add，绝不用 `git add -A`，O7/R15）

硬约束：
  - **恰好一份记录**：同一路径多次原子替换（规格 §7「允许补写同一份记录文件」）；
  - **B2**：`ensure_root` 只负责「不存在则创建」；ER 已存在的 git 性判定在 ③ preflight；
  - **B6**：`status` 与 `outcome` 分离；`rolled_back=true` 即视为已终结；
  - **O2**：`assert_no_secret_index` 供 apply / upgrade / rollback 三条记录写入路径共用；
  - 记录**不要求已提交**（§5.1 末条）：寻址与计次直接读文件系统。
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from lib import clock, jsonio
from lib.errors import Failed, Refused

GIT_IDENTITY = ("-c", "user.name=wikipara-evidence", "-c", "user.email=wikipara@localhost")
STALE_RUN_SECONDS_DEFAULT = 1800
CRASH_AFTER_ENV = "WIKIPARA_CRASH_AFTER"          # 仅测试构建使用（§11.3）
STALE_THRESHOLD_ENV = "WIKIPARA_STALE_RUN_SECONDS"


# ---------------------------------------------------------------- 证据根

def _git(er: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(er), *GIT_IDENTITY, *args],
                          capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise Failed("evidence_git_failed", f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc


def is_git_repo(er: Path) -> bool:
    er = Path(er)
    if not er.is_dir():
        return False
    proc = subprocess.run(["git", "-C", str(er), "rev-parse", "--show-toplevel"],
                          capture_output=True, text=True)
    return proc.returncode == 0 and Path(proc.stdout.strip()).resolve() == er.resolve()


def check_existing_root(er: Path) -> None:
    """③ preflight 用（B2）：目录一旦存在就必须是 git 仓库，否则 2、绝不 init。"""
    er = Path(er)
    if not er.exists():
        return                                    # 不存在 → 允许 ⑤ 创建
    if not er.is_dir() or not is_git_repo(er):
        raise Refused("evidence_root_not_git",
                      f"证据根已存在但不是 git 仓库：{er}（规格 §2/§6；绝不 git init）")


def ensure_root(ctx) -> Path:
    """⑤ 仅当 ER 不存在时创建：mkdir -p + git init + 初始空提交。失败 → Failed(1)。"""
    er = Path(ctx.er)
    if er.exists():
        check_existing_root(er)
        return er
    try:
        er.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(["git", "-C", str(er), "init", "-q"],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise Failed("evidence_root_init_failed", proc.stderr.strip())
        _git(er, "commit", "--allow-empty", "-qm", "init evidence root")
    except OSError as exc:
        raise Failed("evidence_root_init_failed", str(exc))
    return er


def log_path(er: Path, vid: str) -> Path:
    return Path(er) / vid / "maintenance-log.md"


def append_log(ctx, entry: str) -> bool:
    """T8：单次写入一整块。失败返回 False（调用方据此判证据不一致）。

    日志路径一并登记到 ctx.record_paths，T9 才能把它与记录一起提交（§5.1）。"""
    try:
        p = jsonio.append_once(log_path(ctx.er, ctx.vid), entry)
    except OSError:
        return False
    paths = getattr(ctx, "record_paths", None)
    if paths is not None and str(p) not in paths:
        paths.append(str(p))
    return True


def commit_root(ctx, message: str, written: "list[str]") -> None:
    """T9：只 add 本次写过的显式路径（O7/R15），固定身份提交。

    「无变化可提交」不算失败：`upgrade --check` 对同一状态第二次生成的影响清单字节完全相同
    （impact_hash 稳定的直接后果），证据已在库里，重复运行不该报错。
    """
    rel = sorted({str(Path(p).relative_to(Path(ctx.er))) for p in written})
    if not rel:
        return
    _git(ctx.er, "add", "--", *rel)
    staged = _git(ctx.er, "diff", "--cached", "--quiet", check=False)
    if staged.returncode == 0:
        return          # 无变化可提交：证据已在库里（重复 --check 的常态），不算失败
    proc = _git(ctx.er, "commit", "-qm", message, check=False)
    if proc.returncode != 0:
        raise Failed("evidence_git_failed",
                     f"git commit: {(proc.stderr or proc.stdout).strip()}")


# ---------------------------------------------------------------- 记录

def record_path(ctx, kind: "str | None" = None) -> Path:
    """记录寻址的唯一入口（规格 §6 / §15.6）。

    kind=upgrade 时文件名必须是 `upgrade-<run_id>.json`——`verify` / `rollback` 的
    两类扫描与挂起计次的排除都依赖这个命名（S7 授权改动）。
    """
    if kind is None:
        kind = getattr(ctx, "record_kind", None)
    if kind is None:
        kind = (getattr(ctx, "record", None) or {}).get("kind")
    prefix = "upgrade-" if kind == "upgrade" else ""
    return Path(ctx.er) / ctx.vid / str(ctx.head_before) / f"{prefix}{ctx.run_id}.json"


def impact_path(ctx, impact_hash: str) -> Path:
    """升级影响清单落位（规格 §15.4）：<ER>/<vid>/<head_before>/upgrade-impact-<hash>.json"""
    return Path(ctx.er) / ctx.vid / str(ctx.head_before) / f"upgrade-impact-{impact_hash}.json"


def new_record(ctx, kind: str = "apply", base: dict | None = None) -> dict:
    """T4 首版记录：status=in_progress、outcome=null（B6）。"""
    now = clock.iso_utc(ctx.started_at)
    return {
        "run_id": ctx.run_id,
        "kind": kind,
        "status": "in_progress",
        "outcome": None,
        "exit_code": None,
        "started_at": now,
        "recorded_at": now,
        "finished_at": None,
        "vault": str(ctx.vault),
        "vault_id": ctx.vid,
        "head_before": ctx.head_before,
        "evidence_root": str(ctx.er),
        "evidence_root_changed": bool(getattr(ctx, "evidence_root_changed", False)),
        "version_drift": bool(getattr(ctx, "version_drift", False)),
        "skill_version": getattr(ctx, "skill_version", ""),
        "intent": getattr(ctx, "intent", None),
        "baseline": base or {},
        "post_check": None,
        "candidates": [],
        "blocking": [],
        "applied": [],
        "commands": [],
        "evidence_surface": {
            "record_path": "",                    # write_record 填（必须绝对）
            "log_appended": False,
            "indexes_rebuilt": [],
        },
        "evidence_commit": None,
        "stale_in_progress": [],
        "unknown_categories": [],
        "rolled_back": None,
        "rollback_result": None,
        "upgrade_evidence": None,
    }


def write_record(ctx, record: dict) -> Path:
    """原子替换同一份记录文件（始终恰好一份）。"""
    p = record_path(ctx, (record or {}).get("kind"))
    record["evidence_surface"]["record_path"] = str(Path(p).resolve())
    record["recorded_at"] = clock.iso_utc(clock.now_utc())
    jsonio.write_json(p, record)
    ctx.record_paths.append(str(p))
    return p


def mark_finished(ctx, record: dict, outcome: str, exit_code: int) -> None:
    """B6：in_progress → finished，outcome 必填四值之一。"""
    if outcome not in ("succeeded", "pending-approval-only", "failed", "aborted-kill-condition"):
        raise Failed("bad_outcome", f"非法 outcome {outcome!r}")
    now = clock.iso_utc(clock.now_utc())
    record["status"] = "finished"
    record["outcome"] = outcome
    record["exit_code"] = exit_code
    record["finished_at"] = now


def assert_no_secret_index(indexes: "list[str]") -> None:
    """O2 守卫（apply / upgrade / rollback 三条记录写入路径共用）。"""
    hits = [p for p in indexes if Path(p).parts[:2] == ("raw", "secret")]
    if hits:
        raise Failed("secret_index_written",
                     "auto-apply 试图改写 raw/secret 索引：" + ", ".join(hits))


def stale_run_seconds() -> int:
    raw = os.environ.get(STALE_THRESHOLD_ENV, "")
    try:
        return int(raw) if raw else STALE_RUN_SECONDS_DEFAULT
    except ValueError:
        return STALE_RUN_SECONDS_DEFAULT


# ------------------------------------------------- 记录扫描（S5 计次的底座）

def iter_records(er: Path, vid: str) -> "list[Path]":
    """`<ER>/<vid>/*/*.json`：排除 `upgrade-*` 命名的升级证据与 `upgrade-impact-*`。

    `manual-reset.json` 位于 `<vid>/` 根层，不匹配本 glob（规格 §8.4）。
    """
    base = Path(er) / vid
    if not base.is_dir():
        return []
    out: "list[Path]" = []
    for sub in sorted(base.iterdir()):
        if not sub.is_dir():
            continue
        for f in sorted(sub.glob("*.json")):
            if f.name.startswith("upgrade-"):
                continue
            out.append(f)
    return out

def read_record(p: Path) -> "dict | None":
    try:
        obj = jsonio.read_json(p)
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def is_stale_unfinished(record: dict, now=None, threshold: "int | None" = None) -> bool:
    """B6 陈旧未终结：status=in_progress 且 rolled_back != true 且超时。"""
    if record.get("status") != "in_progress" or record.get("rolled_back") is True:
        return False
    threshold = stale_run_seconds() if threshold is None else threshold
    try:
        started = clock.parse_iso(record.get("started_at") or "")
        then = clock.parse_iso(record.get("recorded_at") or record.get("started_at") or "")
    except Refused:
        return True                         # 时间戳不可解析 → 视为陈旧（宁可多告警）
    now = now or clock.now_utc()
    return (now - max(started, then)).total_seconds() > threshold


def stale_unfinished(er: Path, vid: str, now=None, threshold: "int | None" = None) -> "list[str]":
    out = []
    for p in iter_records(er, vid):
        rec = read_record(p)
        if not rec or rec.get("kind") == "upgrade":
            continue
        if is_stale_unfinished(rec, now, threshold):
            out.append(rec.get("run_id") or p.stem)
    return sorted(out)


def failed_streak(er: Path, vid: str, now=None) -> int:
    """连续 failed 计次——唯一实现在 `lib/suspend.py`（S5 起含 manual-reset 语义）。

    这里只做转发：避免「证据层一套计次、挂起层另一套计次」的漂移（§2.4 单一职责纪律）。
    """
    from lib import suspend          # 延迟导入：suspend 依赖本模块的扫描原语
    return suspend.failed_streak(er, vid, now)


def _sort_key(record: dict) -> str:
    raw = record.get("recorded_at") or record.get("started_at") or ""
    try:
        return clock.parse_iso(raw).isoformat()
    except Refused:
        return ""


def evidence_root_changed(ctx, er: Path, vid: str) -> bool:
    """R7 已知限制：本次 ER 与本 vid 下最近一条记录不同 → 告警字段（不拒绝）。"""
    latest = None
    for p in iter_records(er, vid):
        rec = read_record(p)
        if rec and rec.get("evidence_root"):
            key = _sort_key(rec)
            if latest is None or key > latest[0]:
                latest = (key, rec["evidence_root"])
    return bool(latest and Path(latest[1]).resolve() != Path(er).resolve())
