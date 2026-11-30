"""偏好参数：类型转换、列表增删、范围、时间格式、自选品种规范化、工具接口。"""

import pytest

from app.memory import prefs
from app.memory.prefs import PrefError
from app.tools.registry import call_tool


def test_coerce_types():
    assert prefs.coerce("news_topics", "大模型、AI芯片,具身智能，大模型") == ["大模型", "AI芯片", "具身智能"]
    assert prefs.coerce("news_count", "8条") == 8
    assert prefs.coerce("move_alert_pct", "3.5%") == 3.5
    assert prefs.coerce("brief_time", "7:30") == "07:30"
    assert prefs.coerce("wake_time", "6点40") == "06:40"
    assert prefs.coerce("risk_level", "稳健") == "稳健"
    assert prefs.coerce("city", " 上海 ") == "上海"


@pytest.mark.parametrize(("key", "value"), [
    ("news_count", 50), ("news_count", "很多"), ("risk_level", "激进"), ("brief_time", "25:00"),
    ("city", ""), ("unknown_key", "x"),
])
def test_coerce_rejects(key, value):
    with pytest.raises(PrefError):
        prefs.coerce(key, value)


async def test_set_add_remove_delete():
    assert await prefs.set_pref("me", "news_topics", ["大模型"]) == ["大模型"]
    assert await prefs.set_pref("me", "news_topics", "AI芯片、大模型", op="add") == ["大模型", "AI芯片"]
    assert await prefs.set_pref("me", "news_topics", ["大模型"], op="remove") == ["AI芯片"]
    with pytest.raises(PrefError):
        await prefs.set_pref("me", "city", "上海", op="add")
    await prefs.delete_pref("me", "news_topics")
    assert await prefs.get_pref("me", "news_topics", "默认") == "默认"


async def test_tools_roundtrip():
    r = await call_tool("me", "update_preferences", {"key": "city", "value": "深圳"})
    assert r.ok and r.data["value"] == "深圳"
    r = await call_tool("me", "get_preferences", {})
    assert r.data["preferences"]["city"] == "深圳"
    assert "finance_watchlist" in r.data["available_keys"]


async def test_watchlist_is_canonicalized():
    r = await call_tool("me", "update_preferences", {"key": "finance_watchlist", "value": ["沪指", "大饼", "布油"]})
    assert r.ok and r.data["value"] == ["上证指数", "比特币", "布伦特原油"]
    r = await call_tool("me", "update_preferences", {"key": "finance_watchlist", "value": ["以太坊"], "op": "add"})
    assert r.data["value"] == ["上证指数", "比特币", "布伦特原油", "以太坊"]
    r = await call_tool("me", "update_preferences", {"key": "finance_watchlist", "value": ["茅台"]})
    assert not r.ok and "无法识别" in r.error


async def test_invalid_key_rejected_by_schema():
    r = await call_tool("me", "update_preferences", {"key": "password", "value": "x"})
    assert not r.ok and "key" in r.error


async def test_delete_via_tool():
    await call_tool("me", "update_preferences", {"key": "city", "value": "北京"})
    r = await call_tool("me", "update_preferences", {"key": "city", "op": "delete"})
    assert r.ok and await prefs.get_pref("me", "city") is None
