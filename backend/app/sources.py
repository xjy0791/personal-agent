"""读取 config/sources.yaml（已实测的免费数据源清单）。接口地址、品种代码、新闻源一律从这里取，不写死在代码里。

文件修改后自动重新加载（按修改时间判断），改配置不用重启连接器。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from app.config import BACKEND_DIR, settings

_cache: dict[str, Any] | None = None
_mtime: float | None = None


def _path() -> Path:
    path = Path(settings.SOURCES_CONFIG)
    return path if path.is_absolute() else BACKEND_DIR / path


def load_sources() -> dict[str, Any]:
    global _cache, _mtime
    path = _path()
    try:
        mtime: float | None = path.stat().st_mtime
    except OSError:
        mtime = None
    if _cache is None or mtime != _mtime:
        _cache = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        _mtime = mtime
    return _cache


def reload_sources() -> None:
    global _cache
    _cache = None


def section(*keys: str, default: Any = None) -> Any:
    """按路径取配置，如 section("finance", "eastmoney")；不存在时返回 default。"""
    node: Any = load_sources()
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node
