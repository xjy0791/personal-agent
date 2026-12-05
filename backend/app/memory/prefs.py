"""本地偏好参数（02 号的精简版）。

长期记忆由 AWS Quick 负责；这里只保存工具需要的少量默认值（常住城市、自选品种、新闻主题等），
这样定时任务（如每天 07:30 早报）不传参数也能拿到正确的默认值。存放在 profile 表（02 号规格的表结构）。
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from app.db import get_db
from app.utils import utc_now_iso

ListOp = Literal["set", "add", "remove"]

# 键名 → (类型, 约束, 说明)
PREF_SPECS: dict[str, tuple[str, Any, str]] = {
    "city": ("str", 20, "常住城市，天气默认查这里"),
    "extra_cities": ("list", None, "其他关注的城市"),
    "news_topics": ("list", None, "新闻关注主题，命中的新闻排在前面"),
    "news_block": ("list", None, "新闻屏蔽词，命中的新闻不再出现"),
    "news_count": ("int", (3, 20), "每次新闻条数"),
    "brief_news_count": ("int", (5, 30), "每小时播报里的新闻条数（默认 15，只推 AI、科技、金融、时政）"),
    "finance_watchlist": ("list", None, "自选行情品种"),
    "move_alert_pct": ("float", (0.5, 20.0), "行情异动提醒阈值（%）"),
    "risk_level": ("enum", ("保守", "稳健", "积极"), "投资风险偏好"),
    "brief_time": ("time", None, "早报时间"),
    "brief_times": ("times", None, "每天推送播报的时间点（独立运行时使用），如 07:30、12:30"),
    "news_sources_off": ("list", None, "不想看的新闻源（填新闻源编号，如 36kr）"),
    "wake_time": ("time", None, "起床时间"),
    "answer_style": ("enum", ("简洁", "详细"), "回答风格"),
    "alert_enabled": ("enum", ("开", "关"), "要闻即时推送开关（AI、科技、金融、时政；默认开）"),
    "alert_min_score": ("int", (30, 95), "要闻即时推送的分数线（满分 100，默认 60，越高越少）"),
    "alert_daily_max": ("int", (1, 30), "要闻即时推送每天最多几条（默认 8）"),
}
PREF_KEYS = tuple(PREF_SPECS)
MAX_LIST = 30
MAX_ITEM_LEN = 30


class PrefError(ValueError):
    """偏好值不合法；消息是给用户看的中文说明。"""


def _split_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,，、;；\n]+", value)
    elif isinstance(value, list | tuple):
        parts = [str(v) for v in value]
    else:
        parts = [str(value)]
    out: list[str] = []
    for p in parts:
        item = p.strip()
        if not item:
            continue
        if len(item) > MAX_ITEM_LEN:
            raise PrefError(f"“{item[:10]}…”太长了（每项最多 {MAX_ITEM_LEN} 个字）")
        if item not in out:
            out.append(item)
    return out


def coerce(key: str, value: Any) -> Any:
    """把值转换为该键要求的类型；不合法时抛 PrefError。"""
    if key not in PREF_SPECS:
        raise PrefError(f"不支持的偏好项：{key}。可用：{'、'.join(PREF_KEYS)}")
    kind, rule, _ = PREF_SPECS[key]
    if kind == "str":
        text = str(value or "").strip()
        if not text or len(text) > rule:
            raise PrefError(f"{key} 需要 1–{rule} 个字")
        return text
    if kind == "list":
        items = _split_list(value)
        if len(items) > MAX_LIST:
            raise PrefError(f"{key} 最多 {MAX_LIST} 项")
        return items
    if kind in ("int", "float"):
        try:
            num = float(str(value).strip().rstrip("%条个"))
        except ValueError as e:
            raise PrefError(f"{key} 需要数字") from e
        lo, hi = rule
        if not lo <= num <= hi:
            raise PrefError(f"{key} 需要在 {lo:g}–{hi:g} 之间")
        return int(round(num)) if kind == "int" else round(num, 2)
    if kind == "enum":
        text = str(value).strip()
        if text not in rule:
            raise PrefError(f"{key} 只能是：{'、'.join(rule)}")
        return text
    if kind == "times":
        out: list[str] = []
        for item in _split_list(value):
            t = coerce("brief_time", item)
            if t not in out:
                out.append(t)
        if len(out) > 48:
            raise PrefError(f"{key} 最多 48 个时间点")
        return sorted(out)
    if kind == "time":
        m = re.fullmatch(r"\s*(\d{1,2})\s*[:：点]\s*(\d{1,2})?\s*分?\s*", str(value))
        if not m:
            raise PrefError(f"{key} 需要“HH:MM”格式，如 07:30")
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise PrefError(f"{key} 时间不合法")
        return f"{hour:02d}:{minute:02d}"
    raise PrefError(f"未知类型：{kind}")


async def get_profile(uid: str) -> dict[str, Any]:
    rows = await get_db().fetchall("SELECT key, value_json FROM profile WHERE user_id = ? ORDER BY key", (uid,))
    out: dict[str, Any] = {}
    for r in rows:
        try:
            out[r["key"]] = json.loads(r["value_json"])
        except json.JSONDecodeError:
            continue
    return out


async def get_pref(uid: str, key: str, default: Any = None) -> Any:
    raw = await get_db().fetchval(
        "SELECT value_json FROM profile WHERE user_id = ? AND key = ?", (uid, key), default=None
    )
    if raw is None:
        return default
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return default
    return default if value in (None, "", []) else value


async def _save(uid: str, key: str, value: Any) -> None:
    await get_db().execute(
        "INSERT INTO profile(user_id, key, value_json, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
        (uid, key, json.dumps(value, ensure_ascii=False), utc_now_iso()),
    )


async def set_pref(uid: str, key: str, value: Any, op: ListOp = "set") -> Any:
    """设置偏好并返回新值。列表类型支持 add / remove；其他类型只支持 set。"""
    new = coerce(key, value)
    kind = PREF_SPECS[key][0]
    if kind in ("list", "times") and op != "set":
        current = list(await get_pref(uid, key, []) or [])
        limit = 48 if kind == "times" else MAX_LIST
        if op == "add":
            new = current + [x for x in new if x not in current]
            if len(new) > limit:
                raise PrefError(f"{key} 最多 {limit} 项")
        else:
            new = [x for x in current if x not in new]
        if kind == "times":
            new = sorted(new)
    elif op != "set":
        raise PrefError(f"{key} 不是列表，只能直接设置（op=set）")
    await _save(uid, key, new)
    return new


async def delete_pref(uid: str, key: str) -> None:
    await get_db().execute("DELETE FROM profile WHERE user_id = ? AND key = ?", (uid, key))
