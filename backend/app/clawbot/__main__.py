"""微信 ClawBot 桥接程序入口。

    python scripts\\clawbot_login.py    第一次：扫码绑定（凭证只存本机）
    python -m app.clawbot               常驻运行（建议用 scripts\\clawbot_bridge.bat 开机自启）
    python -m app.clawbot --check       检查绑定和配置后退出
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys

# 必须在 init_db() 之前导入：这些模块在导入时登记自己的数据表，init_db() 才会建表
from app import users as _users  # noqa: F401
from app.clawbot import store as _store  # noqa: F401
from app.config import BACKEND_DIR, settings
from app.db import close_db, init_db
from app.http import close_http
from app.logging_setup import setup_logging
from app.tools import REGISTRY as _REGISTRY  # noqa: F401  快捷指令要调用本地工具

log = logging.getLogger("app.clawbot")


def problems() -> list[str]:
    from app.clawbot import account as acct
    from app.wecom import relay

    out = []
    a = acct.load_account()
    if not a:
        out.append("还没有绑定 ClawBot：请先运行 python scripts\\clawbot_login.py 扫码")
    elif not acct.owner_id(a):
        out.append("微信没有返回绑定人 ID：启动后给 ClawBot 发一句话，它会回复你的 ID，填入 .env 的 CLAWBOT_OWNER_USERID")
    from app.clawbot.bridge import ClawBridge

    if not relay.configured() and not ClawBridge._local_llm_ready():
        out.append("没有配置大模型（LLM_PROVIDERS）也没有配置邮件转发（RELAY_*）：快捷指令可用，微信里的追问暂时不能回答")
    return out


async def amain(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.clawbot", description="微信 ClawBot 桥接程序")
    parser.add_argument("--check", action="store_true", help="检查绑定和配置后退出")
    parser.add_argument("--brief-now", action="store_true", help="现在生成一份播报写入发件箱（由运行中的桥接程序发出）后退出")
    args = parser.parse_args(argv)
    os.chdir(BACKEND_DIR)
    setup_logging(console=sys.stdout is not None)
    await init_db()
    try:
        found = problems()
        for p in found:
            (print if args.check else log.warning)("· " + p)
        if args.brief_now:
            from app.clawbot import briefing

            oid, dup = await briefing.send_now(settings.MCP_USER_ID)
            print(f"播报已写入发件箱 #{oid}" + ("（与最近一条重复，已合并）" if dup else "；运行中的桥接程序几秒内会发出"))
            return 0
        if args.check:
            if not found:
                print("✓ 已绑定，配置齐全")
            return 0 if not found or "还没有绑定" not in found[0] else 2
        from app.clawbot import account as acct

        if not acct.load_account():
            return 2
        from app.clawbot.bridge import ClawBridge

        await ClawBridge().run_forever()
        return 0
    finally:
        await close_http()
        close_db()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure") and sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    code = 0
    with contextlib.suppress(KeyboardInterrupt):
        code = asyncio.run(amain(sys.argv[1:]))
    sys.exit(code)


if __name__ == "__main__":
    main()
