"""时间等通用工具。业务逻辑统一用北京时间，数据库统一存 UTC ISO 8601（见 00-conventions 第 4 节）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

TZ_CN = ZoneInfo("Asia/Shanghai")
WEEKDAYS_CN = "一二三四五六日"


def now_cn() -> datetime:
    return datetime.now(TZ_CN)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def to_utc_iso(dt: datetime) -> str:
    """带时区的时间转 UTC ISO 字符串；不带时区的按北京时间处理。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_CN)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def fmt_now(dt: datetime | None = None) -> str:
    """格式化为“2026年11月27日 星期五 20:00”。

    不用 strftime：Windows 上 strftime 的格式串含中文时可能报编码错误。
    """
    d = (dt or now_cn()).astimezone(TZ_CN)
    return f"{d.year}年{d.month:02d}月{d.day:02d}日 星期{WEEKDAYS_CN[d.weekday()]} {d.hour:02d}:{d.minute:02d}"


def cn_day_start(dt: datetime | None = None, days_ago: int = 0) -> datetime:
    """北京时间某天的 00:00（带时区）。"""
    d = (dt or now_cn()).astimezone(TZ_CN)
    return d.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)


def truncate(text: str, limit: int, suffix: str = "…（已截断）") -> str:
    return text if len(text) <= limit else text[:limit] + suffix
