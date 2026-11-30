# 11 Flutter 客户端（Android + Windows）

| 项 | 内容 |
|---|---|
| 模块 ID | CLIENT |
| 版本 | V1.0（MVP 阶段使用 08 号规格的 Web 页代替） |
| 依赖 | 08（V1.0 全部接口）、07（推送）、06（系统闹钟同步） |
| 工时 | 4.0 人天（Android 3.0 + Windows 1.0） |

---

## 1. 目标

用一套 Flutter 代码同时做出 Android App 和 Windows 桌面端：提供原生体验的对话、早报、提醒和记忆管理；Android 端能执行设置系统闹钟、加日历、打开导航等手机动作。

**成功标准：**
- 两款国产手机上的真机测试矩阵全部通过；
- 起床闹钟在飞行模式下也能响；
- 冷启动 < 2 秒；
- Windows 端可以托盘常驻，并用快捷键唤起。

## 2. 范围

| 版本 | 内容 |
|---|---|
| V1.0 | 6 个页面（对话、简报、自选与建议、提醒、记忆、设置）；WebSocket 流式对话；极光推送接收和动作执行；系统闹钟、日历、导航 Intent；首次启动的保活设置引导；桌面小组件（早报摘要）；Windows 托盘、通知、快捷键、开机自启 |
| V2.0 | 语音唤醒、无障碍服务操控手机、iOS 版 |
| 不做 | 离线对话（离线时只能查看缓存的早报） |

## 3. 工程结构与依赖

```
mobile/
├── lib/
│   ├── main.dart
│   ├── app.dart                    # 路由（go_router）、主题
│   ├── core/
│   │   ├── api_client.dart         # dio + Bearer Token + 统一错误处理
│   │   ├── ws_client.dart          # WebSocket、心跳、指数退避重连
│   │   ├── storage.dart            # flutter_secure_storage（Token）、shared_preferences
│   │   └── push_service.dart       # 极光推送初始化、消息分发
│   ├── features/
│   │   ├── chat/                   # chat_page.dart chat_controller.dart message_bubble.dart
│   │   ├── briefing/
│   │   ├── advisor/
│   │   ├── reminders/
│   │   ├── memories/
│   │   └── settings/               # 含保活引导 keepalive_guide.dart
│   ├── platform/
│   │   ├── alarm.dart              # SET_ALARM Intent
│   │   ├── calendar.dart
│   │   ├── navigation.dart         # 高德 URI
│   │   └── desktop.dart            # 托盘、快捷键、自启（只在 Windows 上生效）
│   └── models/                     # 由 08 号规格的 OpenAPI 生成，或手写 freezed 模型
├── android/  windows/
└── pubspec.yaml
```

| 用途 | 依赖包 |
|---|---|
| 状态管理 | flutter_riverpod |
| 路由 | go_router |
| 网络 | dio、web_socket_channel |
| Markdown | flutter_markdown |
| 安全存储 | flutter_secure_storage |
| 推送 | jpush_flutter（极光官方插件） |
| 本地通知 | flutter_local_notifications |
| Intent | android_intent_plus、url_launcher |
| 小组件 | home_widget |
| 语音 | speech_to_text、flutter_tts |
| 桌面 | tray_manager、window_manager、hotkey_manager、launch_at_startup、local_notifier |

> 插件版本以 pub.dev 当前稳定版为准；`flutter pub outdated` 检查兼容性。

## 4. 页面规格

| 页面 | 关键元素 | 交互 |
|---|---|---|
| 对话 | 消息流（Markdown 渲染，工具调用显示为小标签）、输入框、语音按钮、快捷按钮 | 流式显示；长按消息可以复制或朗读；下拉加载历史 |
| 今日简报 | 天气卡片（今天加 3 天、AQI 色块）、行情卡片（涨红跌绿 + 迷你折线）、新闻列表 | 点击新闻打开原文；左滑标记有用或无用；下拉刷新 |
| 自选与建议 | 持仓列表（盈亏）、最新建议卡片（观点色标、依据、触发条件、免责声明） | 添加或编辑持仓；点击查看建议详情 |
| 提醒 | 列表（文本、下次时间、类型图标、开关） | 新增（表单或跳转到对话）、编辑、删除；闹钟类显示“已同步到系统闹钟” |
| 记忆 | 画像（键值）+ 记忆列表（按类型分组） | 编辑、删除、导出、清空（二次确认） |
| 设置 | 服务器地址、Token、推送状态、免打扰、主题、保活引导入口、版本 | “测试推送”按钮 |

**涨跌颜色：** 按国内习惯“红涨绿跌”，设置里可以切换。

## 5. 处理逻辑

### 5.1 推送消息分发（`push_service.dart`）

```dart
void onPushMessage(Map<String, dynamic> extras) {
  switch (extras['action']) {
    case 'set_alarm':                 // 来自 06：写入系统闹钟
      setAlarm(extras['hour'], extras['minute'], extras['text'], days: extras['days']);
      api.post('/reminders/${extras['reminder_id']}/synced');
      break;
    case 'open_briefing':  router.go('/briefing'); break;
    case 'open_advice':    router.go('/advisor/${extras['code']}'); break;
    default:               showLocalNotification(extras);
  }
}
```

### 5.2 设置系统闹钟（`platform/alarm.dart`）

```dart
// AndroidManifest.xml: <uses-permission android:name="com.android.alarm.permission.SET_ALARM"/>
Future<void> setAlarm(int h, int m, String msg, {List<int>? days}) => AndroidIntent(
  action: 'android.intent.action.SET_ALARM',
  arguments: <String, dynamic>{
    'android.intent.extra.alarm.HOUR': h,
    'android.intent.extra.alarm.MINUTES': m,
    'android.intent.extra.alarm.MESSAGE': msg,
    if (days != null) 'android.intent.extra.alarm.DAYS': days,   // Calendar.MONDAY=2 … SUNDAY=1
    'android.intent.extra.alarm.SKIP_UI': true,
  },
).launch();
```

> `days` 要用 `java.util.Calendar` 的星期常量（周日 = 1，周一 = 2 … 周六 = 7），后端下发时完成转换。

### 5.3 其他手机动作

| 动作 | 实现 |
|---|---|
| 加日历 | `android.intent.action.INSERT`，`data=content://com.android.calendar/events`，extras 带 title、beginTime、endTime |
| 导航 | `amapuri://route/plan/?dlat=..&dlon=..&dname=..&dev=0&t=0`；没有安装高德时改用浏览器打开高德网页版 |
| 小组件 | 早报生成后（或推送到达时）调用 `HomeWidget.saveWidgetData` 并更新小组件 |

### 5.4 保活引导（首次启动 + 设置入口）

逐项检测并引导用户：

1. 通知权限（Android 13+ 需要运行时申请）；
2. 精确闹钟权限（Android 12+ 的 `SCHEDULE_EXACT_ALARM`）；
3. 忽略电池优化（`REQUEST_IGNORE_BATTERY_OPTIMIZATIONS` Intent）；
4. 自启动：按品牌（小米、华为、荣耀、OPPO、vivo）跳转到对应设置页，跳转失败就显示图文说明；
5. 在最近任务里锁定 App（只能图文说明）。

### 5.5 Windows 端

- 关闭窗口时最小化到托盘，托盘菜单有：打开、今日早报、退出；
- 全局快捷键 `Ctrl+Alt+Space` 唤起一个小对话窗口；
- 用 local_notifier 接收推送：Windows 端不接极光，通过已连接的 WebSocket 接收服务端事件 `{"type":"notify"}`；
- 设置里可以打开“开机自启”。

## 6. 配置项（App 内设置）

| 项 | 默认值 |
|---|---|
| 服务器地址 | `http://100.x.x.x:8000` |
| Token | 首次启动时输入，存在安全存储里 |
| 涨跌颜色 | 红涨绿跌 |
| 主题 | 跟随系统 |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| 服务器不可达 | 顶部横幅显示“无法连接到助手（检查 Tailscale）”；简报页显示缓存内容 |
| WebSocket 断开 | 按指数退避重连（1、2、4… 最长 30 秒）；正在生成的回答标记为中断 |
| 写系统闹钟失败（ROM 不支持跳过界面） | 不传 SKIP_UI 再试一次，让用户在闹钟界面确认 |
| 推送服务注册失败 | 设置页提示，并回退为只依赖 ntfy App 接收通知 |

## 8. 验收标准与测试

**自动化：**
- widget 测试覆盖消息气泡、行情卡片（涨跌颜色）、提醒列表；
- `ws_client` 单测：重连与心跳；
- `push_service` 单测：各 action 的分发逻辑。

**真机测试矩阵**（至少两个品牌，每项连续 3 天）：

| 测试项 | 亮屏前台 | 锁屏 30 分钟 | 清理后台后 | 飞行模式 | 重启手机后 |
|---|---|---|---|---|---|
| 早报推送 | ✔ | ✔ | ✔ | — | ✔ |
| 普通提醒 | ✔ | ✔ | ✔ | — | ✔ |
| 起床闹钟（系统闹钟） | ✔ | ✔ | ✔ | ✔ | ✔ |
| 对话重连 | ✔ | ✔ | ✔ | — | ✔ |

**功能验收：**

| # | 操作 | 期望 |
|---|---|---|
| 1 | 对话“每个工作日 7 点叫我起床” | 手机系统闹钟里出现周一到周五 07:00“起床”，提醒页显示“已同步” |
| 2 | 点击早报推送 | 直接打开简报页 |
| 3 | 对话“导航去虹桥火车站” | 打开高德导航 |
| 4 | 关闭 Wi-Fi 和移动数据后打开 App | 显示缓存的早报和离线提示 |
| 5 | Windows 上按 `Ctrl+Alt+Space` | 弹出小对话窗口 |

## 9. AI 开发提示词

```text
请阅读 docs/specs/08-api-web.md（接口与 WS 协议）和 docs/specs/11-flutter-client.md，在 mobile/ 下创建 Flutter 工程（Android + Windows），
按第 3 节结构实现：核心层（api_client、ws_client、storage）→ 对话页 → 简报页 → 提醒页 → 记忆页 → 设置页（含保活引导）→ platform 能力。
每完成一页都要能在 Android 模拟器上运行。推送部分先封装 PushService 接口，极光的具体接入放到最后。
写第 8 节的 widget 测试和单测。分步骤进行，每一步完成后告诉我怎么验证。
```

## 10. 完成定义（DoD）

- [ ] 6 个页面功能完整，`flutter test` 通过
- [ ] 两款真机测试矩阵全部通过
- [ ] 功能验收 1–5 通过
- [ ] 生成签名的 release APK 和 Windows 安装包（MSIX 或 Inno Setup）
- [ ] 满足通用 DoD（Dart 代码用 `flutter analyze` 检查，无报错）
