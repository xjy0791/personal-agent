"""07 微信 ClawBot：协议请求格式、游标、只认主人、快捷回复、确认、转给 Quick、发件箱、登录过期、长消息分段。

用 httpx.MockTransport 模拟微信 iLink 服务，不访问网络。
"""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.clawbot import account as acct
from app.clawbot import store
from app.clawbot.bridge import ClawBridge
from app.clawbot.ilink import ILinkClient, SessionExpired, chunks, md_to_text
from app.config import settings
from app.tools import wechat as _wechat_tool  # noqa: F401
from app.tools.registry import ToolResult, call_tool
from app.wecom import commands, relay

OWNER = "o9cq80abc@im.wechat"
ACCOUNT = {"bot_token": "TOKEN123456", "ilink_bot_id": "bot1@im.bot", "baseurl": "https://ilinkai.weixin.qq.com",
           "ilink_user_id": OWNER}


class FakeILink:
    def __init__(self):
        self.updates = []
        self.sent = []
        self.calls = []
        self.update_ret = None
        self.send_ret = None
        self.reject_ctx = False  # True：带 context_token 的发送返回 -2（模拟会话凭证过期）

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        self.calls.append((req.url.path, body, dict(req.headers)))
        if req.url.path.endswith("/getupdates"):
            if self.update_ret is not None:
                return httpx.Response(200, json={"ret": self.update_ret, "errcode": self.update_ret, "errmsg": "x"})
            msgs, self.updates = self.updates, []
            return httpx.Response(200, json={"ret": 0, "msgs": msgs, "get_updates_buf": f"cur{len(self.calls)}"})
        if req.url.path.endswith("/sendmessage"):
            self.sent.append(body["msg"])
            if self.reject_ctx and body["msg"].get("context_token"):
                return httpx.Response(200, json={"ret": -2, "errmsg": "prepare failed"})
            if self.send_ret is not None:
                return httpx.Response(200, json={"ret": self.send_ret, "errmsg": "bad"})
            return httpx.Response(200, json={})
        return httpx.Response(404)

    def texts(self):
        return [m["item_list"][0]["text_item"]["text"] for m in self.sent]


def umsg(text=None, frm=OWNER, mid=1, ctx="CTX1", mtype=1, items=None):
    return {"message_id": mid, "from_user_id": frm, "to_user_id": "bot1@im.bot", "message_type": mtype,
            "message_state": 2, "context_token": ctx,
            "item_list": items if items is not None else [{"type": 1, "text_item": {"text": text}}]}


@pytest.fixture
def server(monkeypatch):
    s = FakeILink()
    monkeypatch.setattr(acct, "load_account", lambda: dict(ACCOUNT))
    return s


def make_bridge(server, **kw):
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
    return ClawBridge(account=dict(ACCOUNT), http=http, **kw)


async def deliver(b, server, *msgs):
    server.updates = list(msgs)
    await b.poll_once()
    await b.drain()


@pytest.fixture
def fake_tools(monkeypatch):
    calls = []

    async def fake(uid, name, args):
        calls.append((name, dict(args or {})))
        if name == "get_weather":
            return ToolResult(ok=True, data={"city": "上海", "daily": [
                {"date": "2026-11-28", "weekday": "周六", "text": "晴", "tmin": 4, "tmax": 14, "pop": 0, "wind": "北风 2 级"}]})
        if name == "update_preferences":
            return ToolResult(ok=True, data={"key": args["key"], "value": args["value"]})
        return ToolResult(ok=False, error="x")

    monkeypatch.setattr(commands, "call_tool", fake)
    return calls


@pytest.fixture
def mail(monkeypatch):
    sent = []
    monkeypatch.setattr(settings, "RELAY_SMTP_USER", "me@163.com")
    monkeypatch.setattr(settings, "RELAY_SMTP_PASSWORD", "authcode")
    monkeypatch.setattr(settings, "RELAY_TO", "pa@us-east-1.mail.quick.aws.com")
    monkeypatch.setattr(relay, "_sender", lambda m: sent.append(m))
    return sent


# ---------------------------------------------------------------- 纯函数
def test_md_to_text():
    md = "**AI 新闻**（07:32）\n1. [标题1](https://x/1) — 量子位\n- 上证 ▲3.73%\n> 数据：东方财富\n## 小结\n`code`"
    assert md_to_text(md) == "AI 新闻（07:32）\n1. 标题1 https://x/1 — 量子位\n• 上证 ▲3.73%\n数据：东方财富\n小结\ncode"


def test_chunks():
    assert chunks("短消息") == ["短消息"]
    long = "\n".join(f"第{i}段" + "字" * 300 for i in range(20))
    parts = chunks(long, 1000)
    assert all(len(p) <= 1000 for p in parts) and len(parts) > 5
    assert "".join(p.replace("\n", "") for p in parts) == long.replace("\n", "")
    assert all(len(p) <= 500 for p in chunks("x" * 1600, 500))


def test_owner_and_base_url(monkeypatch):
    assert acct.owner_id(ACCOUNT) == OWNER
    monkeypatch.setattr(settings, "CLAWBOT_OWNER_USERID", "other@im.wechat")
    assert acct.owner_id(ACCOUNT) == "other@im.wechat"
    assert acct.base_url({"baseurl": "[REDACTED_CONN_STRING]://bad"}) == "https://ilinkai.weixin.qq.com"
    assert acct.base_url({"baseurl": "https://r2.weixin.qq.com/"}) == "https://r2.weixin.qq.com"


# ---------------------------------------------------------------- 协议
async def test_request_format_and_cursor(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server)
    path, body, headers = server.calls[0]
    assert path == "/ilink/bot/getupdates" and body["get_updates_buf"] == ""
    assert body["base_info"]["channel_version"].startswith("3.0.1/")
    assert headers["authorization"] == "Bearer TOKEN123456" and headers["authorizationtype"] == "ilink_bot_token"
    assert headers["ilink-app-id"] == "bot" and headers["x-wechat-uin"]
    await deliver(b, server)
    assert server.calls[1][1]["get_updates_buf"] == "cur1"  # 下一次带上服务端给的游标
    assert await store.get_state("cursor") == "cur2"
    assert (await store.bridge_alive())[0]


async def test_quick_command_reply(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server, umsg("天气", ctx="CTXA"))
    msg = server.sent[0]
    assert msg["to_user_id"] == OWNER and msg["context_token"] == "CTXA" and msg["from_user_id"] == ""
    assert msg["message_type"] == 2 and msg["message_state"] == 2 and msg["client_id"].startswith("personal-agent:")
    text = server.texts()[0]
    assert "上海天气" in text and "**" not in text
    assert (await store.get_state("owner_ctx"))["ctx"] == "CTXA"


async def test_only_owner_and_user_messages(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server, umsg("天气", frm="stranger@im.wechat", mid=1), umsg("天气", mid=2, mtype=2))
    assert server.sent == [] and fake_tools == []
    await deliver(b, server, umsg("天气", mid=3), umsg("天气", mid=3))  # 重复消息只处理一次
    assert len(server.sent) == 1


async def test_owner_unknown_reveals_id_only(server, fake_tools):
    b = make_bridge(server, owner="")
    await deliver(b, server, umsg("天气", frm="someone@im.wechat"))
    assert "someone@im.wechat" in server.texts()[0] and fake_tools == []


async def test_voice_and_unsupported(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server, umsg(items=[{"type": 3, "voice_item": {"text": "天气"}}], mid=1))
    assert "上海天气" in server.texts()[0]
    await deliver(b, server, umsg(items=[{"type": 2, "image_item": {}}], mid=2))
    assert "只支持文字和语音" in server.texts()[1]


async def test_setting_confirmation(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server, umsg("设置 城市 杭州", mid=1))
    assert "回复“确认”" in server.texts()[0]
    assert not any(n == "update_preferences" for n, _ in fake_tools)
    await deliver(b, server, umsg("确认", mid=2))
    assert "已更新 常住城市" in server.texts()[1]


# ---------------------------------------------------------------- 转给 Quick
async def test_relay_and_answer(server, fake_tools, mail):
    b = make_bridge(server)
    await deliver(b, server, umsg("帮我规划周末杭州两日游", ctx="CTXQ"))
    assert "已转给私人助理" in server.texts()[0]
    email = mail[0]
    assert email["Subject"].startswith("[私人助理·微信] R") and "来源：微信" in email.get_content()
    assert "wechat_send" in email.get_content()
    rid = email["Subject"].split()[1]
    r = await call_tool("me", "wechat_send", {"content": "## 杭州两日游\n- 第一天：**西湖**", "request_id": rid.lower()})
    assert r.ok, r.error
    await b.flush_outbox()
    answer = server.texts()[1]
    assert answer.startswith(f"私人助理回复（{rid}") and "• 第一天：西湖" in answer
    assert server.sent[1]["context_token"] == "CTXQ"
    assert (await store.get_request(rid))["status"] == "answered"
    assert not (await call_tool("me", "wechat_send", {"content": "再来", "request_id": rid})).ok


async def test_relay_timeout(server, fake_tools, mail):
    offset = timedelta()
    b = make_bridge(server, clock=lambda: datetime.now(UTC) + offset, relay_timeout=timedelta(minutes=30))
    await deliver(b, server, umsg("一个很难的问题"))
    rid = mail[0]["Subject"].split()[1]
    offset = timedelta(minutes=31)
    await b.expire_requests()
    assert "30 分钟内没有回复" in server.texts()[-1]
    assert (await store.get_request(rid))["status"] == "expired"


async def test_relay_not_configured(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server, umsg("帮我写一首诗"))
    assert "还没有配置" in server.texts()[0]


# ---------------------------------------------------------------- 主动推送
async def test_push_without_owner_message_goes_tokenless(server):
    b = make_bridge(server)
    oid, _ = await store.enqueue("播报")
    await b.flush_outbox()
    assert (await store.outbox_row(oid))["status"] == "sent"
    assert "context_token" not in server.sent[-1]  # 没有凭证时不带 context_token


async def test_stale_token_falls_back_to_tokenless(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server, umsg("你好", ctx="CTXOLD"))
    server.reject_ctx = True
    oid, _ = await store.enqueue("播报")
    await b.flush_outbox()
    assert (await store.outbox_row(oid))["status"] == "sent"
    assert server.sent[-2]["context_token"] == "CTXOLD"  # 先用凭证发，被拒绝
    assert "context_token" not in server.sent[-1]  # 再不带凭证发，成功
    health = await store.get_state("push_health")
    assert health["ok"] is True and health["tokenless"] is True


async def test_failed_push_requeued_when_owner_returns(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server, umsg("你好", ctx="CTX1"))
    server.send_ret = -2
    old, _ = await store.enqueue("旧播报")
    await b.flush_outbox()
    new, _ = await store.enqueue("新播报")
    await b.flush_outbox()
    assert (await store.get_state("push_health"))["ok"] is False
    server.send_ret = None
    await deliver(b, server, umsg("在吗", ctx="CTX2", mid=2))
    assert (await store.outbox_row(new))["status"] == "queued"  # 只补发最新一条
    assert (await store.outbox_row(old))["status"] == "failed"
    await b.flush_outbox()
    assert (await store.outbox_row(new))["status"] == "sent"
    assert await store.requeue_latest_failed() is None  # 后面已有成功的，不再补发


async def test_push_brief(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server, umsg("天气", ctx="CTXP"))
    r = await call_tool("me", "wechat_send", {"content": "# 每日早报\n**晴** 4–14℃"})
    assert r.ok and not r.data["duplicate"]
    assert (await call_tool("me", "wechat_send", {"content": "# 每日早报\n**晴** 4–14℃"})).data["duplicate"]
    await b.flush_outbox()
    assert server.texts()[-1] == "每日早报\n晴 4–14℃" and server.sent[-1]["context_token"] == "CTXP"
    assert await store.queued() == []


async def test_push_failure_recorded(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server, umsg("天气"))
    server.send_ret = -2
    oid, _ = await store.enqueue("早报")
    await b.flush_outbox()
    row = await store.outbox_row(oid)
    assert row["status"] == "failed" and "-2" in row["error"]


async def test_long_message_split(server, fake_tools):
    b = make_bridge(server)
    await deliver(b, server, umsg("天气"))
    await store.enqueue("\n".join("段落" + "字" * 500 for _ in range(10)))
    await b.flush_outbox()
    assert len(server.sent) >= 4 and all(len(t) <= 1800 for t in server.texts())


async def test_tool_refuses_without_binding_or_bridge(monkeypatch):
    monkeypatch.setattr(acct, "load_account", lambda: None)
    assert "还没有绑定" in (await call_tool("me", "wechat_send", {"content": "x"})).error
    monkeypatch.setattr(acct, "load_account", lambda: dict(ACCOUNT))
    assert "没有在运行" in (await call_tool("me", "wechat_send", {"content": "x"})).error


# ---------------------------------------------------------------- 回归：启动时表还没建
async def test_tables_created_on_demand(server, fake_tools):
    """2026-11-28 实测故障：桥接程序在 init_db() 之后才导入存储模块，clawbot_* 表不存在，收消息循环直接退出。"""
    from app.db import get_db

    for t in ("clawbot_requests", "clawbot_outbox", "clawbot_state"):
        await get_db().execute(f"DROP TABLE IF EXISTS {t}")
    store._S._ready_for = None
    b = make_bridge(server)
    await deliver(b, server, umsg("天气"))
    assert "上海天气" in server.texts()[0]
    assert await store.queued() == [] and (await store.bridge_alive())[0]


async def test_poll_loop_survives_unexpected_error(server, fake_tools, monkeypatch):
    import asyncio

    b = make_bridge(server)
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("意外错误")
        stop.set()
        return 0

    stop = asyncio.Event()
    from app.clawbot import bridge as bridge_mod

    monkeypatch.setattr(b, "poll_once", flaky)
    monkeypatch.setattr(bridge_mod, "BACKOFF", (0.01,))
    await asyncio.wait_for(b.poll_loop(stop), 2)
    assert calls["n"] == 2  # 出错后继续重试，没有退出


# ---------------------------------------------------------------- 登录过期
async def test_session_expired(server, fake_tools):
    b = make_bridge(server)
    server.update_ret = -14
    with pytest.raises(SessionExpired):
        await b.poll_once()
    await store.set_state("session_expired", "2026-11-28T00:00:00+00:00")
    r = await call_tool("me", "wechat_send", {"content": "早报"})
    assert not r.ok and "重新扫码" in r.error
    server.update_ret = None
    await b.poll_once()  # 重新扫码后恢复：标记清除
    assert await store.get_state("session_expired") is None


async def test_getupdates_timeout_is_empty():
    def slow(req):
        raise httpx.ReadTimeout("timeout", request=req)

    c = ILinkClient(dict(ACCOUNT), httpx.AsyncClient(transport=httpx.MockTransport(slow)))
    data = await c.get_updates("cur9")
    assert data["msgs"] == [] and data["get_updates_buf"] == "cur9"


async def test_expiry_warning_footer_and_health(server, fake_tools):
    from app.utils import utc_now_iso

    b = make_bridge(server)
    await deliver(b, server, umsg("你好", ctx="CTX1"))
    old = (datetime.now(UTC) - timedelta(hours=21)).isoformat(timespec="seconds")
    await store.set_state("owner_ctx", {"ctx": "CTX1", "at": old})
    await store.enqueue("播报一")
    await b.flush_outbox()
    assert "回复任意一个字" in server.texts()[-1] and "21 小时" in server.texts()[-1]
    health = await store.get_state("push_health")
    assert health["ok"] is True and health["ctx_age_h"] >= 21 and health["sent_since_ctx"] == 1
    await store.set_state("owner_ctx", {"ctx": "CTX1", "at": utc_now_iso()})  # 刚续期：不再提醒
    await store.enqueue("播报二")
    await b.flush_outbox()
    assert "回复任意一个字" not in server.texts()[-1]
