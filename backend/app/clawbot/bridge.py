"""微信 ClawBot 桥接程序：在个人微信里和私人助理对话。

    你的微信 ⇄ 微信官方 iLink 服务 (ilinkai.weixin.qq.com) ⇄ 本程序（你的电脑）⇄ 本地工具 / AWS Quick

职责：
  1. 长轮询收消息（getupdates），游标保存在本地；网络错误指数退避；登录过期（-14）时暂停 1 小时并标记，
     提示重新扫码（python scripts\\clawbot_login.py --force）。
  2. 只认主人：扫码绑定的微信号（或 .env 的 CLAWBOT_OWNER_USERID），其他人一律忽略。
  3. 快捷指令（天气、行情、新闻、早报……）直接调用本地工具，几秒内回复（Markdown 转成纯文本）。
  4. 其他问题：先回“已转给私人助理”，再发邮件给 Quick；Quick 回答后调用 wechat_send 写进发件箱，由本程序发回。
  5. 发件箱：把早报等主动推送发出去。微信的会话凭证（context_token）约 24 小时失效，失效后自动改用
     不带凭证的方式发送（见 ilink.send_text）；仍然失败会记在发件箱和 push_health 里，主人下次发消息时补发最新一条。
  6. 独立播报（BRIEF_ENABLED=true）：按时间表自己生成播报写进发件箱，不依赖 Kiro / Quick（见 briefing.py）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.clawbot import account as acct
from app.clawbot import store
from app.clawbot.ilink import ILinkClient, ILinkError, SessionExpired, md_to_text
from app.config import settings
from app.utils import utc_now_iso
from app.wecom import commands, relay

log = logging.getLogger("app.clawbot")

BACKOFF = (1, 2, 5, 10, 30, 60)
SESSION_PAUSE_S = 3600
CONFIRM_TTL = timedelta(minutes=5)
CHANNEL = "微信"
SEND_TOOL = "wechat_send"
CTX_LIFETIME_HOURS = 24  # 会话凭证的有效期（2026-11-29 至 30 的实测：23.5 小时仍可发，31.5 小时失败）
CTX_WARN_HOURS = 20  # 用了这么久之后，每条播报末尾提醒主人回复一个字续期


def extract_text(msg: dict[str, Any]) -> str | None:
    parts = []
    for item in msg.get("item_list") or []:
        t = item.get("type")
        if t == 1:
            parts.append((item.get("text_item") or {}).get("text") or "")
        elif t == 3:  # 语音：微信已转成文字时才有 text
            parts.append((item.get("voice_item") or {}).get("text") or "")
    text = " ".join(p for p in parts if p).strip()
    return text or None


class ClawBridge:
    def __init__(
        self,
        *,
        account: dict[str, Any] | None = None,
        http: httpx.AsyncClient | None = None,
        owner: str | None = None,
        uid: str | None = None,
        poll_gap: float = 0.5,
        outbox_interval: float = 2.0,
        relay_timeout: timedelta | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.account = account or acct.load_account()
        if not self.account:
            raise RuntimeError("还没有绑定 ClawBot：请先运行 python scripts\\clawbot_login.py")
        self.client = ILinkClient(self.account, http)
        self.owner = owner if owner is not None else acct.owner_id(self.account)
        self.uid = uid or settings.MCP_USER_ID
        self.poll_gap = poll_gap
        self.outbox_interval = outbox_interval
        self.relay_timeout = relay_timeout or timedelta(minutes=settings.RELAY_TIMEOUT_MIN)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.sleep = sleep
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._confirm: dict[str, tuple[commands.Confirm, datetime]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._first_poll_logged = False

    # ------------------------------------------------------------ 发送
    async def send(self, to_user: str, ctx: str, markdown: str) -> None:
        await self.client.send_text(to_user, ctx, md_to_text(markdown))

    async def reply(self, to_user: str, ctx: str, markdown: str) -> bool:
        try:
            await self.send(to_user, ctx, markdown)
            return True
        except (ILinkError, httpx.HTTPError) as e:
            log.warning("回复微信失败：%r", e)
            return False

    # ------------------------------------------------------------ 收消息
    async def poll_once(self) -> int:
        cursor = await store.get_state("cursor", "")
        data = await self.client.get_updates(cursor)
        new_cursor = data.get("get_updates_buf")
        if new_cursor and new_cursor != cursor:
            await store.set_state("cursor", new_cursor)
        await store.heartbeat()
        if await store.get_state("session_expired"):
            await store.del_state("session_expired")
            log.info("ClawBot 登录已恢复")
        msgs = data.get("msgs") or []
        if msgs:
            log.info("收到 %d 条微信消息", len(msgs))
        elif not self._first_poll_logged:
            log.info("已连上微信 iLink 服务，等待消息……")
        self._first_poll_logged = True
        for m in msgs:
            self._spawn(self.on_message(m))
        return len(msgs)

    async def poll_loop(self, stop: asyncio.Event) -> None:
        attempt = 0
        while not stop.is_set():
            try:
                await self.poll_once()
                attempt = 0
                delay: float = self.poll_gap
            except SessionExpired:
                await store.set_state("session_expired", utc_now_iso())
                log.error("ClawBot 登录已过期：请运行 python scripts\\clawbot_login.py --force 重新扫码；1 小时后再试")
                delay = SESSION_PAUSE_S
            except (ILinkError, httpx.HTTPError, OSError) as e:
                delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
                attempt += 1
                log.warning("收消息失败：%r；%s 秒后重试", e, delay)
            except Exception:  # noqa: BLE001 - 任何意外都不能让收消息循环退出
                delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
                attempt += 1
                log.exception("收消息出错（%s 秒后重试）", delay)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _duplicate(self, mid: Any) -> bool:
        if mid in (None, ""):
            return False
        key = str(mid)
        if key in self._seen:
            return True
        self._seen[key] = None
        while len(self._seen) > 2000:
            self._seen.popitem(last=False)
        return False

    async def on_message(self, m: dict[str, Any]) -> None:
        if m.get("message_type") != 1:  # 只处理用户发来的消息（2 是机器人自己发的）
            return
        if self._duplicate(m.get("message_id") or m.get("client_id")):
            return
        sender = str(m.get("from_user_id") or "")
        ctx = str(m.get("context_token") or "")
        try:
            if not self.owner:
                log.warning("收到 %s 的消息，但还不知道主人是谁", sender)
                await self.reply(sender, ctx, f"你好！你的微信 ID 是 {sender}。\n请把它填入 backend\\.env 的 "
                                              "CLAWBOT_OWNER_USERID，然后重启桥接程序。设置之前我不会执行任何指令。")
                return
            if sender != self.owner:
                log.warning("忽略非主人 %s 的消息", sender)
                return
            if ctx:
                await store.set_state("owner_ctx", {"ctx": ctx, "at": utc_now_iso()})
                await store.set_state("sent_since_ctx", 0)
                missed = await store.requeue_latest_failed()  # 主人回来了：补发漏掉的最新一条播报
                if missed:
                    log.info("补发发件箱 #%s", missed)
            text = extract_text(m)
            if not text:
                await self.reply(sender, ctx, "暂时只支持文字和语音消息。发“帮助”查看快捷指令。")
                return
            await self._handle_text(sender, ctx, str(m.get("message_id") or ""), text)
        except Exception:  # noqa: BLE001
            log.exception("处理微信消息出错")
            await self.reply(sender, ctx, "⚠️ 处理出错了，请稍后再试。")

    async def _handle_text(self, sender: str, ctx: str, mid: str, text: str) -> None:
        pending = self._confirm.pop(sender, None)
        if pending and pending[1] > self.clock():
            if text.strip() in ("确认", "确定", "是", "好", "yes", "y", "Y"):
                await self.reply(sender, ctx, await commands.apply_setting(self.uid, pending[0]))
                return
            if text.strip() in ("取消", "不", "否", "no", "n"):
                await self.reply(sender, ctx, "已取消。")
                return
        action = await commands.run(self.uid, text)
        if isinstance(action, commands.Reply):
            await self.reply(sender, ctx, action.text)
        elif isinstance(action, commands.Confirm):
            self._confirm[sender] = (action, self.clock() + CONFIRM_TTL)
            await self.reply(sender, ctx, action.prompt)
        elif self._local_llm_ready():
            await self._answer_locally(sender, ctx, action.question)
        else:
            await self._relay(sender, ctx, mid, action.question)

    @staticmethod
    def _local_llm_ready() -> bool:
        return settings.llm_ready()

    async def _answer_locally(self, sender: str, ctx: str, question: str) -> None:
        """用本地配置的大模型回答追问：模型自己调用新闻详情、读原文等工具，整理后回复。"""
        from app.agent.core import AgentError, chat  # 延迟导入：没配置大模型时不加载

        await self.reply(sender, ctx, "🔎 正在查找资料并整理，请稍等……")
        try:
            answer = await chat(self.uid, question, session_id="wechat")
        except AgentError as e:
            log.warning("本地模型回答失败：%s", e)
            await self.reply(sender, ctx, f"⚠️ 没能回答：{e}")
            return
        await self.reply(sender, ctx, answer)

    async def _relay(self, sender: str, ctx: str, mid: str, question: str) -> None:
        if not relay.configured():
            await self.reply(sender, ctx, "✅ 收到，推送已续期 24 小时。\n"
                                          "这个问题需要大模型回答，但还没有配置（.env 里的 LLM_PROVIDERS）。\n"
                                          "现在可以用快捷指令，发“帮助”查看。")
            return
        rid = await store.new_request(req_id=mid or "-", userid=sender, chatid=None, chattype="single",
                                      question=question, ctx=ctx)
        await self.reply(sender, ctx, f"⏳ 已转给私人助理（编号 {rid}），通常 1–3 分钟回复。")
        try:
            await relay.send(rid, question, channel=CHANNEL, tool=SEND_TOOL)
        except relay.RelayError as e:
            await store.set_request(rid, status="failed")
            await self.reply(sender, ctx, f"⚠️ 没能转给私人助理：{e}")

    # ------------------------------------------------------------ 发件箱
    async def outbox_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.flush_outbox()
                await self.expire_requests()
                await store.heartbeat()
            except Exception:  # noqa: BLE001
                log.exception("处理发件箱出错")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.outbox_interval)

    async def _owner_ctx(self) -> str:
        st = await store.get_state("owner_ctx") or {}
        return str(st.get("ctx") or "")

    async def flush_outbox(self) -> None:
        for row in await store.queued():
            try:
                if row["request_id"]:
                    ok, err = await self._deliver_answer(row)
                else:
                    ok, err = await self._push_owner(row["content"])
            except SessionExpired:
                await store.set_state("session_expired", utc_now_iso())
                ok, err = False, "ClawBot 登录已过期，需要重新扫码"
            except (ILinkError, httpx.HTTPError) as e:
                ok, err = False, f"微信返回错误：{e}"
            await store.mark_outbox(row["id"], "sent" if ok else "failed", err)
            age = await self._ctx_age_hours()
            sent_since = int(await store.get_state("sent_since_ctx", 0) or 0) + (1 if ok else 0)
            await store.set_state("sent_since_ctx", sent_since)
            # 记下失败时凭证的年龄和已发条数，用来判断失效规则是按时间还是按条数
            await store.set_state("push_health", {
                "ok": ok, "at": utc_now_iso(), "error": err, "tokenless": self.client.last_send_tokenless,
                "ctx_age_h": None if age is None else round(age, 1), "sent_since_ctx": sent_since})
            if not ok:
                log.warning("发件箱 #%s 发送失败：%s", row["id"], err)

    async def _push_owner(self, content: str) -> tuple[bool, str | None]:
        if not self.owner:
            return False, "还不知道主人的微信 ID"
        # 没有凭证（从没收到过主人的消息）或凭证过期时，ILinkClient 会先试不带凭证的方式发送
        age = await self._ctx_age_hours()
        if age is not None and age >= CTX_WARN_HOURS:
            content += (f"\n\n⚠ 微信推送凭证已用了 {int(age)} 小时，约 {CTX_LIFETIME_HOURS} 小时后会失效。"
                        "回复任意一个字（如“1”）即可续期，不回复推送会暂停。")
        await self.send(self.owner, await self._owner_ctx(), content)
        return True, None

    async def _ctx_age_hours(self) -> float | None:
        st = await store.get_state("owner_ctx") or {}
        at = store.parse_ts(st.get("at"))
        return None if at is None else (self.clock() - at).total_seconds() / 3600

    async def _deliver_answer(self, row: dict[str, Any]) -> tuple[bool, str | None]:
        req = await store.get_request(row["request_id"])
        if req is None:
            return False, "请求不存在"
        header = f"私人助理回复（{req['id']}：{req['question'][:20]}）\n\n"
        ctx = await self._owner_ctx() or req["ctx"] or ""
        try:
            await self.send(req["userid"], ctx, header + row["content"])
        except ILinkError:
            if req["ctx"] and req["ctx"] != ctx:  # 最新凭证不行就用提问时的凭证再试一次
                await self.send(req["userid"], req["ctx"], header + row["content"])
            else:
                raise
        await store.set_request(req["id"], status="answered", answered_at=utc_now_iso())
        return True, None

    async def expire_requests(self) -> None:
        now = self.clock()
        for req in await store.open_requests():
            if req["status"] != "pending":
                continue
            created = store.parse_ts(req["created_at"]) or now
            if now - created < self.relay_timeout:
                continue
            await store.set_request(req["id"], status="expired")
            minutes = int(self.relay_timeout.total_seconds() // 60)
            ctx = await self._owner_ctx() or req["ctx"] or ""
            await self.reply(req["userid"], ctx,
                             f"⚠️ 私人助理 {minutes} 分钟内没有回复 {req['id']}（{req['question'][:20]}）。"
                             "可能是电脑离线或 Quick 没收到邮件，可以稍后重新发送问题。")

    # ------------------------------------------------------------ 运行
    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        log.info("微信 ClawBot 桥接已启动，主人：%s", self.owner or "（未知，等待第一条消息）")
        loops = [self.poll_loop(stop), self.outbox_loop(stop)]
        if settings.BRIEF_ENABLED:
            from app.clawbot import briefing  # 延迟导入：不用独立播报时不加载

            loops.append(briefing.brief_loop(stop, self.uid))
            from app.clawbot import alerts

            loops.append(alerts.alert_loop(stop, self.uid))
        try:
            await asyncio.gather(*loops)
        finally:
            await self.drain()
            await self.client.close()
