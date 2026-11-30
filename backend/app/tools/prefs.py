"""偏好工具：读取 / 修改本地偏好参数（常住城市、自选品种、新闻主题等），供天气、行情、新闻工具和定时早报取默认值。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.memory import prefs
from app.tools.registry import ToolResult, tool


class EmptyArgs(BaseModel):
    pass


class UpdatePrefArgs(BaseModel):
    key: Literal[prefs.PREF_KEYS] = Field(description="要修改的偏好项")  # type: ignore[valid-type]
    value: Any = Field(None, description="新值；列表类可传数组或用顿号分隔的文字；op=delete 时可不填")
    op: Literal["set", "add", "remove", "delete"] = Field(
        "set", description="set=整体替换；add/remove=给列表类加入/移除若干项；delete=清除这项设置"
    )


@tool(
    "get_preferences",
    "读取用户在本地保存的偏好参数（常住城市、自选品种、新闻关注/屏蔽词、新闻条数、风险偏好、早报时间等）。"
    "需要知道这些默认值时调用。",
    EmptyArgs,
)
async def get_preferences(uid: str, args: EmptyArgs) -> ToolResult:
    profile = await prefs.get_profile(uid)
    keys = {k: desc for k, (_, _, desc) in prefs.PREF_SPECS.items()}
    return ToolResult(ok=True, data={"preferences": profile, "available_keys": keys}, source="local")


@tool(
    "update_preferences",
    "修改用户的长期偏好参数，供工具和定时早报使用：常住城市 city、自选品种 finance_watchlist、新闻关注主题 news_topics、"
    "新闻屏蔽词 news_block、新闻条数 news_count、行情异动阈值 move_alert_pct、风险偏好 risk_level、早报时间 brief_time 等。"
    "用户明确表达长期偏好时调用（如“我搬到深圳了”“以后多关注具身智能”“把以太坊加到自选”）。",
    UpdatePrefArgs,
)
async def update_preferences(uid: str, args: UpdatePrefArgs) -> ToolResult:
    if args.op == "delete":
        await prefs.delete_pref(uid, args.key)
        return ToolResult(ok=True, data={"key": args.key, "deleted": True}, source="local")
    value = args.value
    if args.key == "finance_watchlist" and value not in (None, "", []):
        from app.tools import finance  # 延迟导入，避免循环依赖

        names = prefs.coerce("finance_watchlist", value)
        canonical, unknown = [], []
        for n in names:
            s = finance.resolve(n)
            if s:
                canonical.append(s["name"])
            else:
                unknown.append(n)
        if unknown:
            return ToolResult(ok=False, error=f"无法识别的品种：{'、'.join(unknown)}。可选：{finance.symbol_names()}")
        value = canonical
    try:
        new = await prefs.set_pref(uid, args.key, value, args.op)
    except prefs.PrefError as e:
        return ToolResult(ok=False, error=str(e))
    return ToolResult(ok=True, data={"key": args.key, "value": new}, source="local")
