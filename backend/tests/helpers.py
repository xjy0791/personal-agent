"""测试辅助：按脚本返回结果的假模型后端（不访问网络）。"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.agent.llm import LLMResult, LLMRouter, StreamItem, ToolCall, Usage, set_router
from app.config import LLMProvider


def provider(name: str = "fake", tier: str = "cheap", price_in: float = 0.0, price_out: float = 0.0) -> LLMProvider:
    return LLMProvider(
        name=name, base_url="http://fake.invalid", api_key="sk-test", model=f"{name}-model",
        tier=tier, price_in=price_in, price_out=price_out,
    )


def reply(
    content: str = "",
    tool_calls: list[tuple[str, Any]] | None = None,
    *,
    pt: int = 100,
    ct: int = 20,
    raise_after_tokens: bool = False,
) -> dict[str, Any]:
    """一步脚本：模型输出 content 和/或 tool_calls（[(工具名, 参数 dict 或 JSON 字符串)]）。"""
    return {"content": content, "tool_calls": tool_calls or [], "pt": pt, "ct": ct, "raise_after_tokens": raise_after_tokens}


Step = dict[str, Any] | BaseException | Callable[[int, list[dict[str, Any]], Any], Any]


@dataclass
class ScriptedBackend:
    """第 i 次调用使用 steps[i]（超出时重复最后一步）。fail 中的厂商一律抛 503，且不消耗步骤。"""

    steps: list[Step]
    fail: set[str] = field(default_factory=set)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def stream(self, p: LLMProvider, messages: list[dict[str, Any]], tools: Any, temperature: float) -> AsyncIterator[StreamItem]:
        if p.name in self.fail:
            raise RuntimeError(f"{p.name}: 503 Service Unavailable")
        idx = len(self.calls)
        self.calls.append({"provider": p.name, "messages": copy.deepcopy(messages), "tools": tools})
        step = self.steps[min(idx, len(self.steps) - 1)]
        if callable(step):
            step = step(idx, messages, tools)
        if isinstance(step, BaseException):
            raise step
        content = step.get("content", "")
        for i in range(0, len(content), 4):
            yield ("token", content[i : i + 4])
        if step.get("raise_after_tokens"):
            raise RuntimeError("connection reset")
        calls = [
            ToolCall(id=f"call_{idx}_{i}", name=name, arguments=a if isinstance(a, str) else json.dumps(a, ensure_ascii=False))
            for i, (name, a) in enumerate(step.get("tool_calls", []))
        ]
        usage = Usage(prompt_tokens=step.get("pt", 100), completion_tokens=step.get("ct", 20))
        yield ("result", LLMResult(content=content, tool_calls=calls, usage=usage, provider=p.name, model=p.model))


def make_router(
    steps: list[Step], providers: list[LLMProvider] | None = None, fail: set[str] | None = None
) -> tuple[LLMRouter, ScriptedBackend]:
    backend = ScriptedBackend(steps=steps, fail=set(fail or ()))
    router = LLMRouter(providers=providers or [provider()], backend=backend)
    set_router(router)
    return router, backend


# ---------------------------------------------------------------- 假网络（不依赖 respx，按 URL 前缀返回预设响应）
@dataclass
class Route:
    prefix: str
    status: int = 200
    json: Any = None
    text: str | None = None
    content: bytes | None = None
    fail: bool = False
    handler: Callable[[httpx.Request], httpx.Response] | None = None


class FakeWeb:
    """记录每个请求；按最长匹配前缀返回响应。未匹配的地址返回 404。"""

    def __init__(self) -> None:
        self.routes: list[Route] = []
        self.calls: list[str] = []

    def add(self, prefix: str, **kwargs: Any) -> Route:
        self.routes = [r for r in self.routes if r.prefix != prefix]
        route = Route(prefix=prefix, **kwargs)
        self.routes.append(route)
        return route

    def count(self, prefix: str) -> int:
        return sum(1 for c in self.calls if c.startswith(prefix))

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        matches = [r for r in self.routes if url.startswith(r.prefix)]
        if not matches:
            return httpx.Response(404, text="not mocked: " + url)
        r = max(matches, key=lambda m: len(m.prefix))
        if r.fail:
            raise httpx.ConnectError("mocked network failure", request=request)
        if r.handler is not None:
            return r.handler(request)
        if r.json is not None:
            return httpx.Response(r.status, json=r.json)
        if r.content is not None:
            return httpx.Response(r.status, content=r.content)
        return httpx.Response(r.status, text=r.text or "")


def install_web(monkeypatch: Any) -> FakeWeb:
    """把共享 HTTP 客户端换成假网络，并取消重试等待。"""
    from app import http as app_http

    web = FakeWeb()
    client = httpx.AsyncClient(transport=httpx.MockTransport(web.handle))

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(app_http, "get_http", lambda: client)
    monkeypatch.setattr(app_http, "_sleep", no_sleep)
    return web


def query(url: str) -> dict[str, str]:
    return dict(httpx.URL(url).params)
