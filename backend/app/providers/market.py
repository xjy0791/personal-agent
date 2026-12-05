"""行情数据源：东方财富公开接口（A股指数、黄金、原油），CoinGecko / OKX / Binance（加密货币）。

全部免 Key，地址和额度名从 config/sources.yaml 读取；每次请求都经过额度守卫。
返回的数值保持接口原值，不做任何推测或补全。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any

from app.config import settings
from app.http import get_json, request
from app.sources import section
from app.utils import TZ_CN

QUOTE_TIMEOUT_S = 6.0  # 行情单次请求的超时；备用源失败要快，才赶得上工具的总时限
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 PersonalAgent/0.1"
EM_HEADERS = {"User-Agent": BROWSER_UA, "Referer": "https://quote.eastmoney.com/"}


def num(v: Any) -> float | None:
    if v in (None, "", "-", "--"):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def ts_to_cn(ts: Any) -> datetime | None:
    """Unix 秒或毫秒 → 北京时间。"""
    value = num(ts)
    if value is None or value <= 0:
        return None
    if value > 1e11:  # 毫秒
        value /= 1000
    return datetime.fromtimestamp(value, TZ_CN)


# ---------------------------------------------------------------- 东方财富
def em_conf() -> dict[str, Any]:
    return section("finance", "eastmoney", default={}) or {}


async def em_quotes(secids: list[str]) -> dict[str, dict[str, Any]]:
    """一次请求取多个品种。返回 {secid: {name, price, pct, change, prev_close, ts}}。"""
    c = em_conf()
    data = await get_json(
        c["quotes"],
        params={"fltt": 2, "invt": 2, "fields": "f12,f13,f14,f2,f3,f4,f18,f124", "secids": ",".join(secids)},
        headers=EM_HEADERS,
        quota=c["quota"],
        retries=1,
        timeout=QUOTE_TIMEOUT_S,
    )
    diff = ((data or {}).get("data") or {}).get("diff") or []
    if isinstance(diff, dict):
        diff = list(diff.values())
    out: dict[str, dict[str, Any]] = {}
    for d in diff:
        secid = f"{d.get('f13')}.{d.get('f12')}"
        out[secid] = {
            "name": d.get("f14"),
            "price": num(d.get("f2")),
            "pct": num(d.get("f3")),
            "change": num(d.get("f4")),
            "prev_close": num(d.get("f18")),
            "ts": d.get("f124"),
        }
    if not out:
        raise ValueError("东方财富没有返回任何品种数据")
    return out


async def em_kline(secid: str, days: int) -> list[dict[str, Any]]:
    """日 K 线（前复权）。返回按日期升序的 [{date, open, close, high, low}]。"""
    c = em_conf()
    data = await get_json(
        c["kline"],
        params={
            "secid": secid,
            "fields1": "f1,f2,f3",
            "fields2": "f51,f52,f53,f54,f55",
            "klt": 101,
            "fqt": 1,
            "end": "20500101",
            "lmt": days,
        },
        headers=EM_HEADERS,
        quota=c["quota"],
        retries=1,
    )
    points = []
    for line in ((data or {}).get("data") or {}).get("klines") or []:
        p = str(line).split(",")
        if len(p) >= 5 and num(p[2]) is not None:
            points.append({"date": p[0], "open": num(p[1]), "close": num(p[2]), "high": num(p[3]), "low": num(p[4])})
    if not points:
        raise ValueError(f"东方财富没有返回 {secid} 的 K 线")
    return points


# ---------------------------------------------------------------- 备用源：腾讯、新浪
SINA_HEADERS = {"User-Agent": BROWSER_UA, "Referer": "https://finance.sina.com.cn/"}
_LINE_RE = re.compile(r'(?:v_|hq_str_)([\w]+)="([^"]*)"')


def _cn_ts(text: str, fmt: str) -> float | None:
    try:
        return datetime.strptime(text, fmt).replace(tzinfo=TZ_CN).timestamp()
    except ValueError:
        return None


def _us_ts(text: str) -> float | None:
    try:
        from zoneinfo import ZoneInfo

        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo("America/New_York")).timestamp()
    except Exception:  # noqa: BLE001 - 没有时区库时不给时间，由上层标“未知”
        return None


def _tencent_row(code: str, f: list[str]) -> dict[str, Any] | None:
    if len(f) < 33 or num(f[3]) is None:
        return None
    ts = _us_ts(f[30]) if code.startswith("us") else _cn_ts(f[30], "%Y%m%d%H%M%S")
    return {"name": f[1], "price": num(f[3]), "prev_close": num(f[4]), "change": num(f[31]), "pct": num(f[32]), "ts": ts}


def _sina_row(code: str, f: list[str]) -> dict[str, Any] | None:
    """新浪期货/现货：0 最新价，6 时间，7 昨收，12 日期（北京时间）。"""
    if len(f) < 13 or num(f[0]) in (None, 0.0):
        return None
    price, prev = num(f[0]), num(f[7])
    change = round(price - prev, 4) if prev else None
    return {"name": code, "price": price, "prev_close": prev, "change": change,
            "pct": round(change / prev * 100, 2) if change is not None and prev else None,
            "ts": _cn_ts(f"{f[12]} {f[6]}", "%Y-%m-%d %H:%M:%S")}


async def fallback_quotes(secids: list[str]) -> dict[str, dict[str, Any]]:
    """东方财富不可用时，从腾讯和新浪取同样的品种。返回格式和 em_quotes 相同，每行多一个 src。"""
    conf = section("finance", "fallback", default={}) or {}
    codes: dict[str, str] = conf.get("codes") or {}
    want: dict[str, dict[str, str]] = {"tencent": {}, "sina": {}}  # 数据源 -> {代码: secid}
    for secid in secids:
        src, _, code = str(codes.get(secid, "")).partition(":")
        if src in want and code:
            want[src][code] = secid

    async def one(src: str) -> dict[str, dict[str, Any]]:
        if not want[src]:
            return {}
        c = conf[src]
        resp = await request("GET", c["url"] + ",".join(want[src]), headers=SINA_HEADERS, quota=c["quota"],
                             retries=0, timeout=QUOTE_TIMEOUT_S)
        resp.raise_for_status()
        out: dict[str, dict[str, Any]] = {}
        for code, body in _LINE_RE.findall(resp.content.decode("gbk", errors="replace")):
            secid = want[src].get(code)
            if secid is None:
                continue
            row = _tencent_row(code, body.split("~")) if src == "tencent" else _sina_row(code, body.split(","))
            if row:
                out[secid] = {**row, "src": "腾讯财经" if src == "tencent" else "新浪财经"}
        return out

    parts = await asyncio.gather(one("tencent"), one("sina"), return_exceptions=True)
    merged: dict[str, dict[str, Any]] = {}
    for p in parts:
        if isinstance(p, dict):
            merged.update(p)
    if not merged:
        errs = [str(p)[:80] for p in parts if isinstance(p, BaseException)]
        raise ValueError("备用行情源也没有数据" + (f"：{'；'.join(errs)}" if errs else ""))
    return merged


async def quotes_with_fallback(secids: list[str]) -> dict[str, dict[str, Any]]:
    """先东方财富，失败就用腾讯和新浪；两边都失败时抛出东方财富的错误。"""
    try:
        return await em_quotes(secids)
    except Exception as first:
        try:
            return await fallback_quotes(secids)
        except Exception as second:
            raise RuntimeError(f"{first}；备用源：{second}"[:200]) from first


# ---------------------------------------------------------------- 加密货币
def crypto_conf(name: str) -> dict[str, Any]:
    return section("finance", "crypto", name, default={}) or {}


def _cg_headers() -> dict[str, str]:
    return {"x-cg-demo-api-key": settings.COINGECKO_DEMO_KEY} if settings.COINGECKO_DEMO_KEY else {}


async def coingecko_quotes(symbols: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    c = crypto_conf("coingecko")
    ids = [s["crypto"] for s in symbols]
    data = await get_json(
        c["price"],
        params={"ids": ",".join(ids), "vs_currencies": "usd,cny", "include_24hr_change": "true",
                "include_last_updated_at": "true"},
        headers=_cg_headers(),
        quota=c["quota"],
        retries=0,  # 失败就换 OKX，不原地重试
        timeout=QUOTE_TIMEOUT_S,
    )
    out = {}
    for s in symbols:
        d = (data or {}).get(s["crypto"]) or {}
        if num(d.get("usd")) is None:
            continue
        out[s["id"]] = {"price": num(d["usd"]), "price_cny": num(d.get("cny")), "pct": num(d.get("usd_24h_change")),
                        "ts": d.get("last_updated_at")}
    if not out:
        raise ValueError("CoinGecko 没有返回数据")
    return out


async def okx_quotes(symbols: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    c = crypto_conf("okx")
    out = {}
    todo = [s for s in symbols if s.get("okx")]
    results = await asyncio.gather(
        *(get_json(c["ticker"], params={"instId": s["okx"]}, quota=c["quota"], retries=0,
                   timeout=QUOTE_TIMEOUT_S) for s in todo),
        return_exceptions=True,
    )
    for s, data in zip(todo, results, strict=True):
        if isinstance(data, BaseException):
            continue
        row = ((data or {}).get("data") or [{}])[0]
        last, open24 = num(row.get("last")), num(row.get("open24h"))
        if last is None:
            continue
        pct = (last / open24 - 1) * 100 if open24 else None
        out[s["id"]] = {"price": last, "price_cny": None, "pct": pct, "ts": row.get("ts")}
    if not out:
        raise ValueError("OKX 没有返回数据")
    return out


async def binance_quotes(symbols: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    c = crypto_conf("binance")
    out = {}
    todo = [s for s in symbols if s.get("okx")]
    results = await asyncio.gather(
        *(get_json(c["ticker"], params={"symbol": s["okx"].replace("-", "")}, quota=c["quota"], retries=0,
                   timeout=QUOTE_TIMEOUT_S) for s in todo),
        return_exceptions=True,
    )
    for s, data in zip(todo, results, strict=True):
        if isinstance(data, BaseException):
            continue
        last = num((data or {}).get("lastPrice"))
        if last is None:
            continue
        out[s["id"]] = {"price": last, "price_cny": None, "pct": num(data.get("priceChangePercent")),
                        "ts": data.get("closeTime")}
    if not out:
        raise ValueError("Binance 没有返回数据")
    return out


async def gate_quotes(symbols: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Gate.io：国内网络通常能连。pair 如 BTC_USDT；change_percentage 是 24 小时涨跌百分比。"""
    c = crypto_conf("gate")
    todo = [s for s in symbols if s.get("okx")]
    results = await asyncio.gather(
        *(get_json(c["ticker"], params={"currency_pair": s["okx"].replace("-", "_")}, quota=c["quota"], retries=0,
                   timeout=QUOTE_TIMEOUT_S) for s in todo),
        return_exceptions=True,
    )
    out = {}
    for s, data in zip(todo, results, strict=True):
        row = data[0] if isinstance(data, list) and data else None
        last = num((row or {}).get("last"))
        if last is None:
            continue
        out[s["id"]] = {"price": last, "price_cny": None, "pct": num(row.get("change_percentage")),
                        "ts": datetime.now(TZ_CN).timestamp()}
    if not out:
        raise ValueError("Gate.io 没有返回数据")
    return out


async def htx_quotes(symbols: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """火币 HTX：tick 里有 24 小时前的开盘价 open 和最新价 close，涨跌幅按它们计算。"""
    c = crypto_conf("htx")
    todo = [s for s in symbols if s.get("okx")]
    results = await asyncio.gather(
        *(get_json(c["ticker"], params={"symbol": s["okx"].replace("-", "").lower()}, quota=c["quota"], retries=0,
                   timeout=QUOTE_TIMEOUT_S) for s in todo),
        return_exceptions=True,
    )
    out = {}
    for s, data in zip(todo, results, strict=True):
        tick = (data or {}).get("tick") if isinstance(data, dict) else None
        last, open24 = num((tick or {}).get("close")), num((tick or {}).get("open"))
        if last is None:
            continue
        out[s["id"]] = {"price": last, "price_cny": None, "pct": (last / open24 - 1) * 100 if open24 else None,
                        "ts": (data or {}).get("ts")}
    if not out:
        raise ValueError("HTX 没有返回数据")
    return out


CRYPTO_QUOTE_PROVIDERS = [("CoinGecko", coingecko_quotes), ("OKX", okx_quotes), ("Gate.io", gate_quotes),
                          ("HTX", htx_quotes), ("Binance", binance_quotes)]


async def coingecko_history(symbol: dict[str, Any], days: int) -> list[dict[str, Any]]:
    c = crypto_conf("coingecko")
    url = c["market_chart"].replace("{id}", symbol["crypto"])
    data = await get_json(url, params={"vs_currency": "usd", "days": days, "interval": "daily"},
                          headers=_cg_headers(), quota=c["quota"], retries=1)
    by_day: dict[str, float] = {}
    for ms, price in (data or {}).get("prices") or []:
        dt = ts_to_cn(ms)
        if dt is not None and num(price) is not None:
            by_day[dt.date().isoformat()] = float(price)  # 同一天取最后一个点
    points = [{"date": d, "close": p} for d, p in sorted(by_day.items())]
    if not points:
        raise ValueError("CoinGecko 没有返回历史数据")
    return points[-days:]


async def okx_history(symbol: dict[str, Any], days: int) -> list[dict[str, Any]]:
    c = crypto_conf("okx")
    data = await get_json(c["candles"], params={"instId": symbol["okx"], "bar": "1Dutc", "limit": min(days, 100)},
                          quota=c["quota"], retries=1)
    points = []
    for row in reversed((data or {}).get("data") or []):  # 接口按时间倒序返回
        dt = ts_to_cn(row[0])
        if dt is not None and num(row[4]) is not None:
            points.append({"date": dt.date().isoformat(), "open": num(row[1]), "high": num(row[2]),
                           "low": num(row[3]), "close": num(row[4])})
    if not points:
        raise ValueError("OKX 没有返回历史数据")
    return points


CRYPTO_HISTORY_PROVIDERS = [("CoinGecko", coingecko_history), ("OKX", okx_history)]
