"""网页后台接口：令牌（默认关闭、错误限次）、状态、订阅设置、新闻源开关、提问、播报预览与推送、静态页面。"""

import json

import httpx
import pytest

from app.clawbot import store
from app.config import settings
from app.main import app
from app.memory import prefs
from app.tools.registry import ToolResult
from app.web import api as web_api
from app.wecom import commands
from tests.helpers import make_router, reply

TOKEN = "t" * 20
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(settings, "API_TOKEN", TOKEN)
    web_api._fails.clear()
    yield
    web_api._fails.clear()


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_disabled_without_token(client, monkeypatch):
    monkeypatch.setattr(settings, "API_TOKEN", "")
    r = await client.get("/api/status", headers=AUTH)
    assert r.status_code == 503 and "API_TOKEN" in r.json()["detail"]
    monkeypatch.setattr(settings, "API_TOKEN", "short")
    assert (await client.get("/api/status", headers={"Authorization": "Bearer short"})).status_code == 503


async def test_wrong_token_and_throttle(client):
    assert (await client.get("/api/status")).status_code == 401
    assert (await client.get("/api/status", headers={"Authorization": "Bearer nope"})).status_code == 401
    for _ in range(web_api.FAIL_LIMIT):
        await client.get("/api/status", headers={"Authorization": "Bearer nope"})
    assert (await client.get("/api/status", headers=AUTH)).status_code == 429  # 输错太多：连正确的也先拒绝


async def test_status(client):
    r = await client.get("/api/status", headers=AUTH)
    assert r.status_code == 200
    d = r.json()
    assert d["bridge"]["alive"] is False and d["llm_ready"] is False
    assert len(d["brief"]["times"]) == 17 and d["push"]["outbox"] == {}
    await store.set_state("push_health", {"ok": False, "error": "-2 prepare failed"})
    assert (await client.get("/api/status", headers=AUTH)).json()["push"]["needs_reply"] is True


async def test_settings_roundtrip(client):
    r = await client.get("/api/settings", headers=AUTH)
    d = r.json()
    keys = {s["key"] for s in d["specs"]}
    assert {"city", "news_topics", "finance_watchlist", "brief_times"} <= keys and "brief_time" not in keys
    assert any(s["name"] == "上证指数" for s in d["symbols"]) and len(d["sources"]) > 5

    put = await client.put("/api/settings/city", json={"value": "杭州"}, headers=AUTH)
    assert put.status_code == 200 and await prefs.get_pref("me", "city") == "杭州"
    await client.put("/api/settings/news_topics", json={"value": "AI, 科技，财经"}, headers=AUTH)
    assert await prefs.get_pref("me", "news_topics") == ["AI", "科技", "财经"]
    await client.put("/api/settings/brief_times", json={"value": "21:30, 7点30, 12:00"}, headers=AUTH)
    assert await prefs.get_pref("me", "brief_times") == ["07:30", "12:00", "21:30"]
    await client.put("/api/settings/finance_watchlist", json={"value": ["黄金", "比特币"]}, headers=AUTH)
    assert await prefs.get_pref("me", "finance_watchlist") == ["COMEX黄金", "比特币"]  # 别名换成正式名称
    got = (await client.get("/api/settings", headers=AUTH)).json()["prefs"]
    assert got["city"] == "杭州" and got["brief_times"] == ["07:30", "12:00", "21:30"]

    gone = await client.put("/api/settings/city", json={"op": "delete"}, headers=AUTH)
    assert gone.status_code == 200 and await prefs.get_pref("me", "city") is None


async def test_settings_validation(client):
    bad = await client.put("/api/settings/news_count", json={"value": 99}, headers=AUTH)
    assert bad.status_code == 400 and "3" in bad.json()["detail"]
    assert (await client.put("/api/settings/brief_times", json={"value": "25:99"}, headers=AUTH)).status_code == 400
    assert (await client.put("/api/settings/nope", json={"value": "x"}, headers=AUTH)).status_code == 404
    assert (await client.put("/api/settings/wake_time", json={"value": "07:00"}, headers=AUTH)).status_code == 404


async def test_source_toggle(client):
    first = (await client.get("/api/settings", headers=AUTH)).json()["sources"][0]
    assert first["enabled"] is True
    r = await client.put(f"/api/sources/{first['id']}", json={"enabled": False}, headers=AUTH)
    assert r.status_code == 200
    assert next(s for s in r.json()["sources"] if s["id"] == first["id"])["enabled"] is False
    assert await prefs.get_pref("me", "news_sources_off") == [first["id"]]
    r = await client.put(f"/api/sources/{first['id']}", json={"enabled": True}, headers=AUTH)
    assert next(s for s in r.json()["sources"] if s["id"] == first["id"])["enabled"] is True
    assert (await client.put("/api/sources/nope", json={"enabled": True}, headers=AUTH)).status_code == 404


async def test_ask_requires_llm_then_answers(client, monkeypatch):
    r = await client.post("/api/ask", json={"question": "去杭州玩两天怎么安排"}, headers=AUTH)
    assert r.status_code == 503 and "LLM_PROVIDERS" in r.json()["detail"]

    monkeypatch.setattr(settings, "LLM_PROVIDERS", json.dumps(
        [{"name": "t", "base_url": "http://x.test", "api_key": "k", "model": "m"}]))
    _, backend = make_router([reply("先定住宿区域，再排景点。")])
    r = await client.post("/api/ask", json={"question": "去杭州玩两天怎么安排", "deep": True}, headers=AUTH)
    assert r.status_code == 200 and r.json()["answer"] == "先定住宿区域，再排景点。"
    assert any("旅行建议" in m["content"] for m in backend.calls[0]["messages"] if m["role"] == "system")
    assert (await client.post("/api/ask", json={"question": ""}, headers=AUTH)).status_code == 422


async def test_brief_preview_and_send(client, monkeypatch):
    from app.clawbot import alerts

    async def cands(uid, now, max_age_h=0, topics=False):
        return [{"id": "w1", "title": "标题", "url": "https://x.test/1", "source": "源", "_age": 0.5,
                 "score": {"total": 80, "ai": 20}}]

    async def fake(uid, name, args):
        return ToolResult(ok=False, error="没数据")

    monkeypatch.setattr(alerts, "candidates", cands)
    monkeypatch.setattr(commands, "call_tool", fake)
    monkeypatch.setattr(commands, "RETRY_DELAY_S", 0.0)
    p = await client.get("/api/brief/preview", headers=AUTH)
    assert p.status_code == 200 and "https://x.test/1" in p.json()["text"]
    s = await client.post("/api/brief/send", headers=AUTH)
    assert s.status_code == 200 and s.json()["duplicate"] is False
    assert len(await store.queued()) == 1


async def test_static_page_and_headers(client):
    r = await client.get("/")
    assert r.status_code == 200 and "个人助手" in r.text
    assert "script-src 'self'" in r.headers["content-security-policy"] and r.headers["x-content-type-options"] == "nosniff"
    js = await client.get("/app.js")
    assert js.status_code == 200 and "innerHTML" not in js.text.replace("不使用 innerHTML", "")
    assert (await client.get("/health")).json()["status"] == "ok"
    assert (await client.get("/api/status", headers=AUTH)).headers["cache-control"] == "no-store"
