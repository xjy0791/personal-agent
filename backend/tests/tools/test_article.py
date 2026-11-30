"""新闻原文读取：正文提取、拒绝内网地址、重定向检查、新闻工具新名称。"""

import httpx
import pytest

from app.tools import article
from app.tools.registry import REGISTRY, call_tool
from tests.helpers import install_web

PAGE = (
    "<html><head><title>大模型发布</title></head><body><nav>首页 导航</nav>"
    "<article><h1>大模型发布新版本</h1><p>" + "这是正文第一段，介绍新模型的能力和价格。" * 30 + "</p>"
    "<script>var x=1;</script><p>第二段：发布时间与影响。</p></article><footer>版权所有</footer></body></html>"
)


def test_html_to_text_drops_noise():
    title, text = article.html_to_text(PAGE)
    assert title == "大模型发布"
    assert "正文第一段" in text and "第二段" in text
    assert "var x" not in text and "首页 导航" not in text and "版权所有" not in text


@pytest.mark.parametrize("url", ["http://127.0.0.1/a", "http://localhost/a", "http://192.168.1.5/a",
                                 "http://169.254.169.254/latest", "file:///etc/passwd", "ftp://x.test/a"])
async def test_private_and_non_http_urls_refused(url):
    r = await call_tool("me", "read_article", {"url": url})
    assert not r.ok and r.data is None


async def _public(monkeypatch):
    async def ok(url: str) -> None:
        return None

    monkeypatch.setattr(article, "check_public_url", ok)


async def test_read_article_ok_and_redirect(monkeypatch):
    await _public(monkeypatch)
    web = install_web(monkeypatch)
    web.add("https://n.test/a", handler=lambda req: httpx.Response(302, headers={"location": "https://n.test/b"}))
    web.add("https://n.test/b", handler=lambda req: httpx.Response(200, content=PAGE.encode(), headers={"content-type": "text/html; charset=utf-8"}))
    r = await call_tool("me", "read_article", {"url": "https://n.test/a", "max_chars": 500})
    assert r.ok, r.error
    assert r.data["url"] == "https://n.test/b" and r.data["title"] == "大模型发布"
    assert len(r.data["text"]) <= 500 and r.data["truncated"] is True


async def test_redirect_to_private_is_refused(monkeypatch):
    web = install_web(monkeypatch)
    web.add("https://n.test/a", handler=lambda req: httpx.Response(302, headers={"location": "http://127.0.0.1/admin"}))

    async def fake(url: str) -> None:
        if "127.0.0.1" in url:
            raise article.ArticleError("不允许访问本机或内网地址")

    monkeypatch.setattr(article, "check_public_url", fake)
    r = await call_tool("me", "read_article", {"url": "https://n.test/a"})
    assert not r.ok and "内网" in r.error


async def test_empty_page_reports_failure(monkeypatch):
    await _public(monkeypatch)
    web = install_web(monkeypatch)
    web.add("https://n.test/e", handler=lambda req: httpx.Response(200, content=b"<html><body><div id=app></div></body></html>", headers={"content-type": "text/html"}))
    r = await call_tool("me", "read_article", {"url": "https://n.test/e"})
    assert not r.ok and "正文" in r.error


def test_news_tool_names_registered():
    assert "get_news" in REGISTRY and "get_ai_news" in REGISTRY and "read_article" in REGISTRY
