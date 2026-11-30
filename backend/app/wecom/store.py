"""企业微信桥接的本地存储（表前缀 wecom_）。实现见 app/msgstore.py。

企业微信规定一个机器人同时只能有一个长连接，所以只有桥接程序（python -m app.wecom）连企业微信；
MCP 工具服务的 wecom_send 只往发件箱里写一条。
"""

from __future__ import annotations

from app.msgstore import ALIVE_WINDOW, DEDUPE_WINDOW, REPLY_WINDOW, MsgStore, digest, parse_ts
from app.msgstore import now_utc as _now

__all__ = ["ALIVE_WINDOW", "DEDUPE_WINDOW", "REPLY_WINDOW", "digest", "parse_ts", "_now"]

_S = MsgStore("wecom")
new_request = _S.new_request
get_request = _S.get_request
set_request = _S.set_request
open_requests = _S.open_requests
enqueue = _S.enqueue
queued = _S.queued
mark_outbox = _S.mark_outbox
set_state = _S.set_state
get_state = _S.get_state
heartbeat = _S.heartbeat
bridge_alive = _S.bridge_alive
