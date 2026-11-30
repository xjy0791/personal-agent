# 15 企业微信智能机器人桥接

## 目标
在企业微信 App 里和私人助理双向对话：快捷指令几秒回复；复杂问题交给 AWS Quick 的“私人助理”回答；每日早报推送到企业微信。不经过任何第三方推送服务。

## 架构
```
企业微信 App ⇄ 企业微信官方服务器 (wss://openws.work.weixin.qq.com)
                    ⇅ 长连接（本机主动连出，无需公网服务器/域名）
            桥接程序 python -m app.wecom（本机常驻，唯一持有长连接）
              ├─ 快捷指令 → 直接调用本地工具（app/tools）→ 模板回复
              ├─ 复杂问题 → SMTP（专用 163/QQ 邮箱）→ Quick 收件地址 → 自动运行“私人助理”
              │             私人助理回答后调用 wecom_send(request_id) → 写入发件箱
              └─ 发件箱轮询（2 秒）→ 流式补全 / 主动推送
            MCP 工具服务 python -m app.mcp_server（Quick 本地连接器）
              └─ wecom_send：只写本地发件箱 wecom_outbox，不连企业微信
```
官方规定一个机器人同一时间只能有一个长连接（新连接会踢掉旧连接），所以只有桥接程序连企业微信；两个进程通过同一个 SQLite（WAL）交换数据。

## 协议要点（官方文档 path/101463，2026-10-10 版）
| 动作 | 命令 | 说明 |
|---|---|---|
| 订阅 | aibot_subscribe {bot_id, secret} | 有频率保护；凭证错误时 5 分钟后再试 |
| 心跳 | ping | 每 30 秒；连续 2 次超时视为断线 |
| 收消息 | aibot_msg_callback | text / voice（已转文字）/ mixed；from.userid 在创建者为超级管理员时为明文 |
| 回复 | aibot_respond_msg（同 req_id） | 流式消息 10 分钟内必须 finish；收到消息后 24 小时内可回复 |
| 主动推送 | aibot_send_msg {chatid=userid, chat_type=1, markdown} | 用户需先给机器人发过消息 |
| 踢线 | aibot_event_callback / disconnected_event | 本程序退出，不重连，避免互相抢连接 |
| 频率 | 每会话 30 条/分钟、1000 条/小时 | 远高于个人使用量 |

## 安全
- 只处理 `WECOM_OWNER_USERID` 的消息；未设置时只回复对方的 userid，不执行任何工具。
- 修改偏好必须二次确认（5 分钟内回复“确认”）。
- `wecom_send` 收件人固定为主人；回复必须带有效的请求编号（存在、未回复、24 小时内）。
- Quick 的邮件自动任务只接受专用发件邮箱；该任务只授权读数据工具和 wecom_send，不授权修改偏好。
- 密钥只保存在本机 `.env`；日志自动打码。

## 数据表
- `wecom_requests`：转给 Quick 的问题（编号 R+6 位、回调 req_id、流式 id、状态 pending → answer_queued → answered / expired / failed）
- `wecom_outbox`：待发消息（queued → sent / failed，主动推送 1 小时内相同内容去重）
- `wecom_state`：心跳 `bridge_alive`（90 秒内有效）、`owner_chat_open` 等

## 运行
```
pip install -e ".[dev]"            # 新增依赖 websockets
python -m app.wecom --check        # 自检：配置 + 试连一次
scripts\wecom_bridge.bat           # 后台常驻；开机自启见脚本内注释
```

## 测试
`tests/wecom/test_commands.py`（指令识别与格式化）、`tests/wecom/test_bridge.py`（假长连接：订阅、只认主人、确认、转发、流式补全、超时推送、踢线、重连、工具校验）。
