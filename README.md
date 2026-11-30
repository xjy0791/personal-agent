# 个人智能助手（Personal Agent）

运行在 Windows 11 + Android 上的私人助手：AI 新闻、金融行情、天气、咨询规划、投资建议、提醒和记忆。

**架构（2026-11-28 起）：**
- **AWS Quick 当“大脑”：** 负责对话、记忆、联网搜索、日程和手机通知；
- **本项目当 Quick 的“手”：** 一个本地 MCP 工具服务，负责调用免费数据接口、精确计算数值、控制免费额度。
- **没有大模型 API 费用：** 包含在 Quick Plus 订阅里；
- **数据接口全部免费：** 由额度守卫保证不超限。

| 文档 | 内容 |
|---|---|
| `docs/specs/13-quick-architecture.md` | 新架构、如何接入 Quick、各模块范围变化 |
| `docs/specs/14-free-sources-and-quotas.md` | 已实测的免费数据源、免费额度、每日调用量估算 |
| `docs/specs/README.md` | 全部规格的索引和开发顺序 |
| `AGENTS.md` | 给 AI 编程助手的规则 |

## 当前进度

| 部分 | 状态 |
|---|---|
| 00 项目骨架（配置、数据库、日志、HTTP、缓存、工具注册表） | ✅ |
| MCP 服务（`app/mcp_server.py`），供 Quick 调用 | ✅ |
| 免费额度守卫（`app/quota.py` + `config/quotas.yaml`） | ✅ |
| 免费数据源清单（`config/sources.yaml`，已实测） | ✅ |
| 01 Agent 核心 | ✅ 保留为可选的命令行离线模式，默认不用 |
| 02 偏好参数：`get_preferences` / `update_preferences` | ✅ |
| 03 天气：`get_weather`（逐日、逐小时、空气质量、生活指数） | ✅ |
| 04 行情：`get_quotes` / `get_history`（A股指数、黄金、原油、加密货币） | ✅ |
| 05 AI 新闻：`get_ai_news` / `get_news_detail`（12 个公开源） | ✅ |
| 在 Quick 中创建“私人助理”智能体和 07:30 早报日程 | ⏳ 下一步（完成即 MVP） |

```
personal-agent/
├── AGENTS.md
├── docs/specs/                 # 规格（00–14）
└── backend/
    ├── app/
    │   ├── mcp_server.py       # ★ Quick 本地连接器入口：python -m app.mcp_server
    │   ├── quota.py            # ★ 免费额度守卫
    │   ├── tools/              # 工具注册表；quota_status、echo（演示）
    │   ├── config.py db.py http.py cache.py utils.py logging_setup.py
    │   ├── providers/base.py   # 数据源自动切换
    │   ├── agent/ memory/      # 01 命令行离线模式（可选）
    │   └── main.py             # FastAPI（仅 /health）
    ├── config/
    │   ├── quotas.yaml         # 各数据源每分钟 / 天 / 月上限
    │   └── sources.yaml        # 天气、行情、新闻、地图接口清单
    ├── scripts/                # mcp_selftest.py  check_apis.py  cli_chat.py  usage_report.py
    ├── tests/                  # 单元测试 + eval/ 评测集
    ├── .env.example
    └── pyproject.toml
```

## 一、在 Windows 上安装

### 1. 安装 Python 3.12（已安装可跳过）

```powershell
winget install -e --id Python.Python.3.12
```
装完后**重新打开** PowerShell，运行 `py -3.12 --version` 确认。

### 2. 创建虚拟环境并安装依赖

```powershell
cd "D:\Claude Code\personal-agent\backend"
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -U pip
pip install -e ".[dev]"
```

- 提示“禁止运行脚本”时，先执行：`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`
- 下载慢时在命令末尾加：`-i https://pypi.tuna.tsinghua.edu.cn/simple`

### 3. 配置（可以先不填任何 Key）

```powershell
copy .env.example .env
```

默认配置就能运行：天气、行情、新闻用的都是免 Key 的免费接口。和风天气、高德地图的 Key 以后需要时再填。

### 4. 验收

```powershell
pytest -q                          # 单元测试（不访问网络）
pytest -m live -v                  # 真实数据源测试（会访问网络，少量计入免费额度）
ruff check .                       # 代码规范；提示导入顺序时运行 ruff check --fix .
python scripts\check_apis.py       # 逐个测试免费数据源（每个只请求 1 次，计入额度）
python scripts\mcp_selftest.py     # 模拟 Quick 连接本地 MCP 服务
```

## 二、接入 AWS Quick

1. 打开 Quick 桌面端 → **Customize → Connectors → Create → Local connector**，类型选 **Local**，填写：
   - **Name：** `个人助理数据工具`
   - **Command：** `D:\Claude Code\personal-agent\backend\.venv\Scripts\python.exe`
   - **Arguments：** `-m app.mcp_server`
   - **Description：** `天气与空气质量、A股指数/黄金/原油/加密货币行情、AI 新闻、投资指标、免费额度用量`
2. 保存后，在 Quick 聊天里说：“用个人助理数据工具查一下免费额度用量”。看到各数据源的额度表，就表示接通了。
3. 智能体和日程（每天 07:30 早报等）等 03–05 号工具完成后再创建，步骤见 `docs/specs/13-quick-architecture.md` 第 3 节。

> **电脑要在线：** 本地工具只在电脑开机、Quick 桌面端在线时可用。建议电脑设为“从不睡眠”，BIOS 开启来电自动开机。

## 三、免费额度

- **上限在哪里配置：** 每个外部数据源的每分钟、每天、每月上限都写在 `config/quotas.yaml`，默认不到官方免费额度的一半。
- **超出上限会怎样：** 工具直接返回“今日额度已用完”，不会继续调用。
- **怎么查看用量：** 在 Quick 里问“免费额度用了多少”，或查看 `data/agent.db` 的 `api_usage` 表。

日常使用的估算见 `docs/specs/14-free-sources-and-quotas.md` 第 3 节，用量约为自设上限的十分之一。

## 可选：不用 Quick 的命令行模式

在 `.env` 中填写 `LLM_PROVIDERS`（任一 OpenAI 兼容的大模型）后，可以运行 `python scripts\cli_chat.py` 直接对话（01 号模块）。这会产生大模型 API 费用，默认不需要。
