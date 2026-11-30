"""外部接口调用额度守卫：每个数据源按“分钟 / 天 / 月”计数，超出自设上限就拒绝调用。

为什么需要它：天气、地图、行情等免费接口都有调用上限，超了会被封禁或开始收费。
这里的上限取自 config/quotas.yaml，默认设在官方免费额度的一半以下，留出余量。

用法：
    await quota.acquire("openmeteo")       # 调用前登记一次；超额时抛 QuotaExceeded
    await http.request("GET", url, quota="openmeteo")   # 共享 HTTP 客户端已内置（每次重试也计数）

计数在真正发请求之前登记（失败的请求也算），因为各家平台通常也按请求次数计费。
日期按北京时间划分；月份按自然月。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from app.config import BACKEND_DIR, settings
from app.db import get_db, register_schema
from app.utils import TZ_CN, now_cn, utc_now_iso

log = logging.getLogger("app.quota")

register_schema(
    """CREATE TABLE IF NOT EXISTS api_usage (
        provider TEXT NOT NULL, period TEXT NOT NULL, bucket TEXT NOT NULL,
        count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
        PRIMARY KEY (provider, period, bucket))"""
)

PERIODS = ("minute", "day", "month")


class QuotaRule(BaseModel):
    free: str = ""  # 官方免费额度说明（仅展示）
    per_minute: int | None = None
    per_day: int | None = None
    per_month: int | None = None

    def limit(self, period: str) -> int | None:
        return getattr(self, f"per_{period}")


class QuotaExceeded(Exception):
    def __init__(self, provider: str, period: str, used: int, limit: int) -> None:
        self.provider, self.period, self.used, self.limit = provider, period, used, limit
        label = {"minute": "每分钟", "day": "今日", "month": "本月"}[period]
        super().__init__(f"{provider} {label}调用已达自设上限（{used}/{limit}），为避免超出免费额度暂停调用")


def _buckets(now: datetime) -> dict[str, str]:
    now = now.astimezone(TZ_CN)
    return {
        "minute": f"{now.date().isoformat()}T{now.hour:02d}:{now.minute:02d}",
        "day": now.date().isoformat(),
        "month": f"{now.year}-{now.month:02d}",
    }


def _config_path() -> Path:
    path = Path(settings.QUOTA_CONFIG)
    return path if path.is_absolute() else BACKEND_DIR / path


@lru_cache(maxsize=1)
def load_rules() -> dict[str, QuotaRule]:
    path = _config_path()
    if not path.exists():
        log.warning("找不到额度配置 %s，所有数据源使用默认上限", path)
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(name): QuotaRule(**(conf or {})) for name, conf in raw.items()}


def reload_rules() -> None:
    load_rules.cache_clear()


def get_rule(provider: str) -> QuotaRule:
    rules = load_rules()
    if provider in rules:
        return rules[provider]
    # 未配置的数据源：用 default（若有），否则保守的每天 100 次
    return rules.get("default", QuotaRule(per_day=100, per_minute=20))


_lock: asyncio.Lock | None = None
_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_lock() -> asyncio.Lock:
    """每个事件循环一把锁。

    asyncio.Lock 在发生争用时会绑定到当时的事件循环；测试里每个用例的事件循环不同，所以要按循环重建。
    """
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _lock is None or _lock_loop is not loop:
        _lock = asyncio.Lock()
        _lock_loop = loop
    return _lock


async def _count(provider: str, period: str, bucket: str) -> int:
    value = await get_db().fetchval(
        "SELECT count FROM api_usage WHERE provider = ? AND period = ? AND bucket = ?",
        (provider, period, bucket),
        default=0,
    )
    return int(value)


async def acquire(provider: str, n: int = 1, *, now: datetime | None = None) -> None:
    """登记 n 次调用。任一周期超出上限时抛 QuotaExceeded，且不登记。"""
    rule = get_rule(provider)
    buckets = _buckets(now or now_cn())
    async with _get_lock():  # 单进程内串行，避免并发请求同时越过上限
        for period in PERIODS:
            limit = rule.limit(period)
            if limit is None:
                continue
            used = await _count(provider, period, buckets[period])
            if used + n > limit:
                log.warning("额度不足：%s %s 已用 %d / %d", provider, period, used, limit)
                raise QuotaExceeded(provider, period, used, limit)
        ts = utc_now_iso()
        for period in PERIODS:
            await get_db().execute(
                "INSERT INTO api_usage(provider, period, bucket, count, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(provider, period, bucket) DO UPDATE SET count = count + excluded.count, "
                "updated_at = excluded.updated_at",
                (provider, period, buckets[period], n, ts),
            )


async def remaining(provider: str, *, now: datetime | None = None) -> dict[str, int | None]:
    """各周期剩余次数（无上限的周期为 None）。"""
    rule = get_rule(provider)
    buckets = _buckets(now or now_cn())
    out: dict[str, int | None] = {}
    for period in PERIODS:
        limit = rule.limit(period)
        out[period] = None if limit is None else max(limit - await _count(provider, period, buckets[period]), 0)
    return out


async def usage_report(*, now: datetime | None = None) -> list[dict[str, Any]]:
    """今日与本月各数据源用量（含配置了上限但今天还没用过的数据源）。"""
    buckets = _buckets(now or now_cn())
    rows = await get_db().fetchall(
        "SELECT provider, period, count FROM api_usage WHERE (period = 'day' AND bucket = ?) "
        "OR (period = 'month' AND bucket = ?)",
        (buckets["day"], buckets["month"]),
    )
    used: dict[str, dict[str, int]] = {}
    for r in rows:
        used.setdefault(r["provider"], {})[r["period"]] = r["count"]
    names = sorted(set(used) | {k for k in load_rules() if k != "default"})
    report = []
    for name in names:
        rule = get_rule(name)
        day = used.get(name, {}).get("day", 0)
        month = used.get(name, {}).get("month", 0)
        report.append({
            "provider": name,
            "today": day,
            "day_limit": rule.per_day,
            "month": month,
            "month_limit": rule.per_month,
            "free_quota": rule.free,
        })
    return report


async def prune(days: int = 2) -> None:
    """删除过期的分钟计数（日、月计数保留，用于报表）。"""
    cutoff = _buckets(now_cn() - timedelta(days=days))["minute"]
    await get_db().execute("DELETE FROM api_usage WHERE period = 'minute' AND bucket < ?", (cutoff,))
