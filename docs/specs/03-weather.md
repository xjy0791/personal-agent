# 03 天气与空气质量（F3 Weather）

| 项 | 内容 |
|---|---|
| 模块 ID | F3 |
| 版本 | MVP（Open-Meteo）/ V1.0（和风天气全量 + 预警） |
| 依赖 | 00；城市默认值读 02 的 `profile.city` |
| 工时 | MVP 0.5 人天，V1.0 再加 0.5 人天 |

---

## 1. 目标

提供今日及未来 3 天的预报，并能准确回答细节问题，比如“明天下午会下雨吗”“PM2.5 多少，适合跑步吗”。

**成功标准：**
- 返回的数值与数据源一致；
- 细节类问题选对 `detail` 参数的正确率 ≥ 95%；
- V1.0：气象预警发布后 15 分钟内推送。

## 2. 范围

| 版本 | 内容 |
|---|---|
| MVP | Open-Meteo：地理编码、4 天逐日预报、逐小时（48 小时）、空气质量（中国 AQI 估算 + PM2.5 / PM10 / O₃）、天气代码转中文、运动和开窗建议 |
| V1.0 | 和风天气作主源（含中国标准 AQI、生活指数、气象预警），Open-Meteo 作备用；带伞 / 穿衣提醒；预警轮询推送 |
| V2.0 | 按手机定位自动切换城市 |
| 不做 | 15 天长期预报、雷达图 |

## 3. 接口

```python
class WeatherArgs(BaseModel):
    city: str | None = Field(None, description="城市名，缺省用用户常住城市")
    days: int = Field(4, ge=1, le=4, description="含今天在内的天数，今天+未来3天=4")
    detail: Literal["basic", "hourly", "air", "indices", "alert"] = "basic"
    date: str | None = Field(None, description="只看某一天，YYYY-MM-DD；hourly 时用来筛选")

@tool("get_weather",
      "查询天气。basic=逐日预报；hourly=逐小时（问几点下雨、下午温度时用）；air=空气质量/PM2.5/是否适合运动；"
      "indices=穿衣、运动、洗车等生活指数；alert=气象预警。", WeatherArgs)
async def get_weather(uid: str, args: WeatherArgs) -> ToolResult
```

## 4. 统一输出结构（`data`）

```json
{
  "city": "上海", "lat": 31.23, "lon": 121.47,
  "daily": [
    {"date": "2026-11-27", "text": "多云", "tmax": 15, "tmin": 8, "pop": 20,
     "precip_mm": 0.0, "wind": "东北风 3 级", "uv": 3, "sunrise": "06:35", "sunset": "16:52"}
  ],
  "hourly": [{"time": "2026-11-28T14:00", "text": "小雨", "temp": 12, "pop": 70, "precip_mm": 0.6}],
  "air": {"aqi": 62, "level": "良", "standard": "CN-估算", "pm25": 38, "pm10": 55, "o3": 80,
          "advice": "空气质量可接受，敏感人群减少长时间户外剧烈运动"},
  "indices": [{"name": "运动", "level": "较适宜", "text": "..."}],
  "alerts": [{"title": "大风蓝色预警", "level": "蓝色", "text": "...", "start": "...", "end": "..."}]
}
```

按 `detail` 只返回需要的字段，减少 token 消耗。

## 5. 处理逻辑

1. **解析城市：** `args.city` 或 `profile.city`，两者都没有时返回 `ok=False, error="请告诉我城市"`；
2. **地理编码：** Open-Meteo `https://geocoding-api.open-meteo.com/v1/search?name={city}&language=zh&count=5`，优先选 `country_code=CN` 的结果，缓存 30 天；重名时选人口最多的（结果带 `population` 字段）；
3. **逐日 / 逐小时：** `https://api.open-meteo.com/v1/forecast`
   - `daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum,wind_speed_10m_max,wind_direction_10m_dominant,uv_index_max,sunrise,sunset`
   - `hourly=temperature_2m,precipitation_probability,precipitation,weather_code`
   - `timezone=Asia/Shanghai&forecast_days=4`
4. **空气质量：** `https://air-quality-api.open-meteo.com/v1/air-quality?current=pm2_5,pm10,ozone,us_aqi`
   - 用 PM2.5 和 PM10 的浓度，按 HJ 633-2012 分段**估算中国 AQI**，取两者分指数的较大值，`standard` 标为 `"CN-估算"`（V1.0 改用和风天气提供的官方值）。

| PM2.5（μg/m³） | PM10（μg/m³） | 分指数 IAQI | 等级 |
|---|---|---|---|
| 0–35 | 0–50 | 0–50 | 优 |
| 35–75 | 50–150 | 50–100 | 良 |
| 75–115 | 150–250 | 100–150 | 轻度污染 |
| 115–150 | 250–350 | 150–200 | 中度污染 |
| 150–250 | 350–420 | 200–300 | 重度污染 |
| 250–500 | 420–600 | 300–500 | 严重污染 |

   分段内线性插值：`IAQI = (IH-IL)/(BH-BL) × (C-BL) + IL`。
5. **天气代码转中文：** 维护一张 WMO 代码表（0 晴、1–3 多云 / 阴、45/48 雾、51–57 毛毛雨、61–67 雨、71–77 雪、80–82 阵雨、85/86 阵雪、95–99 雷暴），放在 `providers/wmo_codes.py`；
6. **风力：** 风速（km/h）换算成蒲福风级，风向角度换算成 8 方位中文；
7. **建议：** 根据 AQI 等级和降水概率生成固定话术（规则生成，不经过大模型）；
8. **V1.0 和风天气：** 用其逐日 3 天 / 7 天、逐小时 24 小时、空气质量、生活指数、预警接口。**API Host、接口路径和鉴权方式以和风开发者控制台与当前文档为准**（近年有改版），统一封装在 `providers/qweather.py` 里，输出和 MVP 相同的结构。

## 6. 配置项

| 配置 | 默认值 | 说明 |
|---|---|---|
| `WEATHER_PROVIDERS` | `openmeteo`（V1.0：`qweather,openmeteo`） | 优先级顺序 |
| `QWEATHER_KEY` / `QWEATHER_HOST` | 空 | V1.0 |
| `WEATHER_CACHE_TTL` | 1800 | 秒 |
| `ALERT_POLL_MIN` | 15 | V1.0 预警轮询间隔（分钟） |
| `RAIN_REMIND_POP` | 60 | 降水概率 ≥ 该值时在早报里提醒带伞 |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| 找不到城市 | `ok=False`，`error="没有找到城市 X，请换个写法"` |
| 主数据源失败 | 自动切换到下一个数据源；全部失败时使用 6 小时内的缓存，并在 `as_of` 中标明数据时间 |
| 空气质量接口失败 | 其余字段照常返回，`air=null` 并附说明 |

## 8. 验收标准与测试用例

| # | 输入 | 期望 |
|---|---|---|
| 1 | `city=上海, detail=basic` | `daily` 为 4 条，日期从今天开始连续 |
| 2 | `city=None`，画像城市为杭州 | 返回杭州 |
| 3 | `detail=hourly, date=明天` | 只返回明天 0–23 点的数据 |
| 4 | PM2.5=38、PM10=55 | AQI≈53、等级“良”（分段插值单测） |
| 5 | PM2.5=160 | 等级“重度污染”，建议里包含“减少户外活动” |
| 6 | WMO 代码 61 / 95 | 分别转为“小雨”“雷暴” |
| 7 | 用 respx 模拟主源 500 | 自动切换到备用源（V1.0），`source` 字段正确 |
| 8 | 城市“不存在市” | `ok=False` |
| 9 | 评测：“明天下午会下雨吗”“适合跑步吗”“穿什么” | 分别选 `hourly` / `air` / `indices` |

## 9. AI 开发提示词

```text
请阅读 docs/specs/00-conventions.md 和 docs/specs/03-weather.md，实现 MVP：
providers/openmeteo.py（地理编码、预报、空气质量）、providers/wmo_codes.py、
app/tools/weather.py（get_weather 工具、中国 AQI 估算、风级与风向转换、建议话术），
输出严格符合第 4 节结构。先写第 8 节用例 1–6、8 的测试（用 respx 模拟，样例 JSON 放 tests/fixtures/openmeteo/），再实现。
另外写一个 @pytest.mark.live 的测试真实调用一次上海天气。完成后运行 ruff 与 pytest 并汇报。
```

## 10. 完成定义（DoD）

- [ ] 测试通过；live 测试真实返回上海 4 天预报
- [ ] 在命令行问“明天下午上海会下雨吗？PM2.5 多少？”能得到正确回答
- [ ] AQI 计算单测覆盖每个等级的边界
- [ ] （V1.0）和风天气接入，预警推送可用
- [ ] 满足通用 DoD
