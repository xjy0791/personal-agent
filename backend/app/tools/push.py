"""微信推送：把早报等内容发到用户的个人微信（经第三方免费推送服务中转）。

支持三家服务，在 .env 里填其中一个即可（都填时按 WECHAT_PUSH_PROVIDER 指定，未指定按下面顺序取第一个）：
    SERVERCHAN_SENDKEY   Server酱 Turbo：免实名，每天 5 条免费（早报够用）
    PUSHPLUS_TOKEN       pushplus 推送加：需实名认证，实名后微信渠道每天 200 次
    WXPUSHER_SPT         WxPusher 极简推送：免费，扫码获取 SPT

保护措施：
  * 额度：每家服务在 config/quotas.yaml 里有自设上限（低于免费额度）。
  * 去重：同样的标题和正文 1 小时内只发一次（Quick 重试时不会重复推送、不浪费额度）。
  * 每次推送都写入 push_log 表，便于排查“为什么没收到”。
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import timedelta
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from app import http
from app.config import settings
from app.db import get_db, register_schema
from app.quota import QuotaExceeded
from app.tools.registry import ToolResult, tool
from app.utils import now_cn, to_utc_iso, utc_now_iso

log = logging.getLogger("app.push")

register_schema(
    """CREATE TABLE IF NOT EXISTS push_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT NOT NULL, title TEXT NOT NULL, digest TEXT NOT NULL,
        ok INTEGER NOT NULL, detail TEXT, created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_push_log_digest ON push_log(digest, created_at)",
)

Provider = Literal["serverchan", "pushplus", "wxpusher"]
PROVIDER_NAMES = {"serverchan": "Server酱", "pushplus": "pushplus", "wxpusher": "WxPusher"}
DEDUPE_WINDOW = timedelta(hours=1)
TITLE_MAX = 32  # Server酱标题上限 32 字；其他服务更宽，统一按最严的截断
CONTENT_MAX = 18000  # pushplus 正文上限 2 万字，留余量

PUSHPLUS_URL = "https://www.pushplus.plus/send"
WXPUSHER_URL = "https://wxpusher.zjiecode.com/api/send/message/simple-push"


class PushError(Exception):
    pass


def configured() -> list[Provider]:
    keys: list[tuple[Provider, str]] = [
        ("serverchan", settings.SERVERCHAN_SENDKEY),
        ("pushplus", settings.PUSHPLUS_TOKEN),
        ("wxpusher", settings.WXPUSHER_SPT),
    ]
    return [p for p, k in keys if k.strip()]


def pick_provider() -> Provider | None:
    avail = configured()
    wanted = settings.WECHAT_PUSH_PROVIDER.strip().lower()
    if wanted:
        return wanted if wanted in avail else None  # type: ignore[return-value]
    return avail[0] if avail else None


def digest(title: str, content: str) -> str:
    return hashlib.sha256(f"{title}\n{content}".encode()).hexdigest()[:16]


def _serverchan_url(key: str) -> str:
    """Turbo 版 SendKey（SCT 开头）走 sctapi；Server酱³ 的 SendKey（sctp<数字>t 开头）走各自的子域名。"""
    m = re.match(r"^sctp(\d+)t", key)
    if m:
        return f"https://{m.group(1)}.push.ft07.com/send/{key}.send"
    return f"https://sctapi.ftqq.com/{key}.send"


async def _send_serverchan(title: str, content: str) -> str:
    key = settings.SERVERCHAN_SENDKEY.strip()
    resp = await http.request("POST", _serverchan_url(key), data={"title": title, "desp": content}, quota="serverchan", retries=0)
    body = _json(resp)
    if resp.status_code == 200 and body.get("code") == 0:
        return str((body.get("data") or {}).get("pushid") or "")
    raise PushError(f"Server酱返回 {resp.status_code}：{body.get('message') or body.get('info') or resp.text[:200]}")


async def _send_pushplus(title: str, content: str) -> str:
    payload = {"token": settings.PUSHPLUS_TOKEN.strip(), "title": title, "content": content,
               "template": "markdown", "channel": "wechat"}
    resp = await http.request("POST", PUSHPLUS_URL, json=payload, quota="pushplus", retries=0)
    body = _json(resp)
    if body.get("code") == 200:
        return str(body.get("data") or "")
    hint = "（905 表示账号未实名认证，pushplus 要求实名后才能发送）" if body.get("code") == 905 else ""
    raise PushError(f"pushplus 返回 {body.get('code')}：{body.get('msg') or resp.text[:200]}{hint}")


async def _send_wxpusher(title: str, content: str) -> str:
    payload = {"spt": settings.WXPUSHER_SPT.strip(), "summary": title, "content": content, "contentType": 3}
    resp = await http.request("POST", WXPUSHER_URL, json=payload, quota="wxpusher", retries=0)
    body = _json(resp)
    if body.get("code") == 1000 or body.get("success") is True:
        return str(body.get("data") or "")[:100]
    raise PushError(f"WxPusher 返回 {body.get('code')}：{body.get('msg') or resp.text[:200]}")


SENDERS = {"serverchan": _send_serverchan, "pushplus": _send_pushplus, "wxpusher": _send_wxpusher}


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


async def _recently_sent(dg: str) -> bool:
    since = to_utc_iso(now_cn() - DEDUPE_WINDOW)
    n = await get_db().fetchval(
        "SELECT COUNT(*) FROM push_log WHERE digest=? AND ok=1 AND created_at>=?", (dg, since), default=0)
    return bool(n)


async def _log(provider: str, title: str, dg: str, ok: bool, detail: str) -> None:
    await get_db().execute(
        "INSERT INTO push_log(provider, title, digest, ok, detail, created_at) VALUES (?,?,?,?,?,?)",
        (provider, title, dg, int(ok), detail[:500], utc_now_iso()))


async def send(title: str, content: str) -> dict[str, Any]:
    """发送一条微信推送。返回 {provider, duplicate, id}；失败抛 PushError / QuotaExceeded。"""
    provider = pick_provider()
    if provider is None:
        wanted = settings.WECHAT_PUSH_PROVIDER.strip()
        raise PushError(
            f"WECHAT_PUSH_PROVIDER={wanted} 但没有填写对应的密钥" if wanted else
            "还没有配置微信推送：请在 backend/.env 填写 SERVERCHAN_SENDKEY、PUSHPLUS_TOKEN 或 WXPUSHER_SPT 其中一项，然后重启连接器")
    title = (title.strip() or "个人助理")[:TITLE_MAX]
    content = content.strip()
    if len(content) > CONTENT_MAX:
        content = content[:CONTENT_MAX] + "\n\n…（内容过长，已截断）"
    dg = digest(title, content)
    if await _recently_sent(dg):
        return {"provider": PROVIDER_NAMES[provider], "duplicate": True, "id": ""}
    try:
        msg_id = await SENDERS[provider](title, content)
    except QuotaExceeded as e:
        await _log(provider, title, dg, False, f"额度：{e}")
        raise
    except (PushError, httpx.HTTPError) as e:
        await _log(provider, title, dg, False, str(e))
        if isinstance(e, PushError):
            raise
        raise PushError(f"{PROVIDER_NAMES[provider]}连接失败：{e!r}") from e
    await _log(provider, title, dg, True, msg_id)
    return {"provider": PROVIDER_NAMES[provider], "duplicate": False, "id": msg_id}


class PushArgs(BaseModel):
    title: str = Field(description="消息标题，如“每日早报 · 11月29日 周日”；超过 32 字会被截断", max_length=100)
    content: str = Field(description="消息正文，Markdown 格式（标题、列表、链接）", min_length=1)


@tool(
    "push_wechat",
    "把一条消息推送到用户的个人微信。用于每日早报生成后同步发到微信，或用户明确说“发到我微信”时。"
    "每天免费条数很少（Server酱 5 条），不要用于普通对话回复，也不要拆成多条发送；"
    "同样的内容 1 小时内重复调用不会重复发送。",
    PushArgs,
)
async def push_wechat(uid: str, args: PushArgs) -> ToolResult:
    try:
        r = await send(args.title, args.content)
    except QuotaExceeded as e:
        return ToolResult(ok=False, error=f"今天的微信推送额度已用完（{e}），明天恢复；本次内容未发送", source="local")
    except PushError as e:
        return ToolResult(ok=False, error=str(e), source="local")
    note = "1 小时内已发送过相同内容，本次未重复发送" if r["duplicate"] else "已提交到推送服务，通常几秒内到达微信"
    return ToolResult(ok=True, data={**r, "note": note}, source=r["provider"], as_of=now_cn().isoformat(timespec="seconds"))
