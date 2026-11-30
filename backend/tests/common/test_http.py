"""共享 HTTP 客户端的重试策略（用 respx 模拟，不访问网络）。"""

import httpx
import pytest
import respx

from app import http, quota
from app.quota import QuotaExceeded, QuotaRule


@respx.mock
async def test_retry_on_5xx_then_success():
    route = respx.get("https://x.test/a").mock(side_effect=[httpx.Response(503), httpx.Response(200, json={"ok": 1})])
    resp = await http.request("GET", "https://x.test/a", backoff=(0,))
    assert resp.status_code == 200
    assert route.call_count == 2


@respx.mock
async def test_no_retry_on_4xx():
    route = respx.get("https://x.test/b").mock(return_value=httpx.Response(404))
    resp = await http.request("GET", "https://x.test/b", backoff=(0,))
    assert resp.status_code == 404
    assert route.call_count == 1


@respx.mock
async def test_gives_up_after_retries():
    route = respx.get("https://x.test/c").mock(return_value=httpx.Response(500))
    resp = await http.request("GET", "https://x.test/c", retries=2, backoff=(0,))
    assert resp.status_code == 500
    assert route.call_count == 3


@respx.mock
async def test_get_json():
    respx.get("https://x.test/d").mock(return_value=httpx.Response(200, json={"a": [1, 2]}))
    assert await http.get_json("https://x.test/d") == {"a": [1, 2]}


@respx.mock
async def test_quota_counts_every_attempt_and_blocks_when_exhausted(monkeypatch):
    monkeypatch.setattr(quota, "load_rules", lambda: {"t": QuotaRule(per_day=3)})
    route = respx.get("https://x.test/q").mock(side_effect=[httpx.Response(503), httpx.Response(200)])
    await http.request("GET", "https://x.test/q", quota="t", backoff=(0,))  # 重试共 2 次请求
    assert route.call_count == 2
    assert (await quota.remaining("t"))["day"] == 1
    route.side_effect = None
    route.return_value = httpx.Response(200)
    await http.request("GET", "https://x.test/q", quota="t")
    with pytest.raises(QuotaExceeded):
        await http.request("GET", "https://x.test/q", quota="t")
    assert route.call_count == 3  # 超额后不再发出请求
