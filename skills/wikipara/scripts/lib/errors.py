"""ExitCode + 异常类型 —— 全仓唯一退出码来源（技术方案 §2.3 / 规格 §6）。

切片归属：S0（数据契约层，此后所有切片只消费、不改码表）。

退出码语义（规格 §6，单一来源）：
  0 OK         成功 / 阻断型待批（pending-approval-only）/ upgrade --check 有或无变更
  1 FAILED     回归、回滚失败、证据不一致、升级执行失败
  2 REFUSED    前置拒绝或参数非法 —— 零写入（库内与库外都不写）
  3 ABORTED    关停条件（aborted-kill-condition）—— 写库外记录 + 日志
  4 SUSPENDED  库已挂起（连续 3 次 failed 未复位）—— 零写入、不建证据根
"""
from __future__ import annotations

from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    FAILED = 1
    REFUSED = 2
    ABORTED = 3
    SUSPENDED = 4


class WikiparaError(Exception):
    """所有门内异常的基类；code 是唯一的退出码来源。"""

    code: ExitCode = ExitCode.FAILED

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason if not detail else f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


class Refused(WikiparaError):
    """→ 2，零写入（库内与库外都不写）。前置拒绝 / 参数非法（GATE ①③④）。"""

    code = ExitCode.REFUSED


class Suspended(WikiparaError):
    """→ 4，零写入、不建证据根（GATE ②）。"""

    code = ExitCode.SUSPENDED


class Aborted(WikiparaError):
    """→ 3，写库外记录 + 日志（GATE ⑥，此时证据根必须已建立）。"""

    code = ExitCode.ABORTED


class Failed(WikiparaError):
    """→ 1，写 failed 记录（证据根可写时；不可写时 stderr 输出 outcome: failed）。"""

    code = ExitCode.FAILED


class Blocked(WikiparaError):
    """→ 0，pending-approval-only：库内零写入，只写库外证据（记录 + 日志）。

    blocking 候选归口随异常携带，由 pipeline 落进 stdout 与记录。
    """

    code = ExitCode.OK

    def __init__(self, blocking: list, *, reason: str = "caller-requested content write") -> None:
        super().__init__(reason)
        self.blocking = list(blocking)
