"""Open-Meteo 天气数据源（免 Key；非商业免费：每天 1 万次）。地址从 config/sources.yaml 读取，额度名 openmeteo。"""

from __future__ import annotations

from typing import Any

from app.cache import fetch_cached
from app.http import get_json
from app.sources import section

TZ_NAME = "Asia/Shanghai"
CURRENT_FIELDS = "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,wind_direction_10m"
DAILY_FIELDS = (
    "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum,"
    "wind_speed_10m_max,wind_direction_10m_dominant,uv_index_max,sunrise,sunset"
)
HOURLY_FIELDS = "temperature_2m,precipitation_probability,precipitation,weather_code"
AIR_FIELDS = "pm2_5,pm10,ozone,nitrogen_dioxide,us_aqi"
STALE_S = 6 * 3600


def conf() -> dict[str, Any]:
    return section("weather", "openmeteo", default={}) or {}


def _ttl(name: str, default: int) -> int:
    return int((conf().get("cache_s") or {}).get(name, default))


def _pick(results: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not results:
        return None
    cn = [r for r in results if r.get("country_code") == "CN"]
    pool = cn or results
    best = max(pool, key=lambda r: r.get("population") or 0)
    return {
        "name": best.get("name"),
        "admin1": best.get("admin1"),
        "country": best.get("country_code"),
        "lat": round(float(best["latitude"]), 4),
        "lon": round(float(best["longitude"]), 4),
    }


def _name_variants(city: str) -> list[str]:
    city = city.strip()
    out = [city]
    for suffix in ("市", "区", "县", "省"):
        if city.endswith(suffix) and len(city) > len(suffix) + 1:
            out.append(city[: -len(suffix)])
    return out


async def geocode(city: str) -> dict[str, Any] | None:
    """城市名 → 坐标。优先中国境内、人口最多的同名地点；结果（包括“找不到”）缓存 30 天。"""
    c = conf()
    for name in _name_variants(city):

        async def fetch(name: str = name) -> dict[str, Any]:
            data = await get_json(
                c["geocoding"],
                params={"name": name, "count": 10, "language": "zh", "format": "json"},
                quota=c["quota"],
                retries=1,
            )
            return {"found": _pick((data or {}).get("results") or [])}

        value, _ = await fetch_cached(f"openmeteo.geo:{name}", fetch, ttl=_ttl("geocoding", 2_592_000))
        if value.get("found"):
            return value["found"]
    return None


async def forecast(lat: float, lon: float) -> tuple[dict[str, Any], str]:
    """当前实况 + 4 天逐日 + 96 小时逐时（一次请求）。返回 (原始 JSON, 缓存标记)。"""
    c = conf()

    async def fetch() -> dict[str, Any]:
        return await get_json(
            c["forecast"],
            params={
                "latitude": lat,
                "longitude": lon,
                "timezone": TZ_NAME,
                "forecast_days": 4,
                "current": CURRENT_FIELDS,
                "daily": DAILY_FIELDS,
                "hourly": HOURLY_FIELDS,
            },
            quota=c["quota"],
            retries=1,
        )

    return await fetch_cached(f"openmeteo.fc:{lat:.2f},{lon:.2f}", fetch, ttl=_ttl("forecast", 1800), stale_ttl=STALE_S)


async def air_quality(lat: float, lon: float) -> tuple[dict[str, Any], str]:
    c = conf()

    async def fetch() -> dict[str, Any]:
        return await get_json(
            c["air_quality"],
            params={"latitude": lat, "longitude": lon, "timezone": TZ_NAME, "current": AIR_FIELDS},
            quota=c["quota"],
            retries=1,
        )

    return await fetch_cached(f"openmeteo.air:{lat:.2f},{lon:.2f}", fetch, ttl=_ttl("air_quality", 1800), stale_ttl=STALE_S)
