"""记忆召回（MVP 模式：全量画像 + 最近 30 条记忆）。V1.0 改为向量检索 Top-K（见 02-memory 第 5.2 节）。"""

from __future__ import annotations

import json
import logging
from typing import Any

from pydantic import BaseModel, Field

from app.db import get_db

log = logging.getLogger("app.memory")
RECENT_LIMIT = 30


class MemoryContext(BaseModel):
    profile: dict[str, Any] = Field(default_factory=dict)
    snippets: list[str] = Field(default_factory=list)


async def recall(uid: str, query: str, k: int = 5) -> MemoryContext:  # noqa: ARG001 - V1.0 使用 query 与 k
    db = get_db()
    profile: dict[str, Any] = {}
    for row in await db.fetchall("SELECT key, value_json FROM profile WHERE user_id = ? ORDER BY key", (uid,)):
        try:
            profile[row["key"]] = json.loads(row["value_json"])
        except json.JSONDecodeError:
            log.warning("画像 %s 的值不是合法 JSON，已跳过", row["key"])
    rows = await db.fetchall(
        "SELECT content FROM memories WHERE user_id = ? AND deleted = 0 ORDER BY updated_at DESC LIMIT ?",
        (uid, RECENT_LIMIT),
    )
    return MemoryContext(profile=profile, snippets=[r["content"] for r in rows])
