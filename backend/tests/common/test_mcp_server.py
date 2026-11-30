"""MCP 服务：握手、工具列表、工具调用、错误处理、通知、批量请求（不启动子进程，直接测消息处理器）。"""

import json

from pydantic import BaseModel, Field

from app.mcp_server import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    SUPPORTED_VERSIONS,
    MCPServer,
    list_tool_defs,
)
from app.tools.registry import ToolResult, tool


class CityArgs(BaseModel):
    city: str = Field(description="城市")


def register_city_tool(fail=False):
    @tool("fake_city", "测试工具：返回城市", CityArgs)
    async def _fake(uid, args):
        if fail:
            return ToolResult(ok=False, error="数据源暂时不可用")
        return ToolResult(ok=True, data={"city": args.city, "uid": uid}, source="test")


def req(method, params=None, msg_id=1):
    m = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        m["params"] = params
    return m


async def test_initialize_negotiates_version():
    s = MCPServer()
    r = await s.handle(req("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "quick"}}))
    assert r["result"]["protocolVersion"] == "2025-03-26"
    assert r["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert r["result"]["serverInfo"]["name"] == "personal-agent"
    assert "instructions" in r["result"]


async def test_initialize_unknown_version_falls_back_to_latest():
    s = MCPServer()
    r = await s.handle(req("initialize", {"protocolVersion": "1999-01-01"}))
    assert r["result"]["protocolVersion"] == SUPPORTED_VERSIONS[0]


async def test_initialized_notification_has_no_reply():
    s = MCPServer()
    assert await s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert s.initialized


async def test_ping():
    assert (await MCPServer().handle(req("ping")))["result"] == {}


async def test_tools_list_contains_registered_tools():
    register_city_tool()
    r = await MCPServer().handle(req("tools/list", {}))
    tools = {t["name"]: t for t in r["result"]["tools"]}
    assert {"fake_city", "quota_status"} <= set(tools)
    schema = tools["fake_city"]["inputSchema"]
    assert schema["type"] == "object" and schema["required"] == ["city"]
    assert tools["quota_status"]["inputSchema"]["type"] == "object"


def test_every_tool_schema_is_an_object():
    for t in list_tool_defs():
        assert t["inputSchema"]["type"] == "object", t["name"]
        assert isinstance(t["description"], str) and t["description"]


async def test_tools_call_success():
    register_city_tool()
    s = MCPServer(uid="me")
    await s.handle(req("initialize", {"protocolVersion": "2025-06-18"}))
    r = await s.handle(req("tools/call", {"name": "fake_city", "arguments": {"city": "上海"}}, msg_id=7))
    assert r["id"] == 7
    res = r["result"]
    assert res["isError"] is False
    payload = json.loads(res["content"][0]["text"])
    assert payload["data"] == {"city": "上海", "uid": "me"}
    assert res["structuredContent"] == payload  # 2025-06-18 起提供结构化结果


async def test_tools_call_old_protocol_has_no_structured_content():
    register_city_tool()
    s = MCPServer()
    await s.handle(req("initialize", {"protocolVersion": "2024-11-05"}))
    r = await s.handle(req("tools/call", {"name": "fake_city", "arguments": {"city": "北京"}}))
    assert "structuredContent" not in r["result"]


async def test_tool_failure_is_reported_as_is_error():
    register_city_tool(fail=True)
    r = await MCPServer().handle(req("tools/call", {"name": "fake_city", "arguments": {"city": "上海"}}))
    assert r["result"]["isError"] is True
    assert "暂时不可用" in r["result"]["content"][0]["text"]


async def test_invalid_arguments_become_tool_error_not_protocol_error():
    register_city_tool()
    r = await MCPServer().handle(req("tools/call", {"name": "fake_city", "arguments": {}}))
    assert r["result"]["isError"] is True
    assert "city" in r["result"]["content"][0]["text"]


async def test_unknown_tool_is_protocol_error():
    r = await MCPServer().handle(req("tools/call", {"name": "nope", "arguments": {}}))
    assert r["error"]["code"] == INVALID_PARAMS


async def test_unknown_method():
    r = await MCPServer().handle(req("sampling/createMessage", {}))
    assert r["error"]["code"] == METHOD_NOT_FOUND


async def test_unknown_notification_is_ignored():
    assert await MCPServer().handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}) is None


async def test_invalid_request():
    r = await MCPServer().handle({"id": 3, "method": "ping"})  # 缺少 jsonrpc
    assert r["error"]["code"] == INVALID_REQUEST and r["id"] == 3


async def test_client_response_is_ignored():
    assert await MCPServer().handle({"jsonrpc": "2.0", "id": 9, "result": {}}) is None


async def test_batch_request():
    register_city_tool()
    replies = await MCPServer().handle([
        req("ping", msg_id=1),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        req("tools/call", {"name": "fake_city", "arguments": {"city": "杭州"}}, msg_id=2),
    ])
    assert sorted(r["id"] for r in replies) == [1, 2]


async def test_empty_resource_and_prompt_lists():
    s = MCPServer()
    assert (await s.handle(req("resources/list", {})))["result"] == {"resources": []}
    assert (await s.handle(req("prompts/list", {})))["result"] == {"prompts": []}


async def test_tool_calls_are_logged():
    from app import db

    register_city_tool()
    await MCPServer().handle(req("tools/call", {"name": "fake_city", "arguments": {"city": "上海"}}))
    row = await db.get_db().fetchone("SELECT tool, ok FROM tool_calls")
    assert row["tool"] == "fake_city" and row["ok"] == 1
