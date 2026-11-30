"""大模型用量与费用报表。

用法（在 backend/ 目录下）：python scripts/usage_report.py [--days 7]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.budget import usage_summary, used_today  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import close_db, init_db  # noqa: E402


async def main(days: int) -> None:
    await init_db()
    try:
        rows = await usage_summary(days)
        today = await used_today()
    finally:
        close_db()
    title = "今天" if days == 1 else f"最近 {days} 天（含今天）"
    print(f"\n大模型用量 · {title}\n")
    if not rows:
        print("  没有记录。")
    total_usd = 0.0
    total_tokens = 0
    for r in rows:
        usd = r["cost_usd"] or 0.0
        tokens = (r["prompt_tokens"] or 0) + (r["completion_tokens"] or 0)
        total_usd += usd
        total_tokens += tokens
        flag = "  *含估算" if r["estimated"] else ""
        print(f"  {r['provider']:<10} {r['model']:<22} {r['purpose']:<8} {r['calls']:>5} 次  "
              f"{r['prompt_tokens'] or 0:>10,} 入 {r['completion_tokens'] or 0:>9,} 出  ${usd:>8.4f}{flag}")
    print(f"\n  合计 {total_tokens:,} tokens，约 ${total_usd:.4f} ≈ ¥{total_usd * settings.USD_CNY:.2f}"
          f"（汇率按 {settings.USD_CNY}）")
    if settings.DAILY_TOKEN_LIMIT > 0:
        print(f"  今日预算：{today:,} / {settings.DAILY_TOKEN_LIMIT:,} tokens（{today / settings.DAILY_TOKEN_LIMIT:.0%}）")
    print("  说明：费用按 .env 中配置的单价计算，未计入缓存命中折扣，实际以厂商账单为准。")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=1)
    asyncio.run(main(parser.parse_args().days))
