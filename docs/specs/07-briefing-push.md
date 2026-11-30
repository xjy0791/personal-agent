# 07 每日早报与推送网关（Briefing & Push）

| 项 | 内容 |
|---|---|
| 模块 ID | BRIEF / PUSH |
| 版本 | MVP（ntfy + 企业微信群机器人）/ V1.0（加极光推送，App 内展示） |
| 依赖 | 03、04、05（数据）；06（调度器） |
| 工时 | 0.5 人天 |

---

## 1. 目标

每天在设定时间（默认 07:30）推送一份包含天气、行情和 AI 新闻的早报；为全系统提供统一的多通道推送能力。

**成功标准：**
- 早报在设定时间前送达率 ≥ 99%；
- 单个数据模块失败不影响早报发出；
- 推送失败自动重试并切换通道；
- 推送记录可查询。

## 2. 范围

| 版本 | 内容 |
|---|---|
| MVP | 早报预生成（07:00）+ 定时推送（07:30）；Markdown 模板；`push()` 统一接口；ntfy + 企业微信群机器人双通道；`push_log`；心跳 |
| V1.0 | 极光推送（App 内通知，可携带 `data` 让 App 执行写闹钟等动作）；早报时间跟随画像 `brief_time`；免打扰时段；每天 15:30 收盘简报（配合 10 号模块） |
| 不做 | 短信、邮件推送 |

## 3. 接口

```python
# app/push.py
class PushMessage(BaseModel):
    title: str
    body: str                         # Markdown 或纯文本
    priority: int = 3                 # 1–5，对齐 ntfy；5 = 紧急（闹钟）
    kind: Literal["briefing", "reminder", "alarm", "alert", "advice", "system"] = "system"
    click_url: str | None = None      # 点击后打开的页面，如 Web 聊天页的 /briefing/today
    data: dict | None = None          # V1.0：给 App 的结构化动作

async def push(uid: str, msg: PushMessage, *, channels: list[str] | None = None) -> PushResult
# PushResult: {"ok": bool, "delivered": ["ntfy"], "failed": {"wecom": "timeout"}}

# app/briefing.py
async def build_briefing(uid: str, date: str | None = None) -> Briefing   # 生成并保存
async def send_briefing(uid: str) -> PushResult                           # 读取已生成的早报并推送
```

**通道适配器（统一实现 `async def send(msg) -> None`，失败时抛异常）：**

| 通道 | 调用方式 |
|---|---|
| ntfy | `POST {NTFY_URL}`，JSON 格式：`{"topic", "title", "message", "priority", "tags", "click", "markdown": true}`（用 JSON 方式发送，中文标题不会乱码） |
| 企业微信群机器人 | `POST {WECOM_WEBHOOK}`，`{"msgtype":"markdown","markdown":{"content": "..."}}`，内容不超过 4096 字节，超长时截断并附“查看全文”链接 |
| 极光推送（V1.0） | 使用 JPush REST API v3 的 push 接口，`notification` + `extras` 里放 `data`；鉴权方式以官方文档为准 |

## 4. 数据模型

```sql
CREATE TABLE briefings (
  id TEXT PRIMARY KEY,            -- {uid}:{date}
  user_id TEXT, date TEXT,
  content_md TEXT,                -- 完整早报
  summary TEXT,                   -- 推送通知用的 1–2 行摘要
  sections_json TEXT,             -- 各部分的原始数据（数值校验用）
  status TEXT,                    -- built / sent / partial
  created_at TEXT, sent_at TEXT
);
CREATE TABLE push_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT, kind TEXT, title TEXT, channel TEXT,
  ok INTEGER, error TEXT, created_at TEXT
);
```

## 5. 处理逻辑

### 5.1 时间线（默认值，V1.0 跟随 `brief_time` 自动推算）

| 时间 | 任务 |
|---|---|
| 06:30 | `news.run_pipeline()` |
| 07:00 | `build_briefing()`：并行调用 `get_weather(detail=basic + air)`、`get_quotes()`、`get_ai_news()` |
| 07:30 | `send_briefing()` |
| 每 10 分钟 | 心跳：`push(kind=system, channels=["ntfy_heartbeat"])`，发到单独的心跳 topic，由手机端或外部监控判断是否超时 |

### 5.2 早报模板（`templates/briefing.md.j2`，Jinja2 渲染，**数值由模板填入，不经过大模型**）

```markdown
# ☀️ {{ date }}（{{ weekday }}）早报

## 天气 · {{ w.city }}
今天 {{ w.today.text }}，{{ w.today.tmin }}–{{ w.today.tmax }}℃，降水概率 {{ w.today.pop }}%，{{ w.today.wind }}
空气质量 {{ w.air.aqi }}（{{ w.air.level }}），PM2.5 {{ w.air.pm25 }}
{% if w.today.pop >= 60 %}☂️ 记得带伞{% endif %}
未来 3 天：{% for d in w.next3 %}{{ d.date[5:] }} {{ d.text }} {{ d.tmin }}–{{ d.tmax }}℃；{% endfor %}

## 行情（截至 {{ q.as_of }}）
| 品种 | 最新 | 涨跌 |
|---|---|---|
{% for x in q.quotes %}| {{ x.name }} | {{ x.price }} {{ x.unit }} | {{ "%+.2f"|format(x.pct) }}% |
{% endfor %}

## AI 新闻
{% for n in news %}{{ loop.index }}. **{{ n.title_zh }}**：{{ n.summary_zh }} [原文]({{ n.url }})
{% endfor %}
```

**摘要（通知正文）** 格式示例：`上海 8–15℃ 多云 AQI 62｜上证 +0.57% 黄金 -0.3% BTC +2.1%｜8 条 AI 新闻`

### 5.3 推送逻辑

1. `channels` 缺省时按 `kind` 选择通道：
   - `alarm` / `reminder` / `alert` → 全部通道（双保险）；
   - `briefing` / `advice` → ntfy 加企业微信；
   - `system` → 只发 ntfy；
2. 每个通道独立发送：失败重试 2 次（间隔 2 秒、5 秒），每次结果写入 `push_log`；
3. 至少一个通道成功，就算 `ok=True`；
4. 免打扰时段（V1.0）内只发 `alarm` 和 `alert`，其余消息延后到时段结束后合并发送。

## 6. 配置项

| 配置 | 默认值 |
|---|---|
| `NTFY_URL` / `NTFY_TOPIC` | 例如 `http://100.x.x.x:8080` / `agent-<随机串>`（topic 要足够随机，防止被他人订阅） |
| `NTFY_HEARTBEAT_TOPIC` | `agent-hb-<随机串>` |
| `WECOM_WEBHOOK` | 企业微信群机器人地址（等同于密钥，不得泄露） |
| `JPUSH_APP_KEY` / `JPUSH_MASTER_SECRET` | V1.0 |
| `BRIEF_TIME` | 07:30（画像优先） |
| `QUIET_HOURS` | `23:00-06:30`（V1.0） |
| `PUBLIC_BASE_URL` | Web 页地址，用于 `click_url` |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| 天气 / 行情 / 新闻某一部分失败 | 该部分显示“暂不可用”，`status=partial`，照常推送 |
| 07:00 生成失败（如服务刚重启） | 07:30 推送前检查，没有就立即重新生成 |
| 全部通道失败 | 记录日志；下次 App 或 Web 页打开时显示未读早报 |
| 企业微信内容超长 | 截断，并附 `click_url` |

## 8. 验收标准与测试用例

| # | Given | When | Then |
|---|---|---|---|
| 1 | 三个数据工具都正常（mock） | `build_briefing()` | `content_md` 包含三部分，数值与 mock 完全一致 |
| 2 | 行情工具 `ok=False` | `build_briefing()` | 行情部分显示“暂不可用”，`status=partial` |
| 3 | ntfy 返回 500，企业微信正常 | `push(kind=briefing)` | `ok=True`，`push_log` 有 1 条失败（含 2 次重试）、1 条成功 |
| 4 | 两个通道都失败 | `push()` | `ok=False`，不抛异常 |
| 5 | 早报 Markdown 超过 4096 字节 | 发送到企业微信 | 截断并附链接 |
| 6 | 冻结时间在 07:30，当天没有早报 | `send_briefing()` | 先生成再推送 |
| 7 | 真机 | 连续 7 天 | 每天 07:30 前后 1 分钟内收到推送 |

## 9. AI 开发提示词

```text
请阅读 docs/specs/00-conventions.md 和 docs/specs/07-briefing-push.md，实现 app/push.py（PushMessage、ntfy 与企业微信适配器、
按 kind 选通道、重试、push_log）和 app/briefing.py（build_briefing、send_briefing、Jinja2 模板），
并在 app/scheduler.py 中注册 06:30 / 07:00 / 07:30 / 心跳四个任务。早报中的数值只能由模板渲染，不要调用大模型。
先写第 8 节用例 1–6 的测试（respx 模拟两个通道），再实现。完成后运行 ruff 与 pytest，并写一个 scripts/send_test_push.py 方便我在手机上验证。
```

## 10. 完成定义（DoD）

- [ ] 测试通过；手机上的 ntfy App 和企业微信都收到测试推送
- [ ] 手动运行 `build_briefing` 生成的早报内容完整、排版正常
- [ ] 心跳 topic 每 10 分钟收到一次心跳
- [ ] 满足通用 DoD
