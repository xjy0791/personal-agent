"""微信 ClawBot 工具：让 Quick 给主人的个人微信发消息（主动推送早报，或回复从微信转来的问题）。

只写入本地发件箱，由桥接程序（python -m app.clawbot）发出；收件人固定为扫码绑定的主人，Quick 无法指定其他人。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.clawbot import account as acct
from app.clawbot import store
from app.tools.registry import ToolResult, tool
from app.utils import now_cn

MAX_CHARS = 6000


class WechatSendArgs(BaseModel):
    content: str = Field(description="消息正文。微信不显示 Markdown，会自动转成纯文本；请用短段落和“• ”列表", min_length=1)
    request_id: str | None = Field(
        None, description="回复微信转来的问题时填写邮件里的“请求编号”（如 R1A2B3C）；主动推送（如早报）不填")


@tool(
    "wechat_send",
    "通过微信 ClawBot 给用户本人的微信发消息。两种用法：1）邮件里写明“来源：微信”并给出请求编号时，回答完问题后"
    "带上 request_id 调用一次，把答案发回微信；2）每日早报生成后不带 request_id 调用一次，推送完整早报。"
    "收件人固定是用户本人；不要用于普通对话回复，也不要拆成多条发送（过长会自动分段）。",
    WechatSendArgs,
)
async def wechat_send(uid: str, args: WechatSendArgs) -> ToolResult:
    account = acct.load_account()
    if not account:
        return ToolResult(ok=False, error="还没有绑定微信 ClawBot（需要在电脑上运行 scripts\\clawbot_login.py 扫码），本次未发送")
    if await store.get_state("session_expired"):
        return ToolResult(ok=False, error="微信 ClawBot 登录已过期，需要重新扫码（clawbot_login.py --force），本次未发送")
    content = args.content.strip()
    if len(content) > MAX_CHARS:
        content = content[:MAX_CHARS] + "\n\n…（内容过长，已截断，完整内容请在 Quick 中查看）"
    alive, last = await store.bridge_alive()
    rid = (args.request_id or "").strip().upper() or None

    if rid:
        req = await store.get_request(rid)
        if req is None:
            return ToolResult(ok=False, error=f"找不到请求编号 {rid}，本次未发送")
        if req["status"] not in ("pending", "answer_queued"):
            return ToolResult(ok=False, error=f"请求 {rid} 已经回复过或已过期（状态：{req['status']}），本次未发送")
        created = store.parse_ts(req["created_at"])
        if created is None or store.now_utc() - created > store.REPLY_WINDOW:
            return ToolResult(ok=False, error=f"请求 {rid} 已超过 24 小时，不能再回复")
        oid, dup = await store.enqueue(content, request_id=rid)
        if not dup:
            await store.set_request(rid, status="answer_queued")
        note = "已提交，几秒内会发到微信" if alive else "微信桥接程序暂时没在运行，消息已排队，启动后发出"
    else:
        if not alive:
            return ToolResult(ok=False, error=(
                "微信桥接程序没有在运行（最近心跳：" + (last or "无") + "），本次未发送；请改用其他方式通知用户"))
        oid, dup = await store.enqueue(content)
        note = "1 小时内已发送过相同内容，本次未重复发送" if dup else "已提交，几秒内会发到微信"
        health = await store.get_state("push_health") or {}
        if health.get("ok") is False:
            note += f"；注意：上一次推送失败了（{health.get('error')}），请告诉用户在微信里给 ClawBot 发一句话"
    return ToolResult(ok=True, data={"outbox_id": oid, "duplicate": dup, "request_id": rid, "note": note},
                      source="微信 ClawBot", as_of=now_cn().isoformat(timespec="seconds"))
