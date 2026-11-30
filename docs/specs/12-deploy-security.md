# 12 部署、安全、备份与监控（Deploy & Security）

| 项 | 内容 |
|---|---|
| 模块 ID | OPS |
| 版本 | MVP（本机 Docker + Tailscale + Token）/ V1.0（备份、监控、恢复演练） |
| 依赖 | 08 |
| 工时 | 1.0 人天 |

---

## 1. 目标

让后端在 Windows 11 电脑上 7×24 小时稳定运行，只能通过自己的设备访问，数据可以备份和恢复，出问题时第一时间知道。

**成功标准：**
- 月可用率 ≥ 99%；
- 电脑重启后 5 分钟内服务自动恢复；
- 公网扫描不到任何端口；
- 备份恢复演练成功；
- 故障 15 分钟内收到告警。

## 2. 范围

| 版本 | 内容 |
|---|---|
| MVP | Docker Compose（backend + ntfy）；只绑定 Tailscale 地址；Token 鉴权；Windows 电源和更新设置；开机自启 |
| V1.0 | 每日自动备份 + 保留策略；心跳与外部监控；数据源健康检查；预算告警；恢复演练；运维清单 |
| V2.0 | 云服务器或混合部署（见方案文档 5.3 节） |
| 不做 | Kubernetes、多机高可用 |

## 3. 部署方式

### 3.1 方式 A：Docker Desktop（推荐）

```yaml
# docker-compose.yml
services:
  backend:
    build: ./backend
    env_file: ./backend/.env
    environment:
      - TZ=Asia/Shanghai
    volumes:
      - ./backend/data:/app/data
      - ./web:/app/web:ro
    ports:
      - "${TS_IP}:8000:8000"          # 只绑定 Tailscale 地址，如 100.101.102.103
    restart: always
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request;urllib.request.urlopen('http://localhost:8000/health')"]
      interval: 60s
      timeout: 5s
      retries: 3
  ntfy:
    image: binwiederhier/ntfy
    command: serve
    environment:
      - TZ=Asia/Shanghai
      - NTFY_BASE_URL=http://${TS_IP}:8080
      - NTFY_AUTH_DEFAULT_ACCESS=deny-all   # 启用访问控制，再为自己创建用户
    volumes:
      - ./ntfy/cache:/var/cache/ntfy
      - ./ntfy/etc:/etc/ntfy
    ports:
      - "${TS_IP}:8080:80"
    restart: always
```

```dockerfile
# backend/Dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY pyproject.toml .
RUN pip install --no-cache-dir .
COPY app ./app
COPY config ./config
COPY templates ./templates
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
```

> 必须只用 **1 个 worker**：APScheduler 在进程内运行，多个 worker 会导致任务重复执行。

> Docker Desktop 的端口绑定到 Tailscale 地址时，要求 Tailscale 先于 Docker 启动。如果遇到绑定失败，可以改为绑定 `0.0.0.0`，再用 Windows 防火墙只放行 Tailscale 网段 `100.64.0.0/10`（方式 B 同理）。

### 3.2 方式 B：不用 Docker（NSSM 注册为 Windows 服务）

```powershell
nssm install PersonalAgent "C:\personal-agent\backend\.venv\Scripts\python.exe" "-m uvicorn app.main:app --host 0.0.0.0 --port 8000"
nssm set PersonalAgent AppDirectory C:\personal-agent\backend
nssm set PersonalAgent Start SERVICE_AUTO_START
nssm set PersonalAgent AppRestartDelay 5000
# 防火墙：只允许 Tailscale 网段访问 8000 端口
New-NetFirewallRule -DisplayName "PersonalAgent-Tailscale" -Direction Inbound -LocalPort 8000 -Protocol TCP -RemoteAddress 100.64.0.0/10 -Action Allow
```

### 3.3 Windows 11 主机设置清单

| 项 | 设置 |
|---|---|
| 电源 | 控制面板 → 电源选项：睡眠设为“从不”，关闭“快速启动”（减少异常） |
| 来电自启 | BIOS 中开启 “Restore on AC Power Loss = Power On” |
| 自动登录（可选） | 如果 Docker Desktop 需要用户登录才能启动，设置自动登录或改用方式 B |
| Windows 更新 | 设置活动时间 06:00–24:00，暂停功能更新；每月手动更新一次 |
| 开机启动 | Tailscale 设为“开机运行”，Docker Desktop 设为“登录时启动” |
| 网络 | 优先使用有线网络；路由器给电脑分配固定内网 IP |

## 4. 安全

| 项 | 要求 |
|---|---|
| 网络暴露 | 只在 Tailscale 内网开放；路由器**不做**任何端口映射；在 Tailscale ACL 中只允许自己的设备访问 8000 和 8080 端口 |
| 鉴权 | `API_TOKEN` 至少 32 位，用 `python -c "import secrets;print(secrets.token_urlsafe(32))"` 生成；每 6 个月更换一次 |
| 密钥 | 所有 Key 只放在 `.env`；`.gitignore` 包含 `.env`、`data/`；仓库里只提交 `.env.example` |
| ntfy | 开启访问控制（`deny-all` + 自己的用户）；topic 使用随机字符串 |
| 企业微信 Webhook | 等同于密钥，不能写进日志，不能截图外传 |
| 依赖 | 锁定版本（`pip-compile` 或 `uv lock`）；每月执行一次 `pip-audit` |
| 数据 | 备份文件加密（7-Zip AES-256 或 `age`） |
| 日志 | 不记录 Token、Key、完整持仓（见 00 号规格第 9 节） |

## 5. 备份与恢复（V1.0）

`scripts/backup.py`，由调度器每天 03:00 运行：

1. 用 SQLite 在线备份 API（`sqlite3.connect(...).backup(...)`）备份 `agent.db`、`jobs.db`，并打包 `chroma/`、`config/`；
2. 打包成 `backup_YYYYMMDD.tar.gz` 并加密；
3. 复制到另一个位置（第二块硬盘、NAS 或网盘同步目录）；
4. 保留策略：每天的保留 7 份，每周的保留 4 份，每月的保留 6 份；
5. 把结果写入日志，失败时推送告警。

**恢复演练（每季度一次，V1.0 上线前必须做一次）：** 在另一个目录用最新备份启动一份服务（换个端口），检查画像、记忆、提醒、早报历史是否完整。

## 6. 监控与告警

| 检查 | 方式 | 告警 |
|---|---|---|
| 服务存活 | 后端每 10 分钟往心跳 topic 发一条消息；手机上的 ntfy 订阅该 topic，并用 Tasker 或 MacroDroid 检测超过 30 分钟没有心跳（或者使用外部监控服务） | 手机通知 |
| 容器健康 | Docker healthcheck + `restart: always` | 自动重启 |
| 数据源健康 | 每天 06:00 运行 `check_apis.py`，逐个测试天气、行情、新闻数据源 | 失败项推送 |
| 预算 | token 用量达到日上限 80% 时 | 推送 |
| 推送失败率 | `push_log` 中近 24 小时失败率 > 10% | 推送（换另一个通道发送） |
| 磁盘 | `data/` 所在磁盘剩余空间 < 5GB | 推送 |
| 周报 | 每周一 08:00 汇总：可用率、工具调用次数与成功率、token 和费用、推送成功率 | 推送 |

## 7. 运维清单

| 频率 | 事项 |
|---|---|
| 每天（自动） | 备份、数据源健康检查、数值校验（04 号 `verify_numbers.py`） |
| 每周 | 查看运行周报；查看 `tool_calls` 中的失败记录 |
| 每月 | Windows 更新；`pip-audit`；检查 akshare 等依赖的更新说明 |
| 每季度 | 恢复演练；回归评测集全量运行 |
| 每年 12 月 | 更新 `chinese_calendar`（下一年节假日）；更换 Token |

## 8. 验收标准与测试用例

| # | 操作 | 期望 |
|---|---|---|
| 1 | 从局域网内另一台没装 Tailscale 的设备访问 `电脑IP:8000` | 无法连接 |
| 2 | 手机 4G + Tailscale 访问 | 正常 |
| 3 | 重启电脑（不手动登录，取决于所选部署方式） | 5 分钟内 `/health` 正常，07:30 早报照常推送 |
| 4 | `docker kill backend` | 容器自动重启 |
| 5 | 停掉后端 40 分钟 | 手机收到心跳超时告警 |
| 6 | 运行 `backup.py` 后删除 `data/` 并从备份恢复 | 画像、记忆、提醒完整 |
| 7 | 在仓库中搜索 `sk-`、`key=` | 没有真实密钥 |

## 9. AI 开发提示词

```text
请阅读 docs/specs/12-deploy-security.md，生成：docker-compose.yml、backend/Dockerfile、.dockerignore、.gitignore、
scripts/backup.py（SQLite 在线备份 + 打包 + 保留策略，加密步骤调用外部 7z/age 命令，路径可配置）、scripts/check_apis.py（逐个测试外部 API 并输出表格）、
scripts/heartbeat 任务（注册到调度器），以及 docs/deploy-windows.md（按第 3.3 节写成一步一步的中文操作手册，包含方式 A 和方式 B）。
为 backup.py 写测试（用临时目录）。完成后汇报，并列出需要我手动完成的步骤。
```

## 10. 完成定义（DoD）

- [ ] 用例 1–7 全部通过
- [ ] `docs/deploy-windows.md` 已经按步骤实际操作验证过
- [ ] 完成一次恢复演练，并做了记录
- [ ] 运行周报能正常推送
- [ ] 满足通用 DoD
