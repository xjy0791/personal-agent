"""每个测试使用独立的临时数据库、干净的工具注册表和假模型路由。"""

import pytest

from app import db
from app.agent import budget, core, llm
from app.http import close_http
from app.tools.registry import REGISTRY


@pytest.fixture(autouse=True)
async def _isolated(tmp_path):
    db.reset_db(str(tmp_path / "test.db"))
    await db.init_db()
    saved_tools = dict(REGISTRY)
    budget.reset_warning_state()
    yield
    await core.wait_background()
    await close_http()
    REGISTRY.clear()
    REGISTRY.update(saved_tools)
    llm.set_router(None)
    db.close_db()
