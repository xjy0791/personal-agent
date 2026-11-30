"""企业微信桥接程序入口。

    python -m app.wecom            常驻运行（建议用 scripts\\wecom_bridge.bat 开机自启）
    python -m app.wecom --check    检查配置并试连一次企业微信，成功后退出
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys

from app.config import BACKEND_DIR, settings
from app.db import close_db, init_db
from app.http import close_http
from app.logging_setup import setup_logging

# 必须在 init_db() 之前导入：这些模块在导入时登记自己的数据表，init_db() 才会建表
from app.tools import REGISTRY as _REGISTRY  # noqa: F401  快捷指令要调用本地工具
from app.wecom import store as _store  # noqa: F401

log = logging.getLogger("app.wecom")


def config_problems() -> list[str]:
    from app.wecom import relay

    problems = []
    if not settings.WECOM_BOT_ID.strip() or not settings.WECOM_BOT_SECRET.strip():
        problems.append("缺少 WECOM_BOT_ID / WECOM_BOT_SECRET（企业微信 → 智能机器人 → API 模式 → 长连接）")
    if not settings.WECOM_OWNER_USERID.strip():
        problems.append("还没填 WECOM_OWNER_USERID：先运行桥接程序，在企业微信里给机器人发一句话，它会回复你的 userid")
    if not relay.configured():
        problems.append("未配置邮件转发（RELAY_*）：快捷指令可用，复杂问题暂时不能转给 Quick")
    return problems


async def check() -> int:
    from app.wecom.bridge import AuthFailed, Bridge

    for p in config_problems():
        print("· " + p)
    if not settings.WECOM_BOT_ID.strip() or not settings.WECOM_BOT_SECRET.strip():
        return 2
    bridge = Bridge()
    try:
        bridge.ws = await bridge.connect(bridge.url)
        reader = asyncio.create_task(bridge._reader())
        try:
            await bridge.subscribe()
        finally:
            reader.cancel()
            with contextlib.suppress(BaseException):
                await reader
            await bridge.ws.close()
    except AuthFailed as e:
        print(f"✗ {e}")
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"✗ 连接企业微信失败：{e!r}")
        return 1
    print("✓ 企业微信长连接订阅成功（自检完成后已断开）")
    return 0


async def amain(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.wecom", description="企业微信智能机器人桥接程序")
    parser.add_argument("--check", action="store_true", help="检查配置并试连一次后退出")
    args = parser.parse_args(argv)
    os.chdir(BACKEND_DIR)
    setup_logging(console=sys.stdout is not None)
    await init_db()
    try:
        if args.check:
            return await check()
        problems = config_problems()
        for p in problems:
            log.warning(p)
        if not settings.WECOM_BOT_ID.strip() or not settings.WECOM_BOT_SECRET.strip():
            return 2
        from app.wecom.bridge import Bridge

        await Bridge().run_forever()
        return 0
    finally:
        await close_http()
        close_db()


def main() -> None:
    code = 0
    with contextlib.suppress(KeyboardInterrupt):
        code = asyncio.run(amain(sys.argv[1:]))
    sys.exit(code)


if __name__ == "__main__":
    main()
