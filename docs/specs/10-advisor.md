# 10 股票、债券、基金操作建议（F5 Advisor）

| 项 | 内容 |
|---|---|
| 模块 ID | F5 |
| 版本 | V1.0（MVP 不纳入） |
| 依赖 | 02（风险偏好、持仓记忆）、04（行情适配器）、07（推送） |
| 工时 | 2.5 人天 |

> ⚠️ **边界：** 本模块只供个人自用参考，不对外提供；不接入券商、不自动下单；所有建议都附风险提示。

---

## 1. 目标

基于自选标的、持仓成本和风险偏好，每个交易日给出**有依据、可追溯、带风险提示**的操作建议。

**成功标准：**
- 建议中的每个数字都能追溯到计算结果（自动校验通过率 100%）；
- 100% 附风险提示，不出现“保证收益”“稳赚”之类的表述；
- 每条规则在近 3 年数据上完成回测，并有报告；
- 每天 15:30 开始扫描，16:00 前推送完毕。

## 2. 范围

| 版本 | 内容 |
|---|---|
| V1.0 | 自选与持仓管理；A 股个股、ETF、开放式基金、国债收益率数据；技术指标与估值分位；规则引擎；大模型按固定格式解释；校验器；每日扫描推送；`analyze_holding` 工具；回测脚本 |
| V2.0 | 回测面板、组合再平衡、定投策略对比、宏观因子 |
| 不做 | 自动交易、分钟级信号、杠杆和衍生品建议、荐股给他人 |

## 3. 接口

```python
class AnalyzeArgs(BaseModel):
    target: str | None = Field(None, description="代码或名称，如 600036 / 招商银行 / 沪深300ETF；缺省分析全部持仓")
    horizon: Literal["短线", "中线", "长线"] = "中线"

@tool("analyze_holding",
      "分析自选或持仓标的，给出观点、依据、风险、建议仓位区间和触发条件（仅供参考）。用户询问某只股票/基金/债券怎么操作时调用。", AnalyzeArgs)
async def analyze_holding(uid: str, args: AnalyzeArgs) -> ToolResult

class HoldingArgs(BaseModel):
    action: Literal["add", "update", "remove", "list"]
    code: str | None = None
    name: str | None = None
    asset_type: Literal["stock", "etf", "fund", "bond"] | None = None
    shares: float | None = None
    cost: float | None = None
@tool("manage_holdings", "记录或修改持仓（代码、数量、成本）。用户告诉你买入、卖出或持仓情况时调用。", HoldingArgs)

async def daily_scan(uid: str) -> list[Advice]      # 调度器在交易日 15:30 调用
```

## 4. 数据模型

```sql
CREATE TABLE watchlist (user_id TEXT, code TEXT, name TEXT, asset_type TEXT, added_at TEXT, PRIMARY KEY(user_id, code));
CREATE TABLE holdings (
  user_id TEXT, code TEXT, name TEXT, asset_type TEXT,
  shares REAL, cost REAL, stop_loss_pct REAL, take_profit_pct REAL, max_weight_pct REAL,
  updated_at TEXT, PRIMARY KEY(user_id, code)
);
CREATE TABLE advices (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, date TEXT, code TEXT,
  signals_json TEXT,      -- 规则引擎的原始计算结果
  advice_json TEXT,       -- 最终结构化建议
  validated INTEGER,      -- 数值校验是否通过
  created_at TEXT
);
```

### 4.1 规则配置 `config/advisor_rules.yaml`

```yaml
rules:
  - id: trend_ma
    desc: MA20 与 MA60 的位置关系判断中期趋势
    applies: [stock, etf, fund]
    signal: "bull if ma20 > ma60 else bear"
  - id: break_ma60
    desc: 收盘价跌破 MA60 超过 3%
    applies: [stock, etf]
    trigger: "close < ma60 * 0.97"
    action: 减仓观察
  - id: rsi_extreme
    desc: RSI14 超买或超卖
    applies: [stock, etf]
    trigger: "rsi14 > 75 or rsi14 < 25"
  - id: stop_loss
    desc: 相对成本亏损超过个人止损线
    applies: [stock, etf, fund]
    trigger: "pnl_pct <= -stop_loss_pct"
    action: 执行止损评估
  - id: valuation
    desc: PE 处于近 5 年分位
    applies: [stock, etf]
    signal: "低估 if pe_pct < 20; 高估 if pe_pct > 80"
risk_profiles:
  保守: {max_single_weight: 10, stop_loss_pct: 8}
  稳健: {max_single_weight: 20, stop_loss_pct: 12}
  积极: {max_single_weight: 30, stop_loss_pct: 18}
```

规则表达式只允许使用白名单变量和运算符，用 `simpleeval` 之类的安全求值库，**禁止用 `eval`**。

### 4.2 建议输出结构（`advice_json`）

```json
{
  "code": "600036", "name": "招商银行", "date": "2026-11-27",
  "view": "中性",                         // 偏多 / 中性 / 偏空
  "basis": [
    {"fact": "收盘 32.10，较 MA60 高 2.1%", "ref": "vs_ma60"},
    {"fact": "RSI14 = 58.3，处于中性区间", "ref": "rsi14"},
    {"fact": "持仓浮盈 0.3%，距止损线 12.3 个百分点", "ref": "pnl_pct"}
  ],
  "risks": ["银行板块受利率政策影响较大", "..."],
  "position_range": "维持 10%–15%",
  "triggers": ["跌破 30.50（MA60 31.44 下方 3%）时减仓一半", "放量突破 34 后可加仓至 20%"],
  "triggered_rules": ["trend_ma"],
  "disclaimer": "以上为基于公开数据与预设规则的自动分析，仅供个人参考，不构成投资建议。市场有风险，决策需谨慎。"
}
```

## 5. 处理逻辑

1. **取数**（复用 04 号模块的适配器机制；akshare 接口名以官方文档为准）：
   - 股票和 ETF 日线：`stock_zh_a_hist` / `fund_etf_hist_em`（前复权，近 3 年）；
   - 开放式基金净值：`fund_open_fund_info_em`；
   - 国债收益率：`bond_zh_us_rate`；
   - 估值：个股 PE / PB 历史数据，接口按 akshare 文档选择；
2. **计算指标**（`app/advisor/indicators.py`，纯 pandas，全部写单测）：
   - MA5 / 20 / 60、MACD(12,26,9)、RSI14、布林带(20,2)；
   - 近 1 年最大回撤、年化波动率、PE / PB 近 5 年分位；
   - 持仓盈亏 `pnl_pct`、仓位占比 `weight_pct`；
3. **规则引擎：** 逐条评估规则，得到 `signals`（各变量的数值）和 `triggered_rules`；
4. **大模型解释**（strong 档模型）：输入只有 `signals` + `triggered_rules` + 风险偏好 + 持仓约束 + 最近 3 条相关新闻标题；按 4.2 节结构输出 JSON；提示词规定 `basis` 里的每个数字必须来自 `signals`；
5. **校验器（必做）：**
   - 从 `basis` 和 `triggers` 中提取所有数字，和 `signals`（以及由它们简单推导出的价位，如 `ma60*0.97`）比对，误差不超过 0.5%；
   - 出现禁用词（保证、稳赚、必涨、翻倍、内幕）则不通过；
   - `position_range` 的上限不能超过风险档位的 `max_single_weight`；
   - 不通过时重新生成 1 次；仍不通过就只输出规则引擎的原始结果（不带模型解释），并标注“自动解释未通过校验”；
6. **`disclaimer` 由代码强制写入**，不依赖模型；
7. **每日扫描：** 交易日 15:30 对全部持仓和自选运行分析；有规则触发或观点变化的标的汇总成一条推送（`kind=advice`），其余只入库；
8. **回测**（`scripts/backtest_rules.py`）：用 vectorbt 或 backtrader，对每条带 `action` 的规则在近 3 年数据上回测，输出胜率、年化收益、最大回撤、交易次数到 `data/reports/backtest_YYYYMMDD.md`；没有回测报告的规则不能启用（配置里设 `enabled: false`）。

## 6. 配置项

| 配置 | 默认值 |
|---|---|
| `ADVISOR_SCAN_CRON` | `30 15 * * mon-fri`（触发后再用交易日历判断） |
| `ADVISOR_MODEL_TIER` | `strong` |
| `ADVISOR_HISTORY_YEARS` | 3 |
| `ADVISOR_FORBIDDEN_WORDS` | 保证,稳赚,必涨,翻倍,内幕,无风险 |

## 7. 异常与降级

| 情况 | 处理 |
|---|---|
| 数据不足（新股、新基金） | 跳过需要长周期的指标，在 `risks` 中注明“历史数据不足” |
| 数据源失败 | 当天不出建议，推送“今日数据获取失败” |
| 大模型失败或校验失败 | 只输出规则结果（见 5.5） |
| 非交易日 | 不扫描 |

## 8. 验收标准与测试用例

| # | Given | When | Then |
|---|---|---|---|
| 1 | 构造一个 120 天的价格序列 | 计算 MA / RSI / MACD | 与手工或 pandas-ta 计算结果一致（单测） |
| 2 | 收盘价 = MA60 × 0.96 | 规则评估 | 触发 `break_ma60` |
| 3 | 成本 10，现价 8.7，稳健档 | 规则评估 | 触发 `stop_loss`（-13% ≤ -12%） |
| 4 | 假 LLM 在 `basis` 中写了一个不存在的数字 | 校验 | 不通过 → 重新生成 → 仍不通过时降级输出规则结果 |
| 5 | 假 LLM 输出含“稳赚” | 校验 | 不通过 |
| 6 | 稳健档，模型给出“仓位 25%–30%” | 校验 | 不通过（上限 20%） |
| 7 | 任何建议 | 输出 | `disclaimer` 字段存在且内容固定 |
| 8 | 冻结时间在周六 15:30 | `daily_scan` | 不执行 |
| 9 | 对话“我买了 1000 股招商银行，成本 32” | — | 调用 `manage_holdings`，持仓写入 |
| 10 | 运行回测脚本 | — | 生成报告，包含每条规则的胜率和最大回撤 |

## 9. AI 开发提示词

```text
请阅读 docs/specs/00-conventions.md、04-finance.md 和 10-advisor.md，实现 F5：
app/advisor/indicators.py（纯函数 + 单测）、rules.py（YAML 规则 + 安全表达式求值，禁止 eval）、explain.py（大模型解释，输出第 4.2 节 JSON）、
validator.py（数字溯源、禁用词、仓位上限）、scan.py（daily_scan），工具 analyze_holding、manage_holdings，以及 scripts/backtest_rules.py。
disclaimer 必须由代码写入。先写第 8 节用例 1–9 的测试，再实现。校验器是重点，请为它写充分的边界测试。完成后运行 ruff 与 pytest 并汇报。
```

## 10. 完成定义（DoD）

- [ ] 用例 1–10 通过
- [ ] 对 3 个真实持仓运行 `analyze_holding`，输出结构完整，校验通过
- [ ] 回测报告已生成，并由本人审阅过；未经回测的规则保持禁用
- [ ] 连续 5 个交易日 16:00 前收到建议推送
- [ ] 满足通用 DoD
