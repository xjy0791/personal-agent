"""日志：JSON 格式写入 data/logs/app.log（每天切分，保留 30 天），并自动给密钥打码（见 00-conventions 第 9 节）。"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from app.config import BACKEND_DIR, settings

_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{6,}|Bearer\s+[A-Za-z0-9._\-]{6,}|(?:key|token|secret)=[A-Za-z0-9._\-]{6,})",
    re.IGNORECASE,
)
_configured = False


def redact(text: str) -> str:
    """把形如 sk-xxx、Bearer xxx、key=xxx 的片段只保留前 6 个字符。"""
    return _SECRET_RE.sub(lambda m: m.group(0)[:6] + "***", text)


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = None
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            data["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(data, ensure_ascii=False)


def setup_logging(level: str | None = None, *, console: bool = True, log_dir: str | None = None) -> None:
    """重复调用无副作用。console=False 时只写文件（命令行对话时使用，避免日志打断输出）。"""
    global _configured
    if _configured:
        return
    root = logging.getLogger()
    root.setLevel((level or settings.LOG_LEVEL).upper())

    directory = Path(log_dir or settings.LOG_DIR)
    if not directory.is_absolute():
        directory = BACKEND_DIR / directory
    directory.mkdir(parents=True, exist_ok=True)

    file_handler = TimedRotatingFileHandler(directory / "app.log", when="midnight", backupCount=30, encoding="utf-8")
    file_handler.setFormatter(JsonFormatter())
    file_handler.addFilter(RedactFilter())
    root.addHandler(file_handler)

    if console:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        console_handler.addFilter(RedactFilter())
        root.addHandler(console_handler)

    # 这两个库在 INFO 级别会打印完整请求地址（可能带密钥），只保留警告以上
    for noisy in ("httpx", "httpcore", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _configured = True
