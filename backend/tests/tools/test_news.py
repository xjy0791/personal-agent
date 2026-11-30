"""05 AI 新闻：RSS/Atom/JSON 解析、日期、URL 规范化、关键词、去重合并、兴趣排序、屏蔽、主题、单源上限、失败源、详情、缓存。"""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from app import sources as app_sources
from app.memory import prefs
from app.providers import feeds
from app.tools.registry import call_tool
from tests.helpers import install_web

NOW = datetime.now(UTC)


def rss(items) -> bytes:
    """items: [(title, link, description, datetime)]"""
    body = "".join(
        f"<item><title><![CDATA[{t}]]></title><link>{link}</link>"
        f"<description><![CDATA[{d}]]></description><pubDate>{format_datetime(dt)}</pubDate></item>"
        for t, link, d, dt in items
    )
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'.encode()


ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>The Verge</title>
<entry><title type="html">OpenAI ships a new reasoning model</title>
<link rel="alternate" type="text/html" href="https://www.theverge.com/ai/1"/>
<updated>2026-11-26T09:54:40+00:00</updated>
<summary type="html">&lt;p&gt;The model is &lt;b&gt;faster&lt;/b&gt;.&lt;/p&gt;</summary></entry>
</feed>"""


# ---------------------------------------------------------------- 解析
def test_parse_rss_with_cdata_and_html():
    dt = datetime(2026, 11, 27, 14, 7, 33, tzinfo=UTC)
    items = feeds.parse_feed(rss([("全国首批！大模型", "https://www.qbitai.com/2026/11/1.html", "<p>正文 &amp; 图片</p>", dt)]))
    assert len(items) == 1
    it = items[0]
    assert it["title"] == "全国首批！大模型"
    assert it["summary"] == "正文 & 图片"
    assert it["published"] == "2026-11-27T14:07:33+00:00"
    assert len(it["id"]) == 12


def test_parse_atom():
    items = feeds.parse_feed(ATOM)
    assert items[0]["url"] == "https://www.theverge.com/ai/1"
    assert items[0]["summary"] == "The model is faster ."
    assert items[0]["published"] == "2026-11-26T09:54:40+00:00"


def test_parse_malformed_xml_falls_back_to_regex():
    broken = (b'<?xml version="1.0"?><rss><channel><item><title>AI & robots</title>'
              b"<link>https://36kr.com/p/1</link><pubDate>2026-11-27 18:02:32  +0800</pubDate></item></channel></rss>")
    items = feeds.parse_feed(broken)
    assert items[0]["title"] == "AI & robots"
    assert items[0]["published"] == "2026-11-27T10:02:32+00:00"  # 36氪的日期写法


@pytest.mark.parametrize(("text", "expected"), [
    ("Fri, 27 Nov 2026 17:32:22 GMT", "2026-11-27T17:32:22+00:00"),
    ("Sat, 28 Nov 2026 01:36:24 +0800", "2026-11-27T17:36:24+00:00"),
    ("2026-11-26T09:54:40+00:00", "2026-11-26T09:54:40+00:00"),
    ("2026-11-26T09:54:40Z", "2026-11-26T09:54:40+00:00"),
    ("2026-11-27 18:02:32  +0800", "2026-11-27T10:02:32+00:00"),
    ("2026-11-27 18:02", "2026-11-27T10:02:00+00:00"),  # 没有时区按北京时间
])
def test_parse_date(text, expected):
    assert feeds.parse_date(text).astimezone(UTC).isoformat() == expected


def test_parse_date_invalid():
    assert feeds.parse_date("昨天") is None
    assert feeds.parse_date(None) is None


def test_normalize_url():
    a = feeds.normalize_url("HTTPS://Example.com/a/b/?utm_source=x&id=3&spm=1#top")
    assert a == "https://example.com/a/b?id=3"
    assert feeds.item_id("https://example.com/a/b?id=3&utm_medium=rss") == feeds.item_id("https://example.com/a/b/?id=3")


def test_keywords_word_boundary():
    pats = feeds.compile_keywords(["AI", "大模型", "LLM"])
    assert feeds.keyword_hits("He said hello", pats) == 0
    assert feeds.keyword_hits("Fresh air", pats) == 0
    assert feeds.keyword_hits("New AI chip", pats) == 1
    assert feeds.keyword_hits("AI芯片与大模型", pats) == 2
    assert feeds.keyword_hits("llm agents", pats) == 1
    assert feeds.keyword_hits("LLMs are here", pats) == 1
    assert feeds.keyword_hits("OpenAI agents", feeds.compile_keywords(["Agent"])) == 1


def test_parse_hf_and_hn():
    hf = feeds.parse_hf_papers([{"paper": {"id": "2611.00001", "title": "BiSAT", "summary": "s", "upvotes": 42},
                                 "publishedAt": "2026-11-27T00:00:00.000Z"}])
    assert hf[0]["url"] == "https://huggingface.co/papers/2611.00001" and hf[0]["popularity"] == 42
    hn = feeds.hn_item_to_news({"id": 7, "type": "story", "title": "Show HN: LLM", "url": "https://x.dev/", "time": 1795800000, "score": 120})
    assert hn["url"] == "https://x.dev/" and hn["discussion"].endswith("id=7")
    assert feeds.hn_item_to_news({"id": 8, "type": "comment", "title": "x"}) is None


# ---------------------------------------------------------------- 管道
SRC = [
    {"id": "qbitai", "name": "量子位", "type": "rss", "url": "https://q.test/feed", "lang": "zh", "weight": 1.0, "ai_only": True},
    {"id": "general", "name": "综合科技", "type": "rss", "url": "https://g.test/feed", "lang": "zh", "weight": 0.6},
    {"id": "tc", "name": "TechCrunch AI", "type": "rss", "url": "https://tc.test/feed", "lang": "en", "weight": 0.9, "ai_only": True},
    {"id": "broken", "name": "坏源", "type": "rss", "url": "https://broken.test/feed", "lang": "zh", "weight": 0.5},
    {"id": "hf", "name": "HF Papers", "type": "json", "url": "https://hf.test/api", "lang": "en", "weight": 0.6, "ai_only": True, "quota": "hf_papers"},
    {"id": "hn", "name": "Hacker News", "type": "hn", "url": "https://hn.test/top.json", "item_url": "https://hn.test/item/{id}.json",
     "lang": "en", "weight": 0.6, "top_n": 3, "keywords": ["LLM", "AI"], "ai_only": True, "quota": "hackernews"},
]


@pytest.fixture
def news_env(monkeypatch):
    real = app_sources.load_sources()
    cfg = {**real, "news": {**real["news"], "sources": SRC}}
    monkeypatch.setattr(app_sources, "load_sources", lambda: cfg)
    web = install_web(monkeypatch)
    h = timedelta(hours=1)
    web.add("https://q.test/feed", content=rss([
        ("国产大模型发布新版本", "https://q.test/a?utm_source=rss", "量子位报道", NOW - 2 * h),
        ("具身智能公司融资十亿", "https://q.test/b", "融资新闻", NOW - 3 * h),
        ("AI 芯片新进展一", "https://q.test/c1", "芯片", NOW - 4 * h),
        ("AI 芯片新进展二", "https://q.test/c2", "芯片", NOW - 5 * h),
        ("AI 芯片新进展三", "https://q.test/c3", "芯片", NOW - 6 * h),
        ("很旧的大模型新闻", "https://q.test/old", "旧", NOW - 80 * h),
    ]))
    web.add("https://g.test/feed", content=rss([
        ("国产大模型发布新版本！", "https://g.test/dup", "同一事件的另一篇", NOW - 1 * h),
        ("新款手机开售", "https://g.test/phone", "新品上市，售价 3999 元", NOW - 1 * h),
        ("国产大模型发布新版本", "https://q.test/a", "同一 URL", NOW - 1 * h),
    ]))
    web.add("https://tc.test/feed", content=rss([("OpenAI ships agents", "https://tc.test/1", "Agents for all", NOW - 2 * h)]))
    web.add("https://broken.test/feed", status=500)
    web.add("https://hf.test/api", json=[{"paper": {"id": "2611.1", "title": "A new LLM benchmark", "summary": "Paper", "upvotes": 300},
                                          "publishedAt": (NOW - 5 * h).isoformat()}])
    web.add("https://hn.test/top.json", json=[1, 2, 3])

    def hn_item(request: httpx.Request) -> httpx.Response:
        item_no = int(request.url.path.rsplit("/", 1)[-1].split(".")[0])
        titles = {1: "Show HN: an LLM router", 2: "Rust 2.0 released", 3: "AI agents in production"}
        return httpx.Response(200, json={"id": item_no, "type": "story", "title": titles[item_no],
                                         "url": f"https://hn-link.test/{item_no}", "time": int((NOW - h).timestamp()),
                                         "score": 150})

    web.add("https://hn.test/item/", handler=hn_item)
    return web


async def news(**args):
    return await call_tool("me", "get_ai_news", args)


def titles(r):
    return [i["title"] for i in r.data["items"]]


async def test_pipeline_filters_dedupes_and_reports(news_env):
    r = await news(count=20)
    assert r.ok, r.error
    t = titles(r)
    assert "新款手机开售" not in t  # 综合源里与 AI 无关的被过滤
    assert "很旧的大模型新闻" not in t  # 超出 36 小时
    assert "Rust 2.0 released" not in t  # HN 关键词过滤
    assert t.count("国产大模型发布新版本") == 1 and "国产大模型发布新版本！" not in t  # URL 去重 + 相似标题合并
    merged = next(i for i in r.data["items"] if i["title"] == "国产大模型发布新版本")
    assert merged["source"] == "量子位" and merged["also_in"] == ["综合科技"]
    assert {"OpenAI ships agents", "A new LLM benchmark", "Show HN: an LLM router", "AI agents in production"} <= set(t)
    assert r.data["failed_sources"][0]["source"] == "坏源"
    assert r.data["stats"]["sources_ok"] == 5 and r.data["stats"]["sources_total"] == 6
    assert [i["no"] for i in r.data["items"]] == list(range(1, len(t) + 1))
    assert "中文" in r.data["note"]


async def test_per_source_cap(news_env):
    r = await news(count=6)
    per = {}
    for i in r.data["items"]:
        per[i["source"]] = per.get(i["source"], 0) + 1
    assert len(r.data["items"]) == 6
    assert max(per.values()) <= 2  # 6 条时单源最多 2 条


async def test_interest_and_block(news_env):
    await prefs.set_pref("me", "news_topics", ["芯片"])
    await prefs.set_pref("me", "news_block", ["融资"])
    r = await news(count=20)
    t = titles(r)
    assert "具身智能公司融资十亿" not in t
    assert t[0].startswith("AI 芯片")


async def test_topic_filter(news_env):
    r = await news(topic="Agent 智能体")
    assert set(titles(r)) == {"OpenAI ships agents", "AI agents in production"}
    r = await news(topic="量子计算")
    assert not r.ok and "没有找到" in r.error


async def test_count_from_preferences(news_env):
    await prefs.set_pref("me", "news_count", 3)
    assert len((await news()).data["items"]) == 3


async def test_cache_one_fetch_per_source_per_hour(news_env):
    await news()
    calls = len(news_env.calls)
    await news(topic="芯片")
    assert len(news_env.calls) == calls  # 第二次全部命中缓存；失败的源 10 分钟内也不重试
    assert news_env.count("https://q.test/feed") == 1


async def test_detail_by_number_and_id(news_env):
    r = await news(count=5)
    first = r.data["items"][0]
    d = await call_tool("me", "get_news_detail", {"id": "1"})
    assert d.ok and d.data["title"] == first["title"] and d.data["url"] == first["url"]
    d2 = await call_tool("me", "get_news_detail", {"id": first["id"]})
    assert d2.data["title"] == first["title"]
    d3 = await call_tool("me", "get_news_detail", {"id": "第2条"})
    assert d3.data["no"] == 2


async def test_detail_before_list():
    d = await call_tool("me", "get_news_detail", {"id": "1"})
    assert not d.ok and "先获取" in d.error


async def test_all_sources_down(news_env):
    for s in SRC:
        news_env.add(s["url"], status=503)
    r = await news()
    assert not r.ok and "都暂时不可用" in r.error
