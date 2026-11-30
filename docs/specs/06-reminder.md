# 06 提醒与闹钟（F6 Reminder）

| 项 | 内容 |
|---|---|
| 模块 ID | F6 |
| 版本 | MVP（对话设置 + 后端推送）/ V1.0（写入系统闹钟 + 节假日 + 列表管理） |
| 依赖 | 00、01、07（推送网关）；V1.0 依赖 11（App 写系统闹钟） |
| 工时 | MVP 1.0 人天 |

---

## 1. 目标

用一句话设置一次性或周期性提醒，**到点必达**；起床类闹钟即使手机断网也必须响。

**成功标准：**
- 100 条时间表达测试集解析正确率 ≥ 98%；
- 触发误差 ≤ 1 分钟；
- 后端重启后提醒不丢失；
- 起床闹钟在飞行模式下正常响铃（V1.0）。

## 2. 范围

| 版本 | 内容 |
|---|---|
| MVP | `create_reminder` / `list_reminders` / `delete_reminder` / `update_reminder` 工具；支持一次性、cron、间隔三类；APScheduler 持久化；到点经 07 推送（闹钟类用最高优先级）；创建后回显“下次触发时间” |
| V1.0 | `kind=alarm` 时下发到 App 写入系统闹钟；法定节假日与调休感知（`workday_only`）；提前量提醒；HTTP 管理接口 |
| V2.0 | 地点提醒、与手机日历双向同步 |
| 不做 | 自然语言解析交给专门的 NLP 库（直接由大模型解析成结构化参数，服务端校验） |

## 3. 接口

```python
class Schedule(BaseModel):
    type: Literal["once", "cron", "interval"]
    run_at: str | None = Field(None, description="once 时使用，ISO 8601 北京时间，如 2026-12-02T15:00:00")
    # cron 字段与 APScheduler CronTrigger 一致
    day_of_week: str | None = None   # "mon-fri" / "sat,sun" / "*"
    day: str | None = None           # "1" 表示每月 1 号
    month: str | None = None
    hour: int | None = None
    minute: int | None = 0
    interval_minutes: int | None = None
    workday_only: bool = Field(False, description="只在中国法定工作日触发（含调休），V1.0")
    end_date: str | None = None

class CreateReminderArgs(BaseModel):
    text: str = Field(description="提醒内容，如“起床”“写周报”")
    kind: Literal["notify", "alarm"] = Field("notify", description="起床、吃药等必须响铃的用 alarm")
    schedule: Schedule
    lead_minutes: int = Field(0, ge=0, le=1440, description="提前多少分钟提醒")

@tool("create_reminder",
      "创建提醒或闹钟。请根据系统提示中的当前时间，把用户的时间表达换算成 schedule。"
      "“每个工作日 7 点”= cron, day_of_week=mon-fri, hour=7, workday_only=true；“30 分钟后”= once。", CreateReminderArgs)
async def create_reminder(uid: str, args: CreateReminderArgs) -> ToolResult
# data: {"id": "...", "text": "...", "next_runs": ["2026-11-30T07:00:00+08:00", ...前 3 次], "kind": "alarm"}

@tool("list_reminders", "列出用户当前的全部提醒。", EmptyArgs)
@tool("delete_reminder", "删除提醒，可传 id 或描述（如“起床那个”）。", DeleteReminderArgs)   # {id?: str, query?: str}
@tool("update_reminder", "修改提醒的时间或内容。", UpdateReminderArgs)                   # {id, text?, schedule?, kind?}
```

## 4. 数据模型

```sql
CREATE TABLE reminders (
  id TEXT PRIMARY KEY,           -- 与 APScheduler job id 一致
  user_id TEXT, text TEXT, kind TEXT,
  schedule_json TEXT, lead_minutes INTEGER,
  enabled INTEGER DEFAULT 1,
  synced_to_device INTEGER DEFAULT 0,   -- V1.0：已写入手机系统闹钟
  last_fired_at TEXT, created_at TEXT, updated_at TEXT
);
```

调度任务本身存在 `data/jobs.db`（`SQLAlchemyJobStore`），`reminders` 表保存元数据，用于列表展示和与 App 同步。

## 5. 处理逻辑

### 5.1 时间表达解析约定（写入 create_reminder 工具描述）

评测集 `tests/eval/reminder_parse.yaml` 按以下约定编写，详细说明见 `tests/eval/README.md` 第 3 节：

- **默认时间：** 只给日期、没说时段时用 09:00；早上 08:00、上午 09:00、中午 12:00、下午 15:00、傍晚 18:00、晚上 20:00；“今晚12点”指次日 00:00。
- **星期：**
  - 以周一为一周的第一天；
  - “周X”“这周X”指本周还没过的那天，已经过了就顺延到下周；
  - “下周X”指下一个日历周的周X；
  - “下下周X”再往后推一周。
- **相对时间：** “N分钟/小时后”就是当前时间加 N。
- **周期：**
  - “工作日”写成 `day_of_week=mon-fri`，同时设 `workday_only=true`；
  - “周末”写成 `sat,sun`；
  - “月底”写成 `day=last`；
  - “X点到Y点每N小时”写成 `hour="X-Y/N"`；
  - “每隔N小时”用 `interval` 类型；
  - “到某天为止”写成 `end_date`。
- **提前提醒：** 事件时间写在 `run_at`，提前量写成 `lead_minutes`。
- **提醒类型：** 起床、叫醒、闹钟、吃药用 `kind=alarm`，其余用 `notify`。
- **信息不足：** 没说时间、时间已经过去、间隔说得不明确时，不要创建提醒，先向用户追问。

### 5.2 处理步骤

1. **解析：** 由大模型根据系统提示中的当前时间（含星期）生成 `schedule`；
2. **服务端校验：**
   - `once` 的 `run_at` 必须晚于当前时间，否则返回 `ok=False, error="时间已过去"`；
   - `cron` 至少要有 `hour`；
   - `interval_minutes` ≥ 1；
3. **构造触发器：**
   - `once` → `DateTrigger`；`cron` → `CronTrigger(timezone=Asia/Shanghai)`；`interval` → `IntervalTrigger`；
   - 设置 `misfire_grace_time=300`、`coalesce=True`（服务停机后恢复时补发最近一次，不会重复轰炸）；
   - 有 `lead_minutes` 时，把触发时间整体提前；
4. **回显确认：** 返回前 3 次触发时间，由模型复述给用户确认，例如“好的，下次在 11 月 30 日（周一）07:00 提醒你起床”；
5. **触发时：**
   - `workday_only=True` 时先用 `chinese_calendar.is_workday(date)` 判断，不是工作日就跳过；
   - 调用 `push(uid, title="⏰ " + text, body=..., priority=5 if alarm else 4, kind=kind)`；
   - 更新 `last_fired_at`；
6. **V1.0 系统闹钟：**
   - `kind=alarm` 且为每日固定时间的 cron 时，创建后立即推送一条 `data={"action":"set_alarm","hour":7,"minute":0,"days":[1..5],"text":"起床"}` 给 App，App 写入系统闹钟后回调 `/reminders/{id}/synced`；
   - 后端在原定时间仍推送一条普通通知作为兜底；
7. **删除：** 按 `id` 删除；或按 `query` 模糊匹配文本，匹配到多条时返回候选，让用户确认。

> `chinese_calendar` 库每年都要更新到包含下一年节假日安排的版本（通常在国务院公布次年安排后发布）。每年 12 月检查一次，写进运维清单（12 号文件）。

## 6. 配置项

| 配置 | 默认值 |
|---|---|
| `JOBSTORE_URL` | `sqlite:///data/jobs.db` |
| `REMINDER_MISFIRE_GRACE_S` | 300 |
| `REMINDER_MAX_ACTIVE` | 100 |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| 时间解析得不合理（如凌晨 3 点起床） | 照常创建，但回显时提示“确认是凌晨 3 点吗？” |
| 推送失败 | 07 负责重试并切换通道；三个通道都失败时，记录到 `push_log` 并在下次打开 App 时补发 |
| 服务停机后恢复 | 在 misfire 宽限期内的立即补发，超过宽限期的跳过并记录日志 |
| 节假日库没有覆盖到该年份 | 退化为周一到周五，并告警 |

## 8. 验收标准与测试用例

**时间表达解析评测集** `tests/eval/reminder_parse.yaml`（100 条），示例：

| 当前时间 | 用户说 | 期望 schedule |
|---|---|---|
| 2026-11-27 周五 20:00 | 每个工作日早上 7 点叫我起床 | cron, day_of_week=mon-fri, hour=7, minute=0, workday_only=true, kind=alarm |
| 同上 | 30 分钟后提醒我关火 | once, run_at=2026-11-27T20:30:00 |
| 同上 | 下周三下午 3 点开会 | once, run_at=2026-12-02T15:00:00 |
| 同上 | 每月 1 号提醒我交房租 | cron, day=1, hour=9（未指定钟点时默认 9 点） |
| 同上 | 每周五下午 5 点提醒写周报 | cron, day_of_week=fri, hour=17 |
| 同上 | 明早 6 点半 | once, run_at=2026-11-28T06:30:00 |
| 同上 | 每隔 2 小时提醒我喝水，晚上 10 点前 | interval_minutes=120（V1.0 支持时间窗） |

**单元测试：**

| # | Given | When | Then |
|---|---|---|---|
| 1 | once，`run_at` 已经过去 | 创建 | `ok=False` |
| 2 | cron mon-fri 7:00，冻结时间为周五 20:00 | 创建 | `next_runs[0]` 是下周一 07:00 |
| 3 | `workday_only=True`，触发日为 10 月 1 日 | 触发 | 不推送 |
| 4 | `workday_only=True`，触发日为调休上班的周日 | 触发 | 推送 |
| 5 | 创建后重启调度器（重建 scheduler 实例） | 查询 | 任务仍然存在 |
| 6 | `delete_reminder(query="起床")`，只匹配到 1 条 | 删除 | 任务被移除 |
| 7 | `lead_minutes=10`，会议在 15:00 | 创建 | 14:50 触发 |

## 9. AI 开发提示词

```text
请阅读 docs/specs/00-conventions.md、06-reminder.md、07-briefing-push.md（只看推送接口），
实现 app/scheduler.py（AsyncIOScheduler + SQLAlchemyJobStore，时区 Asia/Shanghai）与 app/tools/reminder.py
（create/list/delete/update 四个工具，服务端校验，返回前 3 次触发时间）。
先写第 8 节单元测试 1–7（用 freezegun 冻结时间，push 用 mock），再实现；
另外建好 tests/eval/reminder_parse.yaml，先写 20 条，并写一个用真实模型运行的评测脚本。完成后运行 ruff 与 pytest 并汇报。
```

## 10. 完成定义（DoD）

- [ ] 单元测试全部通过；评测集正确率 ≥ 98%（扩充到 100 条后）
- [ ] 真实测试：说“2 分钟后提醒我喝水”，手机准时收到推送
- [ ] 重启后端后，已有的提醒照常触发
- [ ] （V1.0）起床闹钟已写入手机系统闹钟，飞行模式下照常响铃
- [ ] 满足通用 DoD
