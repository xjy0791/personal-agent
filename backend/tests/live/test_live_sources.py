"""真实数据源测试（会访问网络、计入免费额度）。默认不运行，手动执行：

    pytest -m live -v

每个测试只发很少的请求；全部跑一遍大约用掉：Open-Meteo 4 次、东方财富 2 次、CoinGecko 2 次、新闻源各 1 次。
用于确认接口地址、品种代码、RSS 地址在你的网络环境下可用（例如浏览器有代理而 Python 没有时）。
"""

import pytest

from app.tools.registry import call_tool

pytestmark = pytest.mark.live


async def test_live_weather_shanghai():
    r = await call_tool("me", "get_weather", {"city": "上海"})
    assert r.ok, r.error
    assert len(r.data["daily"]) == 4
    air = await call_tool("me", "get_weather", {"city": "上海", "detail": "air"})
    assert air.ok, air.error
    assert air.data["air"]["pm25"] is not None


async def test_live_quotes_default_watchlist():
    r = await call_tool("me", "get_quotes", {})
    assert r.ok, r.error
    names = [q["name"] for q in r.data["quotes"]]
    print("\n" + "\n".join(f"{q['name']}: {q['price']} {q['unit']} {q.get('pct')}% {q['status']}" for q in r.data["quotes"]))
    print("failed:", r.data.get("failed"))
    assert "上证指数" in names and "比特币" in names


async def test_live_hs300_symbol():
    """沪深300 的品种代码（1.000300）尚未实测。"""
    r = await call_tool("me", "get_quotes", {"names": ["沪深300"]})
    assert r.ok, r.error


async def test_live_nasdaq_symbol():
    """纳斯达克指数的东方财富代码（100.NDX）尚未实测：返回名称应为“纳斯达克”。"""
    r = await call_tool("me", "get_quotes", {"names": ["纳斯达克"]})
    assert r.ok, r.error
    print("\n", r.data["quotes"][0])


async def test_live_history():
    r = await call_tool("me", "get_history", {"name": "上证指数", "days": 10})
    assert r.ok, r.error
    assert r.data["summary"]["count"] >= 5


async def test_live_futures_kline():
    """期货（COMEX 黄金）的 K 线接口尚未实测。"""
    r = await call_tool("me", "get_history", {"name": "COMEX黄金", "days": 10})
    assert r.ok, r.error


async def test_live_crypto_history():
    """CoinGecko 历史价格接口尚未实测（失败时会自动改用 OKX）。"""
    r = await call_tool("me", "get_history", {"name": "比特币", "days": 7})
    assert r.ok, r.error
    print("\n数据源：", r.source)


async def test_live_news():
    r = await call_tool("me", "get_ai_news", {"count": 10})
    assert r.ok, r.error
    print("\n" + "\n".join(f"{i['no']}. [{i['source']}] {i['title']}" for i in r.data["items"]))
    print("失败的源：", r.data.get("failed_sources"))
    assert r.data["stats"]["sources_ok"] >= 6
