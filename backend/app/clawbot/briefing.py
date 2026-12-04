"""独立播报：桥接程序自己按时间表取数、排版、写入发件箱，不依赖 Kiro 或 AWS Quick。

时间点优先用用户在网页或微信里设置的偏好 brief_times，没有设置就用 .env 的 BRIEF_TIMES。
播报内容由模板生成（app.wecom.commands.build_brief），不调用大模型。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from app import delivery, users
from app.clawbot import store
from app.config import settings
from app.memory import prefs
from app.utils import TZ_CN, now_cn
from app.wecom import commands

log = logging.getLogger("app.clawbot.briefing")

GRACE = timedelta(minutes=5)  # 错过整点后，5 分钟内仍然补发
TICK_S = 20.0
BUILD_TIMEOUT_S = 180.0
LAST_SLOT_KEY = "brief_last_slot"


def parse_times(spec: str | list[str] | None) -> list[tuple[int, int]]:
    """“07:30,12:30” 或列表 → [(7, 30), (12, 30)]，去重排序；不合法的项忽略。"""
    items = spec if isinstance(spec, list) else str(spec or "").replace("，", ",").split(",")
    out: set[tuple[int, int]] = set()
    for item in items:
        try:
            hh, mm = str(item).strip().split(":")
            h, m = int(hh), int(mm)
        except ValueError:
            continue
        if 0 <= h <= 23 and 0 <= m <= 59:
            out.add((h, m))
    return sorted(out)


OLD_DEFAULT = [(h, 30) for h in range(7, 24)]  # 以前的默认值：07:30–23:30


async def load_times(uid: str) -> list[tuple[int, int]]:
    user = parse_times(await prefs.get_pref(uid, "brief_times", None))
    if user == OLD_DEFAULT:  # 网页里存着旧默认值：按新默认（整点）走
        user = []
    return user or parse_times(settings.BRIEF_TIMES)


def due_slot(now: datetime, times: list[tuple[int, int]], last: str | None) -> str | None:
    """现在该发哪一档？返回形如 "2026-11-30 11:30" 的编号；没有到点或这一档已经发过就返回 None。"""
    now = now.astimezone(TZ_CN)
    latest: datetime | None = None
    for h, m in times:
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if t <= now and (latest is None or t > latest):
            latest = t
    if latest is None or now - latest > GRACE:
        return None
    slot = f"{latest:%Y-%m-%d} {latest.hour:02d}:{latest.minute:02d}"
    return None if slot == last else slot


def next_fire(now: datetime, times: list[tuple[int, int]]) -> datetime | None:
    """下一次播报的时间（北京时间），没有设置时间点就返回 None。"""
    if not times:
        return None
    now = now.astimezone(TZ_CN)
    for day in (0, 1):
        for h, m in times:
            t = (now + timedelta(days=day)).replace(hour=h, minute=m, second=0, microsecond=0)
            if t > now:
                return t
    return None


async def send_now(uid: str, *, build: Callable[[str], Awaitable[str]] | None = None) -> tuple[int, bool]:
    """现在生成一份播报并写入发件箱，返回 (发件箱编号, 是否因重复被合并)。"""
    make = build or (lambda u: commands.build_brief(u, mark_seen=True))  # 真发送才把新闻记为已播
    text = await asyncio.wait_for(make(uid), BUILD_TIMEOUT_S)
    return await delivery.send_to_id(uid, text)


async def brief_loop(
    stop: asyncio.Event,
    uid: str,
    *,
    clock: Callable[[], datetime] = now_cn,
    build: Callable[[str], Awaitable[str]] | None = None,
    tick: float = TICK_S,
) -> None:
    log.info("独立播报已启动（不依赖 Kiro / Quick）")
    while not stop.is_set():
        try:
            slot = due_slot(clock(), await load_times(uid), await store.get_state(LAST_SLOT_KEY))
            if slot:
                await store.set_state(LAST_SLOT_KEY, slot)  # 先记下，生成失败也不在同一档里反复重发
                oid, dup = await send_now(uid, build=build)
                log.info("播报 %s 已写入发件箱 #%s%s", slot, oid, "（重复，已合并）" if dup else "")
        except Exception:  # noqa: BLE001 - 播报出错不能让循环退出
            log.exception("生成播报失败")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=tick)


async def broadcast_loop(
    stop: asyncio.Event,
    *,
    clock: Callable[[], datetime] = now_cn,
    build: Callable[[str], Awaitable[str]] | None = None,
    tick: float = TICK_S,
) -> None:
    """给每个启用的用户按他自己的时间点和订阅内容播报。用户可以随时增减，每轮重新读名单。"""
    log.info("多用户独立播报已启动")
    while not stop.is_set():
        try:
            people = await users.active_users()
        except Exception:  # noqa: BLE001
            log.exception("读取用户名单失败")
            people = []
        for person in people:
            uid = person["user_id"]
            key = LAST_SLOT_KEY if person["is_admin"] else f"{LAST_SLOT_KEY}:{uid}"
            try:
                slot = due_slot(clock(), await load_times(uid), await store.get_state(key))
                if slot:
                    await store.set_state(key, slot)  # 先记下，失败也不在同一档里反复重发
                    oid, dup = await send_now(uid, build=build)
                    log.info("播报 %s → %s 已送出 #%s%s", slot, uid, oid, "（重复，已合并）" if dup else "")
            except Exception:  # noqa: BLE001 - 一个用户出错不影响其他人
                log.exception("给 %s 播报失败", uid)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=tick)
