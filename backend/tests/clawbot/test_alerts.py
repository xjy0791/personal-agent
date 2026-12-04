"""要闻即时推送：打分、挑选、静音时段、每日上限。"""

from __future__ import annotations

from datetime import datetime

from app.clawbot import alerts
from app.providers import feeds
from app.utils import TZ_CN

AI_P = feeds.compile_keywords(["AI", "大模型"])
IMP_P = feeds.compile_keywords(alerts.IMPORTANT_WORDS)


def _score(item, age=0.5, weight=0.8, interest=()):
    return alerts.score_item(
        item, age_h=age, source_weight=weight, ai_patterns=AI_P, important_patterns=IMP_P,
        interest_patterns=feeds.compile_keywords(list(interest)),
    )


def test_ai_and_fresh_scores_higher():
    a = {"title": "OpenAI 发布新的大模型 AI", "summary": ""}
    b = {"title": "某公司举办年会", "summary": ""}
    assert _score(a)["total"] > _score(b)["total"]
    assert _score(b)["ai"] == 0


def test_more_sources_raise_attention():
    base = {"title": "AI 新进展", "summary": ""}
    many = {**base, "also_in": ["A", "B", "C"]}
    assert _score(many)["attention"] > _score(base)["attention"]


def test_freshness_steps():
    assert alerts.freshness(0.5) == 20
    assert alerts.freshness(2) == 15
    assert alerts.freshness(5) == 8
    assert alerts.freshness(9) == 0


def test_quiet_hours():
    at = lambda h, m: datetime(2026, 12, 4, h, m, tzinfo=TZ_CN)  # noqa: E731
    assert alerts.in_quiet_hours(at(23, 45))
    assert alerts.in_quiet_hours(at(3, 0))
    assert not alerts.in_quiet_hours(at(7, 0))
    assert not alerts.in_quiet_hours(at(12, 0))


def _cand(i, total, ai=20):
    return {"id": f"id{i}", "score": {"total": total, "ai": ai}}


def test_pick_filters_score_sent_and_non_ai():
    cands = [_cand(1, 80), _cand(2, 70), _cand(3, 50), _cand(4, 90, ai=0), _cand(5, 85), _cand(6, 75)]
    got = alerts.pick(cands, min_score=60, sent_ids={"id2"}, room=10)
    assert [c["id"] for c in got] == ["id1", "id5", "id6"]  # 每次最多 3 条
    assert alerts.pick(cands, min_score=60, sent_ids=set(), room=1)[0]["id"] == "id1"
    assert alerts.pick(cands, min_score=60, sent_ids=set(), room=0) == []


# ---------------------------------------------------------------- 播报新闻：不重复、按重要性、网址单独一行
def _full(i, total):
    return {"id": f"n{i}", "title": f"标题{i}", "source": "源", "url": f"https://x.test/{i}", "_age": 1.0,
            "score": {"total": total, "ai": 20}}


async def test_brief_news_never_repeats_and_is_sorted():
    from app.clawbot import store

    cands = [_full(1, 90), _full(2, 80), _full(3, 70)]

    async def get(uid, now, max_age_h=0):
        return cands

    first = await alerts.brief_news("tester", count=2, mark_seen=True, get_candidates=get)
    assert first.index("标题1") < first.index("标题2") and "标题3" not in first
    assert "\nhttps://x.test/1" in first  # 网址单独一行
    second = await alerts.brief_news("tester", count=2, mark_seen=True, get_candidates=get)
    assert "标题1" not in second and "标题2" not in second and "标题3" in second
    third = await alerts.brief_news("tester", count=2, mark_seen=True, get_candidates=get)
    assert "没有新的重要新闻" in third
    await store.del_state(f"{alerts.BRIEF_SEEN_KEY}:tester")


async def test_brief_preview_does_not_mark_seen():
    from app.clawbot import store

    async def get(uid, now, max_age_h=0):
        return [_full(1, 90)]

    a = await alerts.brief_news("tester2", count=2, mark_seen=False, get_candidates=get)
    b = await alerts.brief_news("tester2", count=2, mark_seen=False, get_candidates=get)
    assert a == b and "标题1" in a
    await store.del_state(f"{alerts.BRIEF_SEEN_KEY}:tester2")


async def test_old_default_times_become_whole_hours():
    from app.clawbot import briefing
    from app.memory import prefs

    old = [f"{h:02d}:30" for h in range(7, 24)]
    await prefs.set_pref("tester3", "brief_times", old)
    times = await briefing.load_times("tester3")
    assert times[0] == (7, 0) and times[-1] == (23, 0) and len(times) == 17
    await prefs.set_pref("tester3", "brief_times", ["09:15"])
    assert await briefing.load_times("tester3") == [(9, 15)]
