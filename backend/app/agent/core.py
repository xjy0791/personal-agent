"""Agent 核心：组装上下文 → 函数调用循环（最多 N 轮）→ 流式回答（见 01-agent-core 第 5 节）。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Coroutine
from typing import Any, Literal

from pydantic import BaseModel

from app.agent import budget
from app.agent.history import load_history, save_turn
from app.agent.llm import LLMError, LLMResult, Tier, get_router
from app.agent.prompts import FORCE_ANSWER_PROMPT, budget_exceeded_message, render_system
from app.config import settings
from app.memory.extract import extract_async
from app.memory.recall import recall
from app.tools.registry import call_tool, openai_tools
from app.utils import fmt_now

log = logging.getLogger("app.agent")


class AgentEvent(BaseModel):
    type: Literal["token", "tool_start", "tool_end", "done", "error"]
    text: str | None = None  # token / done / error 时为文本；done.text 是完整的最终回答
    tool: str | None = None  # tool_start / tool_end
    ok: bool | None = None  # tool_end
    usage: dict[str, int] | None = None  # done：本次对话累计的 tokens


class AgentError(Exception):
    """chat() 在出错时抛出，内容是给用户看的说明。"""


# ---------------------------------------------------------------- 后台任务（记忆提取等）
_background: set[asyncio.Task[Any]] = set()


def _spawn(coro: Coroutine[Any, Any, Any]) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def wait_background() -> None:
    """等待所有后台任务结束（测试、命令行退出前调用）。"""
    if _background:
        await asyncio.gather(*list(_background), return_exceptions=True)


async def _extract_safely(uid: str, user_text: str, answer: str) -> None:
    try:
        await extract_async(uid, user_text, answer)
    except Exception:  # noqa: BLE001 - 后台失败不影响对话
        log.exception("后台记忆提取失败（不影响对话）")


# ---------------------------------------------------------------- 主流程
async def build_messages(uid: str, text: str, session_id: str) -> list[dict[str, Any]]:
    mem = await recall(uid, text)
    system = render_system(fmt_now(), mem.profile, mem.snippets)
    history = await load_history(uid, session_id, settings.AGENT_HISTORY_TURNS)
    return [{"role": "system", "content": system}, *history, {"role": "user", "content": text}]


def _assistant_tool_message(result: LLMResult) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": result.content or None,
        "tool_calls": [
            {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments}}
            for tc in result.tool_calls
        ],
    }


async def chat_stream(
    uid: str, text: str, *, session_id: str = "default", tier: Tier = "cheap"
) -> AsyncIterator[AgentEvent]:
    """流式对话。依次产出事件，最后一项一定是 done 或 error。"""
    status = await budget.check_budget()
    if status.state == "exceeded":
        yield AgentEvent(type="done", text=budget_exceeded_message(status.limit),
                         usage={"prompt_tokens": 0, "completion_tokens": 0})
        return

    try:
        router = get_router()
        tools = openai_tools() or None
        messages = await build_messages(uid, text, session_id)
    except Exception as e:  # noqa: BLE001
        log.exception("组装上下文失败")
        yield AgentEvent(type="error", text=f"助手初始化失败：{e}")
        return

    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    max_rounds = max(settings.AGENT_MAX_TOOL_ROUNDS, 0)
    answer = ""
    partial: list[str] = []
    try:
        for round_no in range(max_rounds + 1):
            forced = round_no == max_rounds
            if forced:
                messages.append({"role": "system", "content": FORCE_ANSWER_PROMPT})
            partial = []
            result: LLMResult | None = None
            async for kind, value in router.stream(messages, None if forced else tools, tier=tier, uid=uid):
                if kind == "token":
                    partial.append(value)
                    yield AgentEvent(type="token", text=value)
                else:
                    result = value
            if result is None:
                raise LLMError("模型没有返回结果")
            usage["prompt_tokens"] += result.usage.prompt_tokens
            usage["completion_tokens"] += result.usage.completion_tokens

            if forced or not result.tool_calls:
                answer = result.content
                break

            # 执行本轮的全部工具调用（并行）
            messages.append(_assistant_tool_message(result))
            for tc in result.tool_calls:
                yield AgentEvent(type="tool_start", tool=tc.name)
            outcomes = await asyncio.gather(*(call_tool(uid, tc.name, tc.arguments) for tc in result.tool_calls))
            for tc, outcome in zip(result.tool_calls, outcomes, strict=True):
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": outcome.to_model_json()})
                yield AgentEvent(type="tool_end", tool=tc.name, ok=outcome.ok)
    except LLMError as e:
        log.warning("对话失败：%s", e)
        if partial:  # 已输出的部分保存下来，并标记为未完成
            await save_turn(uid, session_id, text, "".join(partial) + "\n\n（回答中断）")
        yield AgentEvent(type="error", text=f"模型服务暂时不可用，请稍后再试。（{str(e)[:200]}）")
        return
    except Exception as e:  # noqa: BLE001
        log.exception("对话出错")
        yield AgentEvent(type="error", text=f"助手内部错误：{e!r}"[:300])
        return

    answer = answer.strip() or "（模型没有返回内容）"
    await save_turn(uid, session_id, text, answer)
    _spawn(_extract_safely(uid, text, answer))
    yield AgentEvent(type="done", text=answer, usage=usage)


async def chat(uid: str, text: str, *, session_id: str = "default", tier: Tier = "cheap") -> str:
    """非流式：返回最终回答文本；出错时抛 AgentError。"""
    answer: str | None = None
    async for ev in chat_stream(uid, text, session_id=session_id, tier=tier):
        if ev.type == "done":
            answer = ev.text or ""
        elif ev.type == "error":
            raise AgentError(ev.text or "未知错误")
    if answer is None:
        raise AgentError("没有生成回答")
    return answer
