"""系统工具：查看免费接口的额度用量。"""

from __future__ import annotations

from pydantic import BaseModel

from app import quota
from app.tools.registry import ToolResult, tool
from app.utils import now_cn


class EmptyArgs(BaseModel):
    pass


@tool(
    "quota_status",
    "查看各外部数据源（天气、行情、新闻、地图）今天和本月已调用次数、自设上限和官方免费额度。"
    "用户问“今天接口用了多少”“会不会超出免费额度”时调用。",
    EmptyArgs,
)
async def quota_status(uid: str, args: EmptyArgs) -> ToolResult:
    rows = await quota.usage_report()
    return ToolResult(ok=True, data={"providers": rows}, source="local", as_of=now_cn().isoformat(timespec="seconds"))
