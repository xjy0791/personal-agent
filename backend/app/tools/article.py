"""读取新闻原文：给定网址，返回网页正文文本（供模型整理、回答微信里的追问）。

只做取数：不调用大模型。只允许公开的 http/https 网址；指向本机、内网、链路本地地址的网址一律拒绝
（包括重定向之后的地址）。额度名 webpage（config/quotas.yaml）。
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urljoin, urlparse

from pydantic import BaseModel, Field

from app.http import request
from app.tools.registry import ToolResult, tool
from app.utils import now_cn

MAX_BYTES = 1_500_000
MAX_REDIRECTS = 3
DEFAULT_CHARS = 4000
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 PersonalAgent/0.1"}
NOTE_FOR_MODEL = "以下是网页正文摘录，可能含导航或广告文字。只依据它回答，不要补充网页没有的信息；引用时附上 url。"


class ArticleError(Exception):
    pass


def _is_public(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    return not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast
                or addr.is_reserved or addr.is_unspecified)


async def check_public_url(url: str) -> None:
    """不是公开的 http/https 网址就抛 ArticleError。"""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ArticleError("只支持 http/https 网址")
    host = p.hostname
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80),
                                                              type=socket.SOCK_STREAM)
    except OSError as e:
        raise ArticleError(f"无法解析域名 {host}") from e
    ips = {i[4][0] for i in infos}
    if not ips or not all(_is_public(ip) for ip in ips):
        raise ArticleError("不允许访问本机或内网地址")


_DROP = re.compile(r"<(script|style|noscript|svg|nav|header|footer|aside|form|iframe)\b[^>]*>.*?</\1>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")
_BLOCK = re.compile(r"</?(p|div|br|li|h[1-6]|tr|section|article|blockquote)\b[^>]*>", re.I)


def html_to_text(raw: str) -> tuple[str, str]:
    """返回 (标题, 正文)。优先取 <article>，否则取整页。"""
    m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
    title = html.unescape(_TAG.sub("", m.group(1))).strip() if m else ""
    body = _DROP.sub(" ", raw)
    art = re.search(r"<article\b[^>]*>(.*?)</article>", body, re.S | re.I)
    if art and len(art.group(1)) > 500:
        body = art.group(1)
    body = _BLOCK.sub("\n", body)
    text = html.unescape(_TAG.sub(" ", body))
    lines = [re.sub(r"[ \t\u3000\xa0]+", " ", ln).strip() for ln in text.splitlines()]
    return title, "\n".join(ln for ln in lines if len(ln) >= 2)


async def fetch_page(url: str) -> tuple[str, str, str]:
    """返回 (最终网址, 标题, 正文)。逐跳检查重定向。"""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        await check_public_url(current)
        resp = await request("GET", current, quota="webpage", retries=1, headers=UA, follow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
            current = urljoin(current, resp.headers["location"])
            continue
        if resp.status_code >= 400:
            raise ArticleError(f"网页返回 HTTP {resp.status_code}")
        ctype = resp.headers.get("content-type", "")
        if ctype and "html" not in ctype and "text" not in ctype and "xml" not in ctype:
            raise ArticleError(f"不是网页（{ctype.split(';')[0]}）")
        title, text = html_to_text(resp.content[:MAX_BYTES].decode(resp.encoding or "utf-8", errors="replace"))
        return current, title, text
    raise ArticleError("重定向次数太多")


class ArticleArgs(BaseModel):
    url: str = Field(description="要读取的网页地址，通常来自新闻列表里的 url")
    max_chars: int = Field(DEFAULT_CHARS, ge=500, le=8000, description="最多返回多少字")


@tool(
    "read_article",
    "读取一个网页（如新闻原文）的正文文字。用户追问某条新闻的详细内容、背景时，先用 get_news_detail 拿到 url，再调用它，"
    "然后用中文整理回答。只能读公开网址。",
    ArticleArgs,
)
async def read_article(uid: str, args: ArticleArgs) -> ToolResult:
    try:
        final, title, text = await fetch_page(args.url.strip())
    except ArticleError as e:
        return ToolResult(ok=False, error=str(e))
    except Exception as e:  # noqa: BLE001 - 额度用完、网络错误等一律转成给模型看的说明
        return ToolResult(ok=False, error=f"读取网页失败：{e!r}"[:200])
    if len(text) < 80:
        return ToolResult(ok=False, error="网页没有可读的正文（可能需要登录或由脚本生成），请直接把原文链接发给用户",
                          data={"url": final})
    data: dict[str, Any] = {"url": final, "title": title, "text": text[: args.max_chars],
                            "truncated": len(text) > args.max_chars, "note": NOTE_FOR_MODEL}
    return ToolResult(ok=True, data=data, source=urlparse(final).hostname, as_of=now_cn().isoformat(timespec="minutes"))
