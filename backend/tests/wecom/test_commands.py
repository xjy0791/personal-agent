"""07 企业微信：快捷指令识别与格式化（不访问网络，工具调用用假数据）。"""

import pytest

from app.tools.registry import ToolResult
from app.wecom import commands

WEATHER = ToolResult(ok=True, source="open-meteo", data={
    "city": "上海", "now": {"time": "11-28 07:30", "text": "晴", "temp": 8.9, "feels_like": 6.1, "humidity": 68, "wind": "西风 2 级"},
    "daily": [{"date": "2026-11-28", "weekday": "周六", "text": "阴", "tmax": 15.1, "tmin": 6.8, "pop": 0, "wind": "西北风 3 级"},
              {"date": "2026-11-29", "weekday": "周日", "text": "小雨", "tmax": 13.9, "tmin": 3.8, "pop": 60, "wind": "南风 3 级"}],
    "attribution": "天气数据来自 Open-Meteo（CC BY 4.0）"})
AIR = ToolResult(ok=True, data={"city": "上海", "air": {"aqi_cn": 85, "level": "良", "primary": "PM2.5", "pm25": 62.6,
                                                        "pm10": 85.7, "advice": "可以接受", "time": "11-28 07:00"}})
QUOTES = ToolResult(ok=True, source="东方财富", as_of="2026-11-28T07:31+08:00", data={"quotes": [
    {"name": "上证指数", "price": 3606.49, "pct": 3.73, "unit": "点", "status": "休市或未开盘（数据为 2026-11-27 收盘）"},
    {"name": "比特币", "price": 59984.0, "pct": -1.05, "unit": "美元", "status": "24 小时连续交易"}]})
NEWS = ToolResult(ok=True, as_of="2026-11-28T07:32+08:00", data={"items": [
    {"no": i, "id": f"n{i}", "title": f"标题{i}", "source": "量子位", "url": f"https://x/{i}"} for i in range(1, 9)]})


@pytest.fixture
def tools(monkeypatch):
    calls = []

    async def fake(uid, name, args):
        calls.append((name, dict(args or {})))
        if name == "get_weather":
            return AIR if (args or {}).get("detail") == "air" else WEATHER
        if name == "get_quotes":
            return QUOTES
        if name == "get_news":
            return NEWS
        if name == "update_preferences":
            return ToolResult(ok=True, data={"key": args["key"], "value": args["value"]})
        if name == "get_history":
            return ToolResult(ok=True, source="东方财富", data={"name": args["name"], "unit": "点", "summary": {
                "start_date": "2026-10-16", "start": 3400.0, "end_date": "2026-11-27", "end": 3606.49, "change": 206.49,
                "change_pct": 6.07, "high": 3606.49, "high_date": "2026-11-27", "low": 3380.0, "low_date": "2026-10-20",
                "count": 30, "basis": "按收盘价计算"}})
        if name == "quota_status":
            return ToolResult(ok=True, data={"providers": [
                {"provider": "openmeteo", "today": 3, "day_limit": 1000, "month": 10, "month_limit": 20000},
                {"provider": "rss", "today": 0, "day_limit": 400, "month": 0, "month_limit": None}]})
        return ToolResult(ok=False, error="未知工具")

    monkeypatch.setattr(commands, "call_tool", fake)
    return calls


@pytest.mark.parametrize(("text", "expected"), [
    ("天气", ("basic", None, None)),
    ("杭州天气", ("basic", "杭州", None)),
    ("明天天气", ("basic", None, "明天")),
    ("天气 北京 明天", ("basic", "北京", "明天")),
    ("上海的天气怎么样", ("basic", "上海", None)),
    ("空气", ("air", None, None)),
    ("杭州空气质量", ("air", "杭州", None)),
])
def test_parse_weather(text, expected):
    assert commands.parse_weather(text) == expected


@pytest.mark.parametrize("text", ["明天会下雨吗", "今天适合跑步吗", "天气不错，我们去哪玩", "穿什么"])
def test_weather_questions_go_to_quick(text):
    assert commands.recognize(text) is None


def test_parse_quotes_and_history():
    assert commands.parse_quotes("行情") == []
    assert commands.parse_quotes("黄金 比特币") == ["COMEX黄金", "比特币"]
    assert commands.parse_quotes("纳指、上证") == ["纳斯达克指数", "上证指数"]
    assert commands.parse_quotes("比特币") == ["比特币"]
    assert commands.parse_quotes("比特币能买吗") is None
    assert commands.parse_history("比特币 30天") == ("比特币", 30)
    assert commands.parse_history("上证走势") == ("上证指数", 30)
    assert commands.parse_history("比特币 2天") == ("比特币", 5)


def test_recognize_misc():
    assert commands.recognize("帮助")[0] == "help"
    assert commands.recognize("早报")[0] == "brief"
    assert commands.recognize("新闻")[0] == "news"
    assert commands.recognize("展开 3") == ("detail", "3")
    assert commands.recognize("额度")[0] == "quota"
    assert commands.recognize("@私人助理 天气")[0] == "weather"
    assert commands.recognize("帮我写一份租房合同") is None


def test_parse_setting():
    c = commands.parse_setting("设置 城市 杭州")
    assert (c.key, c.value, c.op) == ("city", "杭州", "set") and "确认" in c.prompt
    c = commands.parse_setting("设置 自选 加 以太坊")
    assert (c.key, c.value, c.op) == ("finance_watchlist", "以太坊", "add")
    c = commands.parse_setting("设置 自选 删 布伦特原油")
    assert (c.key, c.op) == ("finance_watchlist", "remove")
    assert commands.parse_setting("设置一下闹钟") is None


async def test_run_weather_and_air(tools):
    r = await commands.run("me", "明天天气")
    assert isinstance(r, commands.Reply) and "上海天气" in r.text and "降水概率 60%" in r.text
    assert tools[-1] == ("get_weather", {"detail": "basic", "date": "明天"})
    r = await commands.run("me", "空气")
    assert "AQI 85（良）" in r.text


async def test_run_quotes_news_quota_history(tools):
    r = await commands.run("me", "行情")
    assert "上证指数 3606.49 点 ▲3.73%（休市" in r.text and "比特币 59984.0 美元 ▼1.05%" in r.text
    assert "不构成投资建议" in r.text and tools[-1] == ("get_quotes", {})
    r = await commands.run("me", "新闻")
    assert "1. [标题1](https://x/1) — 量子位" in r.text
    r = await commands.run("me", "额度")
    assert "openmeteo：今天 3/1000，本月 10/20000" in r.text and "rss" not in r.text
    r = await commands.run("me", "上证 30天")
    assert "区间涨跌 +206.49 （+6.07%）" in r.text


async def test_run_brief_combines_sections(tools, monkeypatch):
    from app.clawbot import alerts

    async def cands(uid, now, max_age_h=0, topics=False):
        return [{"id": "n5", "title": "标题5", "url": "https://x/5", "source": "量子位", "_age": 0.5,
                 "score": {"total": 80, "ai": 20}}]

    monkeypatch.setattr(alerts, "candidates", cands)
    r = await commands.run("me", "早报")
    assert "上海天气" in r.text and "空气：AQI 85" in r.text and "行情" in r.text and "1. 标题5" in r.text and "\nhttps://x/5" in r.text


async def test_relay_and_confirm(tools):
    r = await commands.run("me", "帮我规划一下周末去杭州两天的行程")
    assert isinstance(r, commands.Relay) and r.question.startswith("帮我规划")
    c = await commands.run("me", "设置 城市 杭州")
    assert isinstance(c, commands.Confirm)
    assert "已更新 常住城市" in await commands.apply_setting("me", c)
    assert tools[-1] == ("update_preferences", {"key": "city", "value": "杭州", "op": "set"})


async def test_tool_errors_are_reported(monkeypatch):
    async def broken(uid, name, args):
        return ToolResult(ok=False, error="今日额度已用完")

    monkeypatch.setattr(commands, "call_tool", broken)
    r = await commands.run("me", "天气")
    assert "⚠️ 天气暂时没拿到：今日额度已用完" in r.text
