"""04 金融行情工具：A股指数、黄金、原油（东方财富公开接口）与加密货币（CoinGecko → OKX → Binance）。

见 docs/specs/04-finance.md、14-free-sources-and-quotas.md。
所有数值由代码直接取自数据源或用简单算术得出，回答时应照抄并注明 as_of。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, time
from typing import Any

from pydantic import BaseModel, Field

from app.cache import cache_get, cache_set, fetch_cached
from app.memory import prefs
from app.providers import market as mk
from app.quota import QuotaExceeded
from app.sources import section
from app.tools.registry import ToolResult, tool
from app.utils import now_cn

STALE_S = 24 * 3600
MAX_POINTS = 60


# ---------------------------------------------------------------- 品种
def symbols() -> list[dict[str, Any]]:
    return section("finance", "symbols", default=[]) or []


def default_watchlist() -> list[str]:
    return section("finance", "default_watchlist", default=None) or [s["name"] for s in symbols()]


def _norm(s: Any) -> str:
    return re.sub(r"\s+", "", str(s)).lower()


def _keys(s: dict[str, Any]) -> list[str]:
    return [s["id"], s["name"], *(s.get("aliases") or [])]


def resolve(query: str) -> dict[str, Any] | None:
    """品种名 / 别名 / id → 品种配置。先精确匹配，再做包含匹配（如“上证指数今天”）。"""
    q = _norm(query)
    if not q:
        return None
    for s in symbols():
        if q in {_norm(k) for k in _keys(s)}:
            return s
    best, best_len = None, 0
    for s in symbols():
        for k in _keys(s):
            nk = _norm(k)
            if len(nk) >= 2 and (nk in q or (len(q) >= 2 and q in nk)) and len(nk) > best_len:
                best, best_len = s, len(nk)
    return best


def symbol_names() -> str:
    return "、".join(s["name"] for s in symbols())


# ---------------------------------------------------------------- 交易状态
def market_status(market: str, as_of: datetime | None, now: datetime) -> str:
    if market == "CRYPTO":
        return "24 小时连续交易"
    if as_of is None:
        return "未知"
    if market != "CN_A":
        return "最新报价"
    if as_of.date() == now.date():
        t = now.timetz().replace(tzinfo=None)
        if t < time(9, 15):
            return "未开盘"
        if time(11, 30) <= t < time(13, 0):
            return "午间休市"
        if t < time(15, 0):
            return "交易中"
        return "已收盘"
    return f"休市或未开盘（数据为 {as_of.date().isoformat()} 收盘）"


def quotes_ttl(now: datetime) -> int:
    c = (section("finance", "eastmoney", "cache_s", default={}) or {})
    trading = now.weekday() < 5 and time(9, 15) <= now.timetz().replace(tzinfo=None) <= time(15, 5)
    return int(c.get("quotes_trading", 120) if trading else c.get("quotes_closed", 1800))


# ---------------------------------------------------------------- 取数（带缓存和备用源）
async def _remember_rows(prefix: str, rows: dict[str, Any], extra: dict[str, Any] | None = None) -> None:
    """按品种分别保存一份 24 小时备份，这样换了品种组合也能在数据源故障时退回旧数据。"""
    for sid, row in rows.items():
        await cache_set(f"stale:{prefix}:{sid}", {**(extra or {}), "row": row}, STALE_S)


async def _recall_rows(prefix: str, ids: list[str]) -> dict[str, dict[str, Any]]:
    out = {}
    for sid in ids:
        old = await cache_get(f"stale:{prefix}:{sid}")
        if old:
            out[sid] = old
    return out


async def _em_quotes(secids: list[str], now: datetime) -> tuple[dict[str, Any], str]:
    key = "em.quotes:" + ",".join(sorted(secids))
    try:
        data, mark = await fetch_cached(key, lambda: mk.quotes_with_fallback(secids), ttl=quotes_ttl(now))
    except Exception:
        old = await _recall_rows("em", secids)
        if old:
            return {sid: v["row"] for sid, v in old.items()}, "stale"
        raise
    if mark == "live":
        await _remember_rows("em", data)
    return data, mark


async def _crypto_quotes(syms: list[dict[str, Any]]) -> tuple[dict[str, Any], str, str]:
    """依次尝试 CoinGecko、OKX、Binance。返回 (数据, 缓存标记, 数据源名)。"""
    errors: list[str] = []

    async def fetch() -> dict[str, Any]:
        for name, fn in mk.CRYPTO_QUOTE_PROVIDERS:
            try:
                return {"provider": name, "rows": await fn(syms)}
            except Exception as e:  # noqa: BLE001
                errors.append(f"{name}: {e}"[:120])
        raise RuntimeError("加密货币数据源都不可用：" + "；".join(errors))

    key = "crypto.quotes:" + ",".join(sorted(s["id"] for s in syms))
    ttl = int(section("finance", "crypto", "coingecko", "cache_s", default=120) or 120)
    try:
        value, mark = await fetch_cached(key, fetch, ttl=ttl)
    except Exception:
        old = await _recall_rows("crypto", [s["id"] for s in syms])
        if old:
            provider = next(iter(old.values())).get("provider", "缓存")
            return {sid: v["row"] for sid, v in old.items()}, "stale", provider
        raise
    if mark == "live":
        await _remember_rows("crypto", value["rows"], {"provider": value["provider"]})
    return value["rows"], mark, value["provider"]


async def history(sym: dict[str, Any], days: int) -> tuple[list[dict[str, Any]], str, str]:
    """日线历史。返回 (点列表, 缓存标记, 数据源名)。"""
    if sym.get("secid"):
        ttl = int(section("finance", "eastmoney", "cache_s", "kline", default=3600) or 3600)
        pts, mark = await fetch_cached(f"em.kline:{sym['secid']}:{days}", lambda: mk.em_kline(sym["secid"], days),
                                       ttl=ttl, stale_ttl=STALE_S)
        return pts, mark, "东方财富"
    errors: list[str] = []

    async def fetch() -> dict[str, Any]:
        for name, fn in mk.CRYPTO_HISTORY_PROVIDERS:
            try:
                return {"provider": name, "points": await fn(sym, days)}
            except Exception as e:  # noqa: BLE001
                errors.append(f"{name}: {e}"[:120])
        raise RuntimeError("历史数据源都不可用：" + "；".join(errors))

    value, mark = await fetch_cached(f"crypto.hist:{sym['id']}:{days}", fetch, ttl=3600, stale_ttl=STALE_S)
    return value["points"], mark, value["provider"]


def _iso_min(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="minutes") if dt else None


def _round(x: float | None, nd: int = 2) -> float | None:
    return round(x, nd) if x is not None else None


# ---------------------------------------------------------------- get_quotes
class QuotesArgs(BaseModel):
    names: list[str] | None = Field(None, description="品种名或别名，如 [\"上证\", \"黄金\", \"比特币\"]；不填则查用户的自选列表")
    with_trend: bool = Field(False, description="是否附带最近 5 个交易日收盘价（会多用一些接口额度，早报时可开启）")


@tool(
    "get_quotes",
    "查询行情最新价和涨跌幅：A股指数（上证指数、深证成指、创业板指、沪深300）、黄金（上海金Au99.99、COMEX黄金）、"
    "原油（WTI、布伦特）、加密货币（比特币、以太坊）。不填 names 时查用户的自选列表。"
    "数值直接来自数据源，回答时照抄并注明 as_of 时间和交易状态。",
    QuotesArgs,
    timeout_s=45,  # 最坏情况：东方财富 2 次 × 6 秒；加密货币三家各 6 秒，两类同时取
)
async def get_quotes(uid: str, args: QuotesArgs) -> ToolResult:
    now = now_cn()
    names = args.names or await prefs.get_pref(uid, "finance_watchlist") or default_watchlist()
    resolved: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for n in names:
        s = resolve(n)
        if s is None:
            failed.append({"name": n, "reason": f"无法识别的品种。可查询：{symbol_names()}"})
        elif s not in resolved:
            resolved.append(s)
    if not resolved:
        return ToolResult(ok=False, error=failed[0]["reason"] if failed else "没有要查询的品种", data={"failed": failed})

    rows: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    sources: set[str] = set()

    em_syms = [s for s in resolved if s.get("secid")]
    cr_syms = [s for s in resolved if s.get("crypto")]

    async def run_em() -> None:
        if not em_syms:
            return
        try:
            data, mark = await _em_quotes([s["secid"] for s in em_syms], now)
            via = sorted({r["src"] for r in data.values() if r.get("src")})
            label = "、".join(via) if via else "东方财富"
            sources.add(label + ("（缓存）" if mark == "stale" else ""))
            if via and mark != "stale":
                notes.append("东方财富暂时连不上，已改用" + label)
            if mark == "stale":
                notes.append("东方财富暂时不可用，A股、黄金、原油为最近一次成功获取的缓存数据")
            for s in em_syms:
                r = data.get(s["secid"])
                if not r or r.get("price") is None:
                    failed.append({"name": s["name"], "reason": "数据源没有返回该品种（可能停牌或接口调整）"})
                    continue
                as_of = mk.ts_to_cn(r.get("ts"))
                change = r["change"] if r.get("change") is not None else (
                    r["price"] - r["prev_close"] if r.get("prev_close") is not None else None)
                pct = r["pct"] if r.get("pct") is not None else (
                    change / r["prev_close"] * 100 if change is not None and r.get("prev_close") else None)
                rows[s["id"]] = {
                    "name": s["name"], "price": r["price"], "change": _round(change), "pct": _round(pct),
                    "prev_close": r.get("prev_close"), "unit": s["unit"], "pct_basis": "较昨收",
                    "status": market_status(s["market"], as_of, now), "as_of": _iso_min(as_of),
                }
        except QuotaExceeded as e:
            failed.extend({"name": s["name"], "reason": str(e)} for s in em_syms)
        except Exception as e:  # noqa: BLE001
            failed.extend({"name": s["name"], "reason": f"东方财富暂时不可用：{e}"[:160]} for s in em_syms)

    async def run_crypto() -> None:
        if not cr_syms:
            return
        try:
            data, mark, provider = await _crypto_quotes(cr_syms)
            sources.add(provider + ("（缓存）" if mark == "stale" else ""))
            if mark == "stale":
                notes.append("加密货币数据源暂时不可用，为最近一次成功获取的缓存数据")
            for s in cr_syms:
                r = data.get(s["id"])
                if not r:
                    failed.append({"name": s["name"], "reason": f"{provider} 没有返回该品种"})
                    continue
                as_of = mk.ts_to_cn(r.get("ts"))
                row = {"name": s["name"], "price": _round(r["price"], 2), "pct": _round(r.get("pct")), "unit": s["unit"],
                       "pct_basis": "24 小时涨跌", "status": market_status("CRYPTO", as_of, now), "as_of": _iso_min(as_of)}
                if r.get("price_cny") is not None:
                    row["price_cny"] = _round(r["price_cny"], 0)
                rows[s["id"]] = row
        except Exception as e:  # noqa: BLE001
            failed.extend({"name": s["name"], "reason": f"加密货币数据源暂时不可用：{e}"[:200]} for s in cr_syms)

    # 两类数据源同时取，总用时取决于慢的那个，而不是两个相加
    await asyncio.gather(run_em(), run_crypto())

    if args.with_trend and rows:
        async def trend(s: dict[str, Any]) -> None:
            try:
                pts, _, _ = await history(s, 5)
                rows[s["id"]]["trend5"] = [p["close"] for p in pts[-5:]]
            except Exception:  # noqa: BLE001 - 走势是附加信息，失败不影响主结果
                rows[s["id"]]["trend5"] = None

        await asyncio.gather(*(trend(s) for s in resolved if s["id"] in rows))

    quotes = [rows[s["id"]] for s in resolved if s["id"] in rows]
    if not quotes:
        return ToolResult(ok=False, error="所有品种都没有取到数据：" + "；".join(f["reason"] for f in failed)[:300],
                          data={"failed": failed})
    stamps = [q["as_of"] for q in quotes if q.get("as_of")]
    data_out: dict[str, Any] = {"quotes": quotes}
    if failed:
        data_out["failed"] = failed
    if notes:
        data_out["note"] = "；".join(notes)
    return ToolResult(ok=True, data=data_out, source="、".join(sorted(sources)),
                      as_of=max(stamps) if stamps else now.isoformat(timespec="minutes"))


# ---------------------------------------------------------------- get_history
class HistoryArgs(BaseModel):
    name: str = Field(description="品种名或别名，如“上证指数”“比特币”")
    days: int = Field(30, ge=5, le=365, description="最近多少个交易日（加密货币为自然日）")


def summarize(points: list[dict[str, Any]]) -> dict[str, Any]:
    first, last = points[0], points[-1]
    hi = max(points, key=lambda p: p["close"])
    lo = min(points, key=lambda p: p["close"])
    change = last["close"] - first["close"]
    return {
        "start_date": first["date"], "start": first["close"],
        "end_date": last["date"], "end": last["close"],
        "change": round(change, 4 if abs(last["close"]) < 10 else 2),
        "change_pct": round(change / first["close"] * 100, 2) if first["close"] else None,
        "high": hi["close"], "high_date": hi["date"],
        "low": lo["close"], "low_date": lo["date"],
        "count": len(points),
        "basis": "按收盘价计算",
    }


def downsample(points: list[dict[str, Any]], limit: int = MAX_POINTS) -> list[dict[str, Any]]:
    if len(points) <= limit:
        return points
    step = (len(points) - 1) / (limit - 1)
    picked = [points[round(i * step)] for i in range(limit)]
    picked[-1] = points[-1]
    return picked


@tool(
    "get_history",
    "查询某个品种最近 N 天的日线收盘价，并给出区间统计（起止价、涨跌额、涨跌幅、最高、最低）。"
    "用户问“最近一个月走势”“这周涨了多少”时调用；区间涨跌请直接引用 summary，不要自己计算。",
    HistoryArgs,
)
async def get_history(uid: str, args: HistoryArgs) -> ToolResult:
    s = resolve(args.name)
    if s is None:
        return ToolResult(ok=False, error=f"无法识别的品种“{args.name}”。可查询：{symbol_names()}")
    try:
        points, mark, provider = await history(s, args.days)
    except QuotaExceeded as e:
        return ToolResult(ok=False, error=str(e))
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, error=f"历史数据暂时不可用：{e}"[:200])
    points = sorted(points, key=lambda p: p["date"])[-args.days:]
    shown = downsample([{"date": p["date"], "close": p["close"]} for p in points])
    data: dict[str, Any] = {"name": s["name"], "unit": s["unit"], "summary": summarize(points), "points": shown}
    if len(shown) < len(points):
        data["note"] = f"共 {len(points)} 个点，points 已均匀抽取 {len(shown)} 个；summary 按全部数据计算"
    if mark == "stale":
        data["note"] = (data.get("note", "") + "；数据源暂时不可用，为缓存数据").lstrip("；")
    return ToolResult(ok=True, data=data, source=provider + ("（缓存）" if mark == "stale" else ""),
                      as_of=points[-1]["date"])
