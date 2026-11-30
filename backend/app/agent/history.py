"""对话历史：只保存最终的问与答（工具调用的中间消息记录在 tool_calls 表）。"""

from __future__ import annotations

from app.db import get_db
from app.utils import utc_now_iso


async def load_history(uid: str, session_id: str, turns: int) -> list[dict[str, str]]:
    """最近 turns 轮（每轮一问一答），按时间正序。"""
    if turns <= 0:
        return []
    rows = await get_db().fetchall(
        "SELECT role, content FROM messages WHERE user_id = ? AND session_id = ? ORDER BY id DESC LIMIT ?",
        (uid, session_id, turns * 2),
    )
    rows.reverse()
    while rows and rows[0]["role"] != "user":  # 截断后保证以用户消息开头
        rows.pop(0)
    return [{"role": r["role"], "content": r["content"]} for r in rows]


async def save_turn(uid: str, session_id: str, user_text: str, answer: str) -> None:
    now = utc_now_iso()
    await get_db().executemany(
        "INSERT INTO messages(user_id, session_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
        [(uid, session_id, "user", user_text, now), (uid, session_id, "assistant", answer, now)],
    )


async def clear_session(uid: str, session_id: str) -> None:
    await get_db().execute("DELETE FROM messages WHERE user_id = ? AND session_id = ?", (uid, session_id))
