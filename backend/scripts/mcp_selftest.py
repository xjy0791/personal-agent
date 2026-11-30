"""本地 MCP 服务自检：像 AWS Quick 一样启动服务并完成握手、列工具、调用工具。

用法（在 backend/ 目录、已激活虚拟环境）：
    python scripts/mcp_selftest.py

全部通过后，再到 Quick 桌面端注册本地连接器（见 README“接入 AWS Quick”）。
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.mcp_server"],
        cwd=BACKEND,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout
    next_id = 0

    def send(method: str, params: dict | None = None, *, notify: bool = False) -> dict | None:
        nonlocal next_id
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            next_id += 1
            msg["id"] = next_id
        proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()
        if notify:
            return None
        line = proc.stdout.readline()
        if not line:
            err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            raise RuntimeError("服务没有响应，可能启动失败：\n" + err[-2000:])
        return json.loads(line.decode("utf-8"))

    ok = True
    try:
        t0 = time.perf_counter()
        init = send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "selftest", "version": "1"}})
        print(f"✔ 握手成功（{(time.perf_counter() - t0) * 1000:.0f}ms）：协议 {init['result']['protocolVersion']}，"
              f"服务 {init['result']['serverInfo']['name']} {init['result']['serverInfo']['version']}")
        send("notifications/initialized", notify=True)

        tools = send("tools/list", {})["result"]["tools"]
        print(f"✔ 工具列表（{len(tools)} 个）：" + "、".join(t["name"] for t in tools))

        r = send("tools/call", {"name": "quota_status", "arguments": {}})["result"]
        rows = json.loads(r["content"][0]["text"])["data"]["providers"]
        print(f"✔ quota_status：{len(rows)} 个数据源已配置额度")
        for row in rows:
            lim = row["day_limit"] if row["day_limit"] is not None else "不限"
            print(f"    {row['provider']:<13} 今日 {row['today']}/{lim}  本月 {row['month']}/{row['month_limit'] or '不限'}")

        if any(t["name"] == "echo" for t in tools):
            r = send("tools/call", {"name": "echo", "arguments": {"text": "你好"}})["result"]
            echoed = json.loads(r["content"][0]["text"])["data"]["text"]
            print(f"✔ echo：{echoed}")
            ok = ok and echoed == "你好"

        bad = send("tools/call", {"name": "no_such_tool", "arguments": {}})
        print("✔ 未知工具返回协议错误" if "error" in bad else "✘ 未知工具没有返回错误")
        ok = ok and "error" in bad
    except Exception as e:  # noqa: BLE001
        print(f"✘ 自检失败：{e}")
        ok = False
    finally:
        with contextlib.suppress(Exception):
            proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    print("\n结论：" + ("本地 MCP 服务正常，可以在 Quick 中注册。" if ok else "有检查未通过，请把上面的输出发给我。"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
