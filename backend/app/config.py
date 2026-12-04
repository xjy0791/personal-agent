"""全局配置。所有配置都从这里读取，禁止在业务代码中直接使用 os.environ（见 00-conventions 第 3 节）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]


class LLMProvider(BaseModel):
    """一个 OpenAI 兼容的大模型服务。价格单位：美元 / 百万 tokens，仅用于记账。"""

    name: str
    base_url: str
    api_key: SecretStr
    model: str
    tier: Literal["cheap", "strong"] = "cheap"
    price_in: float = 0.0
    price_out: float = 0.0
    stream_usage: bool = True  # 接口是否支持 stream_options.include_usage（不支持时改为 false，用量会按字数估算）


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BACKEND_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    # ---- 基础 ----
    TZ: str = "Asia/Shanghai"
    DB_URL: str = "sqlite:///data/agent.db"  # 相对路径基于 backend/ 目录
    CHROMA_DIR: str = "data/chroma"
    LOG_DIR: str = "data/logs"
    LOG_LEVEL: str = "INFO"
    API_TOKEN: str = ""  # 08 号模块使用

    # ---- 大模型（01）----
    # 默认架构下“大脑”是 AWS Quick，本项目作为本地工具服务（MCP）被 Quick 调用，不需要配置大模型。
    # 只有想脱离 Quick、用命令行 cli_chat.py 直接对话时才需要填写（JSON 数组，见 .env.example）。
    LLM_PROVIDERS: str = "[]"
    LLM_TIMEOUT_S: float = 30
    LLM_TEMPERATURE: float = 0.3
    DAILY_TOKEN_LIMIT: int = 2_000_000  # 0 表示不限制
    BUDGET_WARN_RATIO: float = 0.8
    USD_CNY: float = 7.1  # 用量报表换算人民币

    # ---- Agent（01）----
    AGENT_MAX_TOOL_ROUNDS: int = 6
    AGENT_HISTORY_TURNS: int = 20
    TOOL_TIMEOUT_S: float = 30
    TOOL_RESULT_MAX_CHARS: int = 6000
    DEMO_TOOLS: bool = True  # 注册 echo 演示工具

    # ---- 免费额度与数据源 ----
    QUOTA_CONFIG: str = "config/quotas.yaml"  # 各数据源每分钟 / 每天 / 每月的自设上限
    SOURCES_CONFIG: str = "config/sources.yaml"  # 已实测的免费数据源清单
    MCP_USER_ID: str = "me"  # Quick 通过 MCP 调用工具时使用的用户 ID（单用户）

    # ---- 外部服务（后续模块使用）----
    QWEATHER_KEY: str = ""  # 可选；和风天气每月 5 万次免费
    QWEATHER_HOST: str = ""  # 和风控制台-设置中的 API Host，如 abcxyz.qweatherapi.com
    AMAP_KEY: str = ""  # 可选；高德个人认证开发者（非商业）有免费月配额
    COINGECKO_DEMO_KEY: str = ""  # 可选；不填则用免 Key 公共接口
    TUSHARE_TOKEN: str = ""
    SEARCH_API_KEY: str = ""
    NTFY_URL: str = ""
    NTFY_TOPIC: str = ""
    WECOM_WEBHOOK: str = ""

    # ---- 微信推送（push_wechat 工具，填一项即可）----
    # 默认关闭：第三方推送服务能看到推送内容。改用下面的企业微信智能机器人。
    WECHAT_PUSH_ENABLED: bool = False
    WECHAT_PUSH_PROVIDER: str = ""  # serverchan / pushplus / wxpusher；留空则按下面顺序取第一个已填写的
    SERVERCHAN_SENDKEY: str = ""  # Server酱 Turbo：免实名，每天 5 条免费
    PUSHPLUS_TOKEN: str = ""  # pushplus：需实名认证，实名后微信渠道每天 200 次
    WXPUSHER_SPT: str = ""  # WxPusher 极简推送 SPT

    # ---- 企业微信智能机器人（app/wecom，长连接模式，无需公网服务器）----
    WECOM_BOT_ID: str = ""  # 智能机器人 → API 模式 → 长连接 中的 BotID
    WECOM_BOT_SECRET: str = ""  # 长连接专用 Secret（不要泄露）
    WECOM_OWNER_USERID: str = ""  # 只执行这个 userid 发来的指令；留空时机器人只回复“你的 userid 是…”
    WECOM_WS_URL: str = "wss://openws.work.weixin.qq.com"
    WECOM_RELAY_TIMEOUT_MIN: int = 30  # 复杂问题转给 Quick 后，最多等多少分钟

    # ---- 独立运行（不依赖 Kiro / AWS Quick）----
    BRIEF_ENABLED: bool = False  # true：桥接程序自己按时间表取数、排版、推送播报
    BRIEF_TIMES: str = ",".join(f"{h:02d}:00" for h in range(7, 24))  # 默认 07:30 到 23:30 每小时一次；网页里改的优先
    RUN_BRIDGE: bool = False  # true：Web 服务启动时一并运行微信桥接程序（云端单进程部署用）

    # ---- 复杂问题经邮件转给 Quick（Quick 收到邮件后自动运行“私人助理”）----
    RELAY_TIMEOUT_MIN: int = 30  # 转给 Quick 后最多等多少分钟（微信 ClawBot）
    RELAY_SMTP_HOST: str = "smtp.163.com"  # QQ 邮箱为 smtp.qq.com
    RELAY_SMTP_PORT: int = 465  # SSL

    # ---- 微信 ClawBot（app/clawbot，扫码绑定：python scripts\clawbot_login.py）----
    CLAWBOT_OWNER_USERID: str = ""  # 留空时用扫码绑定的微信号；只执行主人的指令
    RELAY_SMTP_USER: str = ""  # 专用发件邮箱，如 xxx@163.com
    RELAY_SMTP_PASSWORD: str = ""  # 邮箱的“授权码”（不是登录密码）
    RELAY_TO: str = ""  # Quick 的收件地址，如 xxx@us-east-1.mail.quick.aws.com

    def llm_providers(self) -> list[LLMProvider]:
        raw = json.loads(self.LLM_PROVIDERS or "[]")
        if not isinstance(raw, list):
            raise ValueError("LLM_PROVIDERS 必须是 JSON 数组")
        return [LLMProvider(**p) for p in raw]

    def llm_ready(self) -> bool:
        """是否配置了至少一个大模型（网页提问、微信追问需要）。配置写错时按“没配置”处理。"""
        try:
            return bool(self.llm_providers())
        except (ValueError, TypeError):
            return False


settings = Settings()
