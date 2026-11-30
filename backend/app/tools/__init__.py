"""工具包：导入时注册全部工具。新增业务工具模块后，在下面导入它。"""

from app.config import settings
from app.tools import (
    article,  # noqa: F401  新闻原文读取
    finance,  # noqa: F401  04 行情
    news,  # noqa: F401  05 AI 新闻
    prefs,  # noqa: F401  02 偏好参数
    system,  # noqa: F401  额度查询（同时注册 api_usage 表）
    weather,  # noqa: F401  03 天气
    wechat,  # noqa: F401  07 微信 ClawBot（推送与回复）
)
from app.tools.registry import REGISTRY, ToolResult, ToolSpec, call_tool, openai_tools, tool

if settings.WECOM_BOT_ID.strip():
    from app.tools import wecom  # noqa: F401  企业微信智能机器人（配置了才启用）

if settings.WECHAT_PUSH_ENABLED:
    from app.tools import push  # noqa: F401  第三方微信推送（默认关闭）

if settings.DEMO_TOOLS:
    from app.tools import echo  # noqa: F401

__all__ = ["REGISTRY", "ToolResult", "ToolSpec", "call_tool", "openai_tools", "tool"]
