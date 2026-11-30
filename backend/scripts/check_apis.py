"""外部数据源连通性检查（M0 验收用）。

用法（在 backend/ 目录下）：python scripts/check_apis.py [--llm]

逐个测试 config/sources.yaml 中的免费数据源（天气、行情、新闻），每个只发 1 次请求，并计入额度。
默认不测大模型：在 AWS Quick 架构下“大脑”是 Quick，本项目不需要大模型 Key。
加 --llm 时额外测试 .env 中 LLM_PROVIDERS 配置的大模型（仅命令行对话模式需要）。
天气和行情任一必需源失败时退出码为 1。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

from app.config import BACKEND_DIR, settings  # noqa: E402
from app.db import close_db, init_db  # noqa: E402
from app.http import close_http, request  # noqa: E402
from app.quota import QuotaExceeded  # noqa: E402
from app.tools import system  # noqa: E402,F401  注册 api_usage 表

Row = tuple[str, str, bool, str]  # (分组, 名称, 是否成功, 说明)


def load_sources() -> dict:
    path = Path(settings.SOURCES_CONFIG)
    path = path if path.is_absolute() else BACKEND_DIR / path
    return yaml.safe_load(path.read_text(encoding="utf-8"))


async def probe(group: str, name: str, url: str, quota: str, params: dict | None = None,
                check=None, headers: dict | None = None) -> Row:
    start = time.perf_counter()
    try:
        resp = await request("GET", url, params=params, headers=headers, quota=quota, retries=1, backoff=(1.0,))
        ms = (time.perf_counter() - start) * 1000
        if resp.status_code != 200:
            return (group, name, False, f"HTTP {resp.status_code}，{ms:.0f}ms")
        detail = check(resp) if check else ""
        return (group, name, True, f"{ms:.0f}ms" + (f"，{detail}" if detail else ""))
    except QuotaExceeded as e:
        return (group, name, False, str(e))
    except Exception as e:  # noqa: BLE001
        return (group, name, False, f"{type(e).__name__}: {str(e)[:120]}")


def rss_count(resp) -> str:
    text = resp.text
    n = len(re.findall(r"<item[\s>]", text)) or len(re.findall(r"<entry[\s>]", text))
    if not n:
        raise ValueError("返回内容不是 RSS/Atom")
    return f"{n} 条"


async def main(with_llm: bool) -> int:
    await init_db()
    src = load_sources()
    om = src["weather"]["openmeteo"]
    em = src["finance"]["eastmoney"]
    syms = [s for s in src["finance"]["symbols"] if s.get("secid")]
    cg = src["finance"]["crypto"]["coingecko"]
    okx = src["finance"]["crypto"]["okx"]

    def em_check(resp) -> str:
        diff = (resp.json().get("data") or {}).get("diff") or []
        got = {f"{d['f13']}.{d['f12']}": d for d in diff}
        missing = [s["name"] for s in syms if s["secid"] not in got]
        if missing:
            raise ValueError("缺少品种：" + "、".join(missing))
        sh = got["1.000001"]
        return f"{len(got)} 个品种，上证 {sh['f2']}（{sh['f3']:+}%）"

    tasks = [
        probe("天气", "Open-Meteo 地理编码", om["geocoding"], om["quota"], {"name": "上海", "count": 1, "language": "zh"},
              lambda r: r.json()["results"][0]["name"]),
        probe("天气", "Open-Meteo 预报", om["forecast"], om["quota"],
              {"latitude": 31.23, "longitude": 121.47, "daily": "temperature_2m_max", "timezone": "Asia/Shanghai", "forecast_days": 4},
              lambda r: f"{len(r.json()['daily']['time'])} 天"),
        probe("天气", "Open-Meteo 空气质量", om["air_quality"], om["quota"],
              {"latitude": 31.23, "longitude": 121.47, "current": "pm2_5,pm10"},
              lambda r: f"PM2.5 {r.json()['current']['pm2_5']}"),
        probe("行情", "东方财富 实时行情", em["quotes"], em["quota"],
              {"fltt": 2, "fields": "f12,f13,f14,f2,f3,f18,f124", "secids": ",".join(s["secid"] for s in syms)}, em_check),
        probe("行情", "东方财富 日K线", em["kline"], em["quota"],
              {"secid": "1.000001", "fields1": "f1,f2,f3", "fields2": "f51,f53", "klt": 101, "fqt": 1, "end": "20500101", "lmt": 5},
              lambda r: f"{len(r.json()['data']['klines'])} 根"),
        probe("行情", "CoinGecko 比特币", cg["price"], cg["quota"],
              {"ids": "bitcoin", "vs_currencies": "usd", "include_24hr_change": "true"},
              lambda r: f"BTC ${r.json()['bitcoin']['usd']:,}"),
        probe("行情", "OKX 比特币（备用）", okx["ticker"], okx["quota"], {"instId": "BTC-USDT"},
              lambda r: f"BTC ${float(r.json()['data'][0]['last']):,.0f}"),
    ]
    for s in src["news"]["sources"]:
        if s["type"] == "rss":
            tasks.append(probe("新闻", s["name"], s["url"], s.get("quota", "rss"), check=rss_count,
                               headers={"User-Agent": "Mozilla/5.0 PersonalAgent"}))
        elif s["type"] in ("json", "hn"):
            tasks.append(probe("新闻", s["name"], s["url"], s.get("quota", "rss"), check=lambda r: f"{len(r.json())} 条"))

    try:
        rows: list[Row] = list(await asyncio.gather(*tasks))
        if with_llm:
            rows += await check_llm()
    finally:
        await close_http()
        close_db()

    for group in ("天气", "行情", "新闻", "大模型"):
        part = [r for r in rows if r[0] == group]
        if part:
            print(f"\n=== {group} ===")
            for _, name, ok, detail in part:
                print(f"  {'✔' if ok else '✘'} {name}：{detail}")
    print("\n=== 需要 Key 的可选服务 ===")
    for key, purpose in [("QWEATHER_KEY", "和风天气（中国 AQI、预警、生活指数）"), ("AMAP_KEY", "高德地图（旅游规划）"),
                         ("COINGECKO_DEMO_KEY", "CoinGecko Demo（更稳定的限速）")]:
        print(f"  {'●' if getattr(settings, key) else '○'} {key}：{'已配置' if getattr(settings, key) else '未配置'}，{purpose}")

    required_ok = all(ok for g, n, ok, _ in rows if g == "天气" or n.startswith("东方财富"))
    news_ok = sum(ok for g, _, ok, _ in rows if g == "新闻")
    print(f"\n结论：天气与行情{'正常' if required_ok else '有失败项'}；新闻源可用 {news_ok} 个。"
          "（境外源失败通常是网络原因，不影响中文源。）")
    return 0 if required_ok else 1


async def check_llm() -> list[Row]:
    from app.agent.llm import LLMRouter, OpenAIBackend

    rows: list[Row] = []
    providers = settings.llm_providers()
    if not providers:
        return [("大模型", "LLM_PROVIDERS", True, "未配置（使用 AWS Quick 时不需要）")]
    backend = OpenAIBackend(timeout_s=settings.LLM_TIMEOUT_S)
    for p in providers:
        router = LLMRouter(providers=[p], backend=backend, temperature=0)
        start = time.perf_counter()
        try:
            r = await router.complete([{"role": "user", "content": "只回复两个字：在线"}], purpose="check", uid="system")
            rows.append(("大模型", f"{p.name}（{p.model}）", True,
                         f"{(time.perf_counter() - start) * 1000:.0f}ms，回复“{r.content.strip()[:10]}”"))
        except Exception as e:  # noqa: BLE001
            rows.append(("大模型", f"{p.name}（{p.model}）", False, str(e)[:160]))
    return rows


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--llm", action="store_true", help="同时测试 LLM_PROVIDERS 中的大模型")
    sys.exit(asyncio.run(main(parser.parse_args().llm)))
