"""数据源自动切换（见 00-conventions 第 6 节）。"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

log = logging.getLogger("app.providers")


class AllProvidersFailed(Exception):
    """所有数据源都失败。errors 属性：{数据源名: 错误说明}。"""

    errors: dict[str, str]


def provider_name(p: Any) -> str:
    return getattr(p, "name", None) or repr(p)


async def with_fallback(providers: Sequence[Any], method: str, *args: Any, **kwargs: Any) -> tuple[Any, str]:
    """依次调用 providers[i].<method>(*args, **kwargs)，返回 (结果, 数据源名)。全部失败时抛 AllProvidersFailed。"""
    errors: dict[str, str] = {}
    for p in providers:
        name = provider_name(p)
        try:
            result = await getattr(p, method)(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 - 任何异常都换下一个数据源
            log.warning("数据源 %s.%s 失败，尝试下一个：%r", name, method, e)
            errors[name] = repr(e)[:300]
            continue
        return result, name
    exc = AllProvidersFailed("所有数据源都失败：" + "；".join(f"{k}: {v}" for k, v in errors.items()))
    exc.errors = errors
    raise exc
