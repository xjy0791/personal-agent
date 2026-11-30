"""命令行多轮对话（M1 验收用）。

用法（在 backend/ 目录下）：
    python scripts/cli_chat.py
    python scripts/cli_chat.py --tier strong --session work

对话中的命令：/new 开始新会话   /usage 查看今日用量   /quit 退出
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.budget import usage_summary  # noqa: E402
from app.agent.core import chat_stream, wait_background  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import close_db, init_db  # noqa: E402
from app.http import close_http  # noqa: E402
from app.logging_setup import setup_logging  # noqa: E402
from app.tools.registry import REGISTRY  # noqa: E402

HELP = "命令：/new 新会话  /usage 今日用量  /quit 退出"


async def print_usage() -> None:
    rows = await usage_summary(1)
    if not rows:
        print("  今天还没有调用过大模型。")
        return
    total_usd = 0.0
    for r in rows:
        usd = r["cost_usd"] or 0.0
        total_usd += usd
        flag = "（含估算）" if r["estimated"] else ""
        print(f"  {r['provider']}/{r['model']} [{r['purpose']}] {r['calls']} 次，"
              f"输入 {r['prompt_tokens']:,} / 输出 {r['completion_tokens']:,} tokens，${usd:.4f}{flag}")
    print(f"  合计约 ${total_usd:.4f} ≈ ¥{total_usd * settings.USD_CNY:.3f}")


async def repl(session: str, tier: str, uid: str) -> None:
    setup_logging(console=False)
    await init_db()
    print(f"个人智能助手 · 命令行（会话 {session}，模型档位 {tier}，已注册工具：{', '.join(REGISTRY) or '无'}）")
    print(HELP)
    try:
        while True:
            try:
                text = (await asyncio.to_thread(input, "\n你 > ")).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not text:
                continue
            if text in ("/quit", "/exit", "/q"):
                break
            if text == "/new":
                session = "cli-" + uuid.uuid4().hex[:6]
                print(f"已开始新会话：{session}")
                continue
            if text == "/usage":
                await print_usage()
                continue

            print("助手 > ", end="", flush=True)
            streamed = False
            need_prefix = False
            async for ev in chat_stream(uid, text, session_id=session, tier=tier):
                if ev.type == "token":
                    if need_prefix:
                        print("助手 > ", end="")
                        need_prefix = False
                    print(ev.text, end="", flush=True)
                    streamed = True
                elif ev.type == "tool_start":
                    print(f"\n  🔧 正在调用 {ev.tool} …", flush=True)
                elif ev.type == "tool_end":
                    print(f"  {'✔' if ev.ok else '✘'} {ev.tool}", flush=True)
                    need_prefix = True
                elif ev.type == "done":
                    if not streamed:
                        print(("助手 > " if need_prefix else "") + (ev.text or ""), end="")
                    u = ev.usage or {}
                    print(f"\n  （本轮 tokens：输入 {u.get('prompt_tokens', 0):,}，输出 {u.get('completion_tokens', 0):,}）")
                elif ev.type == "error":
                    print(f"\n  ⚠ {ev.text}")
    finally:
        await wait_background()
        await close_http()
        close_db()


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8")  # Windows 控制台显示中文
    parser = argparse.ArgumentParser(description="个人智能助手 · 命令行对话")
    parser.add_argument("--session", default="cli")
    parser.add_argument("--tier", default="cheap", choices=["cheap", "strong"])
    parser.add_argument("--uid", default="me")
    args = parser.parse_args()
    asyncio.run(repl(args.session, args.tier, args.uid))


if __name__ == "__main__":
    main()
