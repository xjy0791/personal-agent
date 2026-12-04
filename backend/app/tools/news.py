"""05 AI 新闻工具：抓取公开 RSS / 接口 → 规范化 → 去重 → 按 AI 关键词和个人兴趣筛选排序。

见 docs/specs/05-news.md、14-free-sources-and-quotas.md。
本地不调用大模型：返回原文标题和摘录，由 AWS Quick 翻译、概括成早报。
每个源最多每小时抓一次（缓存），并受 config/quotas.yaml 的额度限制。
"""

from __future__ import annotations

import asyncio
import math
import re
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import Any

from pydantic import BaseModel, Field

from app.cache import cache_get, cache_set, fetch_cached
from app.http import get_json, request
from app.memory import prefs
from app.providers import feeds
from app.sources import section
from app.tools.registry import ToolResult, tool
from app.utils import TZ_CN, now_cn

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 PersonalAgent/0.1",
      "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}
LIST_SUMMARY_CHARS = 160
DETAIL_SUMMARY_CHARS = 1500
TITLE_SIMILARITY = 0.8
FAIL_BACKOFF_S = 600  # 失败的源 10 分钟内不再请求，节省额度
HN_ITEM_URL = "https://hacker-news.firebaseio.com/v0/item/{id}.json"
NOTE_FOR_MODEL = (
    "title/summary 为原文摘录，英文源为英文。请用中文为每条写一句话要点（不超过 60 字），"
    "只依据给出的内容，不要补充原文没有的信息；引用时附 url。"
)


def news_conf() -> dict[str, Any]:
    return section("news", default={}) or {}


def enabled_sources() -> list[dict[str, Any]]:
    return [s for s in news_conf().get("sources") or [] if s.get("enabled", True)]


# ---------------------------------------------------------------- 抓取单个源
async def _fetch_hn(src: dict[str, Any]) -> list[dict[str, Any]]:
    quota = src.get("quota", "hackernews")
    ids = await get_json(src["url"], quota=quota, retries=1)
    top = [i for i in (ids or [])[: int(src.get("top_n", 30))] if isinstance(i, int)]
    template = src.get("item_url") or HN_ITEM_URL
    patterns = feeds.compile_keywords(src.get("keywords") or [])
    sem = asyncio.Semaphore(8)

    async def one(item_id: int) -> dict[str, Any] | None:
        async def fetch() -> dict[str, Any]:
            async with sem:
                return await get_json(template.replace("{id}", str(item_id)), quota=quota, retries=0)

        try:
            raw, _ = await fetch_cached(f"hn.item:{item_id}", fetch, ttl=6 * 3600)
        except Exception:  # noqa: BLE001 - 单条失败（含额度用尽）跳过
            return None
        return feeds.hn_item_to_news(raw)

    items = [i for i in await asyncio.gather(*(one(i) for i in top)) if i]
    if patterns:
        items = [i for i in items if feeds.keyword_hits(i["title"], patterns)]
    return items


async def fetch_source(src: dict[str, Any]) -> list[dict[str, Any]]:
    kind = src.get("type", "rss")
    quota = src.get("quota", "rss")
    if kind == "rss":
        resp = await request("GET", src["url"], headers=UA, quota=quota, retries=1)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        items = feeds.parse_feed(resp.content)
    elif kind == "json":
        items = feeds.parse_hf_papers(await get_json(src["url"], quota=quota, retries=1))
    elif kind == "hn":
        items = await _fetch_hn(src)
    else:
        raise ValueError(f"不支持的源类型：{kind}")
    if src.get("max_items"):
        items = items[: int(src["max_items"])]
    if not items and kind != "hn":
        raise ValueError("没有解析到任何条目（可能返回了网页或验证页）")
    for it in items:
        it["source_id"] = src["id"]
        it["source"] = src["name"]
        it["lang"] = src.get("lang", "zh")
    return items


async def fetch_all(
    sources: list[dict[str, Any]], *, ttl: int | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[str]]:
    """并发抓取所有源（各自缓存 1 小时，失败时用 1 天内的旧数据；失败的源 10 分钟内不重试）。

    ttl 可以缩短缓存时间（要闻推送用 10 分钟，保证及时）。返回 (条目, 失败源, 用了旧数据的源)。
    """
    ttl = int(ttl if ttl is not None else news_conf().get("cache_s", 3600))

    async def one(src: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
        key = f"news.src:{src['id']}"
        recent_error = await cache_get(f"news.fail:{src['id']}")
        if recent_error is not None:
            old = await cache_get("stale:" + key)
            if old is not None:
                return old, "stale"
            raise RuntimeError(f"{recent_error}（10 分钟内不再重试）")
        try:
            return await fetch_cached(key, lambda: fetch_source(src), ttl=ttl, stale_ttl=86400)
        except Exception as e:
            await cache_set(f"news.fail:{src['id']}", str(e)[:120] or type(e).__name__, FAIL_BACKOFF_S)
            raise

    results = await asyncio.gather(*(one(s) for s in sources), return_exceptions=True)
    items: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    stale: list[str] = []
    for src, res in zip(sources, results, strict=True):
        if isinstance(res, BaseException):
            failed.append({"source": src["name"], "reason": str(res)[:120] or type(res).__name__})
            continue
        value, mark = res
        if mark == "stale":
            stale.append(src["name"])
        items.extend(value)
    return items, failed, stale


# ---------------------------------------------------------------- 筛选与排序
def _age_hours(item: dict[str, Any], now: datetime) -> float | None:
    if not item.get("published"):
        return None
    try:
        return (now - datetime.fromisoformat(item["published"])).total_seconds() / 3600
    except ValueError:
        return None


def dedupe(items: list[dict[str, Any]], weights: dict[str, float]) -> list[dict[str, Any]]:
    """按 URL 去重，再把标题高度相似的合并为一条（保留权重高的源，其余记入 also_in）。"""
    by_id: dict[str, dict[str, Any]] = {}
    for it in items:
        cur = by_id.get(it["id"])
        if cur is None or weights.get(it["source_id"], 0) > weights.get(cur["source_id"], 0):
            by_id[it["id"]] = it
    ordered = sorted(by_id.values(), key=lambda i: -weights.get(i["source_id"], 0))
    kept: list[dict[str, Any]] = []
    keys: list[str] = []
    for it in ordered:
        key = feeds.title_key(it["title"])
        dup = None
        for k, other in zip(keys, kept, strict=True):
            if not key or not k:
                continue
            matcher = SequenceMatcher(None, key, k)
            if matcher.real_quick_ratio() >= TITLE_SIMILARITY and matcher.ratio() >= TITLE_SIMILARITY:
                dup = other
                break
        if dup is not None:
            if it["source"] != dup["source"] and it["source"] not in dup.setdefault("also_in", []):
                dup["also_in"].append(it["source"])
            continue
        kept.append(it)
        keys.append(key)
    return kept


def rank(
    items: list[dict[str, Any]],
    *,
    now: datetime,
    hours: int,
    count: int,
    ai_patterns: list[re.Pattern[str]],
    topic_patterns: list[re.Pattern[str]],
    interest_patterns: list[re.Pattern[str]],
    block_patterns: list[re.Pattern[str]],
    sources: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    stats = {"fetched": len(items)}
    pool = []
    for it in items:
        src = sources.get(it["source_id"], {})
        text = f"{it['title']} {it.get('summary', '')}"
        age = _age_hours(it, now)
        if age is not None and age > hours:
            continue
        if not src.get("ai_only") and not src.get("general") and not feeds.keyword_hits(text, ai_patterns):
            continue
        if block_patterns and feeds.keyword_hits(text, block_patterns):
            continue
        if topic_patterns and not feeds.keyword_hits(text, topic_patterns):
            continue
        pool.append(it)
    stats["in_window_ai"] = len(pool)
    weights = {sid: float(s.get("weight", 0.5)) for sid, s in sources.items()}
    pool = dedupe(pool, weights)
    stats["after_dedupe"] = len(pool)

    def score(it: dict[str, Any]) -> float:
        text = f"{it['title']} {it.get('summary', '')}"
        age = _age_hours(it, now)
        recency = max(0.0, 1 - age / hours) if age is not None else 0.3
        popularity = min((it.get("popularity") or 0) / 200, 1.0)
        return (weights.get(it["source_id"], 0.5) * 2 + feeds.keyword_hits(text, interest_patterns) * 1.5
                + recency * 2 + popularity + 0.5 * len(it.get("also_in") or []))

    pool.sort(key=score, reverse=True)
    cap = max(2, math.ceil(count / 3))  # 单个源最多占三分之一，避免被综合科技源刷屏
    picked: list[dict[str, Any]] = []
    per_source: dict[str, int] = {}
    for it in pool:
        if per_source.get(it["source_id"], 0) >= cap:
            continue
        picked.append(it)
        per_source[it["source_id"]] = per_source.get(it["source_id"], 0) + 1
        if len(picked) >= count:
            break
    if len(picked) < count:  # 名额没用完时放宽单源上限
        for it in pool:
            if it not in picked:
                picked.append(it)
                if len(picked) >= count:
                    break
    return picked, stats


def _published_cn(item: dict[str, Any]) -> str | None:
    if not item.get("published"):
        return None
    try:
        return datetime.fromisoformat(item["published"]).astimezone(TZ_CN).isoformat(timespec="minutes")
    except ValueError:
        return None


def _tokens(text: str | None) -> list[str]:
    return [t for t in re.split(r"[\s,，、/|;；]+", text or "") if t]


# ---------------------------------------------------------------- get_ai_news
class NewsArgs(BaseModel):
    topic: str | None = Field(None, description="只看某个主题，如“芯片”“降息”，多个用空格分隔；不填按用户兴趣排序")
    count: int | None = Field(None, ge=1, le=20, description="条数，不填用用户设置（默认 8）")
    hours: int = Field(36, ge=6, le=96, description="只看最近多少小时内发布的")


@tool(
    "get_news",
    "获取最新新闻（AI、科技、财经、国际、社会等公开 RSS 源：量子位、36氪、IT之家、BBC、德国之声、CNBC、中新网等），"
    "已去重并按用户关注主题排序，每条带原文链接 url。用户问新闻、某个话题有什么新消息时调用。"
    "返回的是原文标题和摘录，需要你用中文概括，并把 url 附在每条后面。",
    NewsArgs,
)
async def get_news(uid: str, args: NewsArgs) -> ToolResult:
    now = datetime.now(UTC)
    conf = news_conf()
    sources = enabled_sources()
    if not sources:
        return ToolResult(ok=False, error="没有启用的新闻源，请检查 config/sources.yaml")
    off = set(await prefs.get_pref(uid, "news_sources_off", []) or [])
    sources = [s for s in sources if s["id"] not in off]
    if not sources:
        return ToolResult(ok=False, error="所有新闻源都被你关掉了，请在设置里至少打开一个")
    count = args.count or int(await prefs.get_pref(uid, "news_count", 8))
    items, failed, stale = await fetch_all(sources)
    if not items:
        return ToolResult(ok=False, error="所有新闻源都暂时不可用：" + "；".join(f"{f['source']}（{f['reason']}）" for f in failed)[:300])

    picked, stats = rank(
        items,
        now=now,
        hours=args.hours,
        count=count,
        ai_patterns=feeds.compile_keywords(conf.get("ai_keywords") or []),
        topic_patterns=feeds.compile_keywords(_tokens(args.topic)),
        interest_patterns=feeds.compile_keywords(await prefs.get_pref(uid, "news_topics", []) or []),
        block_patterns=feeds.compile_keywords(await prefs.get_pref(uid, "news_block", []) or []),
        sources={s["id"]: s for s in sources},
    )
    if not picked:
        what = f"关于“{args.topic}”的" if args.topic else ""
        return ToolResult(ok=False, error=f"最近 {args.hours} 小时没有找到{what}新闻。可以放宽时间范围。",
                          data={"stats": stats, "failed_sources": failed})

    stored = []
    listed = []
    for no, it in enumerate(picked, 1):
        full = {**it, "no": no, "published_cn": _published_cn(it)}
        stored.append(full)
        entry = {"no": no, "id": it["id"], "title": it["title"], "source": it["source"], "lang": it["lang"],
                 "published": full["published_cn"], "url": it["url"],
                 "summary": feeds.clean_text(it.get("summary"), LIST_SUMMARY_CHARS)}
        if it.get("also_in"):
            entry["also_in"] = it["also_in"]
        listed.append(entry)
    await cache_set(f"news.last:{uid}", stored, 3 * 86400)
    for full in stored:
        await cache_set(f"news.item:{full['id']}", full, 3 * 86400)

    data: dict[str, Any] = {"items": listed, "window_hours": args.hours, "note": NOTE_FOR_MODEL,
                            "stats": {**stats, "sources_ok": len(sources) - len(failed), "sources_total": len(sources)}}
    if args.topic:
        data["topic"] = args.topic
    if failed:
        data["failed_sources"] = failed
    if stale:
        data["stale_sources"] = stale
    return ToolResult(ok=True, data=data, source=f"公开 RSS / 接口（共 {len(sources)} 个源）",
                      as_of=now_cn().isoformat(timespec="minutes"))


@tool("get_ai_news", "旧名称，等同 get_news；请优先使用 get_news。", NewsArgs)
async def get_ai_news(uid: str, args: NewsArgs) -> ToolResult:
    return await get_news(uid, args)


# ---------------------------------------------------------------- get_news_detail
class NewsDetailArgs(BaseModel):
    id: str = Field(description="新闻 id，或最近一次新闻列表中的序号，如“3”")


@tool(
    "get_news_detail",
    "展开某条新闻：返回更长的原文摘录、发布时间和原文链接。用户说“展开第 3 条”“详细说说那条”时调用；"
    "需要先调用过 get_news。要读全文再用 read_article(url)。",
    NewsDetailArgs,
)
async def get_news_detail(uid: str, args: NewsDetailArgs) -> ToolResult:
    key = args.id.strip().lstrip("第").rstrip("条")
    item = None
    if key.isdigit():
        last = await cache_get(f"news.last:{uid}") or []
        idx = int(key) - 1
        if 0 <= idx < len(last):
            item = last[idx]
    if item is None:
        item = await cache_get(f"news.item:{key}")
    if item is None:
        return ToolResult(ok=False, error="找不到这条新闻：请先获取最新新闻列表，再按序号查看")
    data = {k: item.get(k) for k in ("no", "id", "title", "source", "lang", "url", "also_in", "discussion")
            if item.get(k) is not None}
    data["published"] = item.get("published_cn")
    data["summary"] = feeds.clean_text(item.get("summary"), DETAIL_SUMMARY_CHARS) or "（该源没有提供摘要，请打开原文链接）"
    data["note"] = "以上为原文摘录；如需全文请打开 url。"
    return ToolResult(ok=True, data=data, source=item.get("source"), as_of=item.get("published_cn"))
