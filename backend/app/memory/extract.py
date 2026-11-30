"""记忆提取（02 实现）。目前是空实现，01 已在每轮对话后把它放到后台调用。"""

from __future__ import annotations

from typing import Any


async def extract_async(uid: str, user_text: str, answer: str) -> list[dict[str, Any]]:  # noqa: ARG001
    """TODO(02)：调用大模型对照已有记忆，执行 ADD / UPDATE / DELETE，返回执行的操作列表。"""
    return []
