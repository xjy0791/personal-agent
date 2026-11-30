"""03 天气与空气质量工具（数据来自 Open-Meteo，免 Key，非商业免费）。见 docs/specs/03-weather.md。

所有数值由代码直接从接口取得或按规则计算，不经过大模型。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.memory import prefs
from app.providers import openmeteo as om
from app.providers import weather_rules as wr
from app.quota import QuotaExceeded
from app.tools.registry import ToolResult, tool
from app.utils import TZ_CN, WEEKDAYS_CN, now_cn

SOURCE = "open-meteo"
ATTRIBUTION = "天气数据来自 Open-Meteo（CC BY 4.0）"
ALERT_UNSUPPORTED = (
    "免费数据源 Open-Meteo 不提供中国气象部门的预警信息。"
    "可以联网搜索当地气象台的最新预警；如需自动预警，配置和风天气（QWEATHER_HOST / QWEATHER_KEY）后在 V1.0 中启用。"
)
DAY_WORDS = {"今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2, "大后天": 3}


class WeatherArgs(BaseModel):
    city: str | None = Field(None, description="城市名，如“上海”“杭州”；不填则用用户设置的常住城市")
    days: int = Field(4, ge=1, le=4, description="逐日预报天数（含今天），最多 4 天，即今天加未来 3 天")
    detail: Literal["basic", "hourly", "air", "indices", "alert"] = Field(
        "basic",
        description="basic=当前实况+逐日预报；hourly=逐小时（问几点下雨、下午温度时用）；air=空气质量/PM2.5/是否适合运动；"
        "indices=穿衣、带伞、运动、紫外线、洗车建议；alert=气象预警",
    )
    date: str | None = Field(None, description="只看某一天：YYYY-MM-DD，或“今天/明天/后天/大后天”")


def parse_day(text: str, today: date) -> date | None:
    t = text.strip()
    if t in DAY_WORDS:
        return today + timedelta(days=DAY_WORDS[t])
    try:
        return date.fromisoformat(t[:10])
    except ValueError:
        return None


def _col(block: dict[str, Any], key: str, i: int) -> Any:
    values = block.get(key) or []
    return values[i] if i < len(values) else None


def _r(x: Any, nd: int = 1) -> Any:
    return round(float(x), nd) if isinstance(x, int | float) else None


def _hm(iso: str | None) -> str | None:
    return iso[11:16] if iso and len(iso) >= 16 else None


def build_daily(fc: dict[str, Any]) -> list[dict[str, Any]]:
    d = fc.get("daily") or {}
    out = []
    for i, day in enumerate(d.get("time") or []):
        dt = date.fromisoformat(day)
        code = _col(d, "weather_code", i)
        out.append({
            "date": day,
            "weekday": "周" + WEEKDAYS_CN[dt.weekday()],
            "text": wr.wmo_text(code),
            "tmax": _r(_col(d, "temperature_2m_max", i)),
            "tmin": _r(_col(d, "temperature_2m_min", i)),
            "pop": _col(d, "precipitation_probability_max", i),
            "precip_mm": _r(_col(d, "precipitation_sum", i)),
            "wind": wr.wind_text(_col(d, "wind_speed_10m_max", i), _col(d, "wind_direction_10m_dominant", i)),
            "uv": _r(_col(d, "uv_index_max", i)),
            "sunrise": _hm(_col(d, "sunrise", i)),
            "sunset": _hm(_col(d, "sunset", i)),
            "_code": code,
        })
    return out


def build_hourly(fc: dict[str, Any], day: date | None, now: datetime) -> list[dict[str, Any]]:
    h = fc.get("hourly") or {}
    times = h.get("time") or []
    start = now.replace(minute=0, second=0, microsecond=0, tzinfo=None)
    out = []
    for i, t in enumerate(times):
        ts = datetime.fromisoformat(t)
        if day is not None:
            if ts.date() != day:
                continue
        elif not (start <= ts < start + timedelta(hours=24)):
            continue
        out.append({
            "time": t[5:16].replace("T", " "),
            "text": wr.wmo_text(_col(h, "weather_code", i)),
            "temp": _r(_col(h, "temperature_2m", i)),
            "pop": _col(h, "precipitation_probability", i),
            "precip_mm": _r(_col(h, "precipitation", i)),
        })
    return out


def build_now(fc: dict[str, Any]) -> dict[str, Any] | None:
    c = fc.get("current")
    if not c:
        return None
    return {
        "time": (c.get("time") or "")[5:16].replace("T", " "),
        "text": wr.wmo_text(c.get("weather_code")),
        "temp": _r(c.get("temperature_2m")),
        "feels_like": _r(c.get("apparent_temperature")),
        "humidity": c.get("relative_humidity_2m"),
        "wind": wr.wind_text(c.get("wind_speed_10m"), c.get("wind_direction_10m")),
    }


def build_air(raw: dict[str, Any]) -> dict[str, Any]:
    c = raw.get("current") or {}
    pm25, pm10 = c.get("pm2_5"), c.get("pm10")
    cn = wr.cn_aqi(pm25, pm10)
    return {
        "aqi_cn": cn["aqi"],
        "level": cn["level"],
        "primary": cn["primary"],
        "aqi_us": c.get("us_aqi"),
        "pm25": _r(pm25),
        "pm10": _r(pm10),
        "o3": _r(c.get("ozone")),
        "no2": _r(c.get("nitrogen_dioxide")),
        "advice": wr.AQI_ADVICE.get(cn["level"] or "", "数据不足"),
        "suitable_for_running": cn["level"] in ("优", "良") if cn["level"] else None,
        "standard": "中国 AQI 为按 HJ 633-2012 用实时浓度估算；aqi_us 为美国标准（通常更严）",
        "time": (c.get("time") or "")[5:16].replace("T", " "),
    }


def _as_of(fc: dict[str, Any], now: datetime) -> str:
    t = (fc.get("current") or {}).get("time")
    if t:
        return datetime.fromisoformat(t).replace(tzinfo=TZ_CN).isoformat(timespec="minutes")
    return now.isoformat(timespec="minutes")


def _freshness(*marks: str) -> str | None:
    if "stale" in marks:
        return "数据源暂时不可用（可能是网络问题或今日额度用完），以下为最近一次成功获取的缓存数据，请以 as_of 时间为准"
    return None


@tool(
    "get_weather",
    "查询天气（数据来自 Open-Meteo，免费）：今天起最多 4 天逐日预报和当前实况、逐小时预报、空气质量（PM2.5、AQI）、"
    "穿衣/带伞/运动/紫外线/洗车建议。涉及天气、下雨、气温、空气质量、穿什么的问题都调用它。",
    WeatherArgs,
)
async def get_weather(uid: str, args: WeatherArgs) -> ToolResult:
    city = (args.city or "").strip() or await prefs.get_pref(uid, "city")
    if not city:
        return ToolResult(ok=False, error="不知道要查哪个城市：请告诉我城市名，或者说“我住在XX”让我记住常住城市")
    if args.detail == "alert":
        return ToolResult(ok=False, error=ALERT_UNSUPPORTED, source=SOURCE)

    now = now_cn()
    target: date | None = None
    if args.date:
        target = parse_day(args.date, now.date())
        if target is None:
            return ToolResult(ok=False, error=f"无法识别日期“{args.date}”，请用 YYYY-MM-DD 或“今天/明天/后天”")
        if not 0 <= (target - now.date()).days <= 3:
            return ToolResult(ok=False, error="只能查询今天起 4 天内（今天加未来 3 天）的预报")

    try:
        loc = await om.geocode(city)
    except QuotaExceeded as e:
        return ToolResult(ok=False, error=str(e), source=SOURCE)
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, error=f"查询城市坐标失败：{e!r}"[:200], source=SOURCE)
    if not loc:
        return ToolResult(ok=False, error=f"没有找到城市“{city}”，请换个写法（例如只写“杭州”“北京”）", source=SOURCE)

    place = {"city": city, "matched": f"{loc.get('admin1') or ''}{loc['name']}", "lat": loc["lat"], "lon": loc["lon"]}
    marks: list[str] = []
    try:
        fc = air = None
        if args.detail in ("basic", "hourly", "indices"):
            fc, mark = await om.forecast(loc["lat"], loc["lon"])
            marks.append(mark)
        if args.detail in ("air", "indices"):
            air, mark = await om.air_quality(loc["lat"], loc["lon"])
            marks.append(mark)
    except QuotaExceeded as e:
        return ToolResult(ok=False, error=str(e), source=SOURCE)
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, error=f"天气数据源暂时不可用：{e!r}"[:200], source=SOURCE)

    data: dict[str, Any] = {**place}
    if args.detail == "basic":
        days = build_daily(fc)
        days = [d for d in days if d["date"] == target.isoformat()] if target else days[: args.days]
        data["now"] = build_now(fc)
        data["daily"] = [{k: v for k, v in d.items() if not k.startswith("_")} for d in days]
    elif args.detail == "hourly":
        hours = build_hourly(fc, target, now)
        rainy = [h["time"][-5:] for h in hours if (h["pop"] or 0) >= 50 or (h["precip_mm"] or 0) >= 0.1]
        temps = [h["temp"] for h in hours if h["temp"] is not None]
        data["range"] = target.isoformat() if target else "未来 24 小时"
        data["summary"] = {
            "rain_hours": rainy,
            "max_pop": max((h["pop"] or 0 for h in hours), default=None),
            "tmax": max(temps, default=None),
            "tmin": min(temps, default=None),
        }
        data["hourly"] = hours
    elif args.detail == "air":
        data["air"] = build_air(air)
    else:  # indices
        days = build_daily(fc)
        day = next((d for d in days if d["date"] == target.isoformat()), None) if target else (days[0] if days else None)
        if day is None:
            return ToolResult(ok=False, error="预报数据不足，无法生成生活指数", source=SOURCE)
        idx = days.index(day)
        air_info = build_air(air) if air else {}
        aqi_lv = air_info.get("level") if idx == 0 else None  # 空气质量只有实时数据，只用于今天
        data["date"] = day["date"]
        data["weather"] = f"{day['text']}，{day['tmin']}–{day['tmax']}℃，降水概率 {day['pop']}%"
        data["indices"] = {
            "穿衣": wr.clothing(day["tmax"], day["tmin"]),
            "带伞": wr.umbrella(day["pop"], day["_code"]),
            "运动": wr.sport(day["pop"], aqi_lv, day["tmax"], day["tmin"]),
            "紫外线": wr.uv_text(day["uv"]),
            "洗车": wr.car_wash([d["pop"] for d in days[idx : idx + 2]]),
        }
        if aqi_lv:
            data["air"] = {"aqi_cn": air_info.get("aqi_cn"), "level": aqi_lv, "pm25": air_info.get("pm25")}
        data["basis"] = "按预报数值和固定规则生成，不是气象部门发布的指数"

    note = _freshness(*marks)
    if note:
        data["note"] = note
    data["attribution"] = ATTRIBUTION
    as_of = _as_of(fc, now) if fc else (
        datetime.fromisoformat(air["current"]["time"]).replace(tzinfo=TZ_CN).isoformat(timespec="minutes")
        if air and (air.get("current") or {}).get("time") else now.isoformat(timespec="minutes")
    )
    return ToolResult(ok=True, data=data, source=SOURCE + ("（缓存）" if "stale" in marks else ""), as_of=as_of)
