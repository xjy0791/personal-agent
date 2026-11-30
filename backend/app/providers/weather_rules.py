"""天气相关的纯计算：WMO 天气代码、风力风向、中国 AQI 估算、生活指数规则。全部是确定性规则，便于测试。"""

from __future__ import annotations

import math
from typing import Any

WMO_TEXT = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨", 56: "冻毛毛雨", 57: "强冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "米雪",
    80: "阵雨", 81: "中阵雨", 82: "强阵雨", 85: "阵雪", 86: "强阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷阵雨伴冰雹",
}
RAIN_CODES = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99}
SNOW_CODES = {71, 73, 75, 77, 85, 86}


def wmo_text(code: Any) -> str:
    try:
        return WMO_TEXT.get(int(code), "未知")
    except (TypeError, ValueError):
        return "未知"


# 蒲福风级下限（km/h）：1 级 ≥1，2 级 ≥6 … 12 级 ≥118
_BEAUFORT_KMH = [1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118]
_DIRS = ["北", "东北", "东", "东南", "南", "西南", "西", "西北"]


def beaufort(kmh: float | None) -> int | None:
    if kmh is None:
        return None
    return sum(1 for t in _BEAUFORT_KMH if kmh >= t)


def wind_text(kmh: float | None, degree: float | None) -> str:
    level = beaufort(kmh)
    if level is None:
        return "未知"
    if level == 0:
        return "无持续风向 0 级"
    direction = _DIRS[int(round((degree or 0) / 45)) % 8] if degree is not None else ""
    return f"{direction}风 {level} 级".strip()


# 中国 HJ 633-2012 分段（24 小时均值浓度，μg/m³）。实时浓度套用此表，结果标注为“估算”。
_IAQI = [0, 50, 100, 150, 200, 300, 400, 500]
_PM25 = [0, 35, 75, 115, 150, 250, 350, 500]
_PM10 = [0, 50, 150, 250, 350, 420, 500, 600]
AQI_LEVELS = [(50, "优"), (100, "良"), (150, "轻度污染"), (200, "中度污染"), (300, "重度污染"), (10**9, "严重污染")]
AQI_ADVICE = {
    "优": "空气很好，适合户外运动和开窗通风",
    "良": "空气质量可以接受，极少数特别敏感的人应减少长时间户外剧烈运动",
    "轻度污染": "儿童、老人及心脏病、呼吸系统疾病患者应减少长时间、高强度户外运动",
    "中度污染": "建议减少户外运动，外出可佩戴口罩，减少开窗",
    "重度污染": "尽量减少户外活动，关闭门窗，外出佩戴防护口罩",
    "严重污染": "避免户外活动，关闭门窗，开启空气净化器",
}


def iaqi(conc: float | None, breakpoints: list[float]) -> int | None:
    if conc is None or conc < 0:
        return None
    if conc >= breakpoints[-1]:
        return 500
    for i in range(len(breakpoints) - 1):
        lo, hi = breakpoints[i], breakpoints[i + 1]
        if lo <= conc <= hi:
            value = (_IAQI[i + 1] - _IAQI[i]) / (hi - lo) * (conc - lo) + _IAQI[i]
            return int(math.ceil(value - 1e-9))
    return None


def aqi_level(aqi: int | None) -> str | None:
    if aqi is None:
        return None
    return next(name for limit, name in AQI_LEVELS if aqi <= limit)


def cn_aqi(pm25: float | None, pm10: float | None) -> dict[str, Any]:
    """按中国标准估算 AQI：取 PM2.5、PM10 分指数的较大者。"""
    subs = {"PM2.5": iaqi(pm25, _PM25), "PM10": iaqi(pm10, _PM10)}
    valid = {k: v for k, v in subs.items() if v is not None}
    if not valid:
        return {"aqi": None, "level": None, "primary": None}
    primary, aqi = max(valid.items(), key=lambda kv: kv[1])
    return {"aqi": aqi, "level": aqi_level(aqi), "primary": primary if aqi > 50 else None}


def clothing(tmax: float | None, tmin: float | None) -> str:
    if tmax is None or tmin is None:
        return "数据不足"
    avg = (tmax + tmin) / 2
    if avg >= 28:
        text = "短袖、短裤，注意防暑"
    elif avg >= 22:
        text = "短袖或薄长袖"
    elif avg >= 16:
        text = "长袖衬衫或薄外套"
    elif avg >= 10:
        text = "毛衣、夹克或风衣"
    elif avg >= 0:
        text = "厚外套或羽绒服"
    else:
        text = "羽绒服、帽子手套，注意防寒"
    if tmax - tmin >= 10:
        text += "；昼夜温差大，注意增减衣物"
    return text


def umbrella(pop: float | None, code: Any) -> str:
    try:
        rainy = int(code) in RAIN_CODES | SNOW_CODES
    except (TypeError, ValueError):
        rainy = False
    if (pop or 0) >= 60 or (rainy and (pop or 0) >= 40):
        return "建议带伞"
    if (pop or 0) >= 30 or rainy:
        return "可能有雨，可备一把伞"
    return "不用带伞"


def sport(pop: float | None, aqi_lv: str | None, tmax: float | None, tmin: float | None) -> str:
    if (pop or 0) >= 60:
        return "有雨，建议室内运动"
    if aqi_lv and aqi_lv not in ("优", "良"):
        return f"空气{aqi_lv}，建议室内运动"
    if (tmax is not None and tmax >= 35) or (tmin is not None and tmin <= -5):
        return "气温不适宜长时间户外运动"
    return "适宜户外运动"


def uv_text(uv: float | None) -> str:
    if uv is None:
        return "数据不足"
    if uv >= 8:
        return "很强，务必防晒"
    if uv >= 6:
        return "强，注意防晒"
    if uv >= 3:
        return "中等，适当防晒"
    return "弱"


def car_wash(pops_next: list[float | None]) -> str:
    return "不宜洗车（未来两天可能下雨）" if any((p or 0) >= 50 for p in pops_next) else "适宜洗车"
