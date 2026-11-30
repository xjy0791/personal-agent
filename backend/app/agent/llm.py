"""大模型调用：OpenAI 兼容接口、多厂商按顺序自动切换、流式输出、用量记账（见 01-agent-core 第 3 节）。

切换规则：某家在**开始输出之前**失败（超时、429、5xx、Key 错误等），自动换下一家；
已经开始输出后中断，不再切换（避免同一段回答前后来自两个模型），抛 LLMError。
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from app.agent import budget
from app.config import LLMProvider, settings

log = logging.getLogger("app.llm")

Tier = Literal["cheap", "strong"]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # JSON 字符串，原样来自模型


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated: bool = False  # 接口没返回用量时按字数估算


@dataclass
class LLMResult:
    content: str
    tool_calls: list[ToolCall]
    usage: Usage
    provider: str
    model: str
    cost_usd: float = 0.0


# 流式输出的每一项：("token", str) 或最后一项 ("result", LLMResult)
StreamItem = tuple[str, Any]


class LLMError(Exception):
    """大模型调用失败：所有厂商都不可用，或输出中途中断。"""


class Backend(Protocol):
    def stream(
        self,
        p: LLMProvider,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
    ) -> AsyncIterator[StreamItem]: ...


def estimate_tokens(text: str) -> int:
    """粗略估算（中文约 1.5 字一个 token），仅在接口不返回用量时使用。"""
    return max(1, int(len(text) / 1.5))


def calc_cost(p: LLMProvider, u: Usage) -> float:
    return round((u.prompt_tokens * p.price_in + u.completion_tokens * p.price_out) / 1_000_000, 6)


@dataclass
class OpenAIBackend:
    """真实调用：openai SDK，改 base_url 即可接 DeepSeek、通义千问、智谱、本地 Ollama 等。"""

    timeout_s: float = 30.0
    clients: dict[str, Any] = field(default_factory=dict)

    def _client(self, p: LLMProvider) -> Any:
        client = self.clients.get(p.name)
        if client is None:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(
                api_key=p.api_key.get_secret_value(), base_url=p.base_url, timeout=self.timeout_s, max_retries=1
            )
            self.clients[p.name] = client
        return client

    async def stream(
        self,
        p: LLMProvider,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
    ) -> AsyncIterator[StreamItem]:
        kwargs: dict[str, Any] = {"model": p.model, "messages": messages, "temperature": temperature, "stream": True}
        if p.stream_usage:
            kwargs["stream_options"] = {"include_usage": True}
        if tools:
            kwargs["tools"] = tools
        stream = await self._client(p).chat.completions.create(**kwargs)

        parts: list[str] = []
        slots: dict[int, dict[str, str]] = {}
        usage = None
        async for chunk in stream:
            if getattr(chunk, "usage", None):
                usage = chunk.usage
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta is None:
                continue
            if delta.content:
                parts.append(delta.content)
                yield ("token", delta.content)
            for tc in delta.tool_calls or []:
                index = tc.index if tc.index is not None else len(slots)
                slot = slots.setdefault(index, {"id": "", "name": "", "arguments": ""})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function is not None:
                    if tc.function.name and not slot["name"]:
                        slot["name"] = tc.function.name
                    if tc.function.arguments:
                        slot["arguments"] += tc.function.arguments

        content = "".join(parts)
        calls = [
            ToolCall(id=s["id"] or f"call_{i}", name=s["name"], arguments=s["arguments"] or "{}")
            for i, s in sorted(slots.items())
        ]
        if usage is not None:
            u = Usage(prompt_tokens=usage.prompt_tokens or 0, completion_tokens=usage.completion_tokens or 0)
        else:
            u = Usage(
                prompt_tokens=estimate_tokens(json.dumps(messages, ensure_ascii=False, default=str)),
                completion_tokens=estimate_tokens(content + "".join(c.arguments for c in calls)),
                estimated=True,
            )
        yield ("result", LLMResult(content=content, tool_calls=calls, usage=u, provider=p.name, model=p.model))


@dataclass
class LLMRouter:
    providers: list[LLMProvider]
    backend: Backend
    temperature: float = 0.3

    def candidates(self, tier: Tier) -> list[LLMProvider]:
        """先用指定档位的厂商（按配置顺序），再用其他档位的作为兜底。"""
        first = [p for p in self.providers if p.tier == tier]
        return first + [p for p in self.providers if p.tier != tier]

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        tier: Tier = "cheap",
        purpose: str = "chat",
        uid: str = "me",
        temperature: float | None = None,
    ) -> AsyncIterator[StreamItem]:
        if not self.providers:
            raise LLMError("未配置大模型：请在 backend/.env 中设置 LLM_PROVIDERS")
        temp = self.temperature if temperature is None else temperature
        errors: list[str] = []
        for p in self.candidates(tier):
            started = False
            try:
                async for kind, value in self.backend.stream(p, messages, tools, temp):
                    if kind == "result":
                        value.cost_usd = calc_cost(p, value.usage)
                        await self._record(uid, p, purpose, value)
                    started = True
                    yield kind, value
                return
            except LLMError:
                raise
            except Exception as e:  # noqa: BLE001 - 任何错误都尝试下一家
                if started:
                    raise LLMError(f"{p.name} 输出中途中断：{e!r}") from e
                log.warning("大模型 %s 调用失败，尝试下一家：%r", p.name, e)
                errors.append(f"{p.name}: {e!r}"[:300])
        raise LLMError("所有大模型服务都不可用：" + "；".join(errors))

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> LLMResult:
        """非流式便捷接口（记忆提取、新闻摘要等后台任务使用）。"""
        result: LLMResult | None = None
        async for kind, value in self.stream(messages, tools, **kwargs):
            if kind == "result":
                result = value
        if result is None:
            raise LLMError("模型没有返回结果")
        return result

    @staticmethod
    async def _record(uid: str, p: LLMProvider, purpose: str, r: LLMResult) -> None:
        try:
            await budget.record_usage(
                uid, p.name, p.model, purpose, r.usage.prompt_tokens, r.usage.completion_tokens, r.cost_usd,
                r.usage.estimated,
            )
        except Exception:  # noqa: BLE001 - 记账失败不影响回答
            log.warning("写入 llm_usage 失败", exc_info=True)


_router: LLMRouter | None = None


def get_router() -> LLMRouter:
    global _router
    if _router is None:
        _router = LLMRouter(
            providers=settings.llm_providers(),
            backend=OpenAIBackend(timeout_s=settings.LLM_TIMEOUT_S),
            temperature=settings.LLM_TEMPERATURE,
        )
    return _router


def set_router(router: LLMRouter | None) -> None:
    """替换全局路由（测试注入假模型；传 None 则下次按配置重建）。"""
    global _router
    _router = router
