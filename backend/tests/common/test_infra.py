"""基础设施：数据库路径、缓存、数据源切换、日志打码、时间格式、健康检查。"""

from datetime import datetime
from pathlib import Path

import pytest

from app import db
from app.agent.budget import used_today
from app.cache import cached
from app.config import BACKEND_DIR, settings
from app.logging_setup import redact
from app.providers.base import AllProvidersFailed, with_fallback
from app.utils import TZ_CN, fmt_now


def test_resolve_db_path_variants(tmp_path):
    assert db.resolve_db_path("sqlite+aiosqlite:///data/a.db") == str(BACKEND_DIR / "data" / "a.db")
    assert db.resolve_db_path("sqlite:///data/a.db") == str(BACKEND_DIR / "data" / "a.db")
    assert db.resolve_db_path(":memory:") == ":memory:"
    absolute = str(tmp_path / "x.db")
    assert db.resolve_db_path(absolute) == absolute
    assert Path(db.resolve_db_path("sqlite:///" + absolute)) == Path(absolute)


async def test_init_db_is_idempotent():
    await db.init_db()
    await db.init_db()
    tables = {r["name"] for r in await db.get_db().fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"messages", "llm_usage", "tool_calls", "kv_cache", "profile", "memories"} <= tables


async def test_cache_hit_miss_and_expiry():
    calls = []

    @cached(ttl=60, key="test.square")
    async def square(x):
        calls.append(x)
        return {"v": x * x}

    assert await square(3) == {"v": 9}
    assert await square(3) == {"v": 9}
    assert calls == [3]
    await square(4)
    assert calls == [3, 4]
    await db.get_db().execute("UPDATE kv_cache SET expires_at = '2000-01-01T00:00:00+00:00'")
    await square(3)
    assert calls == [3, 4, 3]


async def test_cache_skips_none_and_dynamic_ttl():
    calls = []

    @cached(ttl=lambda x: 0 if x == "no" else 60, key="test.maybe")
    async def maybe(x):
        calls.append(x)
        return None if x == "none" else {"x": x}

    await maybe("none")
    await maybe("none")
    await maybe("no")
    await maybe("no")
    assert calls == ["none", "none", "no", "no"]


class _Bad:
    name = "bad"

    async def get(self):
        raise ValueError("down")


class _Good:
    name = "good"

    async def get(self):
        return 42


async def test_with_fallback():
    assert await with_fallback([_Bad(), _Good()], "get") == (42, "good")
    with pytest.raises(AllProvidersFailed) as excinfo:
        await with_fallback([_Bad()], "get")
    assert "bad" in excinfo.value.errors


def test_redact():
    text = redact("key sk-abcdef1234567890 and Bearer abcdefghijkl and token=zzzzzzzzzz")
    assert "sk-abcdef1234567890" not in text
    assert "abcdefghijkl" not in text
    assert "zzzzzzzzzz" not in text


def test_fmt_now():
    assert fmt_now(datetime(2026, 11, 27, 20, 5, tzinfo=TZ_CN)) == "2026年11月27日 星期五 20:05"
    assert fmt_now(datetime(2026, 11, 30, 8, 0, tzinfo=TZ_CN)) == "2026年11月30日 星期一 08:00"


def test_llm_providers_parsing(monkeypatch):
    monkeypatch.setattr(
        settings,
        "LLM_PROVIDERS",
        '[{"name":"a","base_url":"http://x","api_key":"sk-1","model":"m","price_in":0.3,"price_out":1.2}]',
    )
    providers = settings.llm_providers()
    assert providers[0].tier == "cheap"
    assert "sk-1" not in repr(providers[0])  # SecretStr 不会在日志里泄露


async def test_used_today_counts_only_today():
    await db.get_db().execute(
        "INSERT INTO llm_usage(user_id, provider, model, purpose, prompt_tokens, completion_tokens, cost_usd, created_at) "
        "VALUES ('me', 'p', 'm', 'chat', 500, 500, 0, '2000-01-01T00:00:00+00:00')"
    )
    assert await used_today() == 0


async def test_health_endpoint():
    from app.main import app, health

    assert any(getattr(r, "path", "") == "/health" for r in app.routes)
    result = await health()
    assert result["db"] is True and result["status"] == "ok"
