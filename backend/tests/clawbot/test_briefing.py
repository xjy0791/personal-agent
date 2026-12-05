"""独立播报：时间点解析、到点判断、下一次时间、循环只发一次、播报内容不带括号时间。"""

import asyncio
from datetime import datetime

import pytest

from app.clawbot import briefing, store
from app.memory import prefs
from app.tools.registry import ToolResult
from app.utils import TZ_CN
from app.wecom import commands


def at(h: int, m: int, s: int = 0, day: int = 30) -> datetime:
    return datetime(2026, 11, day, h, m, s, tzinfo=TZ_CN)


def test_parse_times():
    assert briefing.parse_times("07:30, 7:30,23:30，12:00") == [(7, 30), (12, 0), (23, 30)]
    assert briefing.parse_times("25:00,abc,,10:61") == []
    assert briefing.parse_times(["09:30", "08:30"]) == [(8, 30), (9, 30)]
    assert briefing.parse_times(None) == []


def test_default_times_are_hourly_from_0700_to_2300():
    from app.config import settings

    times = briefing.parse_times(settings.BRIEF_TIMES)
    assert times[0] == (7, 0) and times[-1] == (23, 0) and len(times) == 17


def test_due_slot():
    times = [(7, 30), (8, 30)]
    assert briefing.due_slot(at(7, 29, 59), times, None) is None
    assert briefing.due_slot(at(7, 30), times, None) == "2026-11-30 07:30"
    assert briefing.due_slot(at(7, 34, 59), times, None) == "2026-11-30 07:30"  # 5 分钟内补发
    assert briefing.due_slot(at(7, 36), times, None) is None  # 错过太久就跳过
    assert briefing.due_slot(at(7, 31), times, "2026-11-30 07:30") is None  # 这一档已经发过
    assert briefing.due_slot(at(8, 30), times, "2026-11-30 07:30") == "2026-11-30 08:30"
    assert briefing.due_slot(at(12, 0), [], None) is None


def test_next_fire():
    times = [(7, 30), (23, 30)]
    assert briefing.next_fire(at(10, 0), times) == at(23, 30)
    assert briefing.next_fire(at(23, 45), times) == datetime(2026, 12, 1, 7, 30, tzinfo=TZ_CN)
    assert briefing.next_fire(at(7, 30), times) == at(23, 30)  # 正好到点：算下一档
    assert briefing.next_fire(at(10, 0), []) is None


async def test_load_times_prefers_user_setting(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "BRIEF_TIMES", "08:00")
    assert await briefing.load_times("me") == [(8, 0)]
    await prefs.set_pref("me", "brief_times", "7点30、12:00")
    assert await briefing.load_times("me") == [(7, 30), (12, 0)]


async def test_loop_fires_each_slot_once():
    now = [at(7, 30)]
    built: list[str] = []

    async def build(uid: str) -> str:
        built.append(uid)
        return f"播报 {len(built)}"

    stop = asyncio.Event()
    await prefs.set_pref("me", "brief_times", "07:30,08:30")
    task = asyncio.create_task(briefing.brief_loop(stop, "me", clock=lambda: now[0], build=build, tick=0.01))
    await asyncio.sleep(0.15)
    assert len(built) == 1  # 同一档里循环很多次，只发一次
    now[0] = at(8, 30)
    await asyncio.sleep(0.15)
    stop.set()
    await task
    assert len(built) == 2
    assert [r["content"] for r in await store.queued(10)] == ["播报 1", "播报 2"]


async def test_loop_survives_build_error():
    calls = []

    async def build(uid: str) -> str:
        calls.append(1)
        raise RuntimeError("boom")

    stop = asyncio.Event()
    await prefs.set_pref("me", "brief_times", "07:30")
    task = asyncio.create_task(briefing.brief_loop(stop, "me", clock=lambda: at(7, 30), build=build, tick=0.01))
    await asyncio.sleep(0.1)
    stop.set()
    await task
    assert len(calls) == 1  # 失败后不会在同一档里反复重试


@pytest.fixture
def brief_tools(monkeypatch):
    async def fake(uid, name, args):
        if name == "get_weather" and args.get("detail") == "air":
            return ToolResult(ok=True, data={"city": "上海", "air": {"aqi_cn": 40, "level": "优", "pm25": 27.9}})
        if name == "get_weather":
            return ToolResult(ok=True, data={"city": "上海", "now": {"time": "11-30 10:15", "text": "晴", "temp": 12.7,
                                                                      "feels_like": 9.3, "humidity": 53, "wind": "南风 3 级"},
                                             "daily": []})
        if name == "get_quotes":
            return ToolResult(ok=True, source="东方财富", as_of="2026-11-30T10:15:00+08:00",
                              data={"quotes": [{"name": "上证指数", "price": 3606.49, "unit": "点", "pct": 1.2, "status": "交易中"}]})
        if name == "get_news":
            return ToolResult(ok=True, as_of="2026-11-30T10:15:00+08:00",
                              data={"items": [{"no": 1, "title": "标题一", "url": "https://x.test/1", "source": "中新网"}],
                                    "failed_sources": [{"source": "36氪", "reason": "x"}]})
        return ToolResult(ok=False, error="x")

    monkeypatch.setattr(commands, "call_tool", fake)
    monkeypatch.setattr(commands, "RETRY_DELAY_S", 0.0)


@pytest.fixture
def fake_news(monkeypatch):
    from app.clawbot import alerts

    async def cands(uid, now, max_age_h=0, topics=False):
        return [{"id": "a1", "title": "标题一", "url": "https://x.test/1", "source": "中新网", "_age": 0.5,
                 "score": {"total": 80, "ai": 20}}]

    monkeypatch.setattr(alerts, "candidates", cands)


async def test_build_brief_has_links_and_no_bracket_times(brief_tools, fake_news):
    text = await commands.build_brief("me")
    assert text.startswith("【个人播报】")
    assert "\nhttps://x.test/1" in text and "上证指数" in text and "空气：AQI 40" in text
    assert "10:15" not in text and "截至" not in text  # 不带括号里的时间


async def test_build_brief_reports_failures(monkeypatch, fake_news):
    async def fake(uid, name, args):
        return ToolResult(ok=False, error="超时")

    monkeypatch.setattr(commands, "call_tool", fake)
    monkeypatch.setattr(commands, "RETRY_DELAY_S", 0.0)
    text = await commands.build_brief("me")
    assert text.count("超时") == 2  # 天气、行情各说明一次原因；空气失败不单独显示；新闻走自己的来源
