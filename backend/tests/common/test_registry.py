"""工具注册表：schema 生成、参数校验、超时、日志。"""

import asyncio

from pydantic import BaseModel, Field

from app import db
from app.tools.registry import ToolResult, call_tool, openai_tools, tool


class NoteArgs(BaseModel):
    title: str = Field(description="标题")
    count: int = Field(3, ge=1, le=5, description="条数")


def register_note(name="note", *, timeout_s=None, sleep=0.0, ret=None):
    @tool(name, "测试工具", NoteArgs, timeout_s=timeout_s)
    async def _note(uid, args):
        if sleep:
            await asyncio.sleep(sleep)
        if ret is not None:
            return ret
        return ToolResult(ok=True, data={"title": args.title, "count": args.count}, source="test")

    return _note


def test_openai_schema_strips_titles_but_keeps_title_field():
    register_note()
    spec = next(t for t in openai_tools() if t["function"]["name"] == "note")
    params = spec["function"]["parameters"]
    assert "title" not in params  # 模型名生成的 title 被去掉
    assert set(params["properties"]) == {"title", "count"}  # 名为 title 的参数保留
    assert "title" not in params["properties"]["count"]
    assert params["properties"]["count"]["maximum"] == 5
    assert params["required"] == ["title"]


def test_openai_tools_filter_by_names():
    register_note("a")
    register_note("b")
    assert [t["function"]["name"] for t in openai_tools(["b", "missing"])] == ["b"]


async def test_call_ok_with_dict_and_json_string():
    register_note()
    r1 = await call_tool("me", "note", {"title": "x"})
    r2 = await call_tool("me", "note", '{"title": "y", "count": 2}')
    assert r1.ok and r1.data == {"title": "x", "count": 3}
    assert r2.ok and r2.data == {"title": "y", "count": 2}


async def test_unknown_tool():
    r = await call_tool("me", "nope", {})
    assert not r.ok and "未知工具" in r.error


async def test_validation_error_message():
    register_note()
    r = await call_tool("me", "note", {"title": "x", "count": 9})
    assert not r.ok and "count" in r.error


async def test_invalid_json():
    register_note()
    r = await call_tool("me", "note", "{oops")
    assert not r.ok and "JSON" in r.error


async def test_timeout():
    register_note(timeout_s=0.05, sleep=1)
    r = await call_tool("me", "note", {"title": "x"})
    assert not r.ok and "超时" in r.error


async def test_plain_dict_return_is_wrapped():
    register_note(ret={"a": 1})
    r = await call_tool("me", "note", {"title": "x"})
    assert r.ok and r.data == {"a": 1}


async def test_bad_return_type():
    register_note(ret="just a string")
    r = await call_tool("me", "note", {"title": "x"})
    assert not r.ok


async def test_tool_calls_are_logged_and_redacted():
    register_note()
    await call_tool("me", "note", {"title": "sk-abcdefghijklmnop"})
    row = await db.get_db().fetchone("SELECT tool, ok, args_summary, source FROM tool_calls")
    assert row["tool"] == "note" and row["ok"] == 1 and row["source"] == "test"
    assert "sk-abcdefghijklmnop" not in row["args_summary"]


def test_result_json_is_truncated():
    r = ToolResult(ok=True, data={"text": "x" * 10_000})
    assert len(r.to_model_json(limit=100)) < 200
    assert "error" not in r.to_model_json()  # None 字段不输出
