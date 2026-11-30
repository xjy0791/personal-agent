"""03 天气工具：Open-Meteo 解析、默认城市、逐小时、空气质量（中国 AQI 估算）、生活指数、缓存、旧数据兜底、额度。"""

from datetime import date, timedelta

import httpx
import pytest

from app import db, quota
from app.memory import prefs
from app.providers import weather_rules as wr
from app.quota import QuotaRule
from app.tools.registry import call_tool
from app.utils import now_cn
from tests.helpers import install_web, query

GEO = "https://geocoding-api.open-meteo.com/v1/search"
FC = "https://api.open-meteo.com/v1/forecast"
AIR = "https://air-quality-api.open-meteo.com/v1/air-quality"

GEO_HANGZHOU = {"results": [
    {"name": "杭州", "latitude": 30.06517, "longitude": 102.19527, "country_code": "CN", "admin1": "四川", "population": None},
    {"name": "杭州", "latitude": 30.29365, "longitude": 120.16142, "country_code": "CN", "admin1": "浙江", "population": 11936010},
]}
GEO_SHANGHAI = {"results": [{"name": "上海", "latitude": 31.22222, "longitude": 121.45806, "country_code": "CN",
                             "admin1": "上海", "population": 24874500}]}


def forecast_json(today: date) -> dict:
    days = [(today + timedelta(days=i)).isoformat() for i in range(4)]
    hours = [f"{d}T{h:02d}:00" for d in days for h in range(24)]
    rain = [80 if (i // 24 == 1 and 14 <= i % 24 <= 16) else 5 for i in range(96)]
    return {
        "current": {"time": f"{days[0]}T09:00", "temperature_2m": 12.3, "apparent_temperature": 10.14,
                    "relative_humidity_2m": 70, "weather_code": 2, "wind_speed_10m": 15.0, "wind_direction_10m": 45},
        "daily": {
            "time": days,
            "weather_code": [2, 61, 95, 0],
            "temperature_2m_max": [15.1, 13.9, 20.5, 21.9],
            "temperature_2m_min": [8.0, 9.2, 12.0, 10.0],
            "precipitation_probability_max": [10, 70, 80, 5],
            "precipitation_sum": [0.0, 3.2, 10.5, 0.0],
            "wind_speed_10m_max": [15.0, 25.0, 40.0, 8.0],
            "wind_direction_10m_dominant": [45, 90, 180, 0],
            "uv_index_max": [3.1, 1.2, 2.0, 6.5],
            "sunrise": [f"{d}T06:35" for d in days],
            "sunset": [f"{d}T16:52" for d in days],
        },
        "hourly": {
            "time": hours,
            "temperature_2m": [10 + (i % 24) / 4 for i in range(96)],
            "precipitation_probability": rain,
            "precipitation": [0.8 if p == 80 else 0.0 for p in rain],
            "weather_code": [61 if p == 80 else 2 for p in rain],
        },
    }


def air_json(pm25=38.0, pm10=55.0) -> dict:
    return {"current": {"time": f"{now_cn().date().isoformat()}T09:00", "pm2_5": pm25, "pm10": pm10, "ozone": 40.0,
                        "nitrogen_dioxide": 20.0, "us_aqi": 107}}


@pytest.fixture
def web(monkeypatch):
    w = install_web(monkeypatch)
    w.add(GEO, json=GEO_SHANGHAI)
    w.add(FC, json=forecast_json(now_cn().date()))
    w.add(AIR, json=air_json())
    return w


async def weather(**args):
    return await call_tool("me", "get_weather", args)


# ---------------------------------------------------------------- 规则（纯函数）
def test_iaqi_breakpoints():
    assert wr.iaqi(0, wr._PM25) == 0
    assert wr.iaqi(35, wr._PM25) == 50
    assert wr.iaqi(75, wr._PM25) == 100
    assert wr.iaqi(38, wr._PM25) == 54  # (100-50)/(75-35)*(38-35)+50 = 53.75，向上取整
    assert wr.iaqi(600, wr._PM10) == 500
    assert wr.iaqi(None, wr._PM25) is None


def test_cn_aqi_levels():
    assert wr.cn_aqi(38, 55) == {"aqi": 54, "level": "良", "primary": "PM2.5"}
    assert wr.cn_aqi(20, 30)["level"] == "优"
    assert wr.cn_aqi(20, 30)["primary"] is None
    assert wr.cn_aqi(82, 107.6)["aqi"] == 109  # 2026-11-28 01:00 上海实测浓度
    assert wr.cn_aqi(160, 100)["level"] == "重度污染"
    assert wr.cn_aqi(None, None)["aqi"] is None


def test_wmo_and_wind():
    assert wr.wmo_text(61) == "小雨"
    assert wr.wmo_text(95) == "雷阵雨"
    assert wr.wmo_text(None) == "未知"
    assert wr.beaufort(0.5) == 0 and wr.beaufort(15) == 3 and wr.beaufort(120) == 12
    assert wr.wind_text(15, 45) == "东北风 3 级"
    assert wr.wind_text(25, 180) == "南风 4 级"


def test_life_index_rules():
    assert wr.clothing(15.1, 8.0).startswith("毛衣")
    assert "温差大" in wr.clothing(25, 10)
    assert wr.umbrella(70, 61) == "建议带伞"
    assert wr.umbrella(10, 2) == "不用带伞"
    assert wr.sport(10, "良", 15, 8) == "适宜户外运动"
    assert wr.sport(10, "轻度污染", 15, 8).startswith("空气轻度污染")
    assert wr.uv_text(8.5).startswith("很强")
    assert wr.car_wash([10, 70]).startswith("不宜")


# ---------------------------------------------------------------- 工具
async def test_basic_forecast(web):
    r = await weather(city="上海")
    assert r.ok, r.error
    d = r.data
    assert d["matched"] == "上海上海" and d["lat"] == 31.2222
    assert len(d["daily"]) == 4
    first = d["daily"][0]
    assert first["date"] == now_cn().date().isoformat()
    assert first["text"] == "多云" and first["tmax"] == 15.1 and first["tmin"] == 8.0 and first["pop"] == 10
    assert first["wind"] == "东北风 3 级" and first["sunrise"] == "06:35"
    assert "_code" not in first
    assert d["now"]["temp"] == 12.3 and d["now"]["feels_like"] == 10.1
    assert r.source == "open-meteo" and r.as_of.endswith("+08:00")
    q = query(web.calls[-1])
    assert q["forecast_days"] == "4" and q["timezone"] == "Asia/Shanghai"


async def test_days_and_date(web):
    assert len((await weather(city="上海", days=2)).data["daily"]) == 2
    r = await weather(city="上海", date="明天")
    assert [x["text"] for x in r.data["daily"]] == ["小雨"]
    r = await weather(city="上海", date=(now_cn().date() + timedelta(days=5)).isoformat())
    assert not r.ok and "4 天" in r.error
    r = await weather(city="上海", date="下个月")
    assert not r.ok


async def test_default_city_from_preferences(web):
    web.add(GEO, json=GEO_HANGZHOU)
    await prefs.set_pref("me", "city", "杭州")
    r = await weather()
    assert r.ok and r.data["city"] == "杭州"
    assert r.data["matched"] == "浙江杭州"  # 同名时取人口最多的


async def test_missing_city():
    r = await weather()
    assert not r.ok and "城市" in r.error


async def test_unknown_city(web):
    web.add(GEO, json={"results": []})
    r = await weather(city="不存在市")
    assert not r.ok and "没有找到" in r.error


async def test_city_suffix_retry(web):
    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.params["name"]
        return httpx.Response(200, json=GEO_HANGZHOU if name == "杭州" else {})

    web.add(GEO, handler=handler)
    r = await weather(city="杭州市")
    assert r.ok and r.data["matched"] == "浙江杭州"
    assert web.count(GEO) == 2


async def test_hourly_for_tomorrow(web):
    r = await weather(city="上海", detail="hourly", date="明天")
    assert r.ok
    assert len(r.data["hourly"]) == 24
    assert r.data["summary"]["rain_hours"] == ["14:00", "15:00", "16:00"]
    assert r.data["summary"]["max_pop"] == 80
    assert r.data["hourly"][14]["text"] == "小雨"


async def test_hourly_next_24h(web):
    r = await weather(city="上海", detail="hourly")
    hours = r.data["hourly"]
    assert 1 <= len(hours) <= 24
    assert hours[0]["time"].endswith(f"{now_cn().hour:02d}:00")
    assert r.data["range"] == "未来 24 小时"


async def test_air_quality(web):
    r = await weather(city="上海", detail="air")
    air = r.data["air"]
    assert air["aqi_cn"] == 54 and air["level"] == "良" and air["aqi_us"] == 107
    assert air["suitable_for_running"] is True
    assert "daily" not in r.data
    assert web.count(FC) == 0  # 只查空气质量时不请求预报


async def test_air_quality_polluted(web):
    web.add(AIR, json=air_json(pm25=160, pm10=100))
    air = (await weather(city="上海", detail="air")).data["air"]
    assert air["level"] == "重度污染" and air["suitable_for_running"] is False
    assert "减少户外活动" in air["advice"]


async def test_indices_today_and_tomorrow(web):
    r = await weather(city="上海", detail="indices")
    idx = r.data["indices"]
    assert idx["穿衣"].startswith("毛衣")
    assert idx["带伞"] == "不用带伞"
    assert idx["运动"] == "适宜户外运动"
    assert idx["紫外线"].startswith("中等")
    assert idx["洗车"].startswith("不宜")  # 明天降水概率 70%
    assert r.data["air"]["level"] == "良"
    r = await weather(city="上海", detail="indices", date="明天")
    assert r.data["indices"]["带伞"] == "建议带伞"
    assert r.data["indices"]["运动"] == "有雨，建议室内运动"
    assert "air" not in r.data  # 实时空气质量不用于明天


async def test_alert_not_supported(web):
    r = await weather(city="上海", detail="alert")
    assert not r.ok and "预警" in r.error


async def test_cache_avoids_repeat_requests(web):
    await weather(city="上海")
    await weather(city="上海", detail="hourly")
    await weather(city="上海", detail="indices")
    assert web.count(GEO) == 1
    assert web.count(FC) == 1
    assert web.count(AIR) == 1


async def test_stale_fallback_when_source_down(web):
    assert (await weather(city="上海")).ok
    await db.get_db().execute(
        "UPDATE kv_cache SET expires_at = '2000-01-01T00:00:00+00:00' WHERE key LIKE 'openmeteo.fc:%'")
    web.add(FC, fail=True)
    r = await weather(city="上海")
    assert r.ok and "缓存" in r.data["note"] and "缓存" in r.source


async def test_source_down_without_cache(web):
    web.add(FC, status=503)
    r = await weather(city="上海")
    assert not r.ok and "不可用" in r.error


async def test_quota_exhausted(web, monkeypatch):
    monkeypatch.setattr(quota, "load_rules", lambda: {"openmeteo": QuotaRule(per_day=1)})
    r = await weather(city="上海")  # 地理编码用掉唯一 1 次，预报被拦截
    assert not r.ok and "上限" in r.error
    assert web.count(FC) == 0
