"""要闻即时推送：新闻一出现就打分，分数够高的马上推到微信，不等整点播报。

总分 100 = AI 相关（30）+ 重要性（25）+ 关注度（25）+ 时效（20）。
重要性看来源可信度和“发布 / 融资 / 监管”这类标题词；关注度看多少个源同时报道、社区热度、是否命中你的关注主题。
不调用大模型，不花钱。每天有条数上限，夜里不推（07:00–23:30）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from app import delivery, users
from app.clawbot import store
from app.memory import prefs
from app.providers import feeds
from app.tools import news
from app.utils import TZ_CN, now_cn

log = logging.getLogger("app.clawbot.alerts")

BUILD_TIMEOUT_S = 120.0
TICK_S = 600.0  # 每 10 分钟看一次
FETCH_TTL_S = 540  # 比轮询间隔略短，保证每次都能看到新条目
MAX_AGE_H = 6.0  # 超过 6 小时的不算“要闻”
PER_PUSH = 3  # 一次最多推 3 条，合成一条消息
QUIET_FROM, QUIET_TO = (23, 30), (7, 0)
DEFAULT_MIN_SCORE = 60
DEFAULT_DAILY_MAX = 8
STATE_KEY = "alert_state"
KEEP_IDS = 400

IMPORTANT_WORDS = [
    "发布", "推出", "上线", "开源", "融资", "收购", "并购", "监管", "禁令", "突破", "首个", "重磅", "宣布", "财报",
    "launch", "release", "unveil", "announce", "open-source", "raises", "acquire", "ban", "breakthrough", "regulat",
]


def in_quiet_hours(now: datetime) -> bool:
    t = now.astimezone(TZ_CN)
    hm = (t.hour, t.minute)
    return hm >= QUIET_FROM or hm < QUIET_TO


def freshness(age_h: float | None) -> int:
    if age_h is None:
        return 5
    if age_h <= 1:
        return 20
    if age_h <= 3:
        return 15
    if age_h <= 6:
        return 8
    return 0


def score_item(
    item: dict[str, Any],
    *,
    age_h: float | None,
    source_weight: float,
    ai_patterns: list[Any],
    important_patterns: list[Any],
    interest_patterns: list[Any],
) -> dict[str, Any]:
    """给一条新闻打分，返回各项分和总分。"""
    text = f"{item['title']} {item.get('summary', '')}"
    ai_hits = feeds.keyword_hits(text, ai_patterns)
    ai = 0 if ai_hits == 0 else 20 if ai_hits == 1 else 30
    importance = min(25, round(source_weight * 12) + 6 * feeds.keyword_hits(item["title"], important_patterns))
    popularity = min(1.0, (item.get("popularity") or 0) / 200)
    attention = min(25, 8 * len(item.get("also_in") or []) + round(10 * popularity)
                    + 5 * feeds.keyword_hits(text, interest_patterns))
    fresh = freshness(age_h)
    return {"ai": ai, "importance": importance, "attention": attention, "freshness": fresh,
            "total": ai + importance + attention + fresh}


async def candidates(uid: str, now: datetime, *, max_age_h: float = MAX_AGE_H) -> list[dict[str, Any]]:
    """现在所有够新的新闻，已去重、已打分，分高的在前。"""
    conf = news.news_conf()
    off = set(await prefs.get_pref(uid, "news_sources_off", []) or [])
    sources = [s for s in news.enabled_sources() if s["id"] not in off]
    if not sources:
        return []
    items, _, _ = await news.fetch_all(sources, ttl=FETCH_TTL_S)
    by_id = {s["id"]: s for s in sources}
    weights = {sid: float(s.get("weight", 0.5)) for sid, s in by_id.items()}
    ai_p = feeds.compile_keywords(conf.get("ai_keywords") or [])
    block_p = feeds.compile_keywords(await prefs.get_pref(uid, "news_block", []) or [])
    interest_p = feeds.compile_keywords(await prefs.get_pref(uid, "news_topics", []) or [])
    important_p = feeds.compile_keywords(IMPORTANT_WORDS)

    pool = []
    for it in items:
        age = news._age_hours(it, now)  # noqa: SLF001 - 同一个包内复用
        if age is not None and age > max_age_h:
            continue
        if block_p and feeds.keyword_hits(f"{it['title']} {it.get('summary', '')}", block_p):
            continue
        it["_age"] = age
        pool.append(it)
    out = []
    for it in news.dedupe(pool, weights):
        s = score_item(it, age_h=it["_age"], source_weight=weights.get(it["source_id"], 0.5),
                       ai_patterns=ai_p, important_patterns=important_p, interest_patterns=interest_p)
        out.append({**it, "score": s})
    out.sort(key=lambda x: (x["score"]["total"], -(x["_age"] if x["_age"] is not None else 99)), reverse=True)
    return out


def pick(
    cands: list[dict[str, Any]], *, min_score: int, sent_ids: set[str], room: int
) -> list[dict[str, Any]]:
    """从候选里挑出这次要推的：分数够、没推过、不超过剩余名额，且必须与 AI 相关。"""
    chosen = [c for c in cands
              if c["score"]["total"] >= min_score and c["score"]["ai"] > 0 and c["id"] not in sent_ids]
    return chosen[: max(0, min(room, PER_PUSH))]


def render(items: list[dict[str, Any]], now: datetime) -> str:
    lines = ["🔔 AI 要闻"]
    for it in items:
        age = it.get("_age")
        when = "刚刚" if age is None or age < 0.1 else f"{int(age * 60)} 分钟前" if age < 1 else f"{age:.0f} 小时前"
        extra = f"，另有 {len(it['also_in'])} 个源报道" if it.get("also_in") else ""
        lines.append(f"\n【{it['score']['total']} 分】{it['title']}\n{it['source']} · {when}{extra}\n{delivery.clean_url(it['url'])}")
    return "\n".join(lines)


BRIEF_MAX_AGE_H = 24.0
BRIEF_SEEN_KEY = "brief_seen"


def pick_unseen(cands: list[dict[str, Any]], *, seen: set[str], count: int) -> list[dict[str, Any]]:
    """播报用：分数最高的前 count 条，跳过已经播过的（所以每小时的新闻不会重复）。"""
    return [c for c in cands if c["id"] not in seen][: max(1, count)]


def render_brief_news(items: list[dict[str, Any]]) -> str:
    """播报里的新闻段：按重要性从高到低，网址单独占一行，微信里可以直接点开。"""
    if not items:
        return "**新闻**\n这一小时没有新的重要新闻。"
    lines = ["**新闻**（按重要性从高到低）"]
    for no, it in enumerate(items, 1):
        age = it.get("_age")
        when = "刚刚" if age is None or age < 0.1 else f"{int(age * 60)} 分钟前" if age < 1 else f"{age:.0f} 小时前"
        lines.append(f"{no}. {it['title']}\n{it['source']} · {when}\n{delivery.clean_url(it['url'])}")
    return "\n".join(lines)


async def brief_news(uid: str, *, now: datetime | None = None, count: int = 8, mark_seen: bool = False,
                     get_candidates: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None) -> str:
    """播报用的新闻段。mark_seen=True 时把这些新闻记为已播，下一次不再出现（预览不记）。"""
    now = now or now_cn()
    key = BRIEF_SEEN_KEY if uid == users.admin_id() else f"{BRIEF_SEEN_KEY}:{uid}"
    state = await store.get_state(key) or {}
    alert_key = STATE_KEY if uid == users.admin_id() else f"{STATE_KEY}:{uid}"
    alert_state = await store.get_state(alert_key) or {}
    seen = set(state.get("ids", [])) | set(alert_state.get("ids", []))  # 即时推送过的也不再播
    cands = await (get_candidates or candidates)(uid, now, max_age_h=BRIEF_MAX_AGE_H)
    chosen = pick_unseen(cands, seen=seen, count=count)
    if mark_seen and chosen:
        ids = [*state.get("ids", []), *(c["id"] for c in chosen)][-KEEP_IDS:]
        await store.set_state(key, {"ids": ids})
    return render_brief_news(chosen)


async def run_once(
    uid: str,
    *,
    now: datetime | None = None,
    get_candidates: Callable[[str, datetime], Awaitable[list[dict[str, Any]]]] | None = None,
) -> int:
    """跑一轮：该推就写入发件箱。返回推了几条。"""
    now = now or now_cn()
    if await prefs.get_pref(uid, "alert_enabled", "开") == "关" or in_quiet_hours(now):
        return 0
    key = STATE_KEY if uid == users.admin_id() else f"{STATE_KEY}:{uid}"
    state = await store.get_state(key) or {}
    today = now.astimezone(TZ_CN).strftime("%Y-%m-%d")
    count = state.get("count", 0) if state.get("day") == today else 0
    limit = int(await prefs.get_pref(uid, "alert_daily_max", DEFAULT_DAILY_MAX))
    if count >= limit:
        return 0
    min_score = int(await prefs.get_pref(uid, "alert_min_score", DEFAULT_MIN_SCORE))
    cands = await (get_candidates or candidates)(uid, now)
    chosen = pick(cands, min_score=min_score, sent_ids=set(state.get("ids", [])), room=limit - count)
    if not chosen:
        return 0
    ids = [*state.get("ids", []), *(c["id"] for c in chosen)][-KEEP_IDS:]
    await store.set_state(key, {"day": today, "count": count + len(chosen), "ids": ids})  # 先记账，防重发
    await delivery.send_to_id(uid, render(chosen, now))
    return len(chosen)


async def alert_loop(stop: asyncio.Event, *, tick: float = TICK_S) -> None:
    log.info("要闻即时推送已启动（每 %d 分钟检查一次，每个用户按自己的设置）", int(tick // 60))
    while not stop.is_set():
        try:
            people = await users.active_users()
        except Exception:  # noqa: BLE001
            log.exception("读取用户名单失败")
            people = []
        for person in people:
            try:
                n = await run_once(person["user_id"])
                if n:
                    log.info("要闻推送 %s：%d 条", person["user_id"], n)
            except Exception:  # noqa: BLE001 - 一个用户出错不影响其他人
                log.exception("要闻推送失败：%s", person["user_id"])
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=tick)
