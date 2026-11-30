"""SQLite 访问层。

单用户、低并发，直接用标准库 sqlite3，通过 asyncio.to_thread 放到线程里执行，不阻塞事件循环。
所有时间字段存 UTC ISO 8601 字符串。后续模块用 register_schema() 追加自己的表。
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from app.config import BACKEND_DIR, settings

SCHEMA: list[str] = [
    # 01：对话历史（只存最终的问与答，不存工具调用的中间消息）
    """CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL, session_id TEXT NOT NULL,
        role TEXT NOT NULL, content TEXT NOT NULL,
        created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(user_id, session_id, id)",
    # 01：大模型用量
    """CREATE TABLE IF NOT EXISTS llm_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, purpose TEXT NOT NULL,
        prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0, estimated INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_llm_usage_time ON llm_usage(created_at)",
    # 00：工具调用日志
    """CREATE TABLE IF NOT EXISTS tool_calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL, tool TEXT NOT NULL, args_summary TEXT,
        ok INTEGER NOT NULL, error TEXT, source TEXT, duration_ms INTEGER,
        created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_tool_calls_time ON tool_calls(created_at)",
    # 00：通用缓存
    """CREATE TABLE IF NOT EXISTS kv_cache (
        key TEXT PRIMARY KEY, value_json TEXT NOT NULL,
        expires_at TEXT NOT NULL, created_at TEXT NOT NULL)""",
    # 02：结构化画像
    """CREATE TABLE IF NOT EXISTS profile (
        user_id TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, key))""",
    # 02：语义记忆（V1.0 起向量另存于 Chroma，id 一致）
    """CREATE TABLE IF NOT EXISTS memories (
        id TEXT PRIMARY KEY, user_id TEXT NOT NULL, content TEXT NOT NULL,
        type TEXT NOT NULL DEFAULT '事实', importance REAL NOT NULL DEFAULT 0.5,
        source_msg_id INTEGER, deleted INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_memories_user ON memories(user_id, deleted, updated_at)",
]


def register_schema(*ddl: str) -> None:
    """后续模块追加建表语句（必须使用 IF NOT EXISTS）。"""
    for stmt in ddl:
        if stmt not in SCHEMA:
            SCHEMA.append(stmt)


def resolve_db_path(url: str) -> str:
    """支持 sqlite:///path、sqlite+aiosqlite:///path、纯路径和 :memory:；相对路径基于 backend/ 目录。"""
    raw = url.strip()
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    if raw in ("", ":memory:"):
        return ":memory:"
    path = Path(raw)
    if not path.is_absolute():
        path = BACKEND_DIR / path
    return str(path)


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None：自动提交；check_same_thread=False：允许在 to_thread 的线程中使用，由锁保证串行
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._closed = False
        for pragma in ("PRAGMA journal_mode=WAL", "PRAGMA busy_timeout=5000", "PRAGMA foreign_keys=ON"):
            self._conn.execute(pragma)

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """执行一条写语句，返回 lastrowid。"""

        def run() -> int:
            with self._lock:
                return self._conn.execute(sql, tuple(params)).lastrowid or 0

        return await asyncio.to_thread(run)

    async def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        data = [tuple(r) for r in rows]

        def run() -> None:
            with self._lock:
                self._conn.execute("BEGIN")
                try:
                    self._conn.executemany(sql, data)
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise

        await asyncio.to_thread(run)

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        def run() -> list[dict[str, Any]]:
            with self._lock:
                rows = self._conn.execute(sql, tuple(params)).fetchall()
            return [dict(r) for r in rows]

        return await asyncio.to_thread(run)

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        def run() -> dict[str, Any] | None:
            with self._lock:
                row = self._conn.execute(sql, tuple(params)).fetchone()
            return dict(row) if row is not None else None

        return await asyncio.to_thread(run)

    async def fetchval(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        row = await self.fetchone(sql, params)
        if not row:
            return default
        value = next(iter(row.values()))
        return default if value is None else value

    def close(self) -> None:
        if not self._closed:
            with self._lock:
                self._conn.close()
            self._closed = True


_db: Database | None = None


def get_db() -> Database:
    global _db
    if _db is None:
        _db = Database(resolve_db_path(settings.DB_URL))
    return _db


def reset_db(url: str | None = None) -> Database:
    """切换数据库（测试、评测使用）。"""
    global _db
    close_db()
    _db = Database(resolve_db_path(url or settings.DB_URL))
    return _db


def close_db() -> None:
    global _db
    if _db is not None:
        _db.close()
    _db = None


async def init_db() -> None:
    """建表（幂等）。"""
    db = get_db()
    for stmt in SCHEMA:
        await db.execute(stmt)
