"""企业微信快捷指令：识别“天气”“行情”“新闻”“早报”等固定说法，直接调用本地工具、按模板回复（几秒钟，不经过 Quick）。

识别不了的消息一律返回 Relay，由桥接程序转给 Quick 的“私人助理”回答。
修改偏好的指令返回 Confirm，必须由用户回复“确认”后才执行。
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any

from app.tools import finance
from app.tools.registry import ToolResult, call_tool

HELP = (
    "**私人助理 · 快捷指令**（几秒回复）\n"
    "- 天气 / 杭州天气 / 明天天气 / 空气\n"
    "- 行情（自选）/ 纳指 / 黄金 比特币 / 纳指 30天\n"
    "- 新闻 / 展开 3（每条都带链接）\n"
    "- 早报\n"
    "- 额度\n"
    "- 设置 城市 杭州 / 设置 自选 加 以太坊（需回复“确认”）\n\n"
    "其他问题（比如“第 3 条详细讲讲”）直接发给我，由私人助理查找资料后回答。"
)

DAY_WORDS = ("大后天", "后天", "明天", "今天")
WEATHER_FILLERS = ("怎么样", "怎样", "如何", "情况", "预报", "查一下", "查询", "查", "一下", "看看")
QUESTION_HINTS = ("吗", "会不会", "要不要", "适合", "下雨", "下雪", "冷不冷", "热不热", "穿", "带伞", "能不能", "为什么")
AIR_WORDS = ("空气质量", "空气", "AQI", "aqi", "PM2.5", "pm2.5")
PREF_KEYS = {
    "城市": "city", "常住城市": "city", "自选": "finance_watchlist", "新闻条数": "news_count",
    "关注": "news_topics", "屏蔽": "news_block", "风险偏好": "risk_level", "早报时间": "brief_time",
}
PREF_NAMES = {"city": "常住城市", "finance_watchlist": "自选品种", "news_count": "新闻条数",
              "news_topics": "新闻关注主题", "news_block": "新闻屏蔽词", "risk_level": "风险偏好",
              "brief_time": "早报时间"}
LIST_KEYS = {"finance_watchlist", "news_topics", "news_block"}


@dataclass
class Reply:
    text: str


@dataclass
class Relay:
    question: str


@dataclass
class Confirm:
    prompt: str
    key: str
    value: Any
    op: str = "set"
    args: dict[str, Any] = field(default_factory=dict)


Action = Reply | Relay | Confirm


def clean(text: str) -> str:
    """去掉群聊里的 @机器人 前缀和多余空白。"""
    t = re.sub(r"^\s*@\S+\s*", "", text or "")
    return re.sub(r"\s+", " ", t).strip()


# ---------------------------------------------------------------- 识别
def parse_weather(text: str) -> tuple[str, str | None, str | None] | None:
    s = text.replace(" ", "").replace("的", "").rstrip("?？。.!！")
    is_air = any(w in s for w in AIR_WORDS)
    if "天气" not in s and not is_air:
        return None
    if any(h in s for h in QUESTION_HINTS):
        return None  # “明天会下雨吗”这类问题交给 Quick
    rest = s.replace("天气", "")
    for w in AIR_WORDS:
        rest = rest.replace(w, "")
    day = None
    for d in DAY_WORDS:
        if d in rest:
            day, rest = d, rest.replace(d, "")
            break
    for f in WEATHER_FILLERS:
        rest = rest.replace(f, "")
    if rest and not re.fullmatch(r"[\u4e00-\u9fa5]{2,6}", rest):
        return None
    return ("air" if is_air else "basic"), (rest or None), day


def _exact_symbol(token: str) -> str | None:
    q = finance._norm(token)
    for s in finance.symbols():
        if q in {finance._norm(k) for k in finance._keys(s)}:
            return s["name"]
    return None


def parse_quotes(text: str) -> list[str] | None:
    s = text.replace(" ", "")
    if s in ("行情", "自选", "大盘", "市场", "报价", "看行情"):
        return []
    tokens = [t for t in re.split(r"[\s,，、/和与]+", text.strip()) if t]
    names = [_exact_symbol(t) for t in tokens]
    if tokens and all(names):
        return list(dict.fromkeys(n for n in names if n))
    return None


def parse_history(text: str) -> tuple[str, int] | None:
    s = text.replace(" ", "")
    m = re.fullmatch(r"(.+?)(?:近|最近)?(\d{1,3})(?:天|日|个交易日)(?:走势)?", s) or re.fullmatch(r"(.+?)走势", s)
    if not m:
        return None
    name = _exact_symbol(m.group(1))
    if not name:
        return None
    days = int(m.group(2)) if m.lastindex and m.lastindex >= 2 else 30
    return name, max(5, min(days, 365))


def parse_setting(text: str) -> Confirm | None:
    m = re.fullmatch(r"设置\s*(城市|常住城市|自选|新闻条数|关注|屏蔽|风险偏好|早报时间)\s*(加|添加|删|删除|去掉)?\s*(.+)", text)
    if not m:
        return None
    key = PREF_KEYS[m.group(1)]
    verb = m.group(2) or ""
    value = m.group(3).strip()
    op = "set"
    if key in LIST_KEYS:
        op = "remove" if verb in ("删", "删除", "去掉") else "add"
    action = {"set": "设为", "add": "加入", "remove": "移除"}[op]
    prompt = f"将把 **{PREF_NAMES[key]}** {action}「{value}」。\n回复“确认”执行，5 分钟内有效；回复其他内容则取消。"
    return Confirm(prompt=prompt, key=key, value=value, op=op)


def recognize(text: str) -> tuple[str, Any] | None:
    """返回 (指令, 参数)；不是快捷指令时返回 None。"""
    t = clean(text)
    s = t.replace(" ", "")
    if s.lower() in ("帮助", "help", "菜单", "?", "？", "指令", "你能做什么"):
        return "help", None
    if s in ("早报", "今日早报", "今天早报"):
        return "brief", None
    if s in ("额度", "用量", "接口额度", "免费额度"):
        return "quota", None
    if s.lower() in ("新闻", "ai新闻", "资讯", "ai资讯", "今日新闻", "头条", "今日头条", "最新新闻"):
        return "news", None
    m = re.fullmatch(r"(?:展开|详情|第)\s*(\d{1,2})\s*条?", s)
    if m:
        return "detail", m.group(1)
    setting = parse_setting(t)
    if setting:
        return "setting", setting
    w = parse_weather(t)
    if w:
        return "weather", w
    h = parse_history(t)
    if h:
        return "history", h
    q = parse_quotes(t)
    if q is not None:
        return "quotes", q
    return None


# ---------------------------------------------------------------- 格式化
def _hm(iso: str | None) -> str:
    m = re.search(r"T(\d{2}:\d{2})", iso or "")
    return m.group(1) if m else ""


def _err(r: ToolResult, what: str) -> str:
    return f"⚠️ {what}暂时没拿到：{r.error or '未知原因'}"


def fmt_weather(r: ToolResult, *, stamp: bool = True) -> str:
    if not r.ok:
        return _err(r, "天气")
    d = r.data
    lines = [f"**{d.get('city', '')}天气**"]
    now = d.get("now")
    if now:
        when = f"（{now.get('time', '')}）" if stamp else " "
        lines.append(f"现在{when}{now.get('text', '')} {now.get('temp')}℃，体感 {now.get('feels_like')}℃，"
                     f"湿度 {now.get('humidity')}%，{now.get('wind', '')}")
    for day in d.get("daily") or []:
        rain = f"，降水概率 {day['pop']}%" if day.get("pop") else ""
        lines.append(f"- {day.get('weekday', '')} {str(day.get('date', ''))[5:]} {day.get('text', '')} "
                     f"{day.get('tmin')}–{day.get('tmax')}℃{rain}，{day.get('wind', '')}")
    if d.get("attribution"):
        lines.append(f"> {d['attribution']}")
    return "\n".join(lines)


def fmt_air(r: ToolResult) -> str:
    if not r.ok:
        return _err(r, "空气质量")
    a = r.data.get("air") or {}
    return (f"**{r.data.get('city', '')}空气质量**（{a.get('time', '')}）\n"
            f"AQI {a.get('aqi_cn')}（{a.get('level', '')}），首要污染物 {a.get('primary') or '无'}，"
            f"PM2.5 {a.get('pm25')}，PM10 {a.get('pm10')}\n{a.get('advice', '')}\n"
            f"> {a.get('standard', '中国 AQI 为估算值')}")


def _arrow(pct: Any) -> str:
    try:
        p = float(pct)
    except (TypeError, ValueError):
        return ""
    return f"▲{p:.2f}%" if p > 0 else (f"▼{abs(p):.2f}%" if p < 0 else "0.00%")


def fmt_quotes(r: ToolResult, *, stamp: bool = True) -> str:
    quotes = (r.data or {}).get("quotes") or []
    failed = (r.data or {}).get("failed") or []
    if not r.ok and not quotes:
        return _err(r, "行情")
    lines = [f"**行情**（截至 {_hm(r.as_of)}）" if stamp else "**行情**"]
    for q in quotes:
        status = q.get("status", "")
        note = "" if status in ("最新报价", "交易中", "24 小时连续交易") else f"（{status}）"
        lines.append(f"- {q['name']} {q['price']} {q.get('unit', '')} {_arrow(q.get('pct'))}{note}")
    for f in failed:
        lines.append(f"- {f.get('name')}：{f.get('reason', '暂无数据')}")
    lines.append(f"> 数据：{r.source or ''}；仅供参考，不构成投资建议")
    return "\n".join(lines)


def fmt_history(r: ToolResult) -> str:
    if not r.ok:
        return _err(r, "历史行情")
    s = r.data["summary"]
    pct = f"{s['change_pct']:+.2f}%" if s.get("change_pct") is not None else ""
    return (f"**{r.data['name']} 近 {s['count']} 个交易日**（{s['basis']}）\n"
            f"- {s['start_date']} {s['start']} → {s['end_date']} {s['end']} {r.data.get('unit', '')}\n"
            f"- 区间涨跌 {s['change']:+} （{pct}）\n"
            f"- 最高 {s['high']}（{s['high_date']}），最低 {s['low']}（{s['low_date']}）\n"
            f"> 数据：{r.source or ''}")


def fmt_news(r: ToolResult, limit: int | None = None, *, stamp: bool = True) -> str:
    if not r.ok:
        return _err(r, "新闻")
    items = (r.data.get("items") or [])[: limit or None]
    if not items:
        return "最近没有新的新闻。"
    lines = [f"**新闻**（{_hm(r.as_of)}）" if stamp else "**新闻**"]
    for it in items:
        lines.append(f"{it['no']}. [{it['title']}]({it['url']}) — {it.get('source', '')}")
    lines.append("> 回复“展开 3”看第 3 条摘要；想了解更多可以直接问，例如“第 3 条详细讲讲”“总结今天的财经新闻”")
    return "\n".join(lines)


def fmt_detail(r: ToolResult) -> str:
    if not r.ok:
        return _err(r, "新闻详情")
    d = r.data
    return f"**{d.get('title', '')}**\n{d.get('source', '')} · {d.get('published') or ''}\n\n{d.get('summary', '')}\n\n[原文]({d.get('url', '')})"


def fmt_quota(r: ToolResult) -> str:
    if not r.ok:
        return _err(r, "额度")
    rows = [p for p in r.data.get("providers") or [] if p.get("today") or p.get("month")]
    if not rows:
        return "今天还没有调用外部接口。"
    lines = ["**今日接口用量**（自设上限远低于免费额度）"]
    for p in rows:
        day = f"今天 {p['today']}/{p['day_limit']}" if p.get("day_limit") else f"今天 {p['today']}"
        month = f"，本月 {p['month']}/{p['month_limit']}" if p.get("month_limit") else ""
        lines.append(f"- {p['provider']}：{day}{month}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 播报
RETRY_DELAY_S = 3.0


async def _call_retry(uid: str, name: str, args: dict[str, Any]) -> ToolResult:
    """调用工具；失败（多半是网络抖动）时等几秒再试一次。"""
    r = await call_tool(uid, name, args)
    if not r.ok:
        await asyncio.sleep(RETRY_DELAY_S)
        r = await call_tool(uid, name, args)
    return r


async def _brief_news(uid: str, mark_seen: bool) -> str:
    from app.clawbot import alerts  # 延迟导入，避免循环依赖
    from app.memory import prefs

    count = int(await prefs.get_pref(uid, "brief_news_count", 15))
    try:
        return await alerts.brief_news(uid, count=count, mark_seen=mark_seen)
    except Exception:  # noqa: BLE001 - 新闻失败不能拖垮整份播报
        return "**新闻**\n这一小时没取到新闻，下一个整点再试。"


async def build_brief(uid: str, *, mark_seen: bool = False) -> str:
    """天气 + 行情 + 新闻（只播没播过的、按重要性排序，网址单独一行）。不调用大模型。

    mark_seen=True（真正发送时）会把这次的新闻记为已播；网页预览不记。
    """
    weather, air, quotes, news_text = await asyncio.gather(
        _call_retry(uid, "get_weather", {}),
        _call_retry(uid, "get_weather", {"detail": "air", "days": 1}),
        _call_retry(uid, "get_quotes", {}),
        _brief_news(uid, mark_seen),
    )
    air_line = ""
    if air.ok:
        a = air.data.get("air") or {}
        air_line = f"\n空气：AQI {a.get('aqi_cn')}（{a.get('level', '')}），PM2.5 {a.get('pm25')}"
    parts = ["【个人播报】", fmt_weather(weather, stamp=False) + air_line, fmt_quotes(quotes, stamp=False), news_text]
    return "\n\n".join(parts)


# ---------------------------------------------------------------- 执行
async def run(uid: str, text: str) -> Action:
    hit = recognize(text)
    if hit is None:
        return Relay(clean(text))
    cmd, arg = hit
    if cmd == "help":
        return Reply(HELP)
    if cmd == "setting":
        return arg
    if cmd == "weather":
        kind, city, day = arg
        args: dict[str, Any] = {"detail": kind}
        if city:
            args["city"] = city
        if day and kind == "basic":
            args["date"] = day
        r = await call_tool(uid, "get_weather", args)
        return Reply(fmt_air(r) if kind == "air" else fmt_weather(r))
    if cmd == "quotes":
        r = await call_tool(uid, "get_quotes", {"names": arg} if arg else {})
        return Reply(fmt_quotes(r))
    if cmd == "history":
        name, days = arg
        return Reply(fmt_history(await call_tool(uid, "get_history", {"name": name, "days": days})))
    if cmd == "news":
        return Reply(fmt_news(await call_tool(uid, "get_news", {})))
    if cmd == "detail":
        return Reply(fmt_detail(await call_tool(uid, "get_news_detail", {"id": arg})))
    if cmd == "quota":
        return Reply(fmt_quota(await call_tool(uid, "quota_status", {})))
    if cmd == "brief":
        return Reply(await build_brief(uid))
    return Relay(clean(text))


async def apply_setting(uid: str, c: Confirm) -> str:
    r = await call_tool(uid, "update_preferences", {"key": c.key, "value": c.value, "op": c.op})
    if not r.ok:
        return f"⚠️ 没有修改成功：{r.error}"
    return f"✅ 已更新 {PREF_NAMES.get(c.key, c.key)}：{r.data.get('value')}"
