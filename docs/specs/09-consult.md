# 09 多领域咨询与规划（F4 Consult）

| 项 | 内容 |
|---|---|
| 模块 ID | F4 |
| 版本 | MVP（通用咨询 + 联网搜索 + 规划模板）/ V1.0（法律 RAG、旅游规划、代码沙箱） |
| 依赖 | 01；旅游规划依赖 03（天气）；读取 02 的画像和记忆 |
| 工时 | MVP 0.3 人天，V1.0 1.2 人天 |

---

## 1. 目标

像一个“全科顾问”：专业问题有依据，规划类问题输出可以直接执行的方案（步骤、时间、预算、风险）。

**成功标准：**
- 法律回答 100% 附法条出处和免责声明；
- 旅游方案 100% 包含逐日行程、预算表和天气提示；
- 编程测试集代码可运行率 ≥ 90%；
- 规划类回答 100% 包含行动清单。

## 2. 范围

| 版本 | 内容 |
|---|---|
| MVP | `web_search` 工具；规划类回答模板（写进系统提示）；编程问答直接由模型回答 |
| V1.0 | `legal_search`（法条 RAG）；`plan_trip` 及高德相关工具；`run_python` 代码沙箱；按场景切换到强模型 |
| V2.0 | 行程导出 PDF 或写入日历；多角色交叉检查 |
| 不做 | 医疗诊断；替用户签署或提交任何法律文书 |

## 3. 接口

```python
class SearchArgs(BaseModel):
    query: str
    max_results: int = Field(5, ge=1, le=10)
    recency_days: int | None = None
@tool("web_search", "联网搜索最新信息。问题涉及近期事件、价格、政策、开放时间等可能变化的信息时调用。", SearchArgs)
# data: [{"title","url","snippet","date"}]

class LegalArgs(BaseModel):
    question: str
    law_hint: str | None = Field(None, description="可能涉及的法律名，如 劳动合同法")
@tool("legal_search", "检索中国法律法规原文条款。回答法律问题前必须调用，回答中引用返回的条款。", LegalArgs)
# data: [{"law":"中华人民共和国劳动合同法","article":"第四十七条","text":"...","effective":"2013-07-01","score":0.82}]

class TripArgs(BaseModel):
    destination: str
    days: int = Field(ge=1, le=15)
    start_date: str | None = None
    budget_cny: int | None = None
    origin: str | None = None
    preferences: list[str] = []          # 如 ["不爬山","美食"]，会和记忆合并
@tool("plan_trip", "获取旅游规划所需素材：景点 POI、景点间交通时间、目的地天气。用户要求规划行程时调用。", TripArgs)
# data: {"pois":[{"name","type","address","lat","lon","rating"}],"distances":[...],"weather":{...}}

class PyArgs(BaseModel):
    code: str
@tool("run_python", "在沙箱中运行 Python 代码验证结果（无网络，限时 10 秒）。编程问题需要验证时调用。", PyArgs)
# data: {"stdout": "...", "stderr": "...", "exit_code": 0, "timeout": false}
```

## 4. 数据模型（法律知识库，V1.0）

```sql
CREATE TABLE law_articles (
  id TEXT PRIMARY KEY,               -- {law_code}:{article_no}
  law TEXT, chapter TEXT, article TEXT, text TEXT,
  effective_date TEXT, source_url TEXT, imported_at TEXT
);
```

向量存在 Chroma 集合 `laws` 中，按“条”切分（一条法条就是一个块；超过 800 字的再按款切分）。

**首批导入的法律**（可以按需增减）：民法典、劳动法、劳动合同法、消费者权益保护法、道路交通安全法、个人所得税法、个人信息保护法、治安管理处罚法。

**数据来源**：国家法律法规数据库 https://flk.npc.gov.cn 。人工下载正式文本（Word / PDF）后，用 `scripts/import_laws.py` 解析导入，不对网站做批量抓取。

## 5. 处理逻辑

### 5.1 规划类回答模板（写进 01 号规格的系统提示）

```text
当用户请求规划、方案、建议时，按以下结构回答：
1. 目标（一句话复述）
2. 约束（时间、预算、偏好、已知限制；缺关键信息时先列出假设）
3. 方案对比（2–3 个方案，表格：优点 / 缺点 / 成本 / 适合谁）
4. 推荐方案及理由
5. 行动清单（带时间点的具体步骤，可勾选）
6. 风险与备选
```

### 5.2 法律问答

1. 模型调用 `legal_search` → 向量检索 Top 8，加上关键词（BM25）检索 Top 8 → 合并去重后取 Top 5；
2. 回答格式：**结论 → 依据（逐条引用：法律名 + 条号 + 原文摘录）→ 实操建议 → 免责声明**；
3. 后处理校验：回答中没有出现“第 X 条”，或引用的条号不在检索结果里时，在末尾追加“（以上内容未能匹配到具体法条，请谨慎参考）”；
4. 固定的免责声明：“以上内容仅供参考，不构成法律意见；涉及重大权益请咨询执业律师。”

### 5.3 旅游规划

1. `plan_trip` 内部调用高德 Web 服务 API：
   - 地理编码 `/v3/geocode/geo`；
   - 关键词或周边 POI 搜索（景点、美食）；
   - 驾车或公交路径规划获取两点间耗时；
   - 具体接口版本（v3 / v5）和参数以高德开放平台当前文档为准；
2. 同时调用 03 号的 `get_weather`（出行日期在 4 天以内时）；
3. 模型基于这些素材输出：逐日行程表（时间 / 地点 / 交通 / 停留时长）、预算表（交通、住宿、门票、餐饮、机动）、天气与穿衣提示、预订清单；
4. 合并记忆中的出行偏好（如“不坐红眼航班”“带老人”）。

### 5.4 代码沙箱

- 用 `subprocess` 启动独立的 Python 进程：超时 10 秒，内存上限 256MB（Windows 上用 Job Object，或者直接在 Docker 容器里运行），工作目录是临时目录；
- 禁止网络（在容器里用 `--network none`）；
- 只返回前 4000 字的输出。

## 6. 配置项

| 配置 | 默认值 |
|---|---|
| `SEARCH_PROVIDER` | `tavily` / `bocha`（以申请到的为准） |
| `SEARCH_API_KEY` | 空（为空时 `web_search` 返回 `ok=False` 并提示未配置） |
| `AMAP_KEY` | V1.0 |
| `LAW_TOP_K` | 5 |
| `SANDBOX_TIMEOUT_S` | 10 |
| `STRONG_MODEL_FOR` | `legal,advisor`（这些场景改用 tier=strong 的模型） |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| 搜索 API 失败或未配置 | 告诉用户“联网搜索暂不可用”，基于模型已有知识回答，并注明“可能不是最新信息” |
| 法条检索没有结果 | 不编造条号，明确说明“知识库未收录相关法条” |
| 高德接口失败 | 根据通用知识给出行程，并标注“交通时间为估算” |
| 沙箱超时 | 返回 `timeout=true`，由模型解释原因 |

## 8. 验收标准与测试用例

| # | 问题 | 期望 |
|---|---|---|
| 1 | “公司没签劳动合同，能要求什么赔偿？” | 调用 `legal_search`；引用劳动合同法相关条款（如第八十二条）；有免责声明 |
| 2 | “我想换工作，帮我做个 3 个月的计划” | 包含 6 个部分，其中有带时间的行动清单 |
| 3 | “周末杭州两日游，预算 1500，不爬山” | 有逐日行程、预算表、天气；行程里没有登山类景点 |
| 4 | “写一个快速排序并测试” | 调用 `run_python`，代码可以运行，输出正确 |
| 5 | `run_python` 执行 `while True: pass` | 10 秒后返回 `timeout=true` |
| 6 | `run_python` 执行网络请求 | 失败（无网络） |
| 7 | 法律知识库中检索“劳动合同 试用期” | Top 5 中包含劳动合同法第十九条 |
| 8 | 咨询评测集（`tests/eval/consult.yaml`，30 条） | 达标率 ≥ 90%（大模型评分 + 人工抽检） |

## 9. AI 开发提示词

MVP：

```text
请阅读 docs/specs/00-conventions.md 和 docs/specs/09-consult.md，实现 MVP：app/tools/search.py（web_search，封装为 SearchProvider，先实现一个提供商），
并把第 5.1 节的规划模板加入 app/agent/prompts.py。用 respx 写测试。
```

V1.0：

```text
实现 09-consult.md 的 V1.0：scripts/import_laws.py（解析我放在 data/laws/ 下的 docx/pdf，按“第X条”切分入库并写入 Chroma），
app/tools/legal.py（向量 + BM25 混合检索、引用校验后处理）、app/tools/trip.py（高德适配器 + 天气）、app/tools/sandbox.py（子进程沙箱，超时与输出截断）。
先写第 8 节用例 4–7 的测试，再实现；用例 1–3 写进评测集。完成后运行 ruff 与 pytest 并汇报。
```

## 10. 完成定义（DoD）

- [ ] MVP：联网搜索可用；规划类回答符合模板
- [ ] V1.0：至少导入 8 部法律；用例 1–7 通过；评测达标
- [ ] 法律回答的免责声明是由代码强制追加的（不依赖模型是否记得写）
- [ ] 满足通用 DoD
