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
