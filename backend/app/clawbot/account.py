"""ClawBot 登录凭证（scripts\\clawbot_login.py 扫码后保存在 backend\\data\\clawbot\\account.json，只在本机）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.config import BACKEND_DIR, settings

API = "https://ilinkai.weixin.qq.com"


def account_path() -> Path:
    return BACKEND_DIR / "data" / "clawbot" / "account.json"


def load_account() -> dict[str, Any] | None:
    p = account_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("bot_token") else None


def owner_id(account: dict[str, Any] | None) -> str:
    """只执行这个微信用户的指令：优先用 .env 的 CLAWBOT_OWNER_USERID，否则用扫码绑定时微信返回的绑定人。"""
    override = settings.CLAWBOT_OWNER_USERID.strip()
    if override:
        return override
    return str((account or {}).get("ilink_user_id") or "").strip()


def base_url(account: dict[str, Any] | None) -> str:
    url = str((account or {}).get("baseurl") or "").strip().rstrip("/")
    return url if url.startswith("https://") else API
