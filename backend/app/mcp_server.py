"""本地 MCP 服务：把 app/tools 里注册的全部工具提供给 AWS Quick 调用。

架构：AWS Quick 负责对话、记忆、联网搜索、日程和手机通知（“大脑”），
本服务只负责取数和计算（天气、行情、新闻、投资指标……），并统一控制免费接口的调用额度。

在 Quick 桌面端注册（Customize → Connectors → Create → Local connector → Local）：
    Command:   D:\\Claude Code\\personal-agent\\backend\\.venv\\Scripts\\python.exe
    Arguments: -m app.mcp_server
    （工作目录不必设置：本模块会自动切换到 backend/ 目录）

协议：MCP（Model Context Protocol）stdio 传输——每行一条 JSON-RPC 2.0 消息，UTF-8 编码。
stdout 只能输出协议消息；日志一律写入 data/logs/app.log。
自检：python scripts/mcp_selftest.py
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
from collections.abc import Callable
from typing import Any

from app import VERSION
from app.config import BACKEND_DIR, settings
from app.db import close_db, init_db
from app.http import close_http
from app.logging_setup import setup_logging
from app.tools import REGISTRY, call_tool, openai_tools  # 导入即注册全部工具

log = logging.getLogger("app.mcp")

SUPPORTED_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
SERVER_NAME = "personal-agent"
INSTRUCTIONS = (
    "个人智能助手的本地数据工具：天气与空气质量、A股指数/黄金/原油/加密货币行情、AI 新闻、投资指标等。"
    "回答中的数字只能来自这些工具的返回值，并注明数据时间（as_of）；工具返回 ok=false 时如实告诉用户哪项数据没拿到。"
    "所有外部接口都受免费额度保护，额度用尽时会返回说明，此时不要反复重试。"
)

# JSON-RPC 错误码
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def list_tool_defs() -> list[dict[str, Any]]:
    """MCP tools/list 的工具定义：直接复用 OpenAI 格式的 schema（已去掉 title 等冗余字段）。"""
    out = []
    for spec in openai_tools():
        fn = spec["function"]
        schema = dict(fn["parameters"])
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        out.append({"name": fn["name"], "description": fn["description"], "inputSchema": schema})
    return out


class MCPServer:
    """与传输方式无关的消息处理器：输入一条 JSON-RPC 消息，返回响应（通知返回 None）。"""

    def __init__(self, uid: str | None = None) -> None:
        self.uid = uid or settings.MCP_USER_ID
        self.initialized = False
        self.protocol_version = SUPPORTED_VERSIONS[0]
        self.client_info: dict[str, Any] = {}

    async def handle(self, msg: Any) -> dict[str, Any] | list[dict[str, Any]] | None:
        if isinstance(msg, list):  # 2025-03-26 版本允许批量请求
            if not msg:
                return _error(None, INVALID_REQUEST, "空的批量请求")
            replies = [r for r in await asyncio.gather(*(self._handle_one(m) for m in msg)) if r is not None]
            return replies or None
        return await self._handle_one(msg)

    async def _handle_one(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            if isinstance(msg, dict) and "method" not in msg and ("result" in msg or "error" in msg):
                return None  # 客户端对我方请求的响应（本服务不发请求），忽略
            return _error(msg.get("id") if isinstance(msg, dict) else None, INVALID_REQUEST, "不是合法的 JSON-RPC 请求")
        method = msg["method"]
        is_notification = "id" not in msg
        msg_id = msg.get("id")
        params = msg.get("params") or {}
        handler: Callable[[dict[str, Any]], Any] | None = {
            "initialize": self._initialize,
            "ping": self._ping,
            "tools/list": self._tools_list,
            "tools/call": self._tools_call,
            "resources/list": self._empty("resources"),
            "prompts/list": self._empty("prompts"),
        }.get(method)

        if method.startswith("notifications/"):
            if method == "notifications/initialized":
                self.initialized = True
            return None
        if handler is None:
            return None if is_notification else _error(msg_id, METHOD_NOT_FOUND, f"不支持的方法：{method}")
        if not isinstance(params, dict):
            return None if is_notification else _error(msg_id, INVALID_PARAMS, "params 必须是对象")
        try:
            result = await handler(params)
        except RpcError as e:
            return None if is_notification else _error(msg_id, e.code, e.message)
        except Exception as e:  # noqa: BLE001
            log.exception("处理 %s 出错", method)
            return None if is_notification else _error(msg_id, INTERNAL_ERROR, f"内部错误：{e!r}"[:300])
        return None if is_notification else {"jsonrpc": "2.0", "id": msg_id, "result": result}

    async def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        self.protocol_version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        self.client_info = params.get("clientInfo") or {}
        log.info("MCP 客户端连接：%s，协议版本 %s", self.client_info, self.protocol_version)
        return {
            "protocolVersion": self.protocol_version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "title": "个人智能助手 · 本地数据工具", "version": VERSION},
            "instructions": INSTRUCTIONS,
        }

    async def _ping(self, params: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def _tools_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"tools": list_tool_defs()}

    async def _tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise RpcError(INVALID_PARAMS, "缺少工具名 name")
        if name not in REGISTRY:
            raise RpcError(INVALID_PARAMS, f"未知工具：{name}")
        arguments = params.get("arguments") or {}
        result = await call_tool(self.uid, name, arguments)  # 参数校验、超时、日志都在这里
        payload = result.model_dump(exclude_none=True, mode="json")
        text = json.dumps(payload, ensure_ascii=False)
        out: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": not result.ok}
        if self.protocol_version >= "2025-06-18":
            out["structuredContent"] = payload
        return out

    def _empty(self, kind: str) -> Callable[[dict[str, Any]], Any]:
        async def handler(params: dict[str, Any]) -> dict[str, Any]:
            return {kind: []}

        return handler


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


# ---------------------------------------------------------------- stdio 传输
async def serve_stdio(server: MCPServer | None = None) -> None:
    server = server or MCPServer()
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    write_lock = asyncio.Lock()
    pending: set[asyncio.Task[None]] = set()

    async def send(obj: Any) -> None:
        data = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        async with write_lock:
            stdout.write(data)
            stdout.flush()

    async def process(line: bytes) -> None:
        try:
            msg = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            await send(_error(None, PARSE_ERROR, f"无法解析的消息：{e}"))
            return
        reply = await server.handle(msg)
        if reply is not None:
            await send(reply)

    while True:
        # Windows 上 asyncio 不能直接异步读取标准输入，放到线程里读
        line = await asyncio.to_thread(stdin.readline)
        if not line:  # 客户端关闭了管道
            break
        if not line.strip():
            continue
        task = asyncio.create_task(process(line))  # 并发处理，允许一个慢工具不阻塞其他请求
        pending.add(task)
        task.add_done_callback(pending.discard)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def amain() -> None:
    os.chdir(BACKEND_DIR)  # 相对路径（数据库、配置）都以 backend/ 为准
    setup_logging(console=False)  # stdout 只能用于协议消息
    await init_db()
    log.info("MCP 服务启动，已注册工具：%s", ", ".join(REGISTRY))
    try:
        await serve_stdio()
    finally:
        await close_http()
        close_db()
        log.info("MCP 服务退出")


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(amain())


if __name__ == "__main__":
    main()
