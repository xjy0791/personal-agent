"""04 行情工具：东方财富解析、别名、加密货币备用源、交易状态、缓存、旧数据兜底、历史统计、额度。"""

from datetime import datetime, timedelta

import pytest

from app import db, quota
from app.memory import prefs
from app.quota import QuotaRule
from app.tools import finance
from app.tools.registry import call_tool
from app.utils import TZ_CN, now_cn
from tests.helpers import install_web, query

EM_Q = "https://push2.eastmoney.com/api/qt/ulist.np/get"
EM_K = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
CG = "https://api.coingecko.com/api/v3/simple/price"
CG_HIST = "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart"
OKX = "https://www.okx.com/api/v5/market/ticker"
BINANCE = "https://api.binance.com/api/v3/ticker/24hr"


def em_json(ts: int) -> dict:
    """2026-11-27 收盘后实测返回值。"""
    rows = [
        ("000001", 1, "上证指数", 3606.49, 3.73, 129.61, 3476.88),
        ("399001", 0, "深证成指", 10814.02, 7.24, 729.98, 10084.04),
        ("399006", 0, "创业板指", 2443.96, 11.61, 254.14, 2189.82),
        ("NDX", 100, "纳斯达克", 19500.12, 0.85, 164.3, 19335.82),
        ("AU9999", 118, "黄金9999", 779, -0.64, -5, 784),
        ("GC00Y", 101, "COMEX黄金", 3666, 2.84, 101.4, 3564.6),
        ("CL00Y", 102, "NYMEX原油", 82.7, -1.17, -0.98, 83.68),
        ("B00Y", 112, "布伦特原油当月连续", 90, -1.82, -1.67, 91.67),
    ]
    diff = [{"f12": c, "f13": m, "f14": n, "f2": p, "f3": pct, "f4": ch, "f18": prev, "f124": ts}
            for c, m, n, p, pct, ch, prev in rows]
    return {"rc": 0, "data": {"total": len(diff), "diff": diff}}


CG_JSON = {
    "bitcoin": {"usd": 59659, "usd_24h_change": -1.2309716582783743, "cny": 397282, "last_updated_at": 1795801141},
    "ethereum": {"usd": 1664.95, "usd_24h_change": -1.4976960894268847, "cny": 11087.26, "last_updated_at": 1795801123},
}
OKX_JSON = {"code": "0", "data": [{"instId": "BTC-USDT", "last": "59659", "open24h": "60464.4", "ts": "1795801148963"}]}


def kline_json(n: int, start: float = 3400.0) -> dict:
    base = datetime(2026, 1, 1)
    lines = []
    for i in range(n):
        close = start + i * 10
        lines.append(f"{(base + timedelta(days=i)).date().isoformat()},{close - 5},{close},{close + 8},{close - 9}")
    return {"rc": 0, "data": {"code": "000001", "name": "上证指数", "klines": lines}}


@pytest.fixture
def web(monkeypatch):
    w = install_web(monkeypatch)
    w.add(EM_Q, json=em_json(int(now_cn().timestamp())))
    w.add(CG, json=CG_JSON)
    w.add(OKX, json=OKX_JSON)
    w.add(EM_K, json=kline_json(30))
    return w


async def quotes(**args):
    return await call_tool("me", "get_quotes", args)


def by_name(r):
    return {q["name"]: q for q in r.data["quotes"]}


# ---------------------------------------------------------------- 品种识别
@pytest.mark.parametrize(("query_text", "expected"), [
    ("上证指数", "上证指数"), ("沪指", "上证指数"), ("大盘", "上证指数"), ("上证指数今天", "上证指数"),
    ("深成指", "深证成指"), ("创业板", "创业板指"), ("黄金", "COMEX黄金"), ("国际金价", "COMEX黄金"),
    ("上海黄金", "上海金Au99.99"), ("Au99.99", "上海金Au99.99"), ("原油", "WTI原油"), ("布油", "布伦特原油"),
    ("大饼", "比特币"), ("BTC", "比特币"), ("eth", "以太坊"), ("沪深300", "沪深300"),
    ("纳指", "纳斯达克指数"), ("纳斯达克", "纳斯达克指数"), ("NASDAQ", "纳斯达克指数"),
])
def test_resolve_aliases(query_text, expected):
    assert finance.resolve(query_text)["name"] == expected


def test_resolve_unknown():
    assert finance.resolve("贵州茅台") is None
    assert finance.resolve("") is None


# ---------------------------------------------------------------- 交易状态
def test_market_status():
    day = datetime(2026, 11, 27, 15, 30, tzinfo=TZ_CN)
    as_of = datetime(2026, 11, 27, 15, 1, tzinfo=TZ_CN)
    assert finance.market_status("CN_A", as_of, day) == "已收盘"
    assert finance.market_status("CN_A", as_of, day.replace(hour=10)) == "交易中"
    assert finance.market_status("CN_A", as_of, day.replace(hour=12)) == "午间休市"
    assert finance.market_status("CN_A", as_of, day.replace(hour=9, minute=0)) == "未开盘"
    assert "2026-11-27" in finance.market_status("CN_A", as_of, datetime(2026, 11, 28, 10, tzinfo=TZ_CN))
    assert finance.market_status("CRYPTO", None, day).startswith("24")
    assert finance.market_status("GLOBAL", as_of, day) == "最新报价"


# ---------------------------------------------------------------- get_quotes
async def test_default_watchlist(web):
    r = await quotes()
    assert r.ok, r.error
    q = by_name(r)
    assert list(q) == ["上证指数", "深证成指", "创业板指", "纳斯达克指数", "上海金Au99.99", "COMEX黄金", "WTI原油", "布伦特原油", "比特币"]
    assert q["纳斯达克指数"]["price"] == 19500.12 and q["纳斯达克指数"]["status"] == "最新报价"
    assert (q["上证指数"]["price"], q["上证指数"]["change"], q["上证指数"]["pct"]) == (3606.49, 129.61, 3.73)
    assert q["上证指数"]["unit"] == "点" and q["上证指数"]["pct_basis"] == "较昨收"
    assert q["上海金Au99.99"]["price"] == 779 and q["上海金Au99.99"]["unit"] == "元/克"
    assert q["布伦特原油"]["change"] == -1.67
    assert q["比特币"]["price"] == 59659 and q["比特币"]["pct"] == -1.23 and q["比特币"]["price_cny"] == 397282
    assert q["比特币"]["pct_basis"] == "24 小时涨跌"
    assert "failed" not in r.data
    assert web.count(EM_Q) == 1 and web.count(CG) == 1  # 9 个品种只用 2 次请求
    em_call = next(c for c in web.calls if "secids" in query(c))  # 两类数据源同时取，顺序不固定
    assert set(query(em_call)["secids"].split(",")) == {
        "1.000001", "0.399001", "0.399006", "100.NDX", "118.AU9999", "101.GC00Y", "102.CL00Y", "112.B00Y"}
    assert "东方财富" in r.source and "CoinGecko" in r.source


async def test_named_and_unknown(web):
    r = await quotes(names=["沪指", "大饼", "茅台"])
    assert r.ok
    assert list(by_name(r)) == ["上证指数", "比特币"]
    assert r.data["failed"][0]["name"] == "茅台"


async def test_all_unknown(web):
    r = await quotes(names=["茅台"])
    assert not r.ok and "可查询" in r.error


async def test_watchlist_preference(web):
    await prefs.set_pref("me", "finance_watchlist", ["深证成指", "以太坊"])
    r = await quotes()
    assert list(by_name(r)) == ["深证成指", "以太坊"]
    assert web.count(EM_Q) == 1


async def test_crypto_fallback_to_okx(web):
    web.add(CG, status=429)
    r = await quotes(names=["比特币"])
    assert r.ok
    btc = by_name(r)["比特币"]
    assert btc["price"] == 59659
    assert btc["pct"] == round((59659 / 60464.4 - 1) * 100, 2)
    assert r.source == "OKX"


async def test_missing_symbol_and_computed_change(web):
    data = em_json(int(now_cn().timestamp()))
    data["data"]["diff"][0]["f4"] = "-"  # 涨跌额缺失时用最新价减昨收
    web.add(EM_Q, json=data)
    r = await quotes(names=["上证指数", "沪深300"])
    q = by_name(r)
    assert q["上证指数"]["change"] == 129.61
    assert r.data["failed"][0]["name"] == "沪深300"


async def test_everything_down(web):
    web.add(EM_Q, fail=True)
    web.add(CG, fail=True)
    web.add(OKX, fail=True)
    web.add(BINANCE, fail=True)
    r = await quotes(names=["上证指数", "比特币"])
    assert not r.ok and "没有取到数据" in r.error


async def test_cache_and_stale(web):
    await quotes()
    await quotes()
    assert web.count(EM_Q) == 1 and web.count(CG) == 1
    await db.get_db().execute(
        "UPDATE kv_cache SET expires_at = '2000-01-01T00:00:00+00:00' WHERE key NOT LIKE 'stale:%'")
    web.add(EM_Q, fail=True)
    r = await quotes(names=["上证指数"])
    assert r.ok and "缓存" in r.data["note"] and "缓存" in r.source
    assert by_name(r)["上证指数"]["price"] == 3606.49


async def test_quota_exhausted(web, monkeypatch):
    monkeypatch.setattr(quota, "load_rules", lambda: {"eastmoney": QuotaRule(per_day=0), "coingecko": QuotaRule(per_day=5)})
    r = await quotes(names=["深证成指", "比特币"])
    assert r.ok
    assert by_name(r)["比特币"]["price"] == 59659
    assert "上限" in r.data["failed"][0]["reason"]
    assert web.count(EM_Q) == 0  # 超额后根本不发请求


async def test_stale_backup_is_per_symbol(web, monkeypatch):
    """换了品种组合时缓存不命中；若此时数据源额度用完，仍能按品种退回 24 小时内的旧数据。"""
    monkeypatch.setattr(quota, "load_rules", lambda: {"eastmoney": QuotaRule(per_day=1), "coingecko": QuotaRule(per_day=5)})
    await quotes()  # 用掉唯一 1 次，同时按品种保存备份
    r = await quotes(names=["深证成指", "比特币"])
    assert r.ok and by_name(r)["深证成指"]["price"] == 10814.02
    assert "缓存" in r.data["note"] and "东方财富（缓存）" in r.source
    assert web.count(EM_Q) == 1


async def test_with_trend(web):
    r = await quotes(names=["上证指数"], with_trend=True)
    assert by_name(r)["上证指数"]["trend5"] == [3650.0, 3660.0, 3670.0, 3680.0, 3690.0]


# ---------------------------------------------------------------- get_history
async def test_history_summary(web):
    r = await call_tool("me", "get_history", {"name": "上证", "days": 30})
    assert r.ok
    s = r.data["summary"]
    assert (s["start"], s["end"], s["change"], s["count"]) == (3400.0, 3690.0, 290.0, 30)
    assert s["change_pct"] == round(290 / 3400 * 100, 2)
    assert s["high"] == 3690.0 and s["low"] == 3400.0
    assert len(r.data["points"]) == 30
    assert r.as_of == s["end_date"]
    assert query(web.calls[-1])["lmt"] == "30"


async def test_history_downsampled(web):
    web.add(EM_K, json=kline_json(120))
    r = await call_tool("me", "get_history", {"name": "上证指数", "days": 120})
    assert len(r.data["points"]) == 60
    assert r.data["points"][-1]["close"] == r.data["summary"]["end"]
    assert "抽取" in r.data["note"]


async def test_crypto_history(web):
    base = int(datetime(2026, 11, 20, tzinfo=TZ_CN).timestamp() * 1000)
    web.add(CG_HIST, json={"prices": [[base + i * 86_400_000, 50000 + i * 100] for i in range(8)]})
    r = await call_tool("me", "get_history", {"name": "比特币", "days": 7})
    assert r.ok and r.source == "CoinGecko"
    assert r.data["summary"]["count"] == 7 and r.data["summary"]["end"] == 50700


async def test_history_unknown(web):
    r = await call_tool("me", "get_history", {"name": "茅台"})
    assert not r.ok


# ---------------------------------------------------------------- 东方财富连不上时改用腾讯、新浪
TX = "https://qt.gtimg.cn/q="
SINA = "https://hq.sinajs.cn/list="


def _tx_line(code: str, name: str, price: str, prev: str, ts: str, change: str, pct: str) -> str:
    f = [""] * 40
    f[1], f[3], f[4], f[30], f[31], f[32] = name, price, prev, ts, change, pct
    return f'v_{code}="' + "~".join(f) + '";\n'


async def test_fallback_to_tencent_and_sina(web, monkeypatch):
    web.add(EM_Q, fail=True)
    tx = _tx_line("sh000001", "上证指数", "3618.69", "3664.02", "20261204161427", "-45.33", "-1.24")
    sina = 'var hq_str_hf_GC="3820.236,,3820.0,3821.1,3821.8,3653.6,05:59:58,3770.9,3759.1,0,8,1,2026-12-05,x,0";\n'
    web.add(TX + "sh000001", content=tx.encode("gbk"))
    web.add(SINA + "hf_GC", content=sina.encode("gbk"))
    r = await quotes(names=["上证指数", "COMEX黄金"])
    q = by_name(r)
    assert r.ok, r.error
    assert (q["上证指数"]["price"], q["上证指数"]["change"], q["上证指数"]["pct"]) == (3618.69, -45.33, -1.24)
    assert q["COMEX黄金"]["price"] == 3820.236 and q["COMEX黄金"]["change"] == 49.34
    assert "腾讯财经" in r.source and "新浪财经" in r.source
    assert "改用" in r.data["note"]


GATE = "https://api.gateio.ws/api/v4/spot/tickers"
HTX = "https://api.huobi.pro/market/detail/merged"


async def test_crypto_falls_back_to_gate_then_htx(web):
    web.add(CG, fail=True)
    web.add(OKX, fail=True)
    web.add(BINANCE, fail=True)
    web.add(GATE, json=[{"currency_pair": "BTC_USDT", "last": "44624.5", "change_percentage": "-13.95"}])
    r = await quotes(names=["比特币"])
    assert r.ok, r.error
    assert by_name(r)["比特币"]["price"] == 44624.5 and by_name(r)["比特币"]["pct"] == -13.95
    assert "Gate.io" in r.source

    web.add(GATE, fail=True)
    web.add(HTX, json={"status": "ok", "ts": 1796450935877, "tick": {"open": 50000.0, "close": 45000.0}})
    await db.get_db().execute("DELETE FROM kv_cache")
    r = await quotes(names=["比特币"])
    assert r.ok, r.error
    assert by_name(r)["比特币"]["pct"] == -10.0 and "HTX" in r.source
