# 云端部署（不依赖 Kiro / AWS Quick）

部署后的结构：一个容器，里面一个进程，同时做三件事。

| 部分 | 作用 |
|---|---|
| 微信桥接 | 收微信消息，回快捷指令，发推送 |
| 独立播报 | 按时间表取天气、行情、新闻，排成播报，写入发件箱 |
| 网页后台 | 改订阅、看状态、向助手提问 |

播报内容由模板生成，不调用大模型。提问和微信追问才需要大模型（`LLM_PROVIDERS`）。

## 1. 选服务器

- 推荐香港或新加坡的 1 核 1G Linux 云主机。要同时连上微信（国内）和 BBC、CNBC、Open-Meteo（海外），香港最稳。
- 纯国内机房访问 BBC、CNBC 可能很慢或被拦；纯海外机房访问东方财富行情可能被限。
- 装好 Docker 和 Compose 插件。

## 2. 准备服务器目录

```bash
sudo mkdir -p /opt/personal-agent/data && cd /opt/personal-agent
# 从仓库复制这四个文件到这里：docker-compose.yml  Caddyfile  backend/.env.example（改名 app.env）
echo 'APP_IMAGE=ghcr.io/<你的 GitHub 账号小写>/personal-agent:latest' > .env
```

编辑 `app.env`，至少填：

- `API_TOKEN`：网页令牌，16 位以上。
- `LLM_PROVIDERS`：提问和微信追问用，格式见文件末尾的例子。不填则这两项不可用，播报照常。
- 想改默认时间点就填 `BRIEF_TIMES`；也可以在网页里改。

`app.env` 里有密钥，不要提交到 git。

## 3. 绑定微信（只做一次）

先停掉电脑上的桥接程序，两处同时收消息会互相抢。

```bash
docker compose run --rm -it app python scripts/clawbot_login.py
```

用微信扫终端里的二维码。登录凭证存进 `data/clawbot/account.json`。`data/` 要备份，丢了要重新扫码。

## 4. 启动

```bash
docker compose pull && docker compose up -d
docker compose logs -f app
curl -s http://127.0.0.1:8000/health
```

网页后台默认只对本机开放。要从外网访问，先把域名解析到这台机器，再启动 HTTPS：

```bash
DOMAIN=助手.example.com docker compose --profile https up -d
```

## 5. 持续集成与自动部署

仓库里的 `.github/workflows/ci-cd.yml`：

| 事件 | 做什么 |
|---|---|
| 任何推送、拉取请求 | `ruff check` + `pytest` |
| 推到 `main` 且测试通过 | 构建镜像，发布到 `ghcr.io` |
| 同上，且仓库变量 `DEPLOY_ENABLED=true` | SSH 到服务器，`docker compose pull && up -d` |

在 GitHub 仓库 Settings → Secrets and variables → Actions 里设置：

| 名称 | 类型 | 内容 |
|---|---|---|
| `DEPLOY_ENABLED` | 变量 | `true` |
| `DEPLOY_HOST`、`DEPLOY_USER` | 密钥 | 服务器地址、登录用户 |
| `DEPLOY_SSH_KEY` | 密钥 | 专用于部署的私钥（只给这台机器、不要复用） |
| `DEPLOY_KNOWN_HOSTS` | 密钥 | `ssh-keyscan <服务器地址>` 的输出 |
| `DEPLOY_DIR` | 变量，可选 | 服务器目录，默认 `/opt/personal-agent` |

镜像是私有的，服务器上要登录一次：`docker login ghcr.io`，密码用只读 `read:packages` 的令牌。

## 6. 从电脑切到云端

1. 云端按第 3、4 步跑起来，看到 `/health` 返回 `ok`。
2. 在微信里给 ClawBot 发一个字，确认云端能回复。
3. 停掉电脑上的 `python -m app.clawbot`。
4. 暂停 Kiro 里的“个人播报”定时任务。云端的独立播报已经接手。

## 7. 微信会话凭证

微信给的会话凭证约 24 小时失效。失效后推送会失败（日志里是 `-2 prepare failed`），这是微信的限制，服务器上也一样。

- 凭证用了 20 小时后，每条播报末尾会提醒你回复任意一个字。
- 你回复后，凭证续期，并自动补发漏掉的最新一条播报。
- 网页“概览”会显示推送状态和凭证已用时间。

想彻底不用手动续期，需要再加一个备用通道（邮件或企业微信群机器人），推送失败时改走它。

## 8. 日常

| 事 | 命令 |
|---|---|
| 看日志 | `docker compose logs -f app` |
| 立刻发一份播报 | 网页“概览”里点“现在推送一份到微信” |
| 升级 | 推到 `main`，CI 自动做；手动：`docker compose pull && docker compose up -d` |
| 备份 | 复制 `data/` |
| 回滚 | `.env` 里把 `APP_IMAGE` 改成旧的 `:<提交号>` 标签，再 `docker compose up -d` |
