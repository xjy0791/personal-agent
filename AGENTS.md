# 项目规则（给 AI 编程助手）

- 本项目是个人智能助手的**本地 MCP 工具服务**，“大脑”是 AWS Quick。先读 `docs/specs/13-quick-architecture.md` 和 `14-free-sources-and-quotas.md`，再读要实现的模块规格和 `00-conventions.md`。
- 13、14 号与其他规格冲突时，以 13、14 号为准。不要实现已由 Quick 承担的部分（对话循环、记忆、推送、日程、Web 页、Flutter）。
- **所有外部 HTTP 请求必须经过 `app.http.request(..., quota="<数据源名>")`**，数据源名必须在 `config/quotas.yaml` 中配置。不得绕过额度守卫，不得调高上限超过官方免费额度的一半。
- 接口地址、品种代码、新闻源一律从 `config/sources.yaml` 读取，不要写死在代码里。
- 工具只负责取数和计算，返回带 `source` 和 `as_of` 的结构化数据；不要在工具里调用大模型（摘要、解释由 Quick 完成）。
- MCP 服务的 stdout 只能输出协议消息：不要在工具里用 `print`，日志用 `logging`。
- 先写测试（pytest；外部 HTTP 用 respx 模拟），再写实现。提交前在 `backend/` 下运行 `ruff check . && pytest -q`，全部通过才算完成。
- 不得在代码、日志、测试数据中写入真实 API Key。
- 时间：业务逻辑用 `app.utils` 中的北京时间函数，数据库存 UTC ISO 字符串；不要用 `strftime` 输出中文格式（Windows 上可能报错）。
- 新增业务工具：在 `app/tools/` 下建模块，用 `@tool` 注册，并在 `app/tools/__init__.py` 中导入；新增数据表用 `app.db.register_schema()`。
- 规格不清楚时先提问，不要自行扩展范围。

## 当前进度

| 模块 | 状态 |
|---|---|
| 00 公共约定（骨架） | ✅ |
| MCP 服务 + 免费额度守卫 + 数据源清单 | ✅ |
| 01 Agent 核心 | ✅ 保留为可选的命令行离线模式 |
| 02 偏好工具、03 天气、04 行情、05 新闻 | ✅ |
| Quick 智能体与早报日程 | ⏳ 下一步（MVP） |
| 10 投资建议、12 备份监控 | ⏳ V1.0 |

## 2026-11-30 起：独立运行（覆盖上面关于 Quick 的规定）

用户要求推送不能因为 AWS Quick 或 Kiro 中断。所以日程、Web 页、对话改为本项目自己实现，13 号规格中“由 Quick 承担”的这几项不再适用：

- 独立播报：`app/clawbot/briefing.py`（`BRIEF_ENABLED=true`），模板生成，不调用大模型。
- 网页后台：`app/web/`（接口 `/api`，页面 `app/web/static/`），令牌是 `API_TOKEN`，没设置就整体关闭。
- 提问和微信追问：`app/agent`，需要 `LLM_PROVIDERS`；没配置时不可用，不要悄悄回退到 Quick。
- 云端部署：`Dockerfile`、`docker-compose.yml`、`.github/workflows/ci-cd.yml`、`docs/deploy-cloud.md`。
- 微信会话凭证约 24 小时失效（`-2 prepare failed`），见 `app/clawbot/ilink.py` 和 `docs/deploy-cloud.md` 第 7 节。
- 网页接口里不要接受用户给的任意网址去抓取（防 SSRF）；读网页只走 `read_article`，它会拒绝内网地址。
