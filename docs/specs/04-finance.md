# 04 金融数据（F2 Finance）

| 项 | 内容 |
|---|---|
| 模块 ID | F2 |
| 版本 | MVP（7 个固定品种）/ V1.0（自选 + 异动推送 + 走势） |
| 依赖 | 00；自选列表读 02 的 `profile.finance_watchlist` |
| 工时 | MVP 0.8 人天 |

---

## 1. 目标

提供自选品种的行情快照（最新价或收盘价、涨跌幅、5 日走势、数据日期），**数值与权威数据源 100% 一致**。V1.0 起，大幅波动时主动推送。

**成功标准：**
- 与数据源自动比对一致率 100%；
- 单次查询 < 5 秒；
- 主源失败时 10 秒内切换到备用源；
- 非交易日明确标注“休市”。

## 2. 范围

| 版本 | 内容 |
|---|---|
| MVP | 上证指数、深证成指、创业板指、上海金 Au99.99、COMEX 黄金、WTI 原油、布伦特原油、比特币，共 8 个可选品种（默认早报展示 7 个）；`get_quotes`、`get_history` 工具；品种注册表；交易日判断 |
| V1.0 | 自选增删（通过 02 的 `update_preferences`）；异动推送（±阈值）；迷你走势数据；沪深 300、以太坊、美元兑人民币 |
| V2.0 | 宏观日历、板块和资金流向 |
| 不做 | 实时逐笔数据、Level-2 行情、下单 |

## 3. 接口

```python
class QuotesArgs(BaseModel):
    names: list[str] | None = Field(None, description="品种名或别名，缺省用自选列表")

@tool("get_quotes", "查询指数、黄金、原油、加密货币等最新行情（价格、涨跌幅、数据日期）。", QuotesArgs)
async def get_quotes(uid: str, args: QuotesArgs) -> ToolResult

class HistoryArgs(BaseModel):
    name: str
    days: int = Field(30, ge=5, le=365)

@tool("get_history", "查询某个品种最近 N 天的日线收盘价，用于看走势、算区间涨跌。", HistoryArgs)
async def get_history(uid: str, args: HistoryArgs) -> ToolResult

async def check_moves(uid: str) -> list[dict]      # V1.0：调度器调用，返回超过阈值的品种
```

## 4. 数据模型

### 4.1 品种注册表 `config/symbols.yaml`

```yaml
- id: sh000001
  name: 上证指数
  aliases: [上证, 沪指, 大盘]
  market: CN_A            # 决定交易日历与收盘时间
  unit: 点
  providers:
    - {p: akshare, fn: stock_zh_index_daily, symbol: sh000001}
    - {p: yfinance, symbol: 000001.SS}
- id: sz399001
  name: 深证成指
  aliases: [深成指, 深指]
  market: CN_A
  unit: 点
  providers:
    - {p: akshare, fn: stock_zh_index_daily, symbol: sz399001}
    - {p: yfinance, symbol: 399001.SZ}
- id: sz399006
  name: 创业板指
  aliases: [创业板]
  market: CN_A
  unit: 点
  providers:
    - {p: akshare, fn: stock_zh_index_daily, symbol: sz399006}
    - {p: yfinance, symbol: 399006.SZ}
- id: sge_au9999
  name: 上海金Au99.99
  aliases: [国内金价, 上海金]
  market: CN_SGE
  unit: 元/克
  providers:
    - {p: akshare, fn: spot_hist_sge, symbol: Au99.99}
- id: comex_gc
  name: COMEX黄金
  aliases: [黄金, 国际金价, 纽约金]
  market: GLOBAL
  unit: 美元/盎司
  providers:
    - {p: yfinance, symbol: GC=F}
- id: wti
  name: WTI原油
  aliases: [原油, 美油]
  market: GLOBAL
  unit: 美元/桶
  providers:
    - {p: yfinance, symbol: CL=F}
- id: brent
  name: 布伦特原油
  aliases: [布油]
  market: GLOBAL
  unit: 美元/桶
  providers:
    - {p: yfinance, symbol: BZ=F}
- id: btc
  name: 比特币
  aliases: [BTC, 大饼]
  market: CRYPTO
  unit: 美元
  providers:
    - {p: coingecko, symbol: bitcoin}
    - {p: binance, symbol: BTCUSDT}
```

> akshare 的函数名和参数经常更新，开发时以 https://akshare.akfamily.xyz 当前文档为准；只需要改 YAML 和适配器，不用改业务代码。

### 4.2 统一输出

```json
{"quotes": [
  {"id": "sh000001", "name": "上证指数", "price": 3350.12, "prev_close": 3331.20,
   "change": 18.92, "pct": 0.57, "date": "2026-11-27", "status": "收盘",
   "unit": "点", "spark5": [3301.2, 3315.8, 3320.1, 3331.2, 3350.12], "source": "akshare"}
], "failed": []}
```

`status` 的取值：`交易中` / `收盘` / `休市`（休市时 `date` 是最近一个交易日）/ `延迟`（使用了缓存）。

## 5. 处理逻辑

1. **解析品种：** 先按名称和别名精确匹配，再做模糊匹配；匹配不到的放进 `failed`；
2. **并发获取：** 对每个品种按 `providers` 顺序尝试（`with_fallback`）；akshare 和 yfinance 都是同步库，用 `asyncio.to_thread` 包一层；
3. **计算：**
   - `change = price - prev_close`；
   - `pct = change / prev_close × 100`，保留 2 位小数；
   - `spark5` 取最近 5 个收盘价；
   - **所有数值都由代码计算，不经过大模型**；
4. **交易日：** A 股用 akshare `tool_trade_date_hist_sina` 获取交易日历（每月缓存一次）；
   - 交易日 9:30–15:00 → `交易中`；15:00 之后 → `收盘`；非交易日 → `休市`；
   - 国际期货和加密货币统一标注为数据源返回的最新时间；
5. **加密货币：**
   - CoinGecko `GET https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd,cny&include_24hr_change=true`；
   - 备用：币安 `GET https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT`；
   - 加密货币的 `pct` 使用 24 小时涨跌幅，并在输出中注明；
6. **缓存：** 交易时段 300 秒，其他时间 3600 秒；
7. **V1.0 异动：** 交易日 15:10（A 股）和 08:30（外盘）调用 `check_moves`，`|pct| ≥ profile.move_alert_pct`（默认 3）时推送；同一品种同一天只推一次。

### 数值校验脚本 `scripts/verify_numbers.py`

每天收盘后运行：从备用源（或原始接口）重新取一次数据，和 `briefings` 里早报的数值逐项比对，差异超过 0.01% 就告警。

## 6. 配置项

| 配置 | 默认值 |
|---|---|
| `FINANCE_DEFAULT_WATCHLIST` | 上证指数,深证成指,创业板指,COMEX黄金,WTI原油,布伦特原油,比特币 |
| `MOVE_ALERT_PCT` | 3.0（画像里的值优先） |
| `TUSHARE_TOKEN` | 空（作 A 股备用源，可选） |
| `YF_PROXY` | 空（国内访问 yfinance 不稳定时可配置代理） |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| 某个品种所有数据源都失败 | 放进 `failed`，附原因；其余品种正常返回 |
| yfinance 在国内超时 | 缩短超时到 6 秒并切换备用源；使用 24 小时内的缓存，`status=延迟` |
| 返回空数据（如节假日） | 往前找最近一个交易日 |
| 品种名无法识别 | `failed` 中附“可选品种列表” |

## 8. 验收标准与测试用例

| # | 输入 | 期望 |
|---|---|---|
| 1 | `names=None` | 返回默认 7 个品种，字段齐全 |
| 2 | `names=["沪指","大饼"]` | 别名解析为上证指数和比特币 |
| 3 | 模拟 prev_close=100、price=103 | `change=3.00, pct=3.00` |
| 4 | 冻结时间在周六 | A 股品种 `status=休市`，`date` 为周五 |
| 5 | 模拟 akshare 抛异常 | 上证指数改用 yfinance，`source=yfinance` |
| 6 | 所有数据源都失败 | 该品种进入 `failed`，工具仍然 `ok=True` |
| 7 | `get_history(name=上证, days=30)` | 返回约 30 个交易日的收盘价，日期递增 |
| 8 | V1.0：`move_alert_pct=3`，比特币 -4.2% | `check_moves` 返回比特币；同一天第二次调用不重复返回 |
| 9 | live：真实拉取 7 个品种 | 全部成功，或失败项有明确原因 |

## 9. AI 开发提示词

```text
请阅读 docs/specs/00-conventions.md 和 docs/specs/04-finance.md，实现 F2 MVP：
config/symbols.yaml、providers/akshare_p.py、providers/yf_p.py、providers/crypto_p.py（CoinGecko + 币安）、
app/tools/finance.py（get_quotes、get_history、别名解析、涨跌计算、交易日判断、缓存）。
数值一律由代码计算，不要让大模型生成数字。akshare 函数名先用规格中的写法，跑 live 测试确认；如有变化，只改 YAML 和适配器。
先写第 8 节用例 1–7 的测试（mock 数据源），再实现，最后跑一次 live 测试并汇报结果。
```

## 10. 完成定义（DoD）

- [ ] 测试通过；live 测试 7 个品种全部取到数据
- [ ] `verify_numbers.py` 可以运行，并输出比对结果
- [ ] 命令行问“上证和黄金今天怎么样”时，回答的数值和接口一致，并标明了日期
- [ ] 满足通用 DoD
