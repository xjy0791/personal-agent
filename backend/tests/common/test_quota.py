"""免费额度守卫：分钟 / 天 / 月三级上限、跨日重置、超额不登记、报表。"""

from datetime import datetime

import pytest

from app import quota
from app.quota import QuotaExceeded, QuotaRule
from app.utils import TZ_CN


@pytest.fixture
def rules(monkeypatch):
    table = {
        "demo": QuotaRule(free="测试", per_minute=3, per_day=5, per_month=8),
        "nolimit": QuotaRule(),
        "default": QuotaRule(per_day=2),
    }
    monkeypatch.setattr(quota, "load_rules", lambda: table)
    return table


def at(day, hour=9, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=TZ_CN)


async def test_per_minute_limit(rules):
    for _ in range(3):
        await quota.acquire("demo", now=at(28, 9, 0))
    with pytest.raises(QuotaExceeded) as exc:
        await quota.acquire("demo", now=at(28, 9, 0))
    assert exc.value.period == "minute"
    await quota.acquire("demo", now=at(28, 9, 1))  # 下一分钟恢复


async def test_per_day_limit_and_reset_next_day(rules):
    for m in range(5):
        await quota.acquire("demo", now=at(27, 9, m))
    with pytest.raises(QuotaExceeded) as exc:
        await quota.acquire("demo", now=at(27, 10, 0))
    assert exc.value.period == "day" and exc.value.used == 5 and exc.value.limit == 5
    await quota.acquire("demo", now=at(28, 9, 0))  # 第二天恢复


async def test_per_month_limit(rules):
    for d in range(1, 9):  # 11 月 1–8 日各 1 次，共 8 次
        await quota.acquire("demo", now=at(d))
    with pytest.raises(QuotaExceeded) as exc:
        await quota.acquire("demo", now=at(9))
    assert exc.value.period == "month"
    await quota.acquire("demo", now=datetime(2026, 12, 1, 9, tzinfo=TZ_CN))  # 下个月恢复


async def test_rejected_call_is_not_counted(rules):
    for m in range(5):
        await quota.acquire("demo", now=at(28, 9, m))
    for _ in range(3):
        with pytest.raises(QuotaExceeded):
            await quota.acquire("demo", now=at(28, 11, 0))
    left = await quota.remaining("demo", now=at(28, 11, 0))
    assert left == {"minute": 3, "day": 0, "month": 3}


async def test_day_boundary_uses_beijing_time(rules):
    # 北京时间 11-28 00:30 = UTC 11-27 16:30，应计入 11-28
    for m in range(5):
        await quota.acquire("demo", now=at(27, 23, 50 + m))
    await quota.acquire("demo", now=at(28, 0, 30))


async def test_unconfigured_provider_uses_default(rules):
    await quota.acquire("unknown", now=at(28))
    await quota.acquire("unknown", now=at(28, 9, 1))
    with pytest.raises(QuotaExceeded):
        await quota.acquire("unknown", now=at(28, 9, 2))


async def test_no_limit_provider(rules):
    for _ in range(50):
        await quota.acquire("nolimit", now=at(28))
    assert await quota.remaining("nolimit", now=at(28)) == {"minute": None, "day": None, "month": None}


async def test_usage_report(rules):
    await quota.acquire("demo", n=2, now=at(28))
    report = {r["provider"]: r for r in await quota.usage_report(now=at(28))}
    assert report["demo"]["today"] == 2 and report["demo"]["day_limit"] == 5
    assert report["demo"]["month_limit"] == 8 and report["demo"]["free_quota"] == "测试"
    assert "nolimit" in report and report["nolimit"]["today"] == 0
    assert "default" not in report


def test_shipped_config_is_valid_and_below_free_limits():
    """config/quotas.yaml 能被解析，且每个上限都是正整数。"""
    quota.reload_rules()
    shipped = quota.load_rules()
    assert {"openmeteo", "qweather", "amap_lbs", "amap_search", "amap_weather", "eastmoney", "coingecko", "rss"} <= set(shipped)
    for name, rule in shipped.items():
        for period in quota.PERIODS:
            limit = rule.limit(period)
            assert limit is None or (isinstance(limit, int) and limit > 0), (name, period)
    # 关键数据源：自设上限低于官方免费额度
    assert shipped["openmeteo"].per_day < 10_000 and shipped["openmeteo"].per_month < 300_000
    assert shipped["qweather"].per_month < 50_000
    assert shipped["amap_search"].per_month < 5_000 and shipped["amap_weather"].per_month < 5_000
    assert shipped["amap_lbs"].per_month < 150_000
    assert shipped["coingecko"].per_month < 10_000


async def test_quota_status_tool(rules):
    from app.tools.registry import call_tool

    await quota.acquire("demo", now=at(28))
    result = await call_tool("me", "quota_status", {})
    assert result.ok
    assert any(r["provider"] == "demo" for r in result.data["providers"])
