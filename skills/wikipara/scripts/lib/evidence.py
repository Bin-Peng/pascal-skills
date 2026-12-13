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

import json
import os
import subprocess
import sys
from pathlib import Path

from lib import clock, jsonio
from lib.errors import Failed, Refused

GIT_IDENTITY = ("-c", "user.name=wikipara-evidence", "-c", "user.email=wikipara@localhost")
RUN_LOCK_NAME = ".run.lock"          # 证据根侧互斥（D-3）：绝不放进被维护库
RUN_LOCK_STALE_SECONDS = 1800        # 超过这个时长的锁视为遗弃，可回收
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
    """③ preflight（B2 定案，逐字）：**只要 ER 已存在且不是 git 仓库 → 2、绝不 init**。

    D-10 回归修正：此前为并发放宽过「只含 <vid>/ 的初始化窗口」，那违反 B2 原文。
    现在没有例外——并发竞态改用「临时目录建好 git 仓再原子 rename」（见 ensure_root），
    因此 ER 不可能以「半初始化」形态出现在这个检查面前。
    """
    er = Path(er)
    if not er.exists():
        return                                    # 不存在 → 允许 ⑤ 创建
    if not er.is_dir() or not is_git_repo(er):
        raise Refused("evidence_root_not_git",
                      f"证据根已存在但不是 git 仓库：{er}（规格 §2/§6；绝不 git init）")


INIT_LOCK_SUFFIX = ".init.lock"                   # 放在 ER **之外**（D-10）


def _init_lock_path(er: Path) -> Path:
    return Path(er).with_name(Path(er).name + INIT_LOCK_SUFFIX)


def _acquire_init_lock(er: Path, *, stale_seconds: int = 120) -> Path:
    import time
    lock = _init_lock_path(er)
    lock.parent.mkdir(parents=True, exist_ok=True)
    for attempt in (1, 2):
        try:
            fd = os.open(str(lock), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"pid={os.getpid()}\nstarted_at={clock.iso_utc(clock.now_utc())}\n")
            return lock
        except FileExistsError:
            try:
                age = time.time() - lock.stat().st_mtime
            except OSError:
                age = stale_seconds + 1
            if attempt == 1 and age > stale_seconds:
                try:
                    lock.unlink()
                except OSError:
                    pass
                continue
            raise Refused("evidence_root_init_busy",
                          f"证据根正在被另一个进程创建：{er}（初始化锁 {lock}）")


def _release_init_lock(lock: Path) -> None:
    try:
        lock.unlink()
    except OSError:
        pass


def _git_repo_in_place(path: Path) -> None:
    proc = subprocess.run(["git", "-C", str(path), "init", "-q"], capture_output=True, text=True)
    if proc.returncode != 0:
        raise Failed("evidence_root_init_failed", proc.stderr.strip())
    _git(path, "commit", "--allow-empty", "-qm", "init evidence root")


def ensure_root(ctx) -> Path:
    """⑤ 仅当 ER 不存在时创建（D-10：`git init` 在临时目录完成，再原子 rename）。

    这样 ER 只会以两种形态出现：**不存在** 或 **已是 git 仓库**——B2 的
    「已存在非 git → 2」就永远不需要开例外窗口，并发也不会看到半初始化的 ER。
    """
    import shutil
    er = Path(ctx.er)
    if er.exists():
        check_existing_root(er)
        return er
    init_lock = _acquire_init_lock(er)
    tmp = er.with_name(f"{er.name}.tmp-init-{os.getpid()}")
    try:
        if er.exists():                            # 别的进程刚建好
            check_existing_root(er)
            return er
        try:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True)
            _git_repo_in_place(tmp)
            os.rename(tmp, er)                     # 原子落位；目标已存在则抛错
        except FileExistsError:
            check_existing_root(er)                # 竞争失败：对方已建好且必须是 git 仓
            return er
        except OSError as exc:
            if er.exists():
                check_existing_root(er)            # rename 撞车：按 B2 验对方产物
                return er
            raise Failed("evidence_root_init_failed", str(exc))
        return er
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        _release_init_lock(init_lock)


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


# ---------------------------------------------------------------- 运行锁（D-3）

def run_lock_path(er: Path, vid: str) -> Path:
    return Path(er) / vid / RUN_LOCK_NAME


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _lock_is_stale(lock: Path, stale_seconds: int) -> bool:
    try:
        raw = json.loads(lock.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        try:
            age = clock.now_utc().timestamp() - lock.stat().st_mtime
        except OSError:
            return True
        return age > 5                               # 刚创建的空/半截锁不算遗弃
    pid = int(raw.get("pid") or 0)
    if pid and pid != os.getpid() and not _pid_alive(pid):
        return True
    try:
        started = clock.parse_iso(raw.get("started_at") or "")
    except Refused:
        return True
    return (clock.now_utc() - started).total_seconds() > stale_seconds


def acquire_run_lock(ctx, *, stale_seconds: int = RUN_LOCK_STALE_SECONDS) -> Path:
    """同一 `<ER>/<vid>` 的互斥（D-3）。

    锁放在**证据根侧** `<ER>/<vid>/.run.lock`（规格 §3/§7 的「库内零过程产物」不允许
    把它放进被维护库）。并发时后来的进程拿到 `Refused(vault_busy)`——
    退出码 2、零写入、**不写 failed 记录**，因此不会进入 §8.4 的连续失败计次。
    持锁进程崩溃留下的锁：pid 不再存活或超过 `stale_seconds` 即可回收。
    """
    vid_dir = Path(ctx.er) / ctx.vid
    vid_dir.mkdir(parents=True, exist_ok=True)
    lock = run_lock_path(ctx.er, ctx.vid)
    payload = {"pid": os.getpid(), "run_id": getattr(ctx, "run_id", ""),
               "started_at": clock.iso_utc(clock.now_utc())}
    # 先写临时文件再 os.link：`link` 在目标已存在时失败，从而同时拿到
    # 「原子创建」与「内容已就绪」两个保证（否则读者可能读到空文件而误判为遗弃锁）
    tmp = lock.with_suffix(".tmp.%d" % os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
        fh.flush()
        os.fsync(fh.fileno())
    for attempt in (1, 2):
        try:
            os.link(str(tmp), str(lock))
            lock_ready = True
        except FileExistsError:
            lock_ready = False
        if lock_ready:
            try:
                tmp.unlink()
            except OSError:
                pass
            return lock
        else:
            if attempt == 1 and _lock_is_stale(lock, stale_seconds):
                try:
                    lock.unlink()                    # 回收遗弃锁后重试一次
                except OSError:
                    pass
                continue
            holder = ""
            try:
                holder = " ".join(lock.read_text(encoding="utf-8").split())
            except OSError:
                pass
            try:
                tmp.unlink()
            except OSError:
                pass
            raise Refused("vault_busy",
                          f"同一证据根下已有运行进行中（{lock}）：{holder or '未知持有者'}；"
                          "并发调用不写 failed 记录、不计入连续失败（D-3）")
    try:
        tmp.unlink()
    except OSError:
        pass
    raise Refused("vault_busy", f"无法取得运行锁：{lock}")


def release_run_lock(ctx) -> None:
    lock = run_lock_path(ctx.er, ctx.vid)
    try:
        raw = json.loads(lock.read_text(encoding="utf-8"))
        if int(raw.get("pid") or 0) != os.getpid():
            return                                   # 只删自己的锁
    except (OSError, ValueError):
        pass
    try:
        lock.unlink()
    except OSError:
        pass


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
        "evidence_root_fresh": bool(getattr(ctx, "evidence_root_fresh", False)),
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


def previous_evidence_root(er: Path, vid: str) -> "str | None":
    """本 ER 内该库最近一条记录所用的证据根（R7 告警的比较对象）。"""
    latest = None
    for p in iter_records(er, vid):
        rec = read_record(p)
        if rec and rec.get("evidence_root"):
            key = _sort_key(rec)
            if latest is None or key > latest[0]:
                latest = (key, rec["evidence_root"])
    return latest[1] if latest else None


def evidence_root_fresh(ctx, er: Path, vid: str) -> bool:
    """本 ER 对该库是否「全新」（一条记录都没有）。D-2 的可视化要点：
    换一个全新 ER 时无从比较历史（R7 已知限制），但必须告警而不是静默。"""
    return previous_evidence_root(er, vid) is None


def evidence_root_status(ctx, er: Path, vid: str) -> "tuple[bool, str]":
    """返回 (是否与历史证据根不同, 历史证据根)。"""
    prev = previous_evidence_root(er, vid)
    if prev is None:
        return False, ""
    return Path(prev).resolve() != Path(er).resolve(), prev


def announce_evidence_root(ctx, *, to_stderr: bool = False) -> None:
    """D-2：把证据根状态显式打出来（stdout 两行字段 + 需要时 stderr 告警）。

    审批记录第 30 条要求「换证据根 → 输出 evidence_root_changed: true 告警但不拒绝」。
    换到**全新** ER 时没有历史记录可比较（这正是 R7 的已知限制），因此额外输出
    `evidence_root_fresh: true` 并在 stderr 明确提示「挂起状态不会随库迁移」——
    限制可以存在，但不能是静默的。
    """
    changed = bool(getattr(ctx, "evidence_root_changed", False))
    fresh = bool(getattr(ctx, "evidence_root_fresh", False))
    prev = getattr(ctx, "previous_evidence_root", "") or ""
    stream = sys.stderr if to_stderr else sys.stdout
    print(f"evidence_root: {ctx.er}", file=stream)
    print(f"evidence_root_changed: {'true' if changed else 'false'}", file=stream)
    print(f"evidence_root_fresh: {'true' if fresh else 'false'}", file=stream)
    if changed:
        print(f"WARN: 本次证据根与历史记录不同（历史 {prev}）；挂起状态只存在于记录里，"
              "不会随库迁移（审批记录第 30 条 / R7 已知限制）", file=sys.stderr)
    elif fresh:
        print("WARN: 本证据根对该库是全新的（没有任何历史记录）：若此前使用过其它证据根，"
              "那边的挂起状态不会在这里生效——这是 R7 已知限制，请固定使用同一 ER",
              file=sys.stderr)


def evidence_root_changed(ctx, er: Path, vid: str) -> bool:
    """兼容旧签名：只回答「是否与历史不同」。"""
    return evidence_root_status(ctx, er, vid)[0]
