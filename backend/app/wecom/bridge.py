"""企业微信智能机器人桥接程序（长连接模式）。

    你的企业微信 ⇄ 企业微信官方服务器 (wss://openws.work.weixin.qq.com) ⇄ 本程序（你的电脑）⇄ 本地工具 / AWS Quick

职责：
  1. 保持长连接：订阅（aibot_subscribe）、每 30 秒心跳（ping）、断线指数退避重连；被新连接踢下线时退出，不互相抢连接。
  2. 只认主人：只处理 WECOM_OWNER_USERID 发来的消息，其他人一律忽略。
  3. 快捷指令（天气、行情、新闻、早报……）直接调用本地工具，几秒内回复。
  4. 其他问题：先回一条“已转给私人助理”的流式消息，再发邮件给 Quick；答案写进发件箱后，
     10 分钟内用同一条流式消息补全，超过 10 分钟改为单独推送一条。
  5. 发件箱：把 Quick 通过 wecom_send 写入的消息（早报、回答）发出去。

协议见 https://developer.work.weixin.qq.com/document/path/101463 （智能机器人长连接）。
企业微信限制：每个会话 30 条/分钟、1000 条/小时；收到消息后 24 小时内可以回复；主动推送前用户需先给机器人发过消息。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from app.config import settings
from app.utils import utc_now_iso
from app.wecom import commands, relay, store

log = logging.getLogger("app.wecom")

STREAM_LIMIT = timedelta(minutes=9, seconds=30)  # 官方：流式消息需在 10 分钟内结束
BACKOFF = (1, 2, 5, 10, 30, 60)
AUTH_RETRY_S = 300  # 订阅接口有频率保护，凭证错误时不要频繁重试
CONFIRM_TTL = timedelta(minutes=5)
STREAM_MAX_CHARS = 6000
WELCOME = "你好，我是你的私人助理。发“帮助”查看快捷指令；其他问题直接发给我。"


class Transport(Protocol):
    async def send(self, data: str) -> None: ...
    async def recv(self) -> str: ...
    async def close(self) -> None: ...


Connect = Callable[[str], Awaitable[Transport]]


async def default_connect(url: str) -> Transport:
    import websockets  # 延迟导入：只有桥接程序需要这个依赖

    return await websockets.connect(url, ping_interval=None, max_size=4 * 1024 * 1024, open_timeout=15)


class Kicked(Exception):
    """同一个机器人有了新的长连接，本连接被服务端踢下线。"""


class AuthFailed(Exception):
    pass


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def extract_text(body: dict[str, Any]) -> str | None:
    mt = body.get("msgtype")
    if mt == "text":
        return (body.get("text") or {}).get("content")
    if mt == "voice":  # 企业微信已把语音转成文字
        return (body.get("voice") or {}).get("content")
    if mt == "mixed":
        items = (body.get("mixed") or {}).get("msg_item") or []
        parts = [(i.get("text") or {}).get("content", "") for i in items if i.get("msgtype") == "text"]
        return " ".join(p for p in parts if p) or None
    return None


def _clip(text: str) -> str:
    return text if len(text) <= STREAM_MAX_CHARS else text[:STREAM_MAX_CHARS] + "\n\n…（内容过长，已截断）"


class Bridge:
    def __init__(
        self,
        *,
        connect: Connect = default_connect,
        url: str | None = None,
        bot_id: str | None = None,
        secret: str | None = None,
        owner: str | None = None,
        uid: str | None = None,
        poll_interval: float = 2.0,
        ping_interval: float = 30.0,
        ack_timeout: float = 10.0,
        relay_timeout: timedelta | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.connect = connect
        self.url = url or settings.WECOM_WS_URL
        self.bot_id = (bot_id if bot_id is not None else settings.WECOM_BOT_ID).strip()
        self.secret = (secret if secret is not None else settings.WECOM_BOT_SECRET).strip()
        self.owner = (owner if owner is not None else settings.WECOM_OWNER_USERID).strip()
        self.uid = uid or settings.MCP_USER_ID
        self.poll_interval = poll_interval
        self.ping_interval = ping_interval
        self.ack_timeout = ack_timeout
        self.relay_timeout = relay_timeout or timedelta(minutes=settings.WECOM_RELAY_TIMEOUT_MIN)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.ws: Transport | None = None
        self.connected = asyncio.Event()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_users: dict[str, int] = {}
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._confirm: dict[str, tuple[commands.Confirm, datetime]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------ 发送与回执
    async def request(self, cmd: str, body: dict[str, Any] | None = None, *, req_id: str | None = None,
                      timeout: float | None = None) -> dict[str, Any]:  # noqa: ASYNC109
        """发一帧并等待同 req_id 的回执。同一 req_id 的多次发送串行进行（流式消息多次刷新共用回调的 req_id）。"""
        if self.ws is None:
            raise ConnectionError("未连接企业微信")
        rid = req_id or new_id(cmd)
        lock = self._locks.setdefault(rid, asyncio.Lock())
        self._lock_users[rid] = self._lock_users.get(rid, 0) + 1
        try:
            async with lock:
                fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
                self._pending[rid] = fut
                frame: dict[str, Any] = {"cmd": cmd, "headers": {"req_id": rid}}
                if body is not None:
                    frame["body"] = body
                try:
                    await self.ws.send(json.dumps(frame, ensure_ascii=False))
                    return await asyncio.wait_for(fut, timeout or self.ack_timeout)
                finally:
                    self._pending.pop(rid, None)
        finally:
            self._lock_users[rid] -= 1
            if self._lock_users[rid] <= 0:
                self._lock_users.pop(rid, None)
                self._locks.pop(rid, None)

    async def respond_stream(self, req_id: str, stream_id: str, content: str, finish: bool) -> dict[str, Any]:
        body = {"msgtype": "stream", "stream": {"id": stream_id, "finish": finish, "content": _clip(content)}}
        return await self.request("aibot_respond_msg", body, req_id=req_id)

    async def reply_text(self, req_id: str, content: str) -> bool:
        ack = await self.respond_stream(req_id, new_id("s"), content, True)
        if ack.get("errcode", 0) != 0:
            log.warning("回复失败：%s %s", ack.get("errcode"), ack.get("errmsg"))
            return False
        return True

    async def send_markdown(self, *, userid: str, chatid: str | None, chattype: str, content: str) -> dict[str, Any]:
        group = chattype == "group" and bool(chatid)
        body = {"chatid": chatid if group else userid, "chat_type": 2 if group else 1,
                "msgtype": "markdown", "markdown": {"content": _clip(content)}}
        return await self.request("aibot_send_msg", body)

    # ------------------------------------------------------------ 连接生命周期
    async def subscribe(self) -> None:
        ack = await self.request("aibot_subscribe", {"bot_id": self.bot_id, "secret": self.secret}, timeout=15)
        if ack.get("errcode", 0) != 0:
            raise AuthFailed(f"订阅失败：{ack.get('errcode')} {ack.get('errmsg')}")

    async def session(self) -> None:
        """一次连接的完整生命周期；连接断开时抛异常或返回。"""
        self.ws = await self.connect(self.url)
        reader = asyncio.create_task(self._reader())
        workers: list[asyncio.Task[Any]] = []
        try:
            await self.subscribe()
            await store.heartbeat()
            self.connected.set()
            log.info("企业微信长连接已建立，主人 userid：%s", self.owner or "（未设置）")
            workers = [asyncio.create_task(self._pinger()), asyncio.create_task(self._outbox_loop())]
            done, _ = await asyncio.wait([reader, *workers], return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                exc = t.exception()
                if exc is not None:
                    raise exc
        finally:
            self.connected.clear()
            for t in [reader, *workers]:
                t.cancel()
            for t in [reader, *workers]:
                with contextlib.suppress(BaseException):
                    await t
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("连接已断开"))
            ws, self.ws = self.ws, None
            if ws is not None:
                with contextlib.suppress(Exception):
                    await ws.close()

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        attempt = 0
        while not stop.is_set():
            delay: float
            try:
                await self.session()
                attempt, delay = 0, BACKOFF[0]
            except Kicked:
                log.error("同一个机器人在别处建立了新连接，本程序退出（避免互相抢连接）")
                return
            except AuthFailed as e:
                log.error("%s。请检查 WECOM_BOT_ID / WECOM_BOT_SECRET；%d 秒后重试", e, AUTH_RETRY_S)
                delay = AUTH_RETRY_S
            except Exception as e:  # noqa: BLE001 - 网络问题一律重连
                delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
                attempt += 1
                log.warning("企业微信连接中断：%r；%s 秒后重连", e, delay)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)
        await self.drain()

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ------------------------------------------------------------ 接收
    async def _reader(self) -> None:
        assert self.ws is not None
        while True:
            raw = await self.ws.recv()
            try:
                frame = json.loads(raw)
            except (TypeError, ValueError):
                log.warning("收到无法解析的数据，已忽略")
                continue
            cmd = frame.get("cmd")
            rid = (frame.get("headers") or {}).get("req_id")
            if cmd == "aibot_event_callback":
                event = ((frame.get("body") or {}).get("event") or {}).get("eventtype")
                if event == "disconnected_event":
                    raise Kicked()
                self._spawn(self._on_event(frame))
            elif cmd == "aibot_msg_callback":
                self._spawn(self._on_message(frame))
            elif rid and rid in self._pending:
                fut = self._pending[rid]
                if not fut.done():
                    fut.set_result(frame)
            elif cmd:
                log.debug("忽略未处理的命令：%s", cmd)

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _duplicate(self, msgid: str | None) -> bool:
        if not msgid:
            return False
        if msgid in self._seen:
            return True
        self._seen[msgid] = None
        while len(self._seen) > 1000:
            self._seen.popitem(last=False)
        return False

    async def _on_event(self, frame: dict[str, Any]) -> None:
        body = frame.get("body") or {}
        userid = (body.get("from") or {}).get("userid", "")
        event = (body.get("event") or {}).get("eventtype")
        if event == "enter_chat" and (not self.owner or userid == self.owner):
            with contextlib.suppress(Exception):
                await self.request("aibot_respond_welcome_msg", {"msgtype": "text", "text": {"content": WELCOME}},
                                   req_id=(frame.get("headers") or {}).get("req_id"))

    async def _on_message(self, frame: dict[str, Any]) -> None:
        req_id = (frame.get("headers") or {}).get("req_id") or ""
        body = frame.get("body") or {}
        if self._duplicate(body.get("msgid")):
            return
        userid = (body.get("from") or {}).get("userid", "")
        chattype = body.get("chattype") or "single"
        chatid = body.get("chatid")
        try:
            if not self.owner:
                log.warning("收到 userid=%s 的消息，但还没有设置 WECOM_OWNER_USERID", userid)
                if chattype == "single":
                    await self.reply_text(req_id, f"你好！你的 userid 是 `{userid}`。\n请把它填入 backend\\.env 的 "
                                                  "WECOM_OWNER_USERID，然后重启桥接程序。设置之前我不会执行任何指令。")
                return
            if userid != self.owner:
                log.warning("忽略非主人 userid=%s 的消息", userid)
                return
            await store.set_state("owner_last_message", utc_now_iso())
            if chattype == "single":
                await store.set_state("owner_chat_open", True)  # 主人给机器人发过消息，之后才能主动推送
            text = extract_text(body)
            if not text or not text.strip():
                await self.reply_text(req_id, "暂时只支持文字和语音消息。发“帮助”查看快捷指令。")
                return
            await self._handle_text(req_id, userid, chatid, chattype, text)
        except (ConnectionError, TimeoutError) as e:
            log.warning("回复企业微信消息时连接异常：%r", e)
        except Exception:  # noqa: BLE001
            log.exception("处理企业微信消息出错")
            with contextlib.suppress(Exception):
                await self.reply_text(req_id, "⚠️ 处理出错了，请稍后再试。")

    async def _handle_text(self, req_id: str, userid: str, chatid: str | None, chattype: str, text: str) -> None:
        pending = self._confirm.pop(userid, None)
        if pending and pending[1] > self.clock():
            if text.strip() in ("确认", "确定", "是", "好", "yes", "y", "Y"):
                await self.reply_text(req_id, await commands.apply_setting(self.uid, pending[0]))
                return
            if text.strip() in ("取消", "不", "否", "no", "n"):
                await self.reply_text(req_id, "已取消。")
                return
        action = await commands.run(self.uid, text)
        if isinstance(action, commands.Reply):
            await self.reply_text(req_id, action.text)
        elif isinstance(action, commands.Confirm):
            self._confirm[userid] = (action, self.clock() + CONFIRM_TTL)
            await self.reply_text(req_id, action.prompt)
        else:
            await self._relay(req_id, userid, chatid, chattype, action.question)

    async def _relay(self, req_id: str, userid: str, chatid: str | None, chattype: str, question: str) -> None:
        if not relay.configured():
            await self.reply_text(req_id, "这个问题需要交给私人助理回答，但还没有配置邮件转发（.env 里的 RELAY_* 项）。\n"
                                          "现在可以用快捷指令，发“帮助”查看。")
            return
        sid = new_id("s")
        rid = await store.new_request(req_id=req_id, userid=userid, chatid=chatid, chattype=chattype,
                                      question=question, stream_id=sid)
        await self.respond_stream(req_id, sid, f"⏳ 已转给私人助理（编号 {rid}），通常 1–3 分钟回复……", False)
        try:
            await relay.send(rid, question)
        except relay.RelayError as e:
            await store.set_request(rid, status="failed", stream_closed=1)
            await self.respond_stream(req_id, sid, f"⚠️ 没能转给私人助理：{e}", True)

    # ------------------------------------------------------------ 后台循环
    async def _pinger(self) -> None:
        fails = 0
        while True:
            await asyncio.sleep(self.ping_interval)
            try:
                await self.request("ping")
                fails = 0
                await store.heartbeat()
            except TimeoutError:
                fails += 1
                if fails >= 2:
                    raise ConnectionError("心跳连续超时") from None

    async def _outbox_loop(self) -> None:
        while True:
            await self.flush_outbox()
            await self.expire_requests()
            await asyncio.sleep(self.poll_interval)

    async def flush_outbox(self) -> None:
        for row in await store.queued():
            try:
                if row["request_id"]:
                    ok, err = await self._deliver_answer(row)
                else:
                    ok, err = await self._push_owner(row["content"])
            except TimeoutError:
                ok, err = False, "企业微信没有响应（超时）"
            await store.mark_outbox(row["id"], "sent" if ok else "failed", err)
            if not ok:
                log.warning("发件箱 #%s 发送失败：%s", row["id"], err)

    async def _push_owner(self, content: str) -> tuple[bool, str | None]:
        if not self.owner:
            return False, "未设置 WECOM_OWNER_USERID"
        ack = await self.send_markdown(userid=self.owner, chatid=None, chattype="single", content=content)
        if ack.get("errcode", 0) == 0:
            return True, None
        hint = "" if await store.get_state("owner_chat_open") else "（请先在企业微信里给机器人发一条消息，之后才能主动推送）"
        return False, f"{ack.get('errcode')} {ack.get('errmsg')}{hint}"

    async def _deliver_answer(self, row: dict[str, Any]) -> tuple[bool, str | None]:
        req = await store.get_request(row["request_id"])
        if req is None:
            return False, "请求不存在"
        created = store.parse_ts(req["created_at"]) or self.clock()
        content = row["content"]
        if req["stream_id"] and not req["stream_closed"] and self.clock() - created < STREAM_LIMIT:
            ack = await self.respond_stream(req["req_id"], req["stream_id"], content, True)
            if ack.get("errcode", 0) == 0:
                await store.set_request(req["id"], status="answered", answered_at=utc_now_iso(), stream_closed=1)
                return True, None
            log.info("流式补全失败（%s），改为单独推送", ack.get("errmsg"))
        header = f"**私人助理回复**（{req['id']}：{req['question'][:20]}）\n\n"
        ack = await self.send_markdown(userid=req["userid"], chatid=req["chatid"], chattype=req["chattype"],
                                       content=header + content)
        if ack.get("errcode", 0) == 0:
            await store.set_request(req["id"], status="answered", answered_at=utc_now_iso())
            return True, None
        return False, f"{ack.get('errcode')} {ack.get('errmsg')}"

    async def expire_requests(self) -> None:
        now = self.clock()
        for req in await store.open_requests():
            created = store.parse_ts(req["created_at"]) or now
            age = now - created
            if req["status"] != "pending":
                continue
            if req["stream_id"] and not req["stream_closed"] and age >= STREAM_LIMIT:
                with contextlib.suppress(TimeoutError):
                    await self.respond_stream(req["req_id"], req["stream_id"],
                                              f"⏳ 私人助理还在处理（编号 {req['id']}），完成后会单独发给你。", True)
                await store.set_request(req["id"], stream_closed=1)
            if age >= self.relay_timeout:
                await store.set_request(req["id"], status="expired")
                minutes = int(self.relay_timeout.total_seconds() // 60)
                with contextlib.suppress(TimeoutError):
                    await self.send_markdown(
                        userid=req["userid"], chatid=req["chatid"], chattype=req["chattype"],
                        content=f"⚠️ 私人助理 {minutes} 分钟内没有回复 {req['id']}（{req['question'][:20]}）。"
                                "可能是电脑离线或 Quick 没收到邮件，可以稍后重新发送问题。")
