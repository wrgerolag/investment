# 全市场资本驱动回测设计（v1）

> 状态：设计稿，2026-11-25，**尚未实现**。
> 目标：给定初始资金，程序在**全部 A 股 + 全部场内 ETF** 上自己决定「买不买、买几只、买哪些、各买多少、什么时候卖」，逐日重放历史，输出可复现的净值、成交、持仓与报告。
> 本文回答两件事：这套功能**能干什么、有什么用**（§1），以及**怎么实现**（§2–§15）。

---

## 1 它能干什么、有什么用

### 1.1 它回答的问题

1. **「如果 2015 年 1 月给我 100 万，按这套规则跑十年，今天多少钱？」** —— 带停牌、涨跌停、T+1、手续费、滑点、容量约束，不是纸面收益。
2. **「不写死池子，程序自己会选多少只？」** —— 持仓数、单只权重、现金比例都由**风险预算**和信号强弱决定：市场不好时它可以一只不买（全现金），信号拥挤时自动少买。
3. **「换一个策略族/参数会怎样？」** —— 同一资金、同一宇宙、同一执行假设下对比，避免「A 策略用 5 只、B 策略用 50 只」这种不可比的比较。
4. **「资金变大还成立吗？」** —— 容量模型按 ADV 百分比限仓，可以直接跑 100 万 / 1,000 万 / 1 亿三档看收益衰减。
5. **「成本吃掉多少？」** —— 毛收益（不含费用）与净收益并列，换手率、双边费用、滑点分项列示。
6. **「这个结果是运气还是规律？」** —— walk-forward + holdout 纪律 + 多重检验（DSR）登记，报告里明确写「样本内 / 样本外」。

### 1.2 它不能干什么（写在最前面，防止误用）

- **不预测未来**：它是重放器，不是先知；所有结论只在「历史 + 给定规则」内成立。
- **不做日内**：只有日线，盘中止损、集合竞价、盘中涨停打开都模拟不了。
- **不覆盖场外基金**：P5 已删净值表，只有场内 ETF。
- **默认不完美**：退市股行情目前只回补了 30/244 只（§4 P0），ST 历史、更名历史缺失；报告会显式标注这两条偏差。

### 1.3 与现有两个回测的关系

| 现在有什么 | 回答什么 | 本功能多了什么 |
|---|---|---|
| `afc backtest <code>`（`app/analysis/backtest.py`） | 单只标的、单策略、看曲线 | 不需要人工给池子，自动横截面排序 |
| `afc sim run --backtest`（`app/sim/runner.py`） | 6 个生产账户、池子写在配置里 | 池子 = 全市场，每天重新排；按资金算手数；容量/流动性约束 |

所以本功能**不是再造一个回测**，而是补上「全市场横截面 + 资本驱动 + 容量约束」这三块，并复用现有的执行与记账语义。

---

## 2 现状盘点：能复用的与缺的

**已具备（已验证、可直接依赖）**

- 价格单点：`prices.load_bars()` —— 不复权价 + 阶梯因子现算前复权（方案 A，`docs/design/data-package-import.md` §7.3），含缺口回退与 `attrs` 标注。
- 执行语义：`app/sim/engine.SimEngine` 已实现 T+1、涨跌停拒单、停牌顺延、`broker.compute_fees` 费用（含最低佣金/印花税/过户费）、滑点、幂等键 `(account_id, trade_date)`。
- 组合工具：`app/analysis/portfolio.py`（持仓/权重/漂移）、`app/analysis/gates.py`（计划闸门、只减仓、freshness）、`app/sim/metrics.py`（`compute_metrics` / `compare_accounts`，含年化、夏普、胜率、换手）。
- 样本外纪律：`app/analysis/holdout.py` + `app/analysis/trials.py`（`data/trials.jsonl` 登记、参数族规模、DSR）。
- 池构建：`app/sim/pool.py.build_pool()`（universe 表 + 流动性 + 类别上限），但目前池子规模是「几十只」量级。
- 数据：`daily_bars` 不复权 16,512,456 行（股票 2000-04-03 起，ETF 2005-02-23 起）、`trade_calendar` 2000-01-01～2027-12-31（6,750 个交易日）、`adj_factor_step` 65,173 行阶梯（5,599 个组合）。

**缺口（本设计要补）**

1. 池子 = 全市场（5,226 只在市股票 + 244 只退市 + 1,694 只 ETF），且**每日 as-of**（当天不能知道明天的退市/上市）。
2. 横截面信号与排序（现在策略是「池内 top_n」，池子本身就是人工给的）。
3. 资本驱动的手数与权重（现在权重由策略给定，未闭环到「现金够不够、最小 100 股」）。
4. 容量与流动性（单日成交 ≤ ADV 比例、单只权重 ≤ 流动性比例）。
5. 退市股行情（幸存者偏差）、价格限制规则表、公司行动巡检。

---

## 3 设计原则

1. **单一价格来源**：一律走 `prices.load_bars()`，禁止在回测里另写复权 SQL（否则又会出现 037 那种口径分裂）。
2. **Point-in-time**：每天只用「当天可知」的信息——上市日、退市日、当日及之前的行情；`instruments` 的当前快照只能用于「谁能被交易」，不能用于「当时它是什么状态」。
3. **逐笔可解释**：每一笔成交都能回答「为什么买、为什么卖、为什么是这个价、为什么是这个数量」，写入 `bt_trade.reason` 与 `bt_decision`。
4. **幂等可续跑**：`(run_id, trade_date)` 唯一；中断后重跑同一天得到同一结果；同参数同数据 + 同代码版本 → 结果逐位相同。
5. **执行假设保守**：默认 D 收盘出信号、D+1 开盘成交；涨跌停/停牌按「不能成交」处理，宁可低估收益。
6. **先复用、再替换**：第一阶段复用 `SimEngine` 的执行语义做通链路（M1），第二阶段再换向量化引擎（M2），两套引擎在共同子集上必须逐日对账。

---

## 4 数据前置（P0–P3）

| 编号 | 事项 | 现状 | 做法 | 工时 |
|---|---|---|---|---|
| P0 | **退市股行情** | `instruments` 退市股票 244 只，但只有 30 只有不复权日线 | 用 baostock `query_history_k_data_plus`（adjustflag=3）回补其余 214 只到 `daily_bars(adjust='none', src='baostock')`，并与 `instrument_delistings` 对账 | 0.5 天 |
| P1 | **价格限制规则表** | 代码里只有固定阈值（涨跌停判断在 `broker.OrderGuard`） | 新表 `price_limit_rules(board, from_date, to_date, pct)`：主板 10%（1996-12-16 起）、创业板/科创板 20%（2020-08-24 起；此前创业板 10%）、ST 5%、北交所 30%、ETF 10%；回测启动时加载成区间表 | 0.5 天 |
| P2 | **ST / 更名历史** | 无历史，只有当前 `name` | 短期：`--exclude-st` 用「当前名字含 ST」做**保守**排除（有前视偏差，报告标注）；长期：接交易所名录 | 见待办 |
| P3 | **公司行动巡检** | 2020 年以来 `|日收益|>20%` 有 9,471 行 / 3,141 只（北交所转板、ETF 份额折算、厂商早期事件缺失） | 写 `scripts/audit_corporate_actions.py`：逐码扫描不复权价，若 `|ret|>阈值` 且当日 ±1 天无 `adj_factor_step` 且成交量比接近 2/3/4 等整数 → 标「疑似未登记拆分」，输出清单；回测默认把这类标的的该日标为 `no_trade_day`（不是删除非它），并在报告里计数 | 0.5 天 |

> 日历已够（2000 起 6,750 个交易日），所以**回测起点最早 2000-04-03**（股票原始价起点）；ETF 从 2005-02-23 起。

---

## 5 架构与模块

```
app/bt/
    __init__.py
    panel.py       # 复权面板：close/open/volume/amount 宽表 + 因子阶梯，numpy float32，可缓存
    universe.py    # as-of 掩码：上市/退市/最小历史/流动性/ST/巡检标记
    features.py    # 横截面特征：动量、波动、趋势、流动性、回撤（全部向量化）
    policy.py      # 策略族：etf_rotation / stock_momentum / mixed_risk_budget + 参数 schema
    portfolio.py   # 资金 → 目标权重 → 整数手订单（含现金约束、费用门槛）
    execute.py     # 逐日撮合：T+1、涨跌停、停牌、容量、滑点、费用
    engine.py      # 每日循环 + 幂等落库（bt_* 表）
    report.py      # 指标、年度/月度表、归因、容量曲线、Markdown/CSV/JSON
    sweep.py       # 参数网格 + walk-forward，自动登记 trials.jsonl
```

第一阶段（M1）不新建 `app/bt/` 也能跑：新增 `app/strategies/full_market.py`（一个用全市场池的策略类）+ `build_pool` 支持 `max_members=None`，复用 `SimEngine`。**M2 再抽向量化引擎**，用同一份 `execute.py` 规则做对账。

---

## 6 宇宙定义（as-of）

每个交易日 `D` 的可交易集合：

```
stock:
  list_date <= D
  AND (delist_date IS NULL OR delist_date > D)
  AND bars_count(D-250d .. D) >= 250          -- 至少一年历史（新股默认不买，可关）
  AND median(amount, 20d) >= 3,000 万元        -- 流动性（可配）
  AND close >= 2 元                            -- 规避面值退市/仙股（可配）
  AND NOT 疑似未登记公司行动(D)
  AND (--exclude-st ? name 不含 ST : true)
etf:
  list_date <= D
  AND median(amount, 20d) >= 300 万元
  AND 规模/份额不为 0（成交额为准）
```

- **退市股保留在历史宇宙里**（P0 回补后），到 `delist_date` 自动消失，避免「只看到活下来的人」。
- ETF 无退市记录（`instruments` 里 ETF delisted=0），清盘标的不在库里 → 报告标注为 ETF 幸存者偏差。

---

## 7 策略族（三套，先做前两套）

### 7.1 `etf_rotation`（趋势轮动，ETF 池全覆盖）

- 信号：`score = 0.5*z(mom120) + 0.3*z(mom20) - 0.2*z(vol60)`，仅当日宇宙内 ETF。
- 市场闸门：基准（默认 510300）`close < MA200` → 总仓位上限 30%；`< MA200 且 20 日动量 < 0` → 0%（全现金）。
- 持仓数：`K = clip(round(风险预算 / 单只风险), 2, 8)`，由 `vol_target` 决定（见 §8）。
- 调仓：每周最后一个交易日检查，排名跌出 `2K` 或权重漂移 > 30% 才换手。

### 7.2 `stock_momentum`（个股横截面，全 A 覆盖）

- 信号：`score = 0.4*z(mom12_1) + 0.3*z(低波) + 0.2*z(turn) + 0.1*z(距离 52 周高点)`；`mom12_1` = 过去 12 个月剔除最近 1 个月。
- 分散：同一 `theme` 最多 `ceil(0.3*K)` 只（`instruments.theme` 已有，未标注的按代码首位分组兜底）。
- 持仓数：20–50 只（风险预算驱动），单只上限 5%。
- 调仓：月度（每月最后一个交易日），中间只做风控卖出。

### 7.3 `mixed_risk_budget`（ETF 核心 + 股票卫星）

- ETF 60% 风险预算、股票 40%，统一波动率目标；用于回答「只做 ETF 会不会更好」。

---

## 8 从资金到订单：组合构建

1. **风险预算**：`σ_i` = 60 日已实现波动（年化）；单只风险占比 `r_i ∝ 1/σ_i`，归一化后乘以目标组合波动 `σ*`。
2. **总仓位**：`exposure = min(1, σ*/σ_port_est, regime_cap)`；不足部分留现金（现金收益率按配置 `cash_yield`，默认 0）。
3. **权重上限**：`w_i = min(w_i, 5%, 0.05*ADV20_i/equity)`；超出部分按分数顺序分给下一名。
4. **整数手**：`shares = floor(w_i*equity / (price*100))*100`（ETF 100 份/手），低于一手的候选跳过并记录 `reason=below_min_lot`。
5. **现金约束**：总买入金额 + 预估费用 ≤ 可用现金；不够时按分数优先级截断。
6. **费用门槛**：`预期改善 < 2×(佣金+印花税+滑点)` 的微调不动（换手抑制）。
7. **卖出优先级**：风控卖出（止损/回撤闸门/退市前）> 跌出宇宙 > 排名掉出 `2K` > 权重再平衡。

---

## 9 执行模型

| 项 | 规则 |
|---|---|
| 信号时点 | D 收盘后计算，D+1 执行（默认 `--fill next_open`，可选 `next_close`；`close` 只用于研究） |
| 涨跌停 | 买入：D+1 开盘价 ≥ 涨停价 → 放弃（记 `limit_up`）；卖出：≤ 跌停价 → 顺延（最多 5 日） |
| 停牌 | 当日无 bar → 顺延；连续 5 日 → 放弃并记 `suspended` |
| T+1 | 当日买入的份额当日不可卖（股票/ETF 同） |
| 费用 | 佣金 0.025%（最低 5 元）、印花税卖出 0.05%（2023-08-28 前 0.1%）、过户费 0.001%（沪）、滑点 5/10/20 bps（按 ADV 分档） |
| 容量 | 单日单只成交 ≤ 5% ADV20；超过则拆单到后续交易日（记 `partial_fill`） |
| 现金流 | 分红/拆分按前复权隐含处理（不产生现金，见 §16 限制） |

---

## 10 每日循环（伪代码）

```python
panel = load_panel(start - warmup, end)          # 宽表，float32，缓存到 data/cache/bt/
mask  = pit_universe(panel, end)                 # 每日 as-of 布尔矩阵
state = RunState(cash=initial_cash, holdings={})

for day in trading_days(start, end):
    px = panel.at(day)
    equity = cash + Σ shares * px
    if rebalance_day(day):
        scores  = rank(features[day], mask[day])
        targets = build_targets(equity, scores, regime(day))     # §8
        orders  = diff(state.holdings, targets)
        orders  = apply_gates(orders, px, limits[day], adv[day])  # 闸门 + 容量
    fills = execute(orders, panel.next_open(day))                 # §9
    state.apply(fills, day)
    persist(day, state, fills, scores_head, notes)                # 幂等
report(run_id)
```

---

## 11 存储（迁移 041）

```sql
CREATE TABLE bt_run (
    id            BIGSERIAL PRIMARY KEY,
    name          TEXT NOT NULL,
    policy        TEXT NOT NULL,
    params        JSONB NOT NULL,
    universe_spec JSONB NOT NULL,
    fees          JSONB NOT NULL,
    start_date    DATE NOT NULL,
    end_date      DATE NOT NULL,
    initial_cash  NUMERIC(20,2) NOT NULL,
    benchmark     TEXT,
    code_version  TEXT,                      -- git 短哈希，保证可复现
    status        TEXT NOT NULL DEFAULT 'running',  -- running/done/failed
    summary       JSONB,
    created_at    TIMESTAMPTZ DEFAULT now(),
    finished_at   TIMESTAMPTZ
);
CREATE TABLE bt_equity (                     -- 每 run 每天一行
    run_id BIGINT REFERENCES bt_run(id) ON DELETE CASCADE,
    trade_date DATE NOT NULL,
    equity NUMERIC(20,2), cash NUMERIC(20,2), market_value NUMERIC(20,2),
    exposure NUMERIC(10,6), n_positions INT, drawdown NUMERIC(10,6),
    benchmark_value NUMERIC(20,6),
    PRIMARY KEY (run_id, trade_date)
);
CREATE TABLE bt_holding (run_id BIGINT, trade_date DATE, code TEXT, asset_type TEXT,
    shares NUMERIC(20,4), price NUMERIC(20,6), value NUMERIC(20,2), weight NUMERIC(10,6),
    entry_date DATE, entry_price NUMERIC(20,6), score NUMERIC(12,6), rank INT,
    PRIMARY KEY (run_id, trade_date, code, asset_type));
CREATE TABLE bt_trade (run_id BIGINT, seq INT, trade_date DATE, code TEXT, asset_type TEXT,
    side TEXT, price NUMERIC(20,6), shares NUMERIC(20,4), amount NUMERIC(20,2),
    fees NUMERIC(14,2), slippage NUMERIC(14,2), reason TEXT, score NUMERIC(12,6),
    target_weight NUMERIC(10,6), status TEXT,         -- filled/partial/rejected
    PRIMARY KEY (run_id, seq));
CREATE TABLE bt_day (run_id BIGINT, trade_date DATE,
    regime TEXT, exposure_cap NUMERIC(10,6), n_candidates INT, n_orders INT,
    notes JSONB, PRIMARY KEY (run_id, trade_date));
```

`bt_run.code_version` + `params` + `data_watermark`（三个表的 max(trade_date)）足以重放出同一条曲线。

---

## 12 评估与报告

**核心指标**：CAGR、年化波动、Sharpe（无风险利率按 `settings`）、Sortino、最大回撤、Calmar、月度胜率、换手率（单边/年化）、持有期分布、单笔盈亏分布、费用拖累（毛 vs 净）、容量曲线（不同资金档的 CAGR）。

**相对基准**：alpha/beta、信息比率、相对回撤；基准默认 510300，2005–2012 用 000905 指数。

**稳健性**（每次运行自动附上）：
- 参数扰动：`top_k`、`ma`、`vol_target` 各 ±20%，看 CAGR/回撤的敏感性；
- 成本加倍：费用 ×2 后的收益；
- 执行延迟：`--fill next_close` 版本；
- walk-forward：3 年训练 / 1 年测试滚动，OOS 汇总；
- 多重检验：参数搜索族规模进 `data/trials.jsonl`，报告给 Deflated Sharpe。

**产出**：`data/reports/bt_<run_id>_<stamp>.{md,csv,json}`，Markdown 里固定包含「能干什么/不能干什么」「数据偏差声明」（幸存者偏差覆盖率、ST 近似、巡检跳过数）。

---

## 13 性能预算

- 面板规模：6,000 只 × 6,750 天 × 5 字段（close/open/high/low/volume）float32 ≈ **810 MB**；按需只加载 close/volume/amount（≈490 MB），或按年分块（推荐，峰值 < 1 GB）。
- 特征：全量滚动计算一次（pandas/numpy 向量化），保存为 `data/cache/bt/features_<start>_<end>.npz`，二次运行秒级加载。
- 每日循环：6,750 天 × 只对「当日候选 + 持仓」做运算（通常 < 2,000 只），预计 **3–8 分钟**（本机）。
- 参数扫描：进程池 `--jobs 4`，面板与特征共享（只读 mmap），只在内存里跑策略与撮合。

---

## 14 接口

```bash
# 一次性回测
afc bt run --cash 1000000 --start 2010-01-04 --end 2026-11-20 \
  --policy etf_rotation --params '{"ma":200,"vol_target":0.15,"top_k_range":[2,8]}' \
  --benchmark 510300 --name etf-core

# 报告 / 对比 / 扫描
afc bt report 17
afc bt compare 17 18 19
afc bt sweep --grid data/bt/grid_etf.json --jobs 4 --walk-forward 3:1
```

Web：`GET /api/bt/runs`、`GET /api/bt/runs/{id}`（净值曲线 + 成交）、`POST /api/bt/run`（后台任务，复用 `app/web/lab_job.py` 的单例模式）、Backtest 页面（净值、回撤、年度表、成交明细、稳健性卡片）。

---

## 15 分阶段落地

| 阶段 | 内容 | 交付验收 | 工时 |
|---|---|---|---|
| **M0** | §4 数据前置 P0/P1/P3 + 巡检脚本 | 退市股 ≥ 200 只有行情；价格限制表覆盖 2005+；巡检报告落 `data/reports/` | 1.5 天 |
| **M1** | 全市场池 + `app/strategies/full_market.py`，复用 `SimEngine` 跑通 `etf_rotation` | 1,000 只 ETF 池、2018–2026 能跑完；与现有账户同池同策略净值差 < 1e-6 | 1.5 天 |
| **M2** | 向量化引擎 `app/bt/`（panel/universe/features/execute）+ `stock_momentum` | 5,000 只股票 + ETF、2005–2026 < 10 分钟；与 M1 在共同子集逐日对账 | 2.5 天 |
| **M3** | 组合构建 + 风控闸门 + 容量 + `mixed_risk_budget` | 100 万/1,000 万/1 亿三档容量曲线；回撤闸门与只减仓生效 | 1.5 天 |
| **M4** | 报告/Web/CLI/文档 + walk-forward + trials 登记 | 报告含稳健性四件套；`afc bt sweep` 可用；CHARTER/PLAN 更新 | 1.5 天 |
| **合计** | | | **约 8.5 天** |

**验收红线**（任一不过即视为没做完）：
1. 与 `SimEngine` 的共同子集对账：日净值逐笔一致（差 < 1e-6，或差异有逐条解释）。
2. 同参数两次运行，`bt_equity` 全表 hash 相同。
3. 断点续跑：跑到一半 kill，重跑后与不中断版本一致。
4. 报告里必须出现「数据偏差声明」，且退市股覆盖率、巡检跳过数、ST 近似写清楚。

---

## 16 已知限制与风险

1. **幸存者偏差**：退市股只有 30/244 只有行情（P0 回补前）。补数用 baostock，退市股早期数据可能仍不全 → 报告标注覆盖率。
2. **ST/更名历史缺失**：`--exclude-st` 用当前名字是前视的，只能算「保守近似」。
3. **价格限制历史**：2010 年前创业板/科创板不存在，主板 1996 年前无涨跌停；规则表按「板块 + 日期区间」建，缺的按 10% 兜底并在报告里声明。
4. **分红现金流**：前复权隐含「分红再投资、无税」，与实盘（现金到账、红利税）不同；对高股息策略会高估。
5. **ETF 份额折算**：159220 在 2025-11-10 由 1.240 拆到 0.627，baostock 因子表没有这一天 → P3 巡检先把这类日标成 `no_trade_day`，不假装它是 −49% 的行情。
6. **容量模型粗糙**：只按 ADV 比例限仓，不考虑冲击成本随参与率非线性上升。
7. **多重检验**：`bt sweep` 很容易跑出「漂亮的过拟合」，所以默认强制登记 trials 并给 DSR；不登记的结果不允许进 CHARTER。

---

## 17 与现有文档的关系

- 价格与复权口径：[data-package-import.md](data-package-import.md) §7.3（方案 A）。
- 样本外与 holdout：`app/analysis/holdout.py` + R9 纪律（`docs/CHARTER.md` 执行进度）。
- 逐笔事后评价：[trade_review.py](../..//scripts/trade_review.py)（成交口径 vs 信号口径），本功能报告里复用同一套「命中率 + 入场时点成本」定义。
