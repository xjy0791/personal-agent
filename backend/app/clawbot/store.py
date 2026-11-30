"""微信 ClawBot 桥接的本地存储（表前缀 clawbot_）。实现见 app/msgstore.py。"""

from __future__ import annotations

from app.msgstore import REPLY_WINDOW, MsgStore, now_utc, parse_ts

__all__ = ["REPLY_WINDOW", "now_utc", "parse_ts"]

_S = MsgStore("clawbot")
new_request = _S.new_request
get_request = _S.get_request
set_request = _S.set_request
open_requests = _S.open_requests
enqueue = _S.enqueue
queued = _S.queued
mark_outbox = _S.mark_outbox
outbox_row = _S.outbox_row
outbox_counts = _S.outbox_counts
requeue_latest_failed = _S.requeue_latest_failed
set_state = _S.set_state
get_state = _S.get_state
del_state = _S.del_state
heartbeat = _S.heartbeat
bridge_alive = _S.bridge_alive
