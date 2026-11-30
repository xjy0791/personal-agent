"""微信 ClawBot iLink 协议客户端（腾讯官方，接口 https://ilinkai.weixin.qq.com/ilink/bot/…）。

只实现文字消息需要的两个接口：
  getupdates   长轮询收消息（服务端最多挂起约 35 秒），游标 get_updates_buf
  sendmessage  发文字；必须带上最近一条来信里的 context_token，返回 {} 即成功
协议来源：Tencent/openclaw-weixin docs/protocol.md。iLink 是国内服务，直连，不走系统代理。
"""

from __future__ import annotations

import base64
import logging
import random
import re
import secrets
import time
from typing import Any

import httpx

from app import VERSION
from app.clawbot.account import base_url

PLUGIN_VERSION = (3, 0, 1)  # 服务端按 base_info.channel_version 识别插件版本（openclaw-weixin 3.x）
CHUNK_CHARS = 1800
SESSION_EXPIRED = -14
STALE_CODES = (-2, SESSION_EXPIRED)  # 会话凭证失效时 iLink 返回的错误码（-2 的 errmsg 为空或 prepare failed）

log = logging.getLogger("app.clawbot")


class ILinkError(Exception):
    def __init__(self, code: Any, message: str = "") -> None:
        super().__init__(f"{code} {message}".strip())
        self.code = code


class SessionExpired(ILinkError):
    pass


def channel_version() -> str:
    a, b, c = PLUGIN_VERSION
    return f"{a}.{b}.{c}/personal-agent-{VERSION}"


def client_version() -> str:
    a, b, c = PLUGIN_VERSION
    return str((a << 16) | (b << 8) | c)


def ret_code(resp: dict[str, Any]) -> int:
    for k in ("ret", "errcode"):
        v = resp.get(k)
        if isinstance(v, int) and v != 0:
            return v
    return 0


def md_to_text(md: str) -> str:
    """微信聊天不渲染 Markdown：链接改成“标题 网址”，去掉 #、**、` 等符号，列表改成圆点。"""
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 \2", md or "")
    s = re.sub(r"^\s{0,3}#{1,6}\s*", "", s, flags=re.M)
    s = s.replace("**", "").replace("__", "")
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"^\s*>\s?", "", s, flags=re.M)
    s = re.sub(r"^(\s*)[-*]\s+", r"\1• ", s, flags=re.M)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def chunks(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """按段落切成多条，每条不超过 limit 字。"""
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    out: list[str] = []
    cur = ""
    for para in text.split("\n"):
        while len(para) > limit:
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[:limit])
            para = para[limit:]
        candidate = f"{cur}\n{para}" if cur else para
        if len(candidate) > limit:
            out.append(cur)
            cur = para
        else:
            cur = candidate
    if cur.strip():
        out.append(cur)
    return [c for c in (x.strip() for x in out) if c]


class ILinkClient:
    def __init__(self, account: dict[str, Any], http: httpx.AsyncClient | None = None) -> None:
        self.base = base_url(account)
        self.token = str(account["bot_token"])
        self.http = http or httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(15.0, read=60.0))
        self.last_send_tokenless = False  # 最近一次发送是否用了降级（不带凭证）方式

    async def close(self) -> None:
        await self.http.aclose()

    def headers(self) -> dict[str, str]:
        uin = base64.b64encode(str(random.getrandbits(32)).encode()).decode()
        return {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "Authorization": f"Bearer {self.token}",
            "X-WECHAT-UIN": uin,
            "iLink-App-Id": "bot",
            "iLink-App-ClientVersion": client_version(),
        }

    async def post(self, path: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:  # noqa: ASYNC109
        payload = {**body, "base_info": {"channel_version": channel_version(), "bot_agent": f"PersonalAgent/{VERSION}"}}
        resp = await self.http.post(f"{self.base}/ilink/bot/{path}", json=payload, headers=self.headers(),
                                    timeout=timeout)
        resp.raise_for_status()
        if not resp.content:
            return {}
        try:
            data = resp.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    async def get_updates(self, cursor: str, timeout: float = 45.0) -> dict[str, Any]:  # noqa: ASYNC109
        try:
            data = await self.post("getupdates", {"get_updates_buf": cursor or ""}, timeout)
        except httpx.ReadTimeout:
            return {"ret": 0, "msgs": [], "get_updates_buf": cursor}
        code = ret_code(data)
        if code == SESSION_EXPIRED:
            raise SessionExpired(code, str(data.get("errmsg") or "登录已过期"))
        if code:
            raise ILinkError(code, str(data.get("errmsg") or ""))
        return data

    async def _send_part(self, to_user: str, context_token: str, part: str) -> None:
        msg: dict[str, Any] = {
            "from_user_id": "",
            "to_user_id": to_user,
            "client_id": f"personal-agent:{int(time.time() * 1000)}-{secrets.token_hex(4)}",
            "message_type": 2,
            "message_state": 2,
            "item_list": [{"type": 1, "text_item": {"text": part}}],
        }
        if context_token:
            msg["context_token"] = context_token
        data = await self.post("sendmessage", {"msg": msg}, 20)
        code = ret_code(data)
        if code == SESSION_EXPIRED:
            raise SessionExpired(code, str(data.get("errmsg") or "登录已过期"))
        if code:
            raise ILinkError(code, str(data.get("errmsg") or ""))

    async def send_text(self, to_user: str, context_token: str, text: str) -> int:
        """发文字（自动切分长消息），返回发送的条数；失败抛 ILinkError。

        会话凭证（context_token）在主人一段时间（实测约 24 小时）没有发来新消息后失效，此时 iLink 返回 -2
        （prepare failed）或 -14。先试一次不带凭证的发送：其他项目报告 iLink 有时放行；2026-11-30 实测本账号
        不放行（仍然 -2），这时只能等主人在微信里发一条消息换新凭证（桥接程序会自动补发漏掉的最新播报）。
        降级后仍然 -14，说明机器人登录本身过期了，需要重新扫码。
        """
        self.last_send_tokenless = not context_token
        token = context_token
        parts = chunks(text)
        for part in parts:
            try:
                await self._send_part(to_user, token, part)
            except ILinkError as e:
                if not token or e.code not in STALE_CODES:
                    raise
                log.info("会话凭证已失效（%s），改用不带凭证的方式发送", e.code)
                token = ""
                self.last_send_tokenless = True
                await self._send_part(to_user, "", part)
        return len(parts)
