"""时区解析（技术方案 §10.3 / 规格 §8.4）。

切片归属：S0。

红线：
  - 比较一律用带时区的 datetime，禁止字符串比较（规格 §8.4「不得用 date 字符串直接比较」）；
  - 无时区 → Refused（规格要求 ISO 8601 带时区）；
  - Python 3.9 的 datetime.fromisoformat 不认 `Z`，替换为 +00:00 再解析。
"""
from __future__ import annotations

from datetime import datetime, timezone

from lib.errors import Refused


def parse_iso(raw: str, *, field: str = "timestamp") -> datetime:
    """解析 ISO 8601 带时区时刻；非法或无时区 → Refused(2)。"""
    if not isinstance(raw, str) or not raw.strip():
        raise Refused("bad_timestamp", f"{field} 不是非空字符串：{raw!r}")
    s = raw.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise Refused("bad_timestamp", f"{field} 不可解析为 ISO 8601：{raw!r}（{exc}）")
    if dt.tzinfo is None:
        raise Refused("naive_timestamp", f"{field} 必须带时区（规格 §8.4/§15.5）：{raw!r}")
    return dt


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def is_iso_datetime(raw: object) -> bool:
    """schema 校验用的非抛异常判定（format: date-time）。"""
    if not isinstance(raw, str):
        return False
    try:
        parse_iso(raw)
        return True
    except Refused:
        return False


def iso_utc(dt: datetime) -> str:
    """UTC 时刻 → ISO 8601（带 +00:00），用于 recorded_at / started_at。"""
    return dt.astimezone(timezone.utc).isoformat()
