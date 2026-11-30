"""微信 ClawBot 扫码绑定（腾讯官方 iLink 协议，接口地址 ilinkai.weixin.qq.com）。

在你自己的电脑上运行：
    cd "D:\\Claude Code\\personal-agent\\backend"
    python scripts\\clawbot_login.py

流程：向微信官方服务器申请绑定二维码 → 在终端显示，并在浏览器打开同一张二维码 → 用手机微信扫码并确认
→ 登录凭证只保存在本机 data\\clawbot\\account.json（不打印、不上传）。
二维码过期会自动刷新（最多 3 次）；手机要求输入数字验证码时，按提示在终端输入。
只用 Python 标准库，不调用任何第三方二维码网站。
"""

from __future__ import annotations

import base64
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.clawbot.qr import encode, to_svg, to_terminal  # noqa: E402

API = "https://ilinkai.weixin.qq.com"
PLUGIN_VERSION = (3, 0, 1)  # iLink 协议要求带插件版本号（与官方 openclaw-weixin 3.x 一致）
DATA_DIR = BACKEND / "data" / "clawbot"
ACCOUNT_FILE = DATA_DIR / "account.json"
QR_HTML = DATA_DIR / "login_qr.html"
MAX_REFRESH = 3
TOTAL_TIMEOUT_S = 8 * 60

Fetch = Callable[[str, str, dict[str, str], bytes | None, float], dict[str, Any]]


def client_version() -> str:
    a, b, c = PLUGIN_VERSION
    return str((a << 16) | (b << 8) | c)


def app_headers() -> dict[str, str]:
    return {"iLink-App-Id": "bot", "iLink-App-ClientVersion": client_version()}


def post_headers() -> dict[str, str]:
    uin = base64.b64encode(str(random.getrandbits(32)).encode()).decode()
    return {**app_headers(), "Content-Type": "application/json", "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": uin}


def http_fetch(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - 固定的微信官方 https 地址
        return json.loads(r.read().decode("utf-8") or "{}")


def request_qr(fetch: Fetch) -> dict[str, Any]:
    body = json.dumps({"local_token_list": []}).encode()
    data = fetch("POST", f"{API}/ilink/bot/get_bot_qrcode?bot_type=3", post_headers(), body, 20)
    if not data.get("qrcode") or not data.get("qrcode_img_content"):
        raise RuntimeError(f"微信没有返回二维码：{ {k: v for k, v in data.items() if k != 'qrcode'} }")
    return data


def show_qr(content: str, open_browser: bool = True) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if content.startswith("data:image"):
        img = f'<img src="{content}" width="320" height="320">'
        print("（二维码是图片，已在浏览器中打开）")
    else:
        matrix = encode(content, "M")
        img = to_svg(matrix)
        print(to_terminal(matrix))
    QR_HTML.write_text(
        "<!doctype html><meta charset='utf-8'><title>微信 ClawBot 绑定</title>"
        "<body style='font-family:sans-serif;text-align:center;padding:40px'>"
        f"<h2>用手机微信扫一扫</h2>{img}<p>扫码后在手机上点“确认”。二维码几分钟内有效，过期会自动刷新。</p>"
        "<p style='color:#888'>本页面只在你的电脑本地显示，不会上传。绑定完成后可以关闭。</p></body>",
        encoding="utf-8")
    if open_browser:
        webbrowser.open(QR_HTML.as_uri())
    print("\n用手机微信“扫一扫”扫描上面的二维码（浏览器里也打开了同一张），然后在手机上确认。")


def save_account(data: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    account = {k: data.get(k) for k in ("bot_token", "ilink_bot_id", "baseurl", "ilink_user_id")}
    account["bound_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    tmp = ACCOUNT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(account, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, ACCOUNT_FILE)


def login(fetch: Fetch = http_fetch, ask: Callable[[str], str] = input, *, open_browser: bool = True,
          clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> int:
    print("正在向微信官方服务器申请绑定二维码……")
    qr = request_qr(fetch)
    show_qr(qr["qrcode_img_content"], open_browser)
    base, refresh, verify = API, 1, ""
    deadline = clock() + TOTAL_TIMEOUT_S
    last = ""
    while clock() < deadline:
        q = {"qrcode": qr["qrcode"]}
        if verify:
            q["verify_code"] = verify
        url = f"{base}/ilink/bot/get_qrcode_status?{urllib.parse.urlencode(q)}"
        try:
            data = fetch("GET", url, app_headers(), None, 40)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            sleep(1)
            continue
        status = str(data.get("status") or "wait")
        if status != last:
            last = status
        if status == "wait":
            continue
        if "need_verifycode" in status:
            verify = ask("手机上显示了一组数字，请输入：").strip()
            continue
        if status == "scaned":
            if verify:
                verify = ""
            print("已扫码，请在手机上点“确认”……")
            continue
        if status == "scaned_but_redirect":
            if data.get("redirect_host"):
                base = f"https://{data['redirect_host']}"
            continue
        if status == "confirmed":
            if not data.get("bot_token"):
                print("✗ 微信确认了绑定，但没有返回登录凭证，请重新运行本脚本。")
                return 1
            save_account(data)
            QR_HTML.unlink(missing_ok=True)
            print(f"✓ 绑定成功！凭证已保存到 {ACCOUNT_FILE}（只在本机，请勿分享）。")
            return 0
        if status == "binded_redirect":
            print("这个 ClawBot 已经绑定过，微信没有发新的凭证。" +
                  ("本机已有凭证，可以直接使用。" if ACCOUNT_FILE.exists() else "如需重新绑定，请先在手机微信里解除绑定。"))
            return 0 if ACCOUNT_FILE.exists() else 1
        if status in ("expired", "verify_code_blocked"):
            refresh += 1
            if refresh > MAX_REFRESH:
                print("✗ 二维码已多次过期，请稍后重新运行本脚本。")
                return 1
            print("二维码已过期，正在刷新……" if status == "expired" else "验证码错误次数过多，正在换一张二维码……")
            verify, base = "", API
            qr = request_qr(fetch)
            show_qr(qr["qrcode_img_content"], open_browser)
            continue
        print(f"（未知状态：{status}，继续等待）")
        sleep(1)
    print("✗ 等待超时（8 分钟），请重新运行本脚本。")
    return 1


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows 终端显示中文和方块字符
    if ACCOUNT_FILE.exists() and "--force" not in sys.argv:
        print(f"本机已经绑定过 ClawBot（{ACCOUNT_FILE}）。如需重新绑定，加参数 --force。")
        sys.exit(0)
    try:
        sys.exit(login())
    except urllib.error.URLError as e:
        print(f"✗ 连不上微信服务器：{e.reason}。请检查网络（不要开代理）后重试。")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(130)


if __name__ == "__main__":
    main()
