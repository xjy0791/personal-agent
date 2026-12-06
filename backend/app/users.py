"""多用户：每个用户有自己的令牌、偏好和推送渠道。

· 管理员 = .env 里的 API_TOKEN，对应 MCP_USER_ID（默认 "me"），推送走微信 ClawBot。
· 其他用户由管理员在网页里创建，拿到一个自己的令牌；推送走他们自己的企业微信群机器人。
  （微信 ClawBot 一个账号只能绑一个人，所以别人要用自己的渠道。）
令牌只存哈希，创建时显示一次。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from typing import Any

from app.config import settings
from app.db import get_db, register_schema
from app.utils import utc_now_iso

register_schema(
    """CREATE TABLE IF NOT EXISTS users (
        user_id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL,
        channel TEXT NOT NULL DEFAULT 'none', target TEXT NOT NULL DEFAULT '',
        enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)""",
)

CHANNELS = ("clawbot", "wecom_webhook", "none")
WEBHOOK_PREFIX = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key="  # 只允许企业微信官方地址，防止被当成内网探测器
MAX_USERS = 20
NAME_RE = re.compile(r"^[\w\u4e00-\u9fff -]{1,20}$")


class UserError(ValueError):
    """给用户看的中文错误说明。"""


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def admin_id() -> str:
    return settings.MCP_USER_ID


def check_target(channel: str, target: str) -> str:
    if channel not in CHANNELS:
        raise UserError(f"渠道只能是：{'、'.join(CHANNELS)}")
    target = target.strip()
    if channel == "wecom_webhook":
        if not target.startswith(WEBHOOK_PREFIX) or len(target) <= len(WEBHOOK_PREFIX) + 8 or len(target) > 200:
            raise UserError("企业微信群机器人地址必须以 " + WEBHOOK_PREFIX + " 开头，后面跟机器人的 key")
        return target
    return ""


def _row(r: Any) -> dict[str, Any]:
    return {"user_id": r["user_id"], "name": r["name"], "channel": r["channel"], "target": r["target"],
            "enabled": bool(r["enabled"]), "created_at": r["created_at"], "is_admin": r["user_id"] == admin_id()}


async def admin_user() -> dict[str, Any]:
    """管理员。默认走微信 ClawBot；在网页里改过渠道，就按 users 表里管理员那一行（企业微信群机器人）。"""
    channel, target = "clawbot", ""
    rows = await get_db().fetchall("SELECT channel, target FROM users WHERE user_id = ?", (admin_id(),))
    if rows and rows[0]["channel"] in ("clawbot", "wecom_webhook"):
        channel, target = rows[0]["channel"], rows[0]["target"]
    return {"user_id": admin_id(), "name": "管理员", "channel": channel, "target": target, "enabled": True,
            "created_at": "", "is_admin": True}


async def set_admin_channel(channel: str, target: str = "") -> dict[str, Any]:
    """管理员改推送渠道：clawbot（微信）或 wecom_webhook（企业微信群机器人）。"""
    if channel not in ("clawbot", "wecom_webhook"):
        raise UserError("管理员的渠道只能是微信 ClawBot 或企业微信群机器人")
    target = check_target(channel, target)
    await get_db().execute("DELETE FROM users WHERE user_id = ?", (admin_id(),))
    await get_db().execute(
        "INSERT INTO users(user_id, name, token_hash, channel, target, enabled, created_at) VALUES (?,?,?,?,?,1,?)",
        (admin_id(), "管理员", "!no-login", channel, target, utc_now_iso()),  # token_hash 不是合法哈希，不能用来登录
    )
    return await admin_user()


async def list_users() -> list[dict[str, Any]]:
    rows = await get_db().fetchall("SELECT * FROM users ORDER BY created_at, user_id")
    return [await admin_user(), *(_row(r) for r in rows if r["user_id"] != admin_id())]


async def get_user(user_id: str) -> dict[str, Any] | None:
    if user_id == admin_id():
        return await admin_user()
    rows = await get_db().fetchall("SELECT * FROM users WHERE user_id = ?", (user_id,))
    return _row(rows[0]) if rows else None


async def active_users() -> list[dict[str, Any]]:
    """要推送的用户：启用的，并且有可用渠道。"""
    return [u for u in await list_users() if u["enabled"] and u["channel"] != "none"]


async def resolve_token(token: str) -> dict[str, Any] | None:
    """令牌 → 用户。管理员令牌来自 .env；其他用户比对哈希。"""
    token = token.strip()
    if not token:
        return None
    admin_token = settings.API_TOKEN.strip()
    if len(admin_token) >= 16 and hmac.compare_digest(token.encode(), admin_token.encode()):
        return await admin_user()
    digest = hash_token(token)
    for r in await get_db().fetchall("SELECT * FROM users WHERE enabled = 1 AND user_id != ?", (admin_id(),)):
        if hmac.compare_digest(digest.encode(), r["token_hash"].encode()):
            return _row(r)
    return None


async def create_user(name: str, channel: str, target: str) -> tuple[dict[str, Any], str]:
    name = name.strip()
    if not NAME_RE.match(name):
        raise UserError("名字需要 1–20 个字（中文、字母、数字、空格、减号）")
    if len(await list_users()) >= MAX_USERS:
        raise UserError(f"最多 {MAX_USERS} 个用户")
    target = check_target(channel, target)
    if channel == "clawbot":
        raise UserError("微信 ClawBot 只能给管理员用，其他用户请用企业微信群机器人")
    user_id = "u_" + secrets.token_hex(4)
    token = secrets.token_urlsafe(24)
    await get_db().execute(
        "INSERT INTO users(user_id, name, token_hash, channel, target, enabled, created_at) VALUES (?,?,?,?,?,1,?)",
        (user_id, name, hash_token(token), channel, target, utc_now_iso()),
    )
    user = await get_user(user_id)
    assert user is not None
    return user, token


async def update_user(user_id: str, *, name: str | None = None, channel: str | None = None,
                      target: str | None = None, enabled: bool | None = None) -> dict[str, Any]:
    if user_id == admin_id():
        raise UserError("管理员账号在 .env 里设置，不能在这里改")
    cur = await get_user(user_id)
    if cur is None:
        raise UserError("没有这个用户")
    new_channel = channel if channel is not None else cur["channel"]
    if new_channel == "clawbot":
        raise UserError("微信 ClawBot 只能给管理员用")
    new_target = check_target(new_channel, target if target is not None else cur["target"])
    new_name = (name if name is not None else cur["name"]).strip()
    if not NAME_RE.match(new_name):
        raise UserError("名字需要 1–20 个字")
    await get_db().execute(
        "UPDATE users SET name = ?, channel = ?, target = ?, enabled = ? WHERE user_id = ?",
        (new_name, new_channel, new_target, int(cur["enabled"] if enabled is None else enabled), user_id),
    )
    user = await get_user(user_id)
    assert user is not None
    return user


async def rotate_token(user_id: str) -> str:
    if user_id == admin_id() or await get_user(user_id) is None:
        raise UserError("没有这个用户")
    token = secrets.token_urlsafe(24)
    await get_db().execute("UPDATE users SET token_hash = ? WHERE user_id = ?", (hash_token(token), user_id))
    return token


async def delete_user(user_id: str) -> None:
    if user_id == admin_id():
        raise UserError("不能删除管理员")
    db = get_db()
    await db.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
    for table in ("profile", "memories", "messages"):  # 一并清掉他的数据
        await db.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))  # noqa: S608 - 表名是常量
