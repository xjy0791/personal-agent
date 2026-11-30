# 08 后端 API 与 MVP Web 聊天页（API & Web）

| 项 | 内容 |
|---|---|
| 模块 ID | API |
| 版本 | MVP（核心接口 + Web 页）/ V1.0（管理类接口全量，供 Flutter 使用） |
| 依赖 | 01、02、06、07 |
| 工时 | 0.8 人天 |

---

## 1. 目标

对客户端提供统一、鉴权的 HTTP / WebSocket 接口；MVP 阶段提供一个手机浏览器即可使用的聊天页，可以“添加到主屏幕”当 App 用。

**成功标准：**
- 外网（4G/5G）通过 Tailscale 能正常使用；
- 流式首字 < 2 秒；
- 未带 Token 的请求一律 401；
- Web 页在手机上排版正常。

## 2. 范围

| 版本 | 内容 |
|---|---|
| MVP | `/health`、`/chat`、`/ws`、`/briefing/today`、`/briefing/{date}`、`/prefs`、`/reminders`（GET / DELETE）；静态 Web 聊天页 + PWA manifest |
| V1.0 | `/memories` 全套、`/reminders` 全套、`/watchlist`、`/holdings`、`/advices`、`/news/{id}/feedback`、`/devices`（登记推送 ID）、`/reminders/{id}/synced` |
| 不做 | 多用户注册登录、OAuth |

## 3. 接口

### 3.1 鉴权

- 所有接口（`/health` 除外）都要求请求头 `Authorization: Bearer <API_TOKEN>`；
- WebSocket 在连接参数里带 `?token=`，连接后再校验一次；
- 用 `secrets.compare_digest` 比较 Token，防止时序攻击；
- 限流：每分钟 60 次（slowapi 或自己写一个令牌桶）。

### 3.2 HTTP 接口

| 方法 | 路径 | 请求 | 响应 | 版本 |
|---|---|---|---|---|
| GET | `/health` | — | `{"status":"ok","scheduler":true,"db":true,"version":"1.0.0"}` | MVP |
| POST | `/chat` | `{"text":"...","session_id":"default"}` | `{"answer":"...","tools":[{"name":"get_weather","ok":true}]}` | MVP |
| GET | `/briefing/today` | — | `{"date":"..","content_md":"..","status":".."}` | MVP |
| GET | `/briefing/{date}` | — | 同上 | MVP |
| GET | `/prefs` | — | 画像 JSON | MVP |
| PUT | `/prefs` | `{"key":"city","value":"上海"}` | 更新后的画像 | MVP |
| GET | `/reminders` | — | `[{"id","text","kind","schedule","next_run","enabled"}]` | MVP |
| POST | `/reminders` | `CreateReminderArgs` | 同 `create_reminder` 返回 | V1.0 |
| PATCH | `/reminders/{id}` | 部分字段 | 更新后的提醒 | V1.0 |
| DELETE | `/reminders/{id}` | — | `204` | MVP |
| POST | `/reminders/{id}/synced` | `{"device_id":".."}` | `204` | V1.0 |
| GET | `/memories` | `?type=偏好` | `[{"id","content","type","updated_at"}]` | V1.0 |
| PATCH / DELETE | `/memories/{id}` | `{"content":".."}` | — | V1.0 |
| GET | `/memories/export` | — | JSON 文件下载 | V1.0 |
| POST | `/memories/clear` | `{"confirm":"CLEAR"}` | `204` | V1.0 |
| GET / PUT | `/watchlist` | 品种列表 | — | V1.0 |
| GET / PUT | `/holdings` | 见 10 号规格 | — | V1.0 |
| GET | `/advices/latest` | — | 见 10 号规格 | V1.0 |
| POST | `/news/{id}/feedback` | `{"value":1}` | `204` | V1.0 |
| POST | `/devices` | `{"platform":"android","push_id":".."}` | `204` | V1.0 |

错误格式统一为：`{"error": {"code": "BAD_REQUEST", "message": "中文说明"}}`。

### 3.3 WebSocket `/ws` 协议

客户端发送：

```json
{"type": "chat", "id": "c-123", "text": "明天下午上海会下雨吗", "session_id": "default"}
```

服务端逐条推送（就是 01 号规格中的 `AgentEvent`，加上请求 `id`）：

```json
{"id": "c-123", "type": "tool_start", "tool": "get_weather"}
{"id": "c-123", "type": "tool_end", "tool": "get_weather", "ok": true}
{"id": "c-123", "type": "token", "text": "明天"}
{"id": "c-123", "type": "done", "text": "<完整回答>", "usage": {...}}
```

心跳：客户端每 30 秒发送 `{"type":"ping"}`，服务端回复 `{"type":"pong"}`；超过 90 秒没有消息就断开连接。

## 4. MVP Web 聊天页（`web/`）

| 项 | 要求 |
|---|---|
| 技术 | 单个 `index.html` + 原生 JS（不用打包工具），Markdown 渲染用 marked.js 本地副本，并用 DOMPurify 清洗 |
| 页面 | 顶部：标题 +“今日早报”按钮；中间：消息流（流式显示，工具调用显示成“🔧 正在查询天气…”的小标签）；底部：输入框 + 发送按钮 + 快捷按钮（今日早报 / 天气 / 行情 / 我的提醒） |
| Token | 首次打开时输入，保存在 `localStorage`；设置里可以清除 |
| PWA | `manifest.json`（名称、图标、`display: standalone`）、简单的 Service Worker（只缓存静态资源） |
| 适配 | 移动端优先，最大宽度 720px，深色和浅色跟随系统 |
| 托管 | FastAPI `StaticFiles` 挂载到 `/`，API 挂在 `/api` 前缀下 |
| 断线 | WebSocket 断开后按指数退避自动重连，并提示“连接中…” |

## 5. 处理逻辑要点

- `main.py` 的 `lifespan`：启动时建表、启动调度器、预热共享 HTTP 客户端；关闭时按相反顺序释放；
- CORS：只允许本机和 Tailscale 地址（MVP 的 Web 页和 API 同源，基本用不到）；
- 所有接口的 `uid` 固定为 `"me"`（单用户），但代码里要保留 `uid` 参数。

## 6. 配置项

| 配置 | 默认值 |
|---|---|
| `API_TOKEN` | 必填，至少 32 位随机字符串 |
| `API_HOST` | `0.0.0.0`（容器内）；对外只通过 Tailscale 地址映射，见 12 号规格 |
| `API_PORT` | 8000 |
| `RATE_LIMIT_PER_MIN` | 60 |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| Agent 抛异常 | `/chat` 返回 500 统一错误格式；`/ws` 推送 `error` 事件，连接保持 |
| 客户端中途断开 | 服务端取消该请求对应的生成任务，避免浪费 token |
| 请求体过大（> 16KB） | 413 |

## 8. 验收标准与测试用例

| # | 请求 | 期望 |
|---|---|---|
| 1 | `GET /health` 不带 Token | 200 |
| 2 | `POST /api/chat` 不带 Token | 401 |
| 3 | `POST /api/chat` 带正确 Token（mock Agent） | 200，返回 `answer` |
| 4 | WS 连接，`token` 错误 | 连接被拒绝（关闭码 4401） |
| 5 | WS 发送 chat（mock 流式） | 依次收到 tool_start / tool_end / token / done |
| 6 | `PUT /api/prefs {"key":"news_count","value":50}` | 422（超出 3–20） |
| 7 | 1 分钟内请求 61 次 | 第 61 次返回 429 |
| 8 | 真机：手机 4G + Tailscale 打开 Web 页 | 能对话，能看早报，能“添加到主屏幕” |

## 9. AI 开发提示词

```text
请阅读 docs/specs/00-conventions.md 和 docs/specs/08-api-web.md，实现 MVP 部分：
app/main.py（lifespan、路由挂载、静态文件）、app/api/ 下的 auth.py、chat.py（/chat 与 /ws）、briefing.py、prefs.py、reminders.py（GET / DELETE），
以及 web/index.html（第 4 节的全部要求，原生 JS，不用框架）、manifest.json、sw.js。
先用 FastAPI TestClient 写第 8 节用例 1–7 的测试（Agent 用 mock），再实现。完成后运行 ruff 与 pytest，并告诉我本地启动命令。
```

## 10. 完成定义（DoD）

- [ ] 测试通过
- [ ] 电脑浏览器和手机浏览器（经 Tailscale）都能流式对话
- [ ] 手机“添加到主屏幕”后以全屏方式打开
- [ ] 没有 Token 时任何业务接口都无法访问
- [ ] （V1.0）全部管理接口完成，并生成 OpenAPI 文档供 Flutter 端使用
- [ ] 满足通用 DoD
