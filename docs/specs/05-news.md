# 05 AI 新闻（F1 News）

| 项 | 内容 |
|---|---|
| 模块 ID | F1 |
| 版本 | MVP（5 个 RSS 源 + 关键词过滤 + 摘要）/ V1.0（全部数据源、向量去重、兴趣打分、反馈） |
| 依赖 | 00、01（调用大模型）、02（读取新闻偏好） |
| 工时 | MVP 1.2 人天 |

---

## 1. 目标

每天在早报里提供 8–10 条和个人兴趣高度相关的 AI 新闻：**3 分钟读完，不漏重大事件**，并且可以对任意一条追问。

**成功标准：**
- 同一事件重复率 < 5%；
- 用户标记“相关”的比例 ≥ 80%；
- 抽检 20 条摘要，事实错误 ≤ 1 条；
- 修改偏好后，下一期早报即生效。

## 2. 范围

| 版本 | 内容 |
|---|---|
| MVP | 5 个 RSS 源；抓取、标准化、URL 去重、标题近似去重；按 `news_topics` / `news_block` 关键词过滤；大模型批量摘要；`get_ai_news` / `get_news_detail` 工具 |
| V1.0 | 增加 Hacker News、arXiv、Hugging Face Daily Papers、GitHub Trending、搜索 API；向量去重（相似度 > 0.9 合并为同一事件）；大模型兴趣打分 1–5 分；“有用 / 无用”反馈影响来源权重 |
| V2.0 | AI 周报、话题追踪、语音播报 |
| 不做 | 抓取需要登录或付费订阅的内容；转载全文 |

## 3. 接口

```python
class NewsArgs(BaseModel):
    topic: str | None = Field(None, description="临时关注的主题，如 Agent、AI芯片；缺省按用户偏好")
    count: int | None = Field(None, ge=1, le=20)
    date: str | None = Field(None, description="YYYY-MM-DD，缺省为今天")

@tool("get_ai_news", "获取 AI 领域最新新闻摘要（已按用户兴趣筛选）。用户问 AI 新闻、某个 AI 话题有什么新消息时调用。", NewsArgs)
async def get_ai_news(uid: str, args: NewsArgs) -> ToolResult

class NewsDetailArgs(BaseModel):
    id: str = Field(description="新闻 id，或早报中的序号，如 '3'")

@tool("get_news_detail", "展开某条新闻的详细内容与原文链接。用户说“展开第 3 条”时调用。", NewsDetailArgs)
async def get_news_detail(uid: str, args: NewsDetailArgs) -> ToolResult

async def run_pipeline(uid: str = "me") -> int    # 调度器每天 06:30 调用，返回入库条数
```

## 4. 数据模型

### 4.1 数据源配置 `config/news_sources.yaml`

```yaml
- id: jiqizhixin
  name: 机器之心
  type: rss
  url: <开发时填写并验证>     # 部分中文站点没有官方 RSS，可以自建 RSSHub 获取
  lang: zh
  weight: 1.0
- id: qbitai
  name: 量子位
  type: rss
  url: <开发时填写并验证>
  lang: zh
  weight: 1.0
- id: techcrunch_ai
  name: TechCrunch AI
  type: rss
  url: https://techcrunch.com/category/artificial-intelligence/feed/
  lang: en
  weight: 0.9
- id: verge_ai
  name: The Verge AI
  type: rss
  url: <开发时填写并验证>
  lang: en
  weight: 0.8
- id: 36kr
  name: 36氪
  type: rss
  url: <开发时填写并验证>
  lang: zh
  weight: 0.8
# V1.0
- {id: hn, name: Hacker News, type: hn, url: "https://hacker-news.firebaseio.com/v0/topstories.json", keywords: [AI, LLM, GPT, model, agent], lang: en, weight: 0.7}
- {id: arxiv, name: arXiv, type: arxiv, url: "http://export.arxiv.org/api/query?search_query=cat:cs.AI+OR+cat:cs.CL&sortBy=submittedDate&max_results=50", lang: en, weight: 0.6}
- {id: hf_papers, name: HF Daily Papers, type: json, url: "https://huggingface.co/api/daily_papers", lang: en, weight: 0.7}
```

> 第三方 RSS 地址可能变动。`scripts/check_apis.py` 会逐个检查数据源，失效的源会自动在早报中跳过，并发出告警。

### 4.2 表结构

```sql
CREATE TABLE news_items (
  id TEXT PRIMARY KEY,               -- sha1(规范化 URL) 前 12 位
  source_id TEXT, url TEXT, title TEXT, title_zh TEXT,
  published_at TEXT, fetched_at TEXT, raw_summary TEXT,
  summary_zh TEXT,                   -- ≤ 80 字
  event_id TEXT,                     -- 同一事件聚类 id（V1.0）
  score REAL,                        -- 兴趣分 1–5（V1.0；MVP 为关键词命中数）
  tags_json TEXT,
  feedback INTEGER                   -- 1 有用 / -1 无用 / NULL
);
```

## 5. 处理逻辑（`run_pipeline`）

1. **抓取：** 并发拉取所有启用的数据源（feedparser 或 httpx），只保留最近 36 小时内的条目；
2. **标准化：** 规范化 URL（去掉 `utm_*` 等参数）；从 HTML 摘要中提取纯文本，截取前 500 字；
3. **去重：**
   - MVP：URL 哈希去重 + 标题相似度（`difflib.SequenceMatcher` > 0.8）；
   - V1.0：标题和摘要做嵌入，余弦相似度 > 0.9 的归为同一 `event_id`，只保留来源权重最高的一条，其余作为“相关报道”；
4. **过滤：** 命中 `news_block` 的直接丢弃；MVP 按 `news_topics` 关键词命中数 × 来源权重 + 时效分排序，取前 `count × 2` 条作为候选；
5. **打分（V1.0）：** 候选每 10 条为一批交给便宜模型，输出 JSON：`[{"id":..,"score":1-5,"tags":[..]}]`，提示词里带上用户的兴趣画像；
6. **摘要：** 取前 N 条（`news_count`，默认 8），每批交给模型生成 `title_zh` 和 `summary_zh`。提示词要求：
   - 只根据给定的标题和摘要写，不添加原文中没有的信息；
   - 每条不超过 80 字；
   - 英文标题翻译成中文；
7. **入库：** 写入 `news_items`，记录本期早报包含的 id 和顺序（供“展开第 3 条”使用）。

### 摘要提示词

```text
以下是若干条 AI 新闻的标题和原始摘要（JSON）。请为每条输出：
{"id":"..","title_zh":"中文标题（≤30字）","summary_zh":"一句话要点（≤80字）"}
要求：只依据提供的内容，不得补充或推测原文没有的事实；保留公司、产品、数字等关键信息；输出 JSON 数组。
{items}
```

## 6. 配置项

| 配置 | 默认值 |
|---|---|
| `NEWS_FETCH_HOURS` | 36 |
| `NEWS_DEFAULT_COUNT` | 8（画像 `news_count` 优先） |
| `NEWS_PIPELINE_CRON` | `30 6 * * *` |
| `RSSHUB_BASE` | 空（自建 RSSHub 时填写） |
| `SEARCH_API_KEY` | 空（V1.0，工具传入 topic 时实时搜索补充） |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| 单个数据源失败 | 跳过，记录日志；连续 3 天失败时发告警 |
| 全部数据源失败 | 早报使用前一天的结果，并标注“新闻暂不可用” |
| 大模型摘要失败 | 退回到原始标题加截断的原始摘要 |
| 传入 `topic` 但库里没有相关条目 | V1.0 调用搜索 API 补充；MVP 返回“今日暂无相关新闻” |

## 8. 验收标准与测试用例

| # | Given | When | Then |
|---|---|---|---|
| 1 | 两个源有同一 URL（带不同 utm 参数） | 运行 pipeline | 只入库 1 条 |
| 2 | 两条标题高度相似 | 运行 pipeline | 只保留权重高的那条 |
| 3 | `news_block=["融资"]` | 运行 pipeline | 标题或摘要含“融资”的不入选 |
| 4 | `news_count=5` | `get_ai_news()` | 返回 5 条，每条都有 `title_zh`、`summary_zh`、`url` |
| 5 | 早报已生成 | `get_news_detail(id="3")` | 返回第 3 条的详情 |
| 6 | 假 LLM 摘要失败 | 运行 pipeline | 退回原始标题，不报错 |
| 7 | 一个数据源返回 500 | 运行 pipeline | 其余数据源正常入库 |
| 8 | 人工抽检 20 条摘要 | — | 事实错误 ≤ 1 条，每条 ≤ 80 字 |

## 9. AI 开发提示词

```text
请阅读 docs/specs/00-conventions.md 和 docs/specs/05-news.md，实现 F1 MVP：
config/news_sources.yaml（先填 TechCrunch AI，其余 RSS 地址由我稍后补充，代码里允许 url 为空并跳过）、
app/tools/news.py（run_pipeline：抓取、标准化、URL 去重、标题近似去重、关键词过滤、批量摘要、入库；
get_ai_news、get_news_detail 工具）。先用 tests/fixtures/rss/*.xml 样例写第 8 节用例 1–7 的测试，再实现。
摘要调用通过 01 的 llm.complete（purpose=news），测试里用 FakeLLM。完成后运行 ruff 与 pytest 并汇报。
```

## 10. 完成定义（DoD）

- [ ] 测试通过；至少 3 个真实数据源可以抓取
- [ ] `python -m app.tools.news run` 可以手动运行一次流水线，并输出入库条数
- [ ] 改偏好后再运行一次，结果明显变化
- [ ] 满足通用 DoD
