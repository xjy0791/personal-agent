# 01 Agent 核心（Agent Core）

| 项 | 内容 |
|---|---|
| 模块 ID | CORE |
| 版本 | MVP |
| 依赖 | 00 |
| 工时 | 1.5 人天 |
| 对应需求 | 全部功能的入口 |

---

## 1. 目标

接收用户的一句话 → 组装上下文（时间、画像、记忆、历史）→ 让大模型决定是否调用工具 → 执行工具 → 生成中文回答，支持流式输出。

**成功标准：**
- 普通对话首字延迟 < 2 秒；
- 需要调用工具的回答在 8 秒内完成；
- 主模型不可用时自动切换到备用模型，用户无感；
- 每日 token 用量不超过预算上限。

## 2. 范围

| 版本 | 内容 |
|---|---|
| MVP | 函数调用循环（最多 6 轮）、系统提示词、最近 20 轮历史、多厂商切换、token 记账与日预算、流式事件 |
| V1.0 | 按场景路由模型（简单问题用便宜模型，投资和法律用强模型）、对话摘要压缩 |
| 不做 | 多用户、多 Agent 协作、LangGraph（复杂度上来之后再考虑） |

## 3. 接口

```python
# app/agent/core.py
class AgentEvent(BaseModel):
    type: Literal["token", "tool_start", "tool_end", "done", "error"]
    text: str | None = None          # token / done 时为文本
    tool: str | None = None          # tool_start / tool_end
    ok: bool | None = None           # tool_end
    usage: dict | None = None        # done：{"prompt_tokens":..,"completion_tokens":..}

async def chat(uid: str, text: str, *, session_id: str = "default") -> str:
    """非流式：返回最终回答文本。"""

async def chat_stream(uid: str, text: str, *, session_id: str = "default") -> AsyncIterator[AgentEvent]:
    """流式：依次产出事件，最后一定是 done 或 error。"""
```

```python
# app/agent/llm.py
class LLMProvider(BaseModel):
    name: str            # "deepseek"
    base_url: str        # "https://api.deepseek.com"
    api_key: str
    model: str           # 以厂商官网当前模型名为准
    price_in: float      # 每百万 tokens 输入价格（美元），用于记账
    price_out: float

async def complete(messages: list[dict], tools: list[dict] | None, *, stream: bool,
                   tier: Literal["cheap", "strong"] = "cheap") -> ...:
    """按 LLM_PROVIDERS 顺序调用；超时、429、5xx 时切换到下一家。"""
```

`.env` 里的 `LLM_PROVIDERS` 是 JSON 列表，示例：

```json
[{"name":"deepseek","base_url":"https://api.deepseek.com","api_key":"sk-...","model":"<模型名>","price_in":0.30,"price_out":1.20,"tier":"cheap"},
 {"name":"qwen","base_url":"https://dashscope.aliyuncs.com/compatible-mode/v1","api_key":"sk-...","model":"<模型名>","price_in":0.5,"price_out":1.5,"tier":"cheap"}]
```

## 4. 数据模型

```sql
CREATE TABLE messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT, session_id TEXT,
  role TEXT,               -- user / assistant
  content TEXT,
  created_at TEXT
);
CREATE TABLE llm_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT, provider TEXT, model TEXT, purpose TEXT,   -- chat / memory / news / advisor
  prompt_tokens INTEGER, completion_tokens INTEGER, cost_usd REAL, created_at TEXT
);
```

工具调用的中间消息**不写入** `messages`，只写最终的问与答，避免历史膨胀。工具调用明细记录在 `tool_calls` 表。

## 5. 处理逻辑

1. **预算检查：** 今日 token 用量 ≥ `DAILY_TOKEN_LIMIT` 时，直接返回“今日额度已用完”，并推送告警（达到 80% 时先预警一次）。
2. **组装上下文：**
   - system：`SYSTEM_PROMPT`，填入 `now`（北京时间，含星期）、`profile`（02 的画像 JSON）、`memories`（02 召回的记忆 Top 5）；
   - history：该会话最近 20 轮；
   - user：本次输入。
3. **工具循环（最多 6 轮）：**
   - 调用 `complete(messages, openai_tools())`；
   - 如果有 `tool_calls`：逐个执行 `call_tool`（同一轮里的多个调用用 `asyncio.gather` 并行），把结果以 `role=tool` 追加到消息里，产出 `tool_start` / `tool_end` 事件，然后进入下一轮；
   - 如果没有 `tool_calls`：流式输出 token，结束循环；
   - 达到 6 轮仍未结束：追加一条 system 消息“请基于已有信息直接回答”，再调用一次，且不再提供工具。
4. **保存：** 写入 `messages` 和 `llm_usage`。
5. **后台任务：** `asyncio.create_task(memory.extract_async(uid, text, answer))`，失败不影响本次回答。

### 系统提示词（`prompts.py` 中的 `SYSTEM_PROMPT`）

```text
你是我的私人智能助手。现在时间：{now}（Asia/Shanghai）。
【我的画像】{profile}
【相关记忆】{memories}
工作原则：
1. 涉及天气、行情、新闻、提醒等实时信息，必须调用工具，不得凭记忆回答；
2. 回答中的所有数字只能来自工具结果，并注明数据日期；工具失败时如实说明；
3. 投资类回答使用固定格式并附风险提示；法律类回答注明法条出处并附免责声明；
4. 规划类问题输出：目标 → 约束 → 方案对比 → 推荐 → 行动清单；
5. 用户表达新的长期偏好时，调用 update_preferences；
6. 用简洁的中文回答，先给结论再给细节。
```

## 6. 配置项

| 配置 | 默认值 | 说明 |
|---|---|---|
| `LLM_PROVIDERS` | 必填 | 见第 3 节 |
| `DAILY_TOKEN_LIMIT` | 2000000 | 每日 token 上限 |
| `AGENT_MAX_TOOL_ROUNDS` | 6 | 最多几轮工具调用 |
| `AGENT_HISTORY_TURNS` | 20 | 带入多少轮历史 |
| `LLM_TIMEOUT_S` | 30 | 单次调用超时 |
| `LLM_TEMPERATURE` | 0.3 | 回答要稳定，温度设低 |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| 主模型超时、429 或 5xx | 切换到下一个厂商；全部失败时返回 `error` 事件，提示“模型服务暂时不可用” |
| 工具返回 `ok=False` | 照常把结果交给模型，由模型如实告诉用户哪项数据获取失败 |
| 工具参数校验失败 | 把校验错误作为工具结果返回，模型最多再修正 1 次 |
| 模型返回的 JSON 参数无法解析 | 同上 |
| 流式连接中断 | 已生成的部分保存下来，并标记为未完成 |

## 8. 验收标准与测试用例

| # | Given | When | Then |
|---|---|---|---|
| 1 | 假 LLM 直接返回文本 | `chat("你好")` | 返回该文本；`messages` 新增 2 条 |
| 2 | 假 LLM 第 1 轮调用 `get_weather`，第 2 轮返回文本 | `chat_stream(...)` | 事件顺序为 `tool_start → tool_end → token… → done` |
| 3 | 假 LLM 一直返回 tool_calls | `chat(...)` | 第 6 轮后强制作答，`call_tool` 共调用 6 次 |
| 4 | 工具抛异常 | `chat(...)` | 不崩溃，工具结果为 `ok=False`，最终返回回答 |
| 5 | 第 1 家厂商返回 503 | `complete(...)` | 自动改用第 2 家，`llm_usage.provider` 记为第 2 家 |
| 6 | 今日用量已达上限 | `chat(...)` | 不调用模型，直接返回额度提示 |
| 7 | 同一轮里有 2 个 tool_calls | `chat(...)` | 两个工具并行执行（用 mock 计时验证） |
| 8 | 评测集（`tests/eval/tool_selection.yaml`，50 条） | 用真实模型运行 | 工具选择正确率 ≥ 95% |

评测集格式示例：

```yaml
- q: 明天下午上海会下雨吗
  expect_tool: get_weather
  expect_args: {city: 上海, detail: hourly}
- q: 比特币现在多少钱
  expect_tool: get_quotes
```

## 9. AI 开发提示词

```text
请阅读 docs/specs/00-conventions.md 和 docs/specs/01-agent-core.md，实现 backend/app/agent/ 下的
core.py、llm.py、prompts.py、budget.py，以及 app/tools/registry.py。
要求：
1. 先按规格第 8 节写测试（用一个按脚本返回的 FakeLLM 代替真实模型），再写实现；
2. 支持流式与非流式，事件类型严格按 AgentEvent 定义；
3. 多厂商切换、token 记账、日预算都要实现；
4. 提供 scripts/cli_chat.py，可以在命令行多轮对话；
5. 运行 ruff check . 与 pytest -q，全部通过后汇报改动了哪些文件。
不要实现任何具体业务工具（天气、行情等在后续模块实现），可以用一个 echo 工具做演示。
```

## 10. 完成定义（DoD）

- [ ] 第 8 节用例 1–7 自动化测试全部通过
- [ ] 命令行可以多轮对话，并能调用 echo 工具
- [ ] 手动停掉主厂商（填错 Key）后，能自动切换到备用厂商
- [ ] `llm_usage` 记录正确，`scripts/usage_report.py` 能输出当日费用
- [ ] 满足 00 号文件第 11 节的通用 DoD
