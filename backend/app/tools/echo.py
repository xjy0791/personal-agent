"""演示工具：用于验证函数调用链路。实现业务工具后，可在 .env 中设 DEMO_TOOLS=false 关闭。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.tools.registry import ToolResult, tool


class EchoArgs(BaseModel):
    text: str = Field(description="要原样返回的文本")


@tool(
    "echo",
    "回声测试：原样返回给定文本，用于检查工具调用是否正常。仅当用户明确要求“回声测试”或“echo”时调用，其他情况不要调用。",
    EchoArgs,
)
async def echo(uid: str, args: EchoArgs) -> ToolResult:
    return ToolResult(ok=True, data={"text": args.text}, source="demo")
