"""把一条消息送到某个用户的渠道。

· clawbot：写入微信发件箱，由桥接程序发出（只有管理员用）。
· wecom_webhook：POST 到该用户自己的企业微信群机器人（markdown，超长自动分段）。
"""

from __future__ import annotations

import logging
from typing import Any

from app import users
from app.clawbot import store
from app.http import request

log = logging.getLogger("app.delivery")

CHUNK_BYTES = 3800  # 企业微信 markdown 上限 4096 字节，留余量


class DeliveryError(RuntimeError):
    pass


def split_chunks(text: str, limit: int = CHUNK_BYTES) -> list[str]:
    """按行切成不超过 limit 字节的段；单行太长就硬切。"""
    chunks: list[str] = []
    cur = ""
    for line in text.split("\n"):
        while len(line.encode()) > limit:
            cut = len(line) // 2
            while len(line[:cut].encode()) > limit:
                cut //= 2
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:cut])
            line = line[cut:]
        candidate = f"{cur}\n{line}" if cur else line
        if len(candidate.encode()) > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = candidate
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c.strip()]


async def _post_webhook(url: str, text: str) -> None:
    for part in split_chunks(text):
        resp = await request("POST", url, json={"msgtype": "markdown", "markdown": {"content": part}}, retries=1)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code != 200 or body.get("errcode", 0) != 0:
            raise DeliveryError(f"企业微信群机器人拒绝了消息：{body.get('errmsg') or resp.status_code}")


async def send_to(user: dict[str, Any], text: str) -> tuple[int, bool]:
    """送出一条消息，返回 (发件箱编号, 是否因重复被合并)；webhook 渠道没有编号，返回 (0, False)。"""
    channel = user["channel"]
    if channel == "clawbot":
        return await store.enqueue(text)
    if channel == "wecom_webhook":
        users.check_target(channel, user["target"])
        await _post_webhook(user["target"], text)
        return 0, False
    raise DeliveryError("这个用户还没有设置推送渠道")


async def send_to_id(user_id: str, text: str) -> tuple[int, bool]:
    user = await users.get_user(user_id)
    if user is None:
        raise DeliveryError("没有这个用户")
    return await send_to(user, text)
