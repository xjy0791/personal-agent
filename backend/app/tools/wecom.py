"""企业微信工具：让 Quick 通过企业微信智能机器人给主人发消息（主动推送早报，或回复从企业微信转来的问题）。

只写入本地发件箱，由桥接程序（python -m app.wecom）发出；收件人固定为 .env 里的 WECOM_OWNER_USERID，
Quick 无法指定其他收件人。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.config import settings
from app.tools.registry import ToolResult, tool
from app.utils import now_cn
from app.wecom import store

MAX_CHARS = 6000  # 企业微信 markdown 上限 20480 字节，中文约 3 字节/字，留余量


class WecomSendArgs(BaseModel):
    content: str = Field(description="消息正文，Markdown 格式（标题、粗体、列表、链接）", min_length=1)
    request_id: str | None = Field(
        None, description="回复企业微信转来的问题时填写邮件里的“请求编号”（如 R1A2B3C）；主动推送（如早报）不填")


@tool(
    "wecom_send",
    "通过企业微信给用户本人发消息。两种用法：1）邮件里写明“来源：企业微信”并给出请求编号时，回答完问题后"
    "带上 request_id 调用一次，把答案发回企业微信；2）每日早报生成后不带 request_id 调用一次，推送完整早报。"
    "收件人固定是用户本人；不要用于普通对话回复，也不要拆成多条发送。",
    WecomSendArgs,
)
async def wecom_send(uid: str, args: WecomSendArgs) -> ToolResult:
    if not settings.WECOM_OWNER_USERID.strip():
        return ToolResult(ok=False, error="还没有配置企业微信机器人（backend/.env 里的 WECOM_OWNER_USERID 为空），本次未发送")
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
        if created is None or store._now() - created > store.REPLY_WINDOW:
            return ToolResult(ok=False, error=f"请求 {rid} 已超过 24 小时，企业微信不允许再回复")
        oid, dup = await store.enqueue(content, request_id=rid)
        if not dup:
            await store.set_request(rid, status="answer_queued")
        note = "已提交，几秒内会发到企业微信" if alive else "桥接程序暂时没在运行，消息已排队，桥接程序启动后发出"
    else:
        if not alive:
            return ToolResult(ok=False, error=(
                "企业微信桥接程序没有在运行（最近心跳：" + (last or "无") + "），本次未发送；请改用其他方式通知用户"))
        oid, dup = await store.enqueue(content)
        note = "1 小时内已发送过相同内容，本次未重复发送" if dup else "已提交，几秒内会发到企业微信"
    return ToolResult(ok=True, data={"outbox_id": oid, "duplicate": dup, "request_id": rid, "note": note},
                      source="企业微信", as_of=now_cn().isoformat(timespec="seconds"))
