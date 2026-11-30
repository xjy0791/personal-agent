# 00 公共约定（Conventions）

| 项 | 内容 |
|---|---|
| 模块 ID | COMMON |
| 版本 | 全部版本适用 |
| 依赖 | — |
| 工时 | 0.5 人天（搭骨架） |

所有模块都必须遵守本文件。和其他规格冲突时，**以本文件为准**。

---

## 1. 技术基线

| 类别 | 选型与版本 |
|---|---|
| 语言 | Python 3.11+ |
| Web | FastAPI、uvicorn |
| 数据校验 | pydantic v2、pydantic-settings |
| 数据库 | SQLite：标准库 sqlite3，经 `app.db` 封装为异步接口（`asyncio.to_thread`），不引入 ORM；06 号模块的 APScheduler 任务存储再引入 SQLAlchemy |
| 调度 | APScheduler 3.x（AsyncIOScheduler + SQLAlchemyJobStore） |
| HTTP | httpx（异步），重试由 `app.http.request` 实现 |
| 大模型 | openai SDK（OpenAI 兼容接口，改 `base_url` 切换厂商） |
| 测试 | pytest、pytest-asyncio、respx（模拟 httpx）、freezegun（冻结时间） |
| 代码规范 | ruff（lint + format），全部函数写类型注解 |

## 2. 目录结构

```
personal-agent/
├── backend/
│   ├── app/
│   │   ├── main.py              # FastAPI 入口，挂载路由、启动调度器
│   │   ├── config.py            # Settings（pydantic-settings）
│   │   ├── db.py                # SQLite 封装、建表语句（SCHEMA / register_schema）
│   │   ├── utils.py             # 北京时间、格式化等
│   │   ├── cache.py             # kv_cache 与 @cached 装饰器
│   │   ├── http.py              # 共享 httpx 客户端（超时、重试）
│   │   ├── logging_setup.py     # 日志配置与密钥打码（不叫 logging.py，避免与标准库重名）
│   │   ├── agent/               # 01：core.py llm.py prompts.py budget.py
│   │   ├── memory/              # 02：store.py extract.py recall.py
│   │   ├── tools/               # 03–10：registry.py weather.py finance.py news.py ...
│   │   ├── providers/           # 数据源适配器：openmeteo.py qweather.py akshare_p.py ...
│   │   ├── scheduler.py         # 06/07
│   │   ├── push.py              # 07
│   │   └── api/                 # 08：chat.py briefing.py prefs.py memories.py reminders.py
│   ├── config/                  # YAML：symbols.yaml news_sources.yaml advisor_rules.yaml
│   ├── data/                    # 运行时数据（agent.db、jobs.db、chroma/），不提交
│   ├── scripts/                 # check_apis.py verify_numbers.py backup.py
│   ├── tests/                   # 按模块分目录，fixtures/ 放接口样例 JSON
│   ├── .env.example
│   └── pyproject.toml
├── web/                         # 08：MVP Web 聊天页
├── mobile/                      # 11：Flutter
└── docker-compose.yml           # 12
```

## 3. 配置读取

- 所有配置通过 `app.config.settings` 读取，**禁止**在业务代码里直接用 `os.environ`。
- 字段名和 `.env` 完全一致（大写）。新增配置项时，必须同步更新 `.env.example`。

```python
class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    TZ: str = "Asia/Shanghai"
    DB_URL: str = "sqlite:///data/agent.db"   # 也接受 sqlite+aiosqlite:/// 前缀和纯路径
    API_TOKEN: str                      # 08 鉴权
    LLM_PROVIDERS: str                  # JSON 列表，见 01
    DAILY_TOKEN_LIMIT: int = 2_000_000
    QWEATHER_KEY: str = ""
    AMAP_KEY: str = ""
    TUSHARE_TOKEN: str = ""
    SEARCH_API_KEY: str = ""
    NTFY_URL: str = ""
    NTFY_TOPIC: str = ""
    WECOM_WEBHOOK: str = ""
settings = Settings()
```

## 4. 时间与时区

- 业务逻辑统一使用 `ZoneInfo("Asia/Shanghai")`，工具函数 `app.utils.now_cn()` 返回带时区的当前时间。
- 数据库统一存 **UTC**、ISO 8601 格式；展示和推送时再转成北京时间。
- 日期类字段（交易日、预报日）用 `YYYY-MM-DD` 字符串，指的是北京时间的日期。

## 5. 工具统一契约（最重要）

所有给 Agent 调用的工具都必须满足以下 4 条：

1. 用 `@tool` 装饰器注册，参数定义为 pydantic 模型；
2. 函数签名固定为 `async def fn(uid: str, args: XxxArgs) -> ToolResult`；
3. **永远不向外抛异常**，失败时返回 `ok=False`；
4. 返回的 `data` 必须能被 JSON 序列化，并且尽量精简（这部分会计入 token）。

```python
# app/tools/registry.py
class ToolResult(BaseModel):
    ok: bool
    data: dict | list | None = None
    error: str | None = None        # 给模型看的简短中文错误说明
    source: str | None = None       # 数据来源标识，如 "open-meteo"、"akshare"
    as_of: str | None = None        # 数据时间（ISO 8601，北京时间）

REGISTRY: dict[str, "ToolSpec"] = {}

def tool(name: str, description: str, args_model: type[BaseModel]):
    def deco(fn):
        REGISTRY[name] = ToolSpec(name, description, args_model, fn)
        return fn
    return deco

def openai_tools() -> list[dict]:
    """把 REGISTRY 转成 OpenAI tools 参数（args_model.model_json_schema()）。"""

async def call_tool(uid: str, name: str, raw_args: dict) -> ToolResult:
    """参数校验 → 执行 → 记录 tool_calls 日志；任何异常都转成 ToolResult(ok=False)。"""
```

工具描述（`description`）的写法：一句话说明**用途**，加一句**什么时候该用**，必要时附一个示例问题。全部用中文。

## 6. 数据源适配层

外部数据统一实现 Provider 协议，调用方按优先级逐个尝试（主源失败就自动换下一个）：

```python
class WeatherProvider(Protocol):
    name: str
    async def forecast(self, lat: float, lon: float, days: int) -> dict: ...

async def with_fallback(providers: list, method: str, *a, **kw) -> tuple[Any, str]:
    """依次尝试，返回 (结果, provider.name)；全部失败时抛 AllProvidersFailed。"""
```

## 7. HTTP、缓存与重试

- 共享一个 `httpx.AsyncClient`：`timeout=10s`，User-Agent 设为 `PersonalAgent/1.0`。
- 失败重试：最多 2 次，指数退避（0.5 秒、1 秒），只在网络错误和 5xx 时重试。
- 缓存：用 `@cached(ttl=秒, key="模块.函数")` 装饰器，存在 `kv_cache` 表；`ttl` 也可以是按参数返回秒数的函数。默认有效期：天气 1800 秒、行情 300 秒（交易时段）/ 3600 秒（非交易时段）、地理编码 30 天。

## 8. 数据库表总览

| 表 | 所属模块 | 说明 |
|---|---|---|
| `profile` | 02 | 结构化画像键值 |
| `memories` | 02 | 语义记忆（向量存在 Chroma） |
| `messages` | 01 | 对话历史 |
| `kv_cache` | 00 | 通用缓存（key、value_json、expires_at） |
| `tool_calls` | 00 | 工具调用日志（耗时、成功与否、参数摘要） |
| `llm_usage` | 01 | 每次调用大模型的 token 用量与费用 |
| `news_items` | 05 | 新闻条目与评分 |
| `briefings` | 07 | 每日早报 |
| `reminders` | 06 | 提醒元数据（调度任务在 jobs.db） |
| `push_log` | 07 | 推送记录 |
| `watchlist` / `holdings` | 10 | 自选与持仓 |
| `advices` | 10 | 每日操作建议 |

所有表都包含 `user_id TEXT`（单用户时固定为 `"me"`），以及 `created_at` / `updated_at` 两个字段。

## 9. 日志

- 使用标准库 `logging`，输出 JSON 格式到 `data/logs/app.log`，按天切分，保留 30 天。
- **禁止**在日志里输出 API Key、Token、完整的持仓金额。
- 每次调用工具都写入 `tool_calls`：工具名、参数摘要、耗时（毫秒）、是否成功、来源。

## 10. 测试约定

- 测试文件放在 `tests/<模块>/test_*.py`；外部 HTTP 一律用 respx 模拟，接口样例放在 `tests/fixtures/<provider>/*.json`。
- 需要调用真实接口的测试标记为 `@pytest.mark.live`，默认不运行（`pytest -m live` 手动运行）。
- 涉及时间的测试用 freezegun 冻结时间。
- 大模型相关测试分两层：单元测试用假的 LLM 客户端（按脚本返回 tool_calls）；评测集用真实模型，放在 `tests/eval/`。

## 11. 通用完成定义（DoD）

- [ ] 规格第 8 节的用例全部转成测试，`pytest -q` 全部通过
- [ ] `ruff check .` 无报错
- [ ] 新增配置已写入 `.env.example`
- [ ] 工具已注册，并在命令行对话中实际调用成功
- [ ] 日志里没有敏感信息
- [ ] 已在 README 或模块 docstring 中更新使用说明
