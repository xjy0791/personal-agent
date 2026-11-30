"""01-agent-core 第 8 节用例 1–7，以及若干补充用例。"""

import asyncio
import json
import time

import pytest
from pydantic import BaseModel

from app import db
from app.agent import budget, core
from app.agent.core import AgentError, chat, chat_stream
from app.agent.prompts import FORCE_ANSWER_PROMPT
from app.config import settings
from app.tools.registry import ToolResult, tool
from app.utils import utc_now_iso
from tests.helpers import make_router, provider, reply


class CityArgs(BaseModel):
    city: str


def register_weather(seen=None, *, fail=False, delay=0.0, name="fake_weather"):
    @tool(name, "测试用天气工具", CityArgs)
    async def _weather(uid, args):
        if delay:
            await asyncio.sleep(delay)
        if seen is not None:
            seen.append(args.city)
        if fail:
            raise RuntimeError("boom")
        return ToolResult(ok=True, data={"city": args.city, "text": "多云"}, source="fake")

    return _weather


async def collect(text, **kwargs):
    return [ev async for ev in chat_stream("me", text, **kwargs)]


def squash(types):
    """连续的 token 合并为一个，便于断言事件顺序。"""
    out = []
    for t in types:
        if not (out and t == "token" and out[-1] == "token"):
            out.append(t)
    return out


async def count_messages():
    return await db.get_db().fetchval("SELECT COUNT(*) FROM messages", default=0)


# ---------------------------------------------------------------- 规格用例 1–7
async def test_1_plain_answer_saves_two_messages():
    make_router([reply("你好！我是你的助手。")])
    assert await chat("me", "你好") == "你好！我是你的助手。"
    rows = await db.get_db().fetchall("SELECT role, content FROM messages ORDER BY id")
    assert [(r["role"], r["content"]) for r in rows] == [("user", "你好"), ("assistant", "你好！我是你的助手。")]


async def test_2_stream_event_order():
    register_weather()
    make_router([reply(tool_calls=[("fake_weather", {"city": "上海"})]), reply("明天上海多云。")])
    events = await collect("明天上海天气")
    assert squash([e.type for e in events]) == ["tool_start", "tool_end", "token", "done"]
    assert events[0].tool == "fake_weather"
    assert events[1].ok is True
    assert events[-1].text == "明天上海多云。"
    assert events[-1].usage == {"prompt_tokens": 200, "completion_tokens": 40}


async def test_3_force_answer_after_max_rounds(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_MAX_TOOL_ROUNDS", 6)
    seen = []
    register_weather(seen)

    def step(idx, messages, tools):
        if tools is None:
            return reply("根据已有信息：多云。")
        return reply(tool_calls=[("fake_weather", {"city": f"城市{idx}"})])

    _, backend = make_router([step])
    assert await chat("me", "一直查天气") == "根据已有信息：多云。"
    assert len(seen) == 6
    assert len(backend.calls) == 7
    assert backend.calls[-1]["tools"] is None
    assert any(m.get("content") == FORCE_ANSWER_PROMPT for m in backend.calls[-1]["messages"])


async def test_4_tool_exception_does_not_crash():
    register_weather(fail=True)
    _, backend = make_router([reply(tool_calls=[("fake_weather", {"city": "上海"})]), reply("天气数据暂时获取失败。")])
    events = await collect("上海天气")
    assert next(e for e in events if e.type == "tool_end").ok is False
    assert events[-1].type == "done"
    assert "失败" in events[-1].text
    tool_msg = next(m for m in backend.calls[1]["messages"] if m["role"] == "tool")
    payload = json.loads(tool_msg["content"])
    assert payload["ok"] is False
    assert "boom" in payload["error"]


async def test_5_failover_to_second_provider():
    make_router([reply("ok")], providers=[provider("p1"), provider("p2")], fail={"p1"})
    assert await chat("me", "你好") == "ok"
    rows = await db.get_db().fetchall("SELECT provider FROM llm_usage")
    assert [r["provider"] for r in rows] == ["p2"]


async def test_6_budget_exceeded_skips_model(monkeypatch):
    monkeypatch.setattr(settings, "DAILY_TOKEN_LIMIT", 1000)
    await budget.record_usage("me", "p", "m", "chat", 800, 200, 0.0)
    _, backend = make_router([reply("不应被调用")])
    answer = await chat("me", "你好")
    assert "上限" in answer
    assert backend.calls == []
    assert await count_messages() == 0


async def test_7_parallel_tool_calls():
    register_weather(delay=0.3)
    make_router([
        reply(tool_calls=[("fake_weather", {"city": "上海"}), ("fake_weather", {"city": "北京"})]),
        reply("两地都多云。"),
    ])
    start = time.perf_counter()
    assert await chat("me", "上海和北京天气") == "两地都多云。"
    assert time.perf_counter() - start < 0.55  # 串行需要 0.6 秒以上


# ---------------------------------------------------------------- 补充用例
async def test_history_is_included_in_next_turn():
    _, backend = make_router([reply("记住了。"), reply("你住在上海。")])
    await chat("me", "我住上海")
    await chat("me", "我住哪里")
    convo = [(m["role"], m["content"]) for m in backend.calls[1]["messages"][1:]]
    assert convo == [("user", "我住上海"), ("assistant", "记住了。"), ("user", "我住哪里")]


async def test_sessions_are_isolated():
    _, backend = make_router([reply("好的。")])
    await chat("me", "第一句", session_id="a")
    await chat("me", "第二句", session_id="b")
    assert [m["role"] for m in backend.calls[1]["messages"]] == ["system", "user"]


async def test_history_is_limited(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_HISTORY_TURNS", 2)
    _, backend = make_router([reply("嗯。")])
    for i in range(4):
        await chat("me", f"第{i}句")
    convo = [m["content"] for m in backend.calls[3]["messages"][1:]]
    assert convo == ["第1句", "嗯。", "第2句", "嗯。", "第3句"]


async def test_invalid_tool_arguments_are_reported_to_model():
    register_weather()
    _, backend = make_router([reply(tool_calls=[("fake_weather", "{bad json")]), reply("抱歉，参数有误。")])
    events = await collect("天气")
    assert next(e for e in events if e.type == "tool_end").ok is False
    tool_msg = next(m for m in backend.calls[1]["messages"] if m["role"] == "tool")
    assert "JSON" in json.loads(tool_msg["content"])["error"]


async def test_unknown_tool_is_reported_to_model():
    _, backend = make_router([reply(tool_calls=[("no_such_tool", {})]), reply("这个功能暂不支持。")])
    assert await chat("me", "帮我订机票") == "这个功能暂不支持。"
    tool_msg = next(m for m in backend.calls[1]["messages"] if m["role"] == "tool")
    assert "未知工具" in json.loads(tool_msg["content"])["error"]


async def test_assistant_tool_message_format():
    register_weather()
    _, backend = make_router([reply("我查一下。", tool_calls=[("fake_weather", {"city": "上海"})]), reply("多云。")])
    await chat("me", "上海天气")
    assistant = backend.calls[1]["messages"][-2]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == "我查一下。"
    assert assistant["tool_calls"][0]["function"]["name"] == "fake_weather"
    assert backend.calls[1]["messages"][-1]["tool_call_id"] == assistant["tool_calls"][0]["id"]


async def test_all_providers_fail():
    make_router([reply("x")], providers=[provider("p1"), provider("p2")], fail={"p1", "p2"})
    events = await collect("你好")
    assert events[-1].type == "error"
    with pytest.raises(AgentError):
        await chat("me", "你好")
    assert await count_messages() == 0


async def test_no_providers_configured():
    from app.agent.llm import LLMRouter, set_router
    from tests.helpers import ScriptedBackend

    set_router(LLMRouter(providers=[], backend=ScriptedBackend(steps=[reply("x")])))
    events = await collect("你好")
    assert events[-1].type == "error"
    assert "LLM_PROVIDERS" in events[-1].text


async def test_mid_stream_failure_keeps_partial_and_does_not_failover():
    _, backend = make_router(
        [reply("这是一段很长的回答", raise_after_tokens=True)], providers=[provider("p1"), provider("p2")]
    )
    events = await collect("讲讲")
    assert "token" in [e.type for e in events]
    assert events[-1].type == "error"
    assert [c["provider"] for c in backend.calls] == ["p1"]
    rows = await db.get_db().fetchall("SELECT content FROM messages WHERE role = 'assistant'")
    assert rows and rows[0]["content"].endswith("（回答中断）")


async def test_strong_tier_prefers_strong_provider():
    _, backend = make_router([reply("ok")], providers=[provider("cheap1"), provider("strong1", tier="strong")])
    events = [e async for e in chat_stream("me", "分析一下", tier="strong")]
    assert events[-1].type == "done"
    assert backend.calls[0]["provider"] == "strong1"


async def test_profile_and_memories_in_system_prompt():
    now = utc_now_iso()
    await db.get_db().execute(
        "INSERT INTO profile(user_id, key, value_json, updated_at) VALUES ('me', 'city', '\"上海\"', ?)", (now,)
    )
    await db.get_db().execute(
        "INSERT INTO memories(id, user_id, content, created_at, updated_at) VALUES ('m1', 'me', '用户喜欢爬山', ?, ?)",
        (now, now),
    )
    _, backend = make_router([reply("好的")])
    await chat("me", "周末去哪")
    system = backend.calls[0]["messages"][0]["content"]
    assert "上海" in system
    assert "- 用户喜欢爬山" in system
    assert "星期" in system


async def test_usage_cost_recorded():
    make_router([reply("ok", pt=1_000_000, ct=1_000_000)], providers=[provider("p", price_in=0.3, price_out=1.2)])
    await chat("me", "hi")
    cost = await db.get_db().fetchval("SELECT cost_usd FROM llm_usage")
    assert abs(cost - 1.5) < 1e-9


async def test_budget_warning_still_answers(monkeypatch):
    monkeypatch.setattr(settings, "DAILY_TOKEN_LIMIT", 1000)
    await budget.record_usage("me", "p", "m", "chat", 850, 0, 0.0)
    make_router([reply("仍然可以回答")])
    assert (await budget.check_budget()).state == "warn"
    assert await chat("me", "你好") == "仍然可以回答"


async def test_background_extract_is_called(monkeypatch):
    seen = []

    async def fake_extract(uid, user_text, answer):
        seen.append((uid, user_text, answer))
        return []

    monkeypatch.setattr(core, "extract_async", fake_extract)
    make_router([reply("好的")])
    await chat("me", "我喜欢跑步")
    await core.wait_background()
    assert seen == [("me", "我喜欢跑步", "好的")]


async def test_background_extract_failure_is_swallowed(monkeypatch):
    async def broken_extract(uid, user_text, answer):
        raise RuntimeError("extract failed")

    monkeypatch.setattr(core, "extract_async", broken_extract)
    make_router([reply("好的")])
    assert await chat("me", "我喜欢跑步") == "好的"
    await core.wait_background()
