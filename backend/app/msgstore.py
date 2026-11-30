"""聊天桥接（企业微信 / 微信 ClawBot）共用的本地存储：待回复的请求、发件箱、桥接程序心跳。

两个进程共用同一个 SQLite 数据库（WAL 模式，可并发读写）：
  * 桥接程序：唯一连接聊天平台的进程。收消息、建请求、发出发件箱里的消息。
  * MCP 工具服务：Quick 调用发送工具时只往发件箱里写一条，由桥接程序发出。
每个平台用自己的一组表（前缀不同），互不影响。
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from app.db import get_db, register_schema
from app.utils import utc_now_iso

REPLY_WINDOW = timedelta(hours=24)  # 收到消息后 24 小时内可以回复
DEDUPE_WINDOW = timedelta(hours=1)
ALIVE_WINDOW = timedelta(seconds=90)  # 心跳每 30 秒左右一次，90 秒没有更新视为桥接程序没在运行


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def now_utc() -> datetime:
    return datetime.now(UTC)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class MsgStore:
    def __init__(self, prefix: str) -> None:
        self.p = prefix
        self._ddl = (
            f"""CREATE TABLE IF NOT EXISTS {prefix}_requests (
                id TEXT PRIMARY KEY, req_id TEXT NOT NULL, userid TEXT NOT NULL,
                chatid TEXT, chattype TEXT NOT NULL, question TEXT NOT NULL,
                stream_id TEXT, stream_closed INTEGER NOT NULL DEFAULT 0, ctx TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL, answered_at TEXT)""",
            f"CREATE INDEX IF NOT EXISTS idx_{prefix}_requests_status ON {prefix}_requests(status, created_at)",
            f"""CREATE TABLE IF NOT EXISTS {prefix}_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT, content TEXT NOT NULL,
                digest TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', error TEXT,
                created_at TEXT NOT NULL, sent_at TEXT)""",
            f"CREATE INDEX IF NOT EXISTS idx_{prefix}_outbox_status ON {prefix}_outbox(status, id)",
            f"""CREATE TABLE IF NOT EXISTS {prefix}_state (
                key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)""",
        )
        register_schema(*self._ddl)
        self._ready_for: int | None = None

    async def _ensure(self) -> None:
        """确保本组表已建好。模块在 init_db() 之后才被导入时，register_schema 来不及生效，这里兜底补建。"""
        db = get_db()
        if self._ready_for == id(db):
            return
        for stmt in self._ddl:
            await db.execute(stmt)
        self._ready_for = id(db)

    # ------------------------------------------------------------ 请求（转给 Quick 的复杂问题）
    async def new_request(self, *, req_id: str, userid: str, chatid: str | None, chattype: str,
                          question: str, stream_id: str | None = None, ctx: str | None = None) -> str:
        await self._ensure()
        rid = "R" + secrets.token_hex(3).upper()
        await get_db().execute(
            f"INSERT INTO {self.p}_requests(id, req_id, userid, chatid, chattype, question, stream_id, ctx, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (rid, req_id, userid, chatid, chattype, question, stream_id, ctx, utc_now_iso()))
        return rid

    async def get_request(self, rid: str) -> dict[str, Any] | None:
        await self._ensure()
        return await get_db().fetchone(f"SELECT * FROM {self.p}_requests WHERE id=?", (rid.strip().upper(),))

    async def set_request(self, rid: str, **fields: Any) -> None:
        await self._ensure()
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        await get_db().execute(f"UPDATE {self.p}_requests SET {cols} WHERE id=?", (*fields.values(), rid))  # noqa: S608

    async def open_requests(self) -> list[dict[str, Any]]:
        await self._ensure()
        return await get_db().fetchall(
            f"SELECT * FROM {self.p}_requests WHERE status IN ('pending', 'answer_queued') ORDER BY created_at")

    # ------------------------------------------------------------ 发件箱
    async def enqueue(self, content: str, *, request_id: str | None = None) -> tuple[int, bool]:
        """写入一条待发消息，返回 (id, 是否重复)。1 小时内相同内容只排队一次。"""
        await self._ensure()
        dg = digest((request_id or "") + "\n" + content)
        since = (now_utc() - DEDUPE_WINDOW).isoformat(timespec="seconds")
        dup = await get_db().fetchone(
            f"SELECT id FROM {self.p}_outbox WHERE digest=? AND status IN ('queued', 'sent') AND created_at>=? LIMIT 1",
            (dg, since))
        if dup:
            return int(dup["id"]), True
        oid = await get_db().execute(
            f"INSERT INTO {self.p}_outbox(request_id, content, digest, created_at) VALUES (?,?,?,?)",
            (request_id, content, dg, utc_now_iso()))
        return oid, False

    async def queued(self, limit: int = 10) -> list[dict[str, Any]]:
        await self._ensure()
        return await get_db().fetchall(
            f"SELECT * FROM {self.p}_outbox WHERE status='queued' ORDER BY id LIMIT ?", (limit,))

    async def mark_outbox(self, oid: int, status: str, error: str | None = None) -> None:
        await self._ensure()
        await get_db().execute(
            f"UPDATE {self.p}_outbox SET status=?, error=?, sent_at=? WHERE id=?",
            (status, (error or "")[:300] or None, utc_now_iso(), oid))

    async def requeue_latest_failed(self, within: timedelta = timedelta(hours=6)) -> int | None:
        """把最近一条发送失败的主动推送（非回复）重新排队，返回它的 id；没有或后面已经有成功发出的就返回 None。

        主人重新联系机器人时用：只补发最新一条，不把积压的旧播报一次性全发出去。
        """
        await self._ensure()
        since = (now_utc() - within).isoformat(timespec="seconds")
        row = await get_db().fetchone(
            f"SELECT id FROM {self.p}_outbox WHERE request_id IS NULL AND status='failed' AND created_at>=? "
            "ORDER BY id DESC LIMIT 1", (since,))
        if not row:
            return None
        later_ok = await get_db().fetchone(
            f"SELECT id FROM {self.p}_outbox WHERE request_id IS NULL AND status='sent' AND id>? LIMIT 1", (row["id"],))
        if later_ok:
            return None
        await get_db().execute(f"UPDATE {self.p}_outbox SET status='queued', error=NULL WHERE id=?", (row["id"],))
        return int(row["id"])

    async def outbox_counts(self) -> dict[str, int]:
        await self._ensure()
        rows = await get_db().fetchall(f"SELECT status, COUNT(*) AS n FROM {self.p}_outbox GROUP BY status")
        return {r["status"]: int(r["n"]) for r in rows}

    async def outbox_row(self, oid: int) -> dict[str, Any] | None:
        await self._ensure()
        return await get_db().fetchone(f"SELECT * FROM {self.p}_outbox WHERE id=?", (oid,))

    # ------------------------------------------------------------ 状态与心跳
    async def set_state(self, key: str, value: Any) -> None:
        await self._ensure()
        await get_db().execute(
            f"INSERT INTO {self.p}_state(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), utc_now_iso()))

    async def get_state(self, key: str, default: Any = None) -> Any:
        await self._ensure()
        row = await get_db().fetchone(f"SELECT value FROM {self.p}_state WHERE key=?", (key,))
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return default

    async def del_state(self, key: str) -> None:
        await self._ensure()
        await get_db().execute(f"DELETE FROM {self.p}_state WHERE key=?", (key,))

    async def heartbeat(self) -> None:
        await self.set_state("bridge_alive", utc_now_iso())

    async def bridge_alive(self) -> tuple[bool, str | None]:
        last = await self.get_state("bridge_alive")
        ts = parse_ts(last)
        return (ts is not None and now_utc() - ts <= ALIVE_WINDOW), last
