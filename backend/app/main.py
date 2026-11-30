"""FastAPI 入口：/health、网页后台接口（/api）和页面（/）。

启动（在 backend/ 目录下）：uvicorn app.main:app --host 127.0.0.1 --port 8000
云端单进程部署：设置 RUN_BRIDGE=true，微信桥接程序和独立播报随服务一起运行（见 docs/deploy-cloud.md）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles

from app import VERSION
from app.config import settings
from app.db import close_db, get_db, init_db
from app.http import close_http
from app.logging_setup import setup_logging
from app.web.api import router as web_router

log = logging.getLogger("app.main")
STATIC_DIR = Path(__file__).parent / "web" / "static"
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
       "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


async def _run_bridge(stop: asyncio.Event) -> None:
    from app.clawbot import account as acct
    from app.clawbot.bridge import ClawBridge

    if not acct.load_account():
        log.error("RUN_BRIDGE=true 但还没有绑定 ClawBot：先运行 python scripts/clawbot_login.py 扫码")
        return
    await ClawBridge().run_forever(stop)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    setup_logging()
    await init_db()
    stop = asyncio.Event()
    bridge: asyncio.Task[None] | None = None
    if settings.RUN_BRIDGE:
        from app.tools import REGISTRY as _tools  # noqa: F401  快捷指令要调用本地工具

        bridge = asyncio.create_task(_run_bridge(stop))
    yield
    stop.set()
    if bridge is not None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(bridge, 30)
    await close_http()
    close_db()


app = FastAPI(title="Personal Agent", version=VERSION, lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)


@app.middleware("http")
async def security_headers(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    resp = await call_next(request)
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.path.startswith("/api"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.get("/health")
async def health() -> dict[str, Any]:
    try:
        db_ok = await get_db().fetchval("SELECT 1") == 1
    except Exception:  # noqa: BLE001
        db_ok = False
    return {"status": "ok" if db_ok else "degraded", "db": db_ok, "scheduler": settings.BRIEF_ENABLED,
            "version": VERSION}


app.include_router(web_router)
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
