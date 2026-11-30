"""工具注册表与统一调用入口（见 00-conventions 第 5 节）。

工具契约：
1. 用 @tool 注册，参数是 pydantic 模型；
2. 签名固定为 async def fn(uid: str, args: XxxArgs) -> ToolResult；
3. 不向外抛异常（call_tool 兜底，异常一律转为 ok=False）；
4. data 必须能被 JSON 序列化，并且尽量精简（会计入 token）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from app.config import settings
from app.db import get_db
from app.logging_setup import redact
from app.utils import truncate, utc_now_iso

log = logging.getLogger("app.tools")


class ToolResult(BaseModel):
    ok: bool
    data: Any = None
    error: str | None = None  # 给模型看的简短中文错误说明
    source: str | None = None  # 数据来源，如 "open-meteo"
    as_of: str | None = None  # 数据时间（ISO 8601，北京时间）

    def to_model_json(self, limit: int | None = None) -> str:
        text = json.dumps(self.model_dump(exclude_none=True), ensure_ascii=False, default=str)
        return truncate(text, limit or settings.TOOL_RESULT_MAX_CHARS)


ToolFn = Callable[[str, Any], Awaitable[Any]]


@dataclass
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    fn: ToolFn
    timeout_s: float | None = None


REGISTRY: dict[str, ToolSpec] = {}


def tool(
    name: str, description: str, args_model: type[BaseModel], *, timeout_s: float | None = None
) -> Callable[[ToolFn], ToolFn]:
    """注册工具。description：一句话说明用途 + 一句话说明什么时候该用，全部用中文。"""

    def deco(fn: ToolFn) -> ToolFn:
        if name in REGISTRY:
            log.warning("工具 %s 被重复注册，后注册的覆盖先注册的", name)
        REGISTRY[name] = ToolSpec(name, description, args_model, fn, timeout_s)
        return fn

    return deco


def _clean_schema(node: Any) -> Any:
    """去掉 pydantic 生成的 title 字段以节省 token；不会误删名为 title 的参数。"""
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "title" and isinstance(v, str):
                continue
            if k == "properties" and isinstance(v, dict):
                out[k] = {pk: _clean_schema(pv) for pk, pv in v.items()}
            else:
                out[k] = _clean_schema(v)
        return out
    if isinstance(node, list):
        return [_clean_schema(x) for x in node]
    return node


def openai_tools(names: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """转换为 OpenAI tools 参数。names 为空时返回全部已注册工具。"""
    specs = list(REGISTRY.values()) if names is None else [REGISTRY[n] for n in names if n in REGISTRY]
    return [
        {
            "type": "function",
            "function": {
                "name": s.name,
                "description": s.description,
                "parameters": _clean_schema(s.args_model.model_json_schema()),
            },
        }
        for s in specs
    ]


def _validation_message(e: ValidationError) -> str:
    parts = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err.get("loc", ())) or "参数"
        parts.append(f"{loc}: {err.get('msg', '')}")
    return "参数校验失败：" + "；".join(parts)


async def _run(spec: ToolSpec, uid: str, raw_args: Any) -> ToolResult:
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args) if raw_args.strip() else {}
        except json.JSONDecodeError as e:
            return ToolResult(ok=False, error=f"参数不是合法的 JSON：{e.msg}，请修正后重试")
    if raw_args is None:
        raw_args = {}
    if not isinstance(raw_args, dict):
        return ToolResult(ok=False, error="参数必须是 JSON 对象")
    try:
        args = spec.args_model.model_validate(raw_args)
    except ValidationError as e:
        return ToolResult(ok=False, error=_validation_message(e))

    timeout = spec.timeout_s or settings.TOOL_TIMEOUT_S
    try:
        out = await asyncio.wait_for(spec.fn(uid, args), timeout=timeout)
    except TimeoutError:
        return ToolResult(ok=False, error=f"工具执行超时（超过 {timeout:g} 秒）")
    except Exception as e:  # noqa: BLE001 - 工具契约：异常一律转为 ok=False
        log.exception("工具 %s 执行出错", spec.name)
        return ToolResult(ok=False, error="工具执行出错：" + truncate(repr(e), 200))

    if isinstance(out, ToolResult):
        return out
    if isinstance(out, dict | list):
        return ToolResult(ok=True, data=out)
    return ToolResult(ok=False, error="工具返回值格式不正确")


async def _log_call(uid: str, name: str, raw_args: Any, result: ToolResult, started: float) -> None:
    try:
        summary = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False, default=str)
        await get_db().execute(
            "INSERT INTO tool_calls(user_id, tool, args_summary, ok, error, source, duration_ms, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                uid,
                name,
                redact(truncate(summary, 300)),
                int(result.ok),
                result.error,
                result.source,
                int((time.perf_counter() - started) * 1000),
                utc_now_iso(),
            ),
        )
    except Exception:  # noqa: BLE001 - 日志失败不影响工具结果
        log.warning("写入 tool_calls 失败", exc_info=True)


async def call_tool(uid: str, name: str, raw_args: dict[str, Any] | str | None) -> ToolResult:
    """参数校验 → 执行（带超时）→ 记录 tool_calls；任何异常都转成 ToolResult(ok=False)。"""
    started = time.perf_counter()
    spec = REGISTRY.get(name)
    if spec is None:
        result = ToolResult(ok=False, error=f"未知工具：{name}")
    else:
        result = await _run(spec, uid, raw_args)
    await _log_call(uid, name, raw_args, result, started)
    return result
