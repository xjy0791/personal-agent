"""共享 httpx 客户端：超时 10 秒；网络错误和 5xx 最多重试 2 次（见 00-conventions 第 7 节）。

传入 quota="数据源名" 时，每次实际发出请求（包括重试）前都会登记额度（见 app/quota.py），
超出自设上限时抛 QuotaExceeded，不会发出请求。
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import httpx

from app import VERSION

DEFAULT_TIMEOUT = 10.0
_client: httpx.AsyncClient | None = None
_client_loop: asyncio.AbstractEventLoop | None = None
_sleep = asyncio.sleep  # 测试中替换为不等待


def get_http() -> httpx.AsyncClient:
    """每个事件循环一个客户端（测试中每个用例的事件循环不同）。"""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            headers={"User-Agent": f"PersonalAgent/{VERSION}"},
            follow_redirects=True,
        )
        _client_loop = loop
    return _client


async def close_http() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        with contextlib.suppress(Exception):
            await _client.aclose()
    _client = None


async def request(
    method: str,
    url: str,
    *,
    retries: int = 2,
    backoff: tuple[float, ...] = (0.5, 1.0),
    quota: str | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """发送请求。只在网络错误和 5xx 时重试；4xx 直接返回，由调用方处理。"""
    if quota:
        from app import quota as quota_mod  # 延迟导入，避免循环依赖
    for attempt in range(retries + 1):
        if quota:
            await quota_mod.acquire(quota)
        try:
            resp = await get_http().request(method, url, **kwargs)
        except httpx.TransportError:
            if attempt >= retries:
                raise
        else:
            if resp.status_code < 500 or attempt >= retries:
                return resp
        await _sleep(backoff[min(attempt, len(backoff) - 1)])
    raise RuntimeError("unreachable")


async def get_json(url: str, *, quota: str | None = None, **kwargs: Any) -> Any:
    resp = await request("GET", url, quota=quota, **kwargs)
    resp.raise_for_status()
    return resp.json()
