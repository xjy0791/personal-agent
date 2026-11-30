"""07 微信推送：服务选择、三家接口的请求格式与返回判断、去重、额度、未配置提示。"""

import json

import httpx
import pytest

from app import quota
from app.config import settings
from app.quota import QuotaRule
from app.tools import push
from app.tools.registry import call_tool
from tests.helpers import install_web

SC = "https://sctapi.ftqq.com/"
SC3 = "https://12345.push.ft07.com/send/"
PP = push.PUSHPLUS_URL
WX = push.WXPUSHER_URL


@pytest.fixture
def keys(monkeypatch):
    def set_keys(**kw):
        for name in ("WECHAT_PUSH_PROVIDER", "SERVERCHAN_SENDKEY", "PUSHPLUS_TOKEN", "WXPUSHER_SPT"):
            monkeypatch.setattr(settings, name, kw.get(name, ""))
    set_keys()
    return set_keys


async def run(title="每日早报 · 11月29日", content="## 天气\n- 上海 晴 4–14℃"):
    return await call_tool("me", "push_wechat", {"title": title, "content": content})


async def test_not_configured(keys, monkeypatch):
    web = install_web(monkeypatch)
    r = await run()
    assert not r.ok and "SERVERCHAN_SENDKEY" in r.error
    assert web.calls == []


def test_pick_provider(keys):
    assert push.pick_provider() is None
    keys(PUSHPLUS_TOKEN="pp", WXPUSHER_SPT="SPT_x")
    assert push.pick_provider() == "pushplus"
    keys(PUSHPLUS_TOKEN="pp", SERVERCHAN_SENDKEY="SCT1")
    assert push.pick_provider() == "serverchan"
    keys(PUSHPLUS_TOKEN="pp", SERVERCHAN_SENDKEY="SCT1", WECHAT_PUSH_PROVIDER="pushplus")
    assert push.pick_provider() == "pushplus"
    keys(SERVERCHAN_SENDKEY="SCT1", WECHAT_PUSH_PROVIDER="wxpusher")
    assert push.pick_provider() is None


def test_serverchan_url():
    assert push._serverchan_url("SCT123abc") == "https://sctapi.ftqq.com/SCT123abc.send"
    assert push._serverchan_url("sctp12345tABCD") == "https://12345.push.ft07.com/send/sctp12345tABCD.send"


async def test_serverchan_send_and_dedupe(keys, monkeypatch):
    keys(SERVERCHAN_SENDKEY="SCT123abc")
    web = install_web(monkeypatch)
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(dict(httpx.QueryParams(req.content.decode())))
        return httpx.Response(200, json={"code": 0, "message": "", "data": {"pushid": "42", "errno": 0}})

    web.add(SC, handler=handler)
    long_title = "每日早报 · 2026年11月29日 周日 · 上海 晴 空气良 · 纳指上涨"
    r = await run(title=long_title)
    assert r.ok and r.data["provider"] == "Server酱" and r.data["id"] == "42" and not r.data["duplicate"]
    assert seen["title"] == long_title[:32] and seen["desp"].startswith("## 天气")
    # 同样内容再发一次：不发请求
    r2 = await run(title=long_title)
    assert r2.ok and r2.data["duplicate"] and web.count(SC) == 1
    # 内容不同：照常发送
    assert (await run(title=long_title, content="另一条")).ok and web.count(SC) == 2


async def test_serverchan3_key(keys, monkeypatch):
    keys(SERVERCHAN_SENDKEY="sctp12345tABCD")
    web = install_web(monkeypatch)
    web.add(SC3, json={"code": 0, "data": {"pushid": "7"}})
    assert (await run()).ok and web.count(SC3) == 1


async def test_serverchan_error_not_logged_as_sent(keys, monkeypatch):
    keys(SERVERCHAN_SENDKEY="SCTbad")
    web = install_web(monkeypatch)
    web.add(SC, status=400, json={"code": 40001, "message": "bad pushkey"})
    r = await run()
    assert not r.ok and "bad pushkey" in r.error
    # 失败不算“已发送”，修好 Key 后可以立刻重发
    web.add(SC, json={"code": 0, "data": {"pushid": "1"}})
    r2 = await run()
    assert r2.ok and not r2.data["duplicate"]


async def test_pushplus(keys, monkeypatch):
    keys(PUSHPLUS_TOKEN="tok")
    web = install_web(monkeypatch)
    sent = {}

    def handler(req):
        sent.update(json.loads(req.content))
        return httpx.Response(200, json={"code": 200, "msg": "请求成功", "data": "abc"})

    web.add(PP, handler=handler)
    r = await run()
    assert r.ok and r.data["id"] == "abc"
    assert sent["template"] == "markdown" and sent["channel"] == "wechat" and sent["token"] == "tok"


async def test_pushplus_not_verified(keys, monkeypatch):
    keys(PUSHPLUS_TOKEN="tok")
    web = install_web(monkeypatch)
    web.add(PP, json={"code": 905, "msg": "账号未实名"})
    r = await run()
    assert not r.ok and "实名" in r.error


async def test_wxpusher(keys, monkeypatch):
    keys(WXPUSHER_SPT="SPT_abc")
    web = install_web(monkeypatch)
    sent = {}

    def handler(req):
        sent.update(json.loads(req.content))
        return httpx.Response(200, json={"code": 1000, "msg": "处理成功", "success": True, "data": "ok"})

    web.add(WX, handler=handler)
    assert (await run()).ok
    assert sent["spt"] == "SPT_abc" and sent["contentType"] == 3 and sent["summary"].startswith("每日早报")


async def test_network_failure(keys, monkeypatch):
    keys(SERVERCHAN_SENDKEY="SCT1")
    web = install_web(monkeypatch)
    web.add(SC, fail=True)
    r = await run()
    assert not r.ok and "连接失败" in r.error and web.count(SC) == 1  # 推送不自动重试，避免重复发送


async def test_quota_exhausted(keys, monkeypatch):
    keys(SERVERCHAN_SENDKEY="SCT1")
    web = install_web(monkeypatch)
    web.add(SC, json={"code": 0, "data": {"pushid": "1"}})
    monkeypatch.setattr(quota, "get_rule", lambda p: QuotaRule(per_day=1) if p == "serverchan" else QuotaRule())
    assert (await run(content="第一条")).ok
    r = await run(content="第二条")
    assert not r.ok and "额度已用完" in r.error and web.count(SC) == 1


async def test_long_content_truncated(keys, monkeypatch):
    keys(SERVERCHAN_SENDKEY="SCT1")
    web = install_web(monkeypatch)
    got = {}

    def handler(req):
        got.update(dict(httpx.QueryParams(req.content.decode())))
        return httpx.Response(200, json={"code": 0, "data": {}})

    web.add(SC, handler=handler)
    assert (await run(content="字" * 30000)).ok
    assert len(got["desp"]) < push.CONTENT_MAX + 50 and got["desp"].endswith("已截断）")
