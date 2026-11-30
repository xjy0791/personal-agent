"""大模型用量记账与每日预算。

预算按全部用户合计——它控制的是花出去的钱。日期按北京时间计算。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

from app.config import settings
from app.db import get_db
from app.utils import cn_day_start, now_cn, to_utc_iso, utc_now_iso

log = logging.getLogger("app.budget")
_warned_day: str | None = None


@dataclass
class BudgetStatus:
    state: Literal["ok", "warn", "exceeded"]
    used: int
    limit: int


async def record_usage(
    uid: str,
    provider: str,
    model: str,
    purpose: str,
    prompt_tokens: int,
    completion_tokens: int,
    cost_usd: float,
    estimated: bool = False,
) -> None:
    await get_db().execute(
        "INSERT INTO llm_usage(user_id, provider, model, purpose, prompt_tokens, completion_tokens, cost_usd, "
        "estimated, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (uid, provider, model, purpose, prompt_tokens, completion_tokens, cost_usd, int(estimated), utc_now_iso()),
    )


async def used_today() -> int:
    start = to_utc_iso(cn_day_start())
    value = await get_db().fetchval(
        "SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) FROM llm_usage WHERE created_at >= ?",
        (start,),
        default=0,
    )
    return int(value)


async def check_budget() -> BudgetStatus:
    """调用大模型前检查。达到预警比例时每天只提醒一次。"""
    global _warned_day
    limit = settings.DAILY_TOKEN_LIMIT
    used = await used_today()
    if limit <= 0:
        return BudgetStatus("ok", used, limit)
    if used >= limit:
        return BudgetStatus("exceeded", used, limit)
    if used >= limit * settings.BUDGET_WARN_RATIO:
        today = now_cn().date().isoformat()
        if _warned_day != today:
            _warned_day = today
            log.warning("今日大模型用量已达上限的 %.0f%%：%d / %d tokens", used / limit * 100, used, limit)
            # TODO(07)：接入推送网关后，在这里推送预算预警
        return BudgetStatus("warn", used, limit)
    return BudgetStatus("ok", used, limit)


def reset_warning_state() -> None:
    global _warned_day
    _warned_day = None


async def usage_summary(days: int = 1) -> list[dict[str, Any]]:
    """最近 days 天（北京时间，含今天）按厂商、模型、用途汇总。"""
    start = to_utc_iso(cn_day_start(days_ago=max(days, 1) - 1))
    return await get_db().fetchall(
        "SELECT provider, model, purpose, COUNT(*) AS calls, "
        "SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens, "
        "SUM(cost_usd) AS cost_usd, MAX(estimated) AS estimated "
        "FROM llm_usage WHERE created_at >= ? GROUP BY provider, model, purpose ORDER BY cost_usd DESC",
        (start,),
    )
