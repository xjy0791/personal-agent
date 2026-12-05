from app.clawbot import alerts
from app.providers import feeds


def _pats(words):
    return feeds.compile_keywords(words)


def test_classify_four_topics():
    ai_p = _pats(["AI", "OpenAI"])
    topic_p = {"金融": _pats(["美联储", "stocks"]), "时政": _pats(["总统", "ceasefire"]), "科技": _pats(["芯片"])}

    def kinds(title, source_topic=None):
        return alerts.classify({"title": title}, source_topic, ai_p, topic_p)

    assert kinds("OpenAI 发布新模型") == ["AI"]
    assert kinds("美联储宣布降息") == ["金融"]
    assert kinds("总统宣布停火 ceasefire") == ["时政"]
    assert kinds("某手机发布", "科技") == ["科技"]  # 来源自带话题
    assert kinds("明星婚礼现场曝光") == []  # 四类之外的不推


def test_render_brief_shows_topic_tag_and_count():
    items = [{"title": f"标题{i}", "source": "源", "url": f"https://a.com/{i}", "_age": 0.5, "topics": ["AI"]}
             for i in range(15)]
    text = alerts.render_brief_news(items)
    assert text.count("https://a.com/") == 15
    assert "1. 【AI】标题0" in text


def test_pick_unseen_gives_fifteen_not_seen_before():
    cands = [{"id": str(i), "score": {"total": 100 - i}, "topics": ["AI"]} for i in range(40)]
    got = alerts.pick_unseen(cands, seen={"0", "1", "2"}, count=15)
    assert len(got) == 15 and got[0]["id"] == "3"


def test_pick_keeps_room_for_finance_and_politics():
    cands = [{"id": f"a{i}", "score": {"total": 90 - i}, "topics": ["AI"]} for i in range(30)]
    cands += [{"id": f"f{i}", "score": {"total": 40 - i}, "topics": ["金融"]} for i in range(5)]
    cands += [{"id": f"p{i}", "score": {"total": 35 - i}, "topics": ["时政"]} for i in range(5)]
    got = alerts.pick_unseen(cands, seen=set(), count=15)
    kinds = [c["topics"][0] for c in got]
    assert len(got) == 15 and kinds.count("金融") == 3 and kinds.count("时政") == 3
    assert [c["score"]["total"] for c in got] == sorted((c["score"]["total"] for c in got), reverse=True)


def test_alert_pick_accepts_non_ai_topics_and_render_tags():
    cands = [
        {"id": "f1", "title": "美联储降息", "source": "源", "url": "https://a.com/1", "_age": 0.2, "topics": ["金融"],
         "score": {"total": 75, "ai": 24}},
        {"id": "x1", "title": "无关", "source": "源", "url": "https://a.com/2", "_age": 0.2,
         "score": {"total": 80, "ai": 0}},
    ]
    got = alerts.pick(cands, min_score=60, sent_ids=set(), room=5)
    assert [c["id"] for c in got] == ["f1"]
    text = alerts.render(got, None)
    assert text.startswith("🔔 要闻") and "【金融】【75 分】美联储降息" in text


async def test_run_once_skips_news_already_in_hourly_brief(monkeypatch):
    from app.clawbot import store

    await store.set_state("brief_seen", {"ids": ["f1"]})
    sent = []

    async def fake_send(uid, text):
        sent.append(text)
        return 1, False

    monkeypatch.setattr(alerts.delivery, "send_to_id", fake_send)

    async def cands(uid, now):
        return [{"id": "f1", "title": "t", "source": "s", "url": "https://a.com/1", "_age": 0.1,
                 "topics": ["金融"], "score": {"total": 90, "ai": 24}}]

    from datetime import datetime

    from app.utils import TZ_CN

    n = await alerts.run_once(alerts.users.admin_id(), now=datetime(2026, 12, 5, 12, 0, tzinfo=TZ_CN), get_candidates=cands)
    assert n == 0 and sent == []
