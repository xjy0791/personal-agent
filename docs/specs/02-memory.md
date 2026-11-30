# 02 记忆与个人偏好（F7 Memory）

| 项 | 内容 |
|---|---|
| 模块 ID | F7 |
| 版本 | MVP（画像 + 简单记忆）/ V1.0（语义向量记忆 + 管理接口） |
| 依赖 | 00、01 |
| 工时 | MVP 1.0 人天 + V1.0 1.0 人天 |

---

## 1. 目标

自动记住用户的偏好和事实；新信息自动覆盖旧信息；用户随时可以查看、修改、删除。

**成功标准：**
- 记忆提取准确率 ≥ 90%；
- 冲突更新正确率 ≥ 90%；
- 相关记忆 Top 5 召回命中率 ≥ 85%；
- 删除的记忆不再出现在任何回答中。

## 2. 范围

| 版本 | 内容 |
|---|---|
| MVP | `profile` 画像表（键名白名单）；`memories` 表（不建向量，每次全量注入最近 30 条）；对话后自动提取；`update_preferences` / `forget_memory` 工具 |
| V1.0 | Chroma 向量库 + bge-m3 嵌入，Top 5 召回；记忆管理 HTTP 接口（列出、编辑、删除、导出、清空）；禁止记忆的类别设置 |
| V2.0 | 重要性评分与遗忘衰减、记忆变更历史 |
| 不做 | 自动推测用户没有明说的信息 |

## 3. 接口

```python
# app/memory/store.py
async def get_profile(uid: str) -> dict[str, Any]
async def set_profile(uid: str, key: str, value: Any) -> None        # 校验白名单和类型
async def delete_profile(uid: str, key: str) -> None

async def add_memory(uid: str, content: str, type: MemType, importance: float = 0.5) -> str
async def update_memory(uid: str, mem_id: str, content: str) -> None
async def delete_memory(uid: str, mem_id: str) -> None                # 软删除 + 删向量
async def list_memories(uid: str, type: MemType | None = None) -> list[Memory]
async def export_all(uid: str) -> dict                                # {"profile":..,"memories":[..]}
async def clear_all(uid: str) -> None

# app/memory/recall.py
class MemoryContext(BaseModel):
    profile: dict
    snippets: list[str]
async def recall(uid: str, query: str, k: int = 5) -> MemoryContext

# app/memory/extract.py
async def extract_async(uid: str, user_text: str, answer: str) -> list[MemoryOp]
```

**Agent 工具：**

```python
class UpdatePrefArgs(BaseModel):
    key: Literal[<下表全部键名>]
    value: Any
    op: Literal["set", "add", "remove"] = "set"     # 列表类型的键用 add / remove
# @tool("update_preferences", "修改用户的长期偏好设置，例如常住城市、新闻主题、自选品种、早报时间。用户明确表达长期偏好时调用。")

class ForgetArgs(BaseModel):
    query: str                                       # 如“我的持仓信息”
# @tool("forget_memory", "删除与描述相关的记忆。用户要求忘掉某些信息时调用。")
```

## 4. 数据模型

### 4.1 画像键名白名单

| key | 类型 | 示例 | 被哪个模块使用 |
|---|---|---|---|
| `city` | str | 上海 | 03 |
| `extra_cities` | list[str] | ["杭州"] | 03 |
| `news_topics` | list[str] | ["大模型","AI芯片"] | 05 |
| `news_block` | list[str] | ["融资"] | 05 |
| `news_count` | int（3–20） | 8 | 05 |
| `brief_time` | str（HH:MM） | 07:30 | 07 |
| `finance_watchlist` | list[str] | ["上证指数","比特币"] | 04 |
| `move_alert_pct` | float | 3.0 | 04 |
| `risk_level` | 保守 / 稳健 / 积极 | 稳健 | 10 |
| `wake_time` | str | 07:00 | 06 |
| `answer_style` | 简洁 / 详细 | 简洁 | 01 |
| `memory_blocked` | list[str] | ["健康"] | 02 |

### 4.2 表结构

```sql
CREATE TABLE profile (
  user_id TEXT, key TEXT, value_json TEXT, updated_at TEXT,
  PRIMARY KEY (user_id, key)
);
CREATE TABLE memories (
  id TEXT PRIMARY KEY,            -- uuid4
  user_id TEXT, content TEXT,
  type TEXT,                      -- 偏好 / 事实 / 计划 / 经历
  importance REAL DEFAULT 0.5,
  source_msg_id INTEGER,          -- 来自哪条消息
  created_at TEXT, updated_at TEXT, deleted INTEGER DEFAULT 0
);
```

V1.0：使用 Chroma 集合 `memories_{uid}`，`id` 和表里一致，`metadata` 存 `{"type": ..., "updated_at": ...}`。

## 5. 处理逻辑

### 5.1 提取（每轮对话后在后台执行）

1. 把 `已有记忆`（MVP 用全部，V1.0 用和本轮内容相似度 Top 10）和本轮对话一起交给大模型（便宜模型，`purpose=memory`）；
2. 提示词（`prompts/memory_extract.txt`）：

```text
你是记忆管理器。根据【已有记忆】和【本轮对话】，找出关于用户的长期有效信息
（偏好、身份、习惯、持仓、计划）。输出 JSON 数组，每项：
{"op":"ADD|UPDATE|DELETE","id":"(更新/删除时填写已有记忆 id)","content":"...","type":"偏好|事实|计划|经历",
 "profile_key":"(若对应画像白名单中的键则填写，否则留空)","profile_value":"..."}
规则：
1. 只记录用户明确表达的信息，不做推测；
2. 与已有记忆冲突时以新信息为准，使用 UPDATE；
3. 临时性、一次性的内容不记录（如“今天有点累”“帮我查下天气”）；
4. 属于以下禁止类别的不记录：{blocked}；
5. 没有需要记录的内容时输出 []。
【已有记忆】{memories}
【本轮对话】用户：{user_text}  助手：{answer}
```

3. 校验 JSON（解析失败就丢弃，并记录日志）→ 执行操作：有 `profile_key` 的同时写入画像；
4. 去重：执行 ADD 前，如果和已有记忆的相似度 > 0.92（V1.0）或文本完全相同（MVP），改为 UPDATE。

### 5.2 召回（每次对话前）

- 画像：全量注入（转成紧凑的 JSON）；
- MVP：按 `updated_at` 倒序注入最近 30 条记忆；
- V1.0：用 query 做向量检索 Top 5，相似度 < 0.5 的丢弃；另外始终带上 `type=偏好` 中 importance 最高的 3 条。

### 5.3 删除

`forget_memory(query)`：先做向量检索（MVP 用关键词匹配）找出候选 → 删除相似度 > 0.6 的 → 告诉用户删掉了哪几条。

## 6. 配置项

| 配置 | 默认值 |
|---|---|
| `MEMORY_MODE` | `auto`（自动保存）/ `confirm`（需确认后保存，V1.0） |
| `MEMORY_RECALL_K` | 5 |
| `EMBED_MODEL` | `BAAI/bge-m3`（本地）或厂商 embedding API |
| `CHROMA_DIR` | `data/chroma` |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| 提取调用失败或 JSON 无效 | 跳过本轮，记录日志，不影响对话 |
| 向量库不可用 | 退回 MVP 模式（最近 30 条） |
| `set_profile` 类型不合法 | 抛 `ValueError`，工具返回 `ok=False` 并附说明 |

## 8. 验收标准与测试用例

| # | 对话 / 操作 | 期望 |
|---|---|---|
| 1 | “我住北京” | `profile.city = 北京` |
| 2 | 接着说“我上个月搬到上海了” | `city = 上海`，北京相关的记忆被 UPDATE，没有新增重复条目 |
| 3 | “今天有点累” | 不产生任何记忆 |
| 4 | “新闻多关注 AI 芯片，别推融资” | `news_topics` 新增 AI芯片，`news_block` 新增融资 |
| 5 | “我持有 1000 股招商银行，成本 32 元” | 新增一条事实类记忆；V1.0 同时写入 `holdings`（由 10 号模块接收） |
| 6 | “忘掉我的持仓信息” | 持仓相关记忆被删除；之后问“我持有什么”时不再提及 |
| 7 | 设置 `memory_blocked=["健康"]` 后说“我有高血压” | 不记录 |
| 8 | 记忆评测集（`tests/eval/memory.yaml`，40 组多轮对话） | 提取准确率 ≥ 90%，冲突更新正确率 ≥ 90% |
| 9 | V1.0：问“周末去哪玩” | 召回结果包含“喜欢爬山”“不坐红眼航班”之类的相关记忆 |

## 9. AI 开发提示词

```text
请阅读 docs/specs/00-conventions.md 与 docs/specs/02-memory.md，实现 backend/app/memory/ 的 MVP 部分：
profile 表与白名单校验、memories 表、extract_async（含提示词与 JSON 校验）、recall（MVP 模式），
以及 update_preferences、forget_memory 两个工具，并接入 01 的 chat() 流程。
先按第 8 节用例 1–7 写测试（提取部分用 FakeLLM 返回预设 JSON），再实现。暂时不要实现向量库（V1.0 再做）。
完成后运行 ruff 与 pytest 并汇报。
```

V1.0 追加提示词：

```text
在现有 memory 模块上实现 V1.0：接入 Chroma + bge-m3（封装为 Embedder 接口，便于换成 API），
recall 改为向量 Top-K，ADD 前按相似度去重，并新增 08 号规格中的 /memories 管理接口。保持 MVP 测试全部通过。
```

## 10. 完成定义（DoD）

- [ ] 用例 1–7 自动化测试通过；用例 8 评测达标
- [ ] 命令行里说“我住上海”，下一轮问“明天天气”时会自动查上海
- [ ] 提取失败不会影响对话
- [ ] （V1.0）向量召回、导出 / 清空接口可用
- [ ] 满足通用 DoD
