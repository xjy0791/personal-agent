"""多用户：创建用户、各用自己的令牌和设置、管理员专属接口、渠道地址校验、分段发送。"""

import httpx
import pytest

from app import delivery, users
from app.config import settings
from app.main import app
from app.web import api as web_api

ADMIN = "a" * 20
HOOK = users.WEBHOOK_PREFIX + "abcdef1234567890"


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(settings, "API_TOKEN", ADMIN)
    web_api._fails.clear()
    yield
    web_api._fails.clear()


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def auth(token):
    return {"Authorization": f"Bearer {token}"}


async def test_create_user_and_separate_settings(client):
    r = await client.post("/api/users", headers=auth(ADMIN), json={"name": "小王", "channel": "wecom_webhook", "target": HOOK})
    assert r.status_code == 200, r.text
    token, uid = r.json()["token"], r.json()["user"]["user_id"]
    assert "abcdef" not in r.text.replace(token, "")  # 机器人 key 不回显

    assert (await client.put("/api/settings/city", headers=auth(token), json={"value": "杭州"})).status_code == 200
    assert (await client.put("/api/settings/city", headers=auth(ADMIN), json={"value": "上海"})).status_code == 200
    mine = (await client.get("/api/settings", headers=auth(token))).json()["prefs"]
    admin = (await client.get("/api/settings", headers=auth(ADMIN))).json()["prefs"]
    assert mine["city"] == "杭州" and admin["city"] == "上海"
    assert (await client.get("/api/status", headers=auth(token))).json()["me"]["user_id"] == uid


async def test_user_cannot_use_admin_endpoints(client):
    r = await client.post("/api/users", headers=auth(ADMIN), json={"name": "小李"})
    token = r.json()["token"]
    assert (await client.get("/api/users", headers=auth(token))).status_code == 403
    assert (await client.post("/api/users", headers=auth(token), json={"name": "x"})).status_code == 403


async def test_disabled_user_and_rotated_token(client):
    r = await client.post("/api/users", headers=auth(ADMIN), json={"name": "小张"})
    token, uid = r.json()["token"], r.json()["user"]["user_id"]
    new = (await client.post(f"/api/users/{uid}/token", headers=auth(ADMIN))).json()["token"]
    assert (await client.get("/api/status", headers=auth(token))).status_code == 401
    assert (await client.get("/api/status", headers=auth(new))).status_code == 200
    await client.put(f"/api/users/{uid}", headers=auth(ADMIN), json={"enabled": False})
    assert (await client.get("/api/status", headers=auth(new))).status_code == 401


async def test_webhook_must_be_official_address(client):
    bad = await client.post("/api/users", headers=auth(ADMIN),
                            json={"name": "坏人", "channel": "wecom_webhook", "target": "http://192.168.1.1/x"})
    assert bad.status_code == 400
    r = await client.post("/api/users", headers=auth(ADMIN), json={"name": "好人"})
    token = r.json()["token"]
    assert (await client.put("/api/me/channel", headers=auth(token),
                             json={"channel": "wecom_webhook", "target": "https://evil.example/"})).status_code == 400


async def test_active_users_need_channel_and_enabled(client):
    await client.post("/api/users", headers=auth(ADMIN), json={"name": "无渠道"})
    r = await client.post("/api/users", headers=auth(ADMIN), json={"name": "有渠道", "channel": "wecom_webhook", "target": HOOK})
    ids = {u["user_id"] for u in await users.active_users()}
    assert r.json()["user"]["user_id"] in ids and settings.MCP_USER_ID in ids and len(ids) == 2


async def test_delete_user_removes_data(client):
    r = await client.post("/api/users", headers=auth(ADMIN), json={"name": "走人"})
    token, uid = r.json()["token"], r.json()["user"]["user_id"]
    await client.put("/api/settings/city", headers=auth(token), json={"value": "北京"})
    assert (await client.delete(f"/api/users/{uid}", headers=auth(ADMIN))).status_code == 200
    assert (await client.get("/api/status", headers=auth(token))).status_code == 401
    assert (await client.delete(f"/api/users/{settings.MCP_USER_ID}", headers=auth(ADMIN))).status_code == 400


def test_split_chunks_respects_byte_limit():
    text = "\n".join(f"第{i}行" + "字" * 100 for i in range(60))
    parts = delivery.split_chunks(text, 1000)
    assert len(parts) > 1 and all(len(p.encode()) <= 1000 for p in parts)
    assert "".join(parts).replace("\n", "") == text.replace("\n", "")
    assert all(len(p.encode()) <= 1000 for p in delivery.split_chunks("长" * 2000, 1000))


async def test_admin_can_switch_to_wecom_webhook_and_back(client, monkeypatch):
    assert (await users.get_user(users.admin_id()))["channel"] == "clawbot"
    bad = await client.put("/api/me/channel", headers=auth(ADMIN),
                           json={"channel": "wecom_webhook", "target": "https://evil.example/"})
    assert bad.status_code == 400
    assert (await client.put("/api/me/channel", headers=auth(ADMIN), json={"channel": "none"})).status_code == 400

    ok = await client.put("/api/me/channel", headers=auth(ADMIN), json={"channel": "wecom_webhook", "target": HOOK})
    assert ok.status_code == 200 and ok.json()["channel"] == "wecom_webhook"
    assert "abcdef" not in ok.text  # 机器人 key 不回显
    admin = await users.get_user(users.admin_id())
    assert admin["channel"] == "wecom_webhook" and admin["is_admin"]
    assert [u["user_id"] for u in await users.list_users()].count(users.admin_id()) == 1

    sent = []

    async def fake_post(url, text):
        sent.append((url, text))

    monkeypatch.setattr(delivery, "_post_webhook", fake_post)
    await delivery.send_to_id(users.admin_id(), "播报")
    assert sent == [(HOOK, "播报")]

    # 管理员行不能当作别人的登录令牌
    assert (await client.get("/api/settings", headers=auth("!no-login"))).status_code in (401, 403)

    back = await client.put("/api/me/channel", headers=auth(ADMIN), json={"channel": "clawbot"})
    assert back.status_code == 200 and (await users.get_user(users.admin_id()))["channel"] == "clawbot"
