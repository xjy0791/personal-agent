"""通用缓存：kv_cache 表 + @cached 装饰器（见 00-conventions 第 7 节）。

值必须能被 JSON 序列化；命中缓存时返回的是 JSON 反序列化后的对象（元组会变成列表）。
"""

from __future__ import annotations

import functools
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.db import get_db
from app.utils import utc_now_iso


async def cache_get(key: str) -> Any | None:
    row = await get_db().fetchone("SELECT value_json, expires_at FROM kv_cache WHERE key = ?", (key,))
    if row is None:
        return None
    if row["expires_at"] <= utc_now_iso():
        await get_db().execute("DELETE FROM kv_cache WHERE key = ?", (key,))
        return None
    return json.loads(row["value_json"])


async def cache_set(key: str, value: Any, ttl_s: float) -> None:
    now = datetime.now(UTC)
    await get_db().execute(
        "INSERT INTO kv_cache(key, value_json, expires_at, created_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, "
        "expires_at = excluded.expires_at, created_at = excluded.created_at",
        (
            key,
            json.dumps(value, ensure_ascii=False, default=str),
            (now + timedelta(seconds=ttl_s)).isoformat(timespec="seconds"),
            now.isoformat(timespec="seconds"),
        ),
    )


async def purge_expired() -> None:
    await get_db().execute("DELETE FROM kv_cache WHERE expires_at <= ?", (utc_now_iso(),))


async def fetch_cached(
    key: str,
    fetch: Callable[[], Awaitable[Any]],
    *,
    ttl: float,
    stale_ttl: float = 0,
) -> tuple[Any, str]:
    """先查缓存，未命中再取数；取数失败时退回较旧的备份。

    返回 (值, 标记)：
      "cache" 命中有效缓存（没有发出请求）；
      "live"  刚从数据源取到；
      "stale" 数据源失败（含额度用尽），用了 stale_ttl 内的旧数据。
    数据源失败且没有备份时，原样抛出异常。
    """
    hit = await cache_get(key)
    if hit is not None:
        return hit, "cache"
    try:
        value = await fetch()
    except Exception:
        if stale_ttl > 0:
            old = await cache_get("stale:" + key)
            if old is not None:
                return old, "stale"
        raise
    if value is not None:
        if ttl > 0:
            await cache_set(key, value, ttl)
        if stale_ttl > 0:
            await cache_set("stale:" + key, value, stale_ttl)
    return value, "live"


def cached(ttl: float | Callable[..., float], *, key: str) -> Callable:
    """缓存异步函数的返回值。

    ttl：秒数，或根据参数返回秒数的函数（例如交易时段 300 秒、其他时间 3600 秒）。
    key：缓存键前缀，建议用“模块.函数”，如 "weather.forecast"。
    返回 None 的结果不缓存。
    """

    def deco(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            cache_key = key + ":" + json.dumps([args, kwargs], ensure_ascii=False, sort_keys=True, default=str)
            hit = await cache_get(cache_key)
            if hit is not None:
                return hit
            value = await fn(*args, **kwargs)
            if value is not None:
                seconds = ttl(*args, **kwargs) if callable(ttl) else ttl
                if seconds > 0:
                    await cache_set(cache_key, value, seconds)
            return value

        return wrapper

    return deco
