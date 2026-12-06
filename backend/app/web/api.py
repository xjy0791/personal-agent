"""网页后台的接口（/api/…）。单用户，用 .env 的 API_TOKEN 当令牌（Authorization: Bearer …）。

令牌没设置（或短于 16 位）时全部接口返回 503：默认关闭，不会因为忘了设置而裸奔。
"""

from __future__ import annotations

import asyncio
import time
from contextvars import ContextVar
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from app import VERSION, delivery, users
from app.clawbot import account as acct
from app.clawbot import briefing, store
from app.config import settings
from app.memory import prefs
from app.tools import finance, news
from app.tools.registry import call_tool
from app.utils import now_cn
from app.wecom import commands

MIN_TOKEN_LEN = 16
FAIL_LIMIT = 10  # 同一来源 10 分钟内最多输错 10 次
FAIL_WINDOW_S = 600
ASK_TIMEOUT_S = 150
HIDDEN_PREFS = {"brief_time", "wake_time"}  # 旧的单个时间点，网页里用 brief_times
_fails: dict[str, list[float]] = {}


_current: ContextVar[dict[str, Any]] = ContextVar("current_user")


def uid() -> str:
    """当前请求的用户 ID（由令牌决定）。"""
    return _current.get()["user_id"]


def me() -> dict[str, Any]:
    return _current.get()


async def require_token(request: Request, authorization: str = Header(default="")) -> None:
    if len(settings.API_TOKEN.strip()) < MIN_TOKEN_LEN:
        raise HTTPException(503, f"网页后台没有开启：请在 backend/.env 设置 API_TOKEN（至少 {MIN_TOKEN_LEN} 位随机字符）后重启")
    who = request.client.host if request.client else "?"
    now = time.monotonic()
    recent = [t for t in _fails.get(who, []) if now - t < FAIL_WINDOW_S]
    if len(recent) >= FAIL_LIMIT:
        raise HTTPException(429, "输错次数太多，请 10 分钟后再试")
    user = await users.resolve_token(authorization.removeprefix("Bearer ").strip())
    if user is None:
        _fails[who] = [*recent, now]
        raise HTTPException(401, "令牌不对")
    _fails.pop(who, None)
    _current.set(user)


async def require_admin() -> None:
    if not me()["is_admin"]:
        raise HTTPException(403, "只有管理员可以做这个")


router = APIRouter(prefix="/api", dependencies=[Depends(require_token)])


# ---------------------------------------------------------------- 我和用户管理
def _public(u: dict[str, Any]) -> dict[str, Any]:
    """给网页看的用户信息：机器人地址里的 key 是密码，只显示末 4 位。"""
    t = u.get("target") or ""
    return {"user_id": u["user_id"], "name": u["name"], "channel": u["channel"], "enabled": u["enabled"],
            "is_admin": u["is_admin"], "target_hint": ("…" + t[-4:]) if t else ""}


def _me_public() -> dict[str, Any]:
    return _public(me())


class ChannelBody(BaseModel):
    channel: Literal["wecom_webhook", "clawbot", "none"]
    target: str = ""


@router.put("/me/channel")
async def put_my_channel(body: ChannelBody) -> dict[str, Any]:
    try:
        if me()["is_admin"]:
            if body.channel == "none":
                raise users.UserError("管理员请选微信 ClawBot 或企业微信群机器人")
            u = await users.set_admin_channel(body.channel, body.target)
        else:
            u = await users.update_user(uid(), channel=body.channel, target=body.target)
    except users.UserError as e:
        raise HTTPException(400, str(e)) from e
    _current.set(u)
    return _public(u)


@router.post("/me/test")
async def send_test() -> dict[str, Any]:
    try:
        await delivery.send_to(me(), f"✅ 测试消息：{me()['name']}，推送渠道通了。")
    except (delivery.DeliveryError, users.UserError) as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


class NewUserBody(BaseModel):
    name: str = Field(min_length=1, max_length=20)
    channel: Literal["wecom_webhook", "none"] = "none"
    target: str = ""


class UserPatch(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    channel: Literal["wecom_webhook", "none"] | None = None
    target: str | None = None


@router.get("/users", dependencies=[Depends(require_admin)])
async def list_all_users() -> dict[str, Any]:
    return {"users": [_public(u) for u in await users.list_users()]}


@router.post("/users", dependencies=[Depends(require_admin)])
async def add_user(body: NewUserBody) -> dict[str, Any]:
    try:
        u, token = await users.create_user(body.name, body.channel, body.target)
    except users.UserError as e:
        raise HTTPException(400, str(e)) from e
    return {"user": _public(u), "token": token, "note": "令牌只显示这一次，请马上发给对方"}


@router.put("/users/{user_id}", dependencies=[Depends(require_admin)])
async def patch_user(user_id: str, body: UserPatch) -> dict[str, Any]:
    try:
        u = await users.update_user(user_id, name=body.name, channel=body.channel, target=body.target,
                                    enabled=body.enabled)
    except users.UserError as e:
        raise HTTPException(400, str(e)) from e
    return _public(u)


@router.post("/users/{user_id}/token", dependencies=[Depends(require_admin)])
async def new_token(user_id: str) -> dict[str, Any]:
    try:
        return {"token": await users.rotate_token(user_id), "note": "旧令牌已失效；新令牌只显示这一次"}
    except users.UserError as e:
        raise HTTPException(400, str(e)) from e


@router.delete("/users/{user_id}", dependencies=[Depends(require_admin)])
async def remove_user(user_id: str) -> dict[str, Any]:
    try:
        await users.delete_user(user_id)
    except users.UserError as e:
        raise HTTPException(400, str(e)) from e
    return {"deleted": user_id}


# ---------------------------------------------------------------- 状态
@router.get("/status")
async def status() -> dict[str, Any]:
    alive, last = await store.bridge_alive()
    ctx = await store.get_state("owner_ctx") or {}
    at = store.parse_ts(ctx.get("at"))
    age = None if at is None else round((store.now_utc() - at).total_seconds() / 3600, 1)
    times = await briefing.load_times(uid())
    nxt = briefing.next_fire(now_cn(), times)
    return {
        "me": _me_public(),
        "version": VERSION,
        "bound": acct.load_account() is not None,
        "bridge": {"alive": alive, "last_heartbeat": last},
        "push": {"health": await store.get_state("push_health"), "ctx_age_h": age,
                 "needs_reply": bool((await store.get_state("push_health") or {}).get("ok") is False),
                 "outbox": await store.outbox_counts()},
        "brief": {"enabled": settings.BRIEF_ENABLED, "times": [f"{h:02d}:{m:02d}" for h, m in times],
                  "next": nxt.isoformat(timespec="minutes") if nxt else None},
        "llm_ready": settings.llm_ready(),
    }


# ---------------------------------------------------------------- 订阅设置
def _source_rows(off: set[str]) -> list[dict[str, Any]]:
    return [{"id": s["id"], "name": s.get("name", s["id"]), "lang": s.get("lang", ""),
             "enabled": s.get("enabled", True) and s["id"] not in off}
            for s in (news.news_conf().get("sources") or [])]


@router.get("/settings")
async def get_settings() -> dict[str, Any]:
    profile = await prefs.get_profile(uid())
    off = set(profile.get("news_sources_off") or [])
    specs = []
    for key, (kind, rule, desc) in prefs.PREF_SPECS.items():
        if key in HIDDEN_PREFS:
            continue
        spec: dict[str, Any] = {"key": key, "kind": kind, "desc": desc}
        if kind == "enum":
            spec["options"] = list(rule)
        elif kind in ("int", "float"):
            spec["min"], spec["max"] = rule
        specs.append(spec)
    return {
        "prefs": {k: v for k, v in profile.items() if k not in HIDDEN_PREFS},
        "specs": specs,
        "symbols": [{"name": s["name"], "aliases": list(s.get("aliases") or [])} for s in finance.symbols()],
        "default_watchlist": finance.default_watchlist(),
        "default_times": [f"{h:02d}:{m:02d}" for h, m in briefing.parse_times(settings.BRIEF_TIMES)],
        "sources": _source_rows(off),
    }


class PrefBody(BaseModel):
    value: Any = None
    op: Literal["set", "add", "remove", "delete"] = "set"


@router.put("/settings/{key}")
async def put_setting(key: str, body: PrefBody) -> dict[str, Any]:
    if key not in prefs.PREF_SPECS or key in HIDDEN_PREFS:
        raise HTTPException(404, f"不支持的设置项：{key}")
    r = await call_tool(uid(), "update_preferences", {"key": key, "value": body.value, "op": body.op})
    if not r.ok:
        raise HTTPException(400, r.error or "保存失败")
    return r.data if isinstance(r.data, dict) else {"key": key}


class SourceBody(BaseModel):
    enabled: bool


@router.put("/sources/{source_id}")
async def put_source(source_id: str, body: SourceBody) -> dict[str, Any]:
    if source_id not in {s["id"] for s in news.news_conf().get("sources") or []}:
        raise HTTPException(404, f"没有这个新闻源：{source_id}")
    op = "remove" if body.enabled else "add"
    await prefs.set_pref(uid(), "news_sources_off", [source_id], op=op)
    off = set(await prefs.get_pref(uid(), "news_sources_off", []) or [])
    return {"sources": _source_rows(off)}


# ---------------------------------------------------------------- 播报
@router.get("/brief/preview")
async def brief_preview() -> dict[str, str]:
    return {"text": await asyncio.wait_for(commands.build_brief(uid()), briefing.BUILD_TIMEOUT_S)}


@router.post("/brief/send")
async def brief_send() -> dict[str, Any]:
    try:
        oid, dup = await briefing.send_now(uid())
    except (delivery.DeliveryError, users.UserError) as e:
        raise HTTPException(400, str(e)) from e
    return {"outbox_id": oid, "duplicate": dup}


@router.get("/alerts/preview")
async def alerts_preview() -> dict[str, Any]:
    """现在的新闻各得多少分，哪些会被即时推送（只看不发）。"""
    from app.clawbot import alerts

    now = now_cn()
    min_score = int(await prefs.get_pref(uid(), "alert_min_score", alerts.DEFAULT_MIN_SCORE))
    cands = await asyncio.wait_for(alerts.candidates(uid(), now, topics=True), alerts.BUILD_TIMEOUT_S)
    rows = [{"title": c["title"], "source": c["source"], "url": c["url"], "score": c["score"],
             "will_push": c["score"]["total"] >= min_score and c["score"]["ai"] > 0}
            for c in cands[:15]]
    return {"min_score": min_score, "items": rows}


# ---------------------------------------------------------------- 提问
class AskBody(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    deep: bool = False  # True：优先用 strong 档的模型（更慢更贵，适合代码和法律问题）


@router.post("/ask")
async def ask(body: AskBody) -> dict[str, str]:
    if not settings.llm_ready():
        raise HTTPException(503, "还没有配置大模型：请在 backend/.env 设置 LLM_PROVIDERS 后重启")
    from app.agent.core import AgentError, chat  # 延迟导入：没配置大模型时不加载

    try:
        answer = await asyncio.wait_for(
            chat(uid(), body.question.strip(), session_id="web", tier="strong" if body.deep else "cheap"),
            ASK_TIMEOUT_S)
    except AgentError as e:
        raise HTTPException(503, str(e)) from e
    except TimeoutError as e:
        raise HTTPException(504, "回答超时，请换个问法或稍后再试") from e
    return {"answer": answer}
