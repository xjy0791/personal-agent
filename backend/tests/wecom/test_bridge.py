"""07 企业微信桥接：订阅、只认主人、快捷回复、确认流程、转给 Quick、发件箱补全/推送、超时、踢线、重连。

用内存里的假长连接代替企业微信服务器；每一帧都会自动回 errcode=0 的回执（可按命令改写）。
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.tools import wecom as _wecom_tool  # noqa: F401  未配置 WECOM_BOT_ID 时默认不注册，测试中手动导入
from app.tools.registry import ToolResult, call_tool
from app.wecom import bridge as bridge_mod
from app.wecom import commands, relay, store
from app.wecom.bridge import Bridge

OWNER = "zhangsan"


class FakeWS:
    def __init__(self, fail_cmds=None):
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.closed = False
        self.fail_cmds = fail_cmds or {}

    async def send(self, data):
        f = json.loads(data)
        self.sent.append(f)
        err = self.fail_cmds.get(f["cmd"])
        self.incoming.put_nowait(json.dumps({"headers": f["headers"], "errcode": err or 0,
                                             "errmsg": "fail" if err else "ok"}))

    async def recv(self):
        item = await self.incoming.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self):
        self.closed = True

    def push(self, frame):
        self.incoming.put_nowait(json.dumps(frame, ensure_ascii=False))

    def frames(self, cmd):
        return [f for f in self.sent if f["cmd"] == cmd]


def msg(text, userid=OWNER, req="cb1", msgid=None, chattype="single", msgtype="text"):
    body = {"msgid": msgid or uuid.uuid4().hex, "aibotid": "BOT", "chattype": chattype,
            "from": {"userid": userid}, "msgtype": msgtype}
    body[msgtype] = {"content": text}
    return {"cmd": "aibot_msg_callback", "headers": {"req_id": req}, "body": body}


async def until(pred, timeout=3.0):  # noqa: ASYNC109
    for _ in range(int(timeout / 0.01)):
        r = pred()
        if asyncio.iscoroutine(r):
            r = await r
        if r:
            return r
        await asyncio.sleep(0.01)
    raise AssertionError("等待超时")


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


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.setattr(settings, "WECOM_OWNER_USERID", OWNER)


async def start(ws, **kw):
    kw.setdefault("owner", OWNER)
    b = Bridge(connect=lambda url: _ret(ws), bot_id="BOT", secret="SEC", poll_interval=0.01, ping_interval=3600, **kw)
    task = asyncio.create_task(b.session())
    await asyncio.wait_for(b.connected.wait(), 2)
    return b, task


async def _ret(x):
    return x


async def stop(task):
    task.cancel()
    try:
        await task
    except BaseException:  # noqa: BLE001
        pass


def stream_of(f):
    return f["body"]["stream"]


async def test_subscribe_and_heartbeat(fake_tools):
    ws = FakeWS()
    b, task = await start(ws)
    sub = ws.frames("aibot_subscribe")[0]
    assert sub["body"] == {"bot_id": "BOT", "secret": "SEC"}
    alive, _ = await store.bridge_alive()
    assert alive
    await stop(task)
    assert ws.closed


async def test_subscribe_failure_raises(fake_tools):
    ws = FakeWS(fail_cmds={"aibot_subscribe": 40058})
    b = Bridge(connect=lambda url: _ret(ws), bot_id="BOT", secret="bad", owner=OWNER)
    with pytest.raises(bridge_mod.AuthFailed):
        await b.session()


async def test_only_owner_is_served(fake_tools):
    ws = FakeWS()
    b, task = await start(ws)
    ws.push(msg("天气", userid="stranger", req="x1"))
    ws.push(msg("天气", req="x2"))
    await until(lambda: ws.frames("aibot_respond_msg"))
    await asyncio.sleep(0.05)
    replies = ws.frames("aibot_respond_msg")
    assert len(replies) == 1 and replies[0]["headers"]["req_id"] == "x2"
    s = stream_of(replies[0])
    assert s["finish"] is True and "上海天气" in s["content"]
    await stop(task)


async def test_owner_not_set_reveals_userid_only(fake_tools):
    ws = FakeWS()
    b, task = await start(ws, owner="")
    ws.push(msg("天气", userid="lisi"))
    await until(lambda: ws.frames("aibot_respond_msg"))
    assert "`lisi`" in stream_of(ws.frames("aibot_respond_msg")[0])["content"]
    assert fake_tools == []  # 没有执行任何工具
    await stop(task)


async def test_duplicate_msgid_and_voice(fake_tools):
    ws = FakeWS()
    b, task = await start(ws)
    ws.push(msg("天气", msgid="m1", msgtype="voice"))
    ws.push(msg("天气", msgid="m1", msgtype="voice"))
    await until(lambda: ws.frames("aibot_respond_msg"))
    await asyncio.sleep(0.05)
    assert len(ws.frames("aibot_respond_msg")) == 1
    ws.push({"cmd": "aibot_msg_callback", "headers": {"req_id": "img"},
             "body": {"msgid": "m2", "chattype": "single", "from": {"userid": OWNER}, "msgtype": "image", "image": {}}})
    await until(lambda: len(ws.frames("aibot_respond_msg")) == 2)
    assert "只支持文字和语音" in stream_of(ws.frames("aibot_respond_msg")[1])["content"]
    await stop(task)


async def test_setting_needs_confirmation(fake_tools):
    ws = FakeWS()
    b, task = await start(ws)
    ws.push(msg("设置 城市 杭州", req="a"))
    await until(lambda: ws.frames("aibot_respond_msg"))
    assert "回复“确认”" in stream_of(ws.frames("aibot_respond_msg")[0])["content"]
    assert not any(n == "update_preferences" for n, _ in fake_tools)
    ws.push(msg("确认", req="b"))
    await until(lambda: len(ws.frames("aibot_respond_msg")) == 2)
    assert "已更新 常住城市" in stream_of(ws.frames("aibot_respond_msg")[1])["content"]
    assert ("update_preferences", {"key": "city", "value": "杭州", "op": "set"}) in fake_tools
    # 确认只生效一次
    ws.push(msg("确认", req="c"))
    await until(lambda: len(ws.frames("aibot_respond_msg")) >= 3)
    assert [n for n, _ in fake_tools].count("update_preferences") == 1
    await stop(task)


async def test_relay_then_answer_completes_stream(fake_tools, mail, owner):
    ws = FakeWS()
    b, task = await start(ws)
    ws.push(msg("帮我规划周末杭州两日游", req="cb9"))
    await until(lambda: mail)
    first = ws.frames("aibot_respond_msg")[0]
    assert stream_of(first)["finish"] is False and "已转给私人助理" in stream_of(first)["content"]
    email = mail[0]
    assert email["To"] == "pa@us-east-1.mail.quick.aws.com" and "请求编号：R" in email.get_content()
    rid = email["Subject"].split()[1]
    req = await store.get_request(rid)
    assert req["status"] == "pending" and req["question"] == "帮我规划周末杭州两日游"

    r = await call_tool("me", "wecom_send", {"content": "## 杭州两日游\n- 第一天：西湖", "request_id": rid.lower()})
    assert r.ok, r.error
    await until(lambda: len(ws.frames("aibot_respond_msg")) == 2)
    done = ws.frames("aibot_respond_msg")[1]
    assert done["headers"]["req_id"] == "cb9"
    assert stream_of(done) == {"id": stream_of(first)["id"], "finish": True, "content": "## 杭州两日游\n- 第一天：西湖"}
    async def answered():
        return (await store.get_request(rid))["status"] == "answered"

    await until(answered)  # 桥接程序先发帧、后改状态，要等状态变化
    # 已回答的请求不能再回复
    r2 = await call_tool("me", "wecom_send", {"content": "再来一次", "request_id": rid})
    assert not r2.ok
    await stop(task)


async def test_late_answer_is_pushed_separately(fake_tools, mail, owner):
    ws = FakeWS()
    offset = timedelta()
    b, task = await start(ws, clock=lambda: datetime.now(UTC) + offset)
    ws.push(msg("帮我分析一下这份合同的风险", req="cb1"))
    await until(lambda: mail)
    rid = mail[0]["Subject"].split()[1]
    offset = timedelta(minutes=10)  # 超过流式消息 10 分钟上限
    await until(lambda: len(ws.frames("aibot_respond_msg")) == 2)
    closing = stream_of(ws.frames("aibot_respond_msg")[1])
    assert closing["finish"] is True and "完成后会单独发给你" in closing["content"]
    assert (await call_tool("me", "wecom_send", {"content": "合同风险：……", "request_id": rid})).ok
    await until(lambda: ws.frames("aibot_send_msg"))
    push = ws.frames("aibot_send_msg")[0]["body"]
    assert push["chatid"] == OWNER and push["chat_type"] == 1 and push["msgtype"] == "markdown"
    assert push["markdown"]["content"].startswith(f"**私人助理回复**（{rid}") and "合同风险" in push["markdown"]["content"]
    await stop(task)


async def test_relay_timeout_notifies(fake_tools, mail, owner):
    ws = FakeWS()
    offset = timedelta()
    b, task = await start(ws, clock=lambda: datetime.now(UTC) + offset, relay_timeout=timedelta(minutes=30))
    ws.push(msg("问一个很难的问题"))
    await until(lambda: mail)
    rid = mail[0]["Subject"].split()[1]
    offset = timedelta(minutes=31)
    await until(lambda: ws.frames("aibot_send_msg"))
    assert "30 分钟内没有回复" in ws.frames("aibot_send_msg")[0]["body"]["markdown"]["content"]
    assert (await store.get_request(rid))["status"] == "expired"
    assert not (await call_tool("me", "wecom_send", {"content": "迟到的回答", "request_id": rid})).ok
    await stop(task)


async def test_relay_not_configured(fake_tools, owner):
    ws = FakeWS()
    b, task = await start(ws)
    ws.push(msg("帮我写一首诗"))
    await until(lambda: ws.frames("aibot_respond_msg"))
    assert "还没有配置邮件转发" in stream_of(ws.frames("aibot_respond_msg")[0])["content"]
    await stop(task)


async def test_relay_mail_failure(fake_tools, mail, owner, monkeypatch):
    def boom(m):
        raise OSError("network down")

    monkeypatch.setattr(relay, "_sender", boom)
    ws = FakeWS()
    b, task = await start(ws)
    ws.push(msg("帮我写一首诗"))
    await until(lambda: len(ws.frames("aibot_respond_msg")) == 2)
    s = stream_of(ws.frames("aibot_respond_msg")[1])
    assert s["finish"] is True and "没能转给私人助理" in s["content"]
    await stop(task)


async def test_proactive_push_via_tool(fake_tools, owner):
    ws = FakeWS()
    b, task = await start(ws)
    r = await call_tool("me", "wecom_send", {"content": "# 每日早报\n晴 4–14℃"})
    assert r.ok and not r.data["duplicate"]
    r2 = await call_tool("me", "wecom_send", {"content": "# 每日早报\n晴 4–14℃"})
    assert r2.ok and r2.data["duplicate"]
    await until(lambda: ws.frames("aibot_send_msg"))
    await asyncio.sleep(0.05)
    sends = ws.frames("aibot_send_msg")
    assert len(sends) == 1 and sends[0]["body"]["chatid"] == OWNER
    rows = await store.queued()
    assert rows == []
    await stop(task)


async def test_push_failure_is_recorded(fake_tools, owner):
    ws = FakeWS(fail_cmds={"aibot_send_msg": 93006})
    b, task = await start(ws)
    assert (await call_tool("me", "wecom_send", {"content": "早报"})).ok
    await until(lambda: ws.frames("aibot_send_msg"))
    from app.db import get_db

    row = await until(lambda: get_db().fetchone("SELECT * FROM wecom_outbox WHERE status='failed'"))
    assert "93006" in row["error"] and "先在企业微信里给机器人发一条消息" in row["error"]
    await stop(task)


async def test_tool_refuses_when_bridge_down(owner):
    r = await call_tool("me", "wecom_send", {"content": "早报"})
    assert not r.ok and "没有在运行" in r.error
    assert await store.queued() == []


async def test_tool_requires_owner(monkeypatch):
    monkeypatch.setattr(settings, "WECOM_OWNER_USERID", "")
    r = await call_tool("me", "wecom_send", {"content": "早报"})
    assert not r.ok and "WECOM_OWNER_USERID" in r.error


async def test_tool_unknown_request(owner):
    r = await call_tool("me", "wecom_send", {"content": "答案", "request_id": "RNOPE00"})
    assert not r.ok and "找不到请求编号" in r.error


async def test_kicked_stops_run_forever(fake_tools):
    ws = FakeWS()
    b = Bridge(connect=lambda url: _ret(ws), bot_id="BOT", secret="SEC", owner=OWNER, ping_interval=3600)
    runner = asyncio.create_task(b.run_forever())
    await asyncio.wait_for(b.connected.wait(), 2)
    ws.push({"cmd": "aibot_event_callback", "headers": {"req_id": "e"},
             "body": {"msgtype": "event", "event": {"eventtype": "disconnected_event"}}})
    await asyncio.wait_for(runner, 2)


async def test_reconnects_after_drop(fake_tools, monkeypatch):
    monkeypatch.setattr(bridge_mod, "BACKOFF", (0.01,))
    conns = [FakeWS(), FakeWS()]
    made = []

    async def connect(url):
        ws = conns[len(made)]
        made.append(ws)
        return ws

    b = Bridge(connect=connect, bot_id="BOT", secret="SEC", owner=OWNER, ping_interval=3600, poll_interval=0.01)
    stop_ev = asyncio.Event()
    runner = asyncio.create_task(b.run_forever(stop_ev))
    await asyncio.wait_for(b.connected.wait(), 2)
    conns[0].incoming.put_nowait(ConnectionError("reset"))
    await until(lambda: len(made) == 2 and b.connected.is_set())
    assert len(conns[1].frames("aibot_subscribe")) == 1
    stop_ev.set()
    await stop(runner)


async def test_enter_chat_welcome(fake_tools):
    ws = FakeWS()
    b, task = await start(ws)
    ws.push({"cmd": "aibot_event_callback", "headers": {"req_id": "w1"},
             "body": {"msgtype": "event", "from": {"userid": OWNER}, "event": {"eventtype": "enter_chat"}}})
    await until(lambda: ws.frames("aibot_respond_welcome_msg"))
    assert ws.frames("aibot_respond_welcome_msg")[0]["headers"]["req_id"] == "w1"
    await stop(task)


def test_relay_message_format(monkeypatch):
    monkeypatch.setattr(settings, "RELAY_SMTP_USER", "me@163.com")
    monkeypatch.setattr(settings, "RELAY_TO", "pa@us-east-1.mail.quick.aws.com")
    m = relay.build_message("R1A2B3C", "周末去杭州玩两天，怎么安排？")
    assert m["Subject"].startswith("[私人助理·企业微信] R1A2B3C 周末去杭州")
    body = m.get_content()
    assert "来源：企业微信" in body and "请求编号：R1A2B3C" in body and "request_id 填 R1A2B3C" in body
