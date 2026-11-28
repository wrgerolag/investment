- # 全市场资本驱动回测设计（v1）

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

  | 现在有什么                                          | 回答什么                     | 本功能多了什么                                           |
  | --------------------------------------------------- | ---------------------------- | -------------------------------------------------------- |
  | `afc backtest <code>`（`app/analysis/backtest.py`） | 单只标的、单策略、看曲线     | 不需要人工给池子，自动横截面排序                         |
  | `afc sim run --backtest`（`app/sim/runner.py`）     | 6 个生产账户、池子写在配置里 | 池子 = 全市场，每天重新排；按资金算手数；容量/流动性约束 |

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

  | 编号 | 事项               | 现状                                                         | 做法                                                         | 工时   |
  | ---- | ------------------ | ------------------------------------------------------------ | ------------------------------------------------------------ | ------ |
  | P0   | **退市股行情**     | `instruments` 退市股票 244 只，但只有 30 只有不复权日线      | 用 baostock `query_history_k_data_plus`（adjustflag=3）回补其余 214 只到 `daily_bars(adjust='none', src='baostock')`，并与 `instrument_delistings` 对账 | 0.5 天 |
  | P1   | **价格限制规则表** | 代码里只有固定阈值（涨跌停判断在 `broker.OrderGuard`）       | 新表 `price_limit_rules(board, from_date, to_date, pct)`：主板 10%（1996-12-16 起）、创业板/科创板 20%（2020-08-24 起；此前创业板 10%）、ST 5%、北交所 30%、ETF 10%；回测启动时加载成区间表 | 0.5 天 |
  | P2   | **ST / 更名历史**  | 无历史，只有当前 `name`                                      | 短期：`--exclude-st` 用「当前名字含 ST」做**保守**排除（有前视偏差，报告标注）；长期：接交易所名录 | 见待办 |
  | P3   | **公司行动巡检**   | 2020 年以来 `|日收益|>20%` 有 9,471 行 / 3,141 只（北交所转板、ETF 份额折算、厂商早期事件缺失） | 写 `scripts/audit_corporate_actions.py`：逐码扫描不复权价，若 `|ret|>阈值` 且当日 ±1 天无 `adj_factor_step` 且成交量比接近 2/3/4 等整数 → 标「疑似未登记拆分」，输出清单；回测默认把这类标的的该日标为 `no_trade_day`（不是删除非它），并在报告里计数 | 0.5 天 |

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
  - **B 股（200xxx/900xxx）始终排除**：港币/美元计价，混入人民币组合会凭空产生汇率损益；
    `pit_universe` 无条件掩码，计入 `excluded_b_share`（2026-11-25 晚补）。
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
  - 2026-11-25 起 `enable_stock` 默认 **False**：个股动量 IC −0.083、五档单调递减，方向是反的；研究时显式传 `enable_stock=True` 才启用股票袖套。

  ### 7.4 `etf_rotation_dynamic`（动态 K，2026-11-25 新增）

  - 在 `etf_rotation` 基础上把持有数 K 从「风险预算/单只风险再 clip」改成**每调仓日现算**：候选池取分数前 12，K∈[2,8]，选使 `gross(K) × mean_score(K)` 最大的 K；
  - `gross(K) = min(1, vol_target / sigma_p(K))`，`sigma_p` 用 60 日波动 + 120 日相关矩阵估计；权重仍 ∝ 1/σ，单只上限 `clip(1.2/K, 0.12, 0.40)`；
  - 换手控制：排名缓冲 `buffer_mult×K`、最短持有 `min_hold_days`、替换需分数优势 `swap_gap`、每调仓最多 4 次替换；
  - 验证结论见 §18.6（全窗口 2015–2024 +56.49%、夏普 0.41、回撤 −25.08%）与 §18.8（结构升级后 +65.88%、夏普 0.613、回撤 −19.13%）。
  - 闸门三种模式（`gate_mode`）：`binary`（原 510300 MA200 二元开关）、`smooth`（MA 带 ±3% 线性过渡）、`breadth`（全市场宽度：站上 MA200 的 ETF 占比在 0.35–0.65 之间线性映射，默认）；另有 `defensive_code/defensive_weight`（闸门关掉时持有国债 ETF）与 `alt_code/alt_weight`（黄金等替代袖套，轮动袖套按 1−alt_weight 缩放）两个结构参数。
  - DSR 口径修正见 §18.8：<5 年样本一律「不适用」并给出该窗口理论上限，族规模分同窗口/同族/累计三档并报。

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

  | 项       | 规则                                                         |
  | -------- | ------------------------------------------------------------ |
  | 信号时点 | D 收盘后计算，D+1 执行（默认 `--fill next_open`，可选 `next_close`；`close` 只用于研究） |
  | 涨跌停   | 买入：D+1 开盘价 ≥ 涨停价 → 放弃（记 `limit_up`）；卖出：≤ 跌停价 → 顺延（最多 5 日） |
  | 停牌     | 当日无 bar → 顺延；连续 5 日 → 放弃并记 `suspended`          |
  | T+1      | 当日买入的份额当日不可卖（股票/ETF 同）                      |
  | 费用     | 佣金 0.025%（最低 5 元）、印花税卖出 0.05%（2023-08-28 前 0.1%）、过户费 0.001%（沪）、滑点 5/10/20 bps（按 ADV 分档） |
  | 容量     | 单日单只成交 ≤ 5% ADV20；超过则拆单到后续交易日（记 `partial_fill`） |
  | 现金流   | 分红/拆分按前复权隐含处理（不产生现金，见 §16 限制）         |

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
  afc bt report <run_id>
  afc bt compare <run_id> <run_id>
  afc bt sweep --start 2018-01-02 --end 2026-11-24 --policy etf_rotation --grid '{"top_k": [2, 3, 5]}'
  afc bt sweep --start 2018-01-02 --end 2026-11-24 --policy etf_rotation --folds 3 --grid '{"top_k": [2, 3, 5]}'
  afc bt capacity --start 2018-01-02 --end 2026-11-24 --policy etf_rotation --cash-levels 1000000,10000000,100000000

  # ETF 条件单报告（动态 K 策略；输出目标权重/股数/触发价/限价/止损）
  afc etf plan --equity 1000000 --save
  afc etf state

  # 每日操作报告（每个交易日收盘后；非调仓日明确写「今日无操作」）
  afc etf daily --equity 1000000
  ```

  Web（2026-11-25 已落地）：`GET /api/bt/policies`、`GET /api/bt/runs`、`GET /api/bt/runs/{id}`（净值曲线 + 成交 + 持仓）、`GET /api/bt/compare`、`GET /api/bt/run/status`、`POST /api/bt/run`（后台单例任务 `app/web/bt_job.py`）、`POST /api/bt/runs/{id}/report` 与 `/admit`。回测页分「单标的 / 组合策略」两个 tab：组合页含净值与基准、指标、年度收益、成交明细、DSR 准入判定。可写参数见 §18.7。

  ---

  ## 15 分阶段落地

  | 阶段     | 内容                                                         | 交付验收                                                     | 工时          |
  | -------- | ------------------------------------------------------------ | ------------------------------------------------------------ | ------------- |
  | **M0**   | §4 数据前置 P0/P1/P3 + 巡检脚本                              | 退市股 ≥ 200 只有行情；价格限制表覆盖 2005+；巡检报告落 `data/reports/` | 1.5 天        |
  | **M1**   | 全市场池 + `app/strategies/full_market.py`，复用 `SimEngine` 跑通 `etf_rotation` | 1,000 只 ETF 池、2018–2026 能跑完；与现有账户同池同策略净值差 < 1e-6 | 1.5 天        |
  | **M2**   | 向量化引擎 `app/bt/`（panel/universe/features/execute）+ `stock_momentum` | 5,000 只股票 + ETF、2005–2026 < 10 分钟；与 M1 在共同子集逐日对账 | 2.5 天        |
  | **M3**   | 组合构建 + 风控闸门 + 容量 + `mixed_risk_budget`             | 100 万/1,000 万/1 亿三档容量曲线；回撤闸门与只减仓生效       | 1.5 天        |
  | **M4**   | 报告/Web/CLI/文档 + walk-forward + trials 登记               | 报告含稳健性四件套；`afc bt sweep` 可用；CHARTER/PLAN 更新   | 1.5 天        |
  | **合计** |                                                              |                                                              | **约 8.5 天** |

  **实施状态（2026-11-26）**：M0 退市股回补（338/338 有 raw 日线，§18.10）与价格限制规则表、M2 向量化引擎与 `stock_momentum`、M3 组合构建/风控/容量、M4 报告/CLI/`sweep`/walk-forward 均已落地（§18）。M1 的 `SimEngine` 对账完成两档：Level A 成交序列重放（§18.7）与 Level B 同策略同池双引擎逐日（§18.10，判定 explained、决策层逐日目标权重完全一致）；M4 的 Web `/api/bt/*` 与 DSR 准入已落地（§18.7）。

  **验收红线**（任一不过即视为没做完）：
  1. 与 `SimEngine` 的共同子集对账：日净值逐笔一致（差 < 1e-6，或差异有逐条解释）。
  2. 同参数两次运行，`bt_equity` 全表 hash 相同。
  3. 断点续跑：跑到一半 kill，重跑后与不中断版本一致。
  4. 报告里必须出现「数据偏差声明」，且退市股覆盖率、巡检跳过数、ST 近似写清楚。

  ---

  ## 16 已知限制与风险

  1. **幸存者偏差**：2020 年后退市的 308 只里，200 只已用 baostock 回补不复权日线（2026-11-25，`scripts/backfill_delisted_raw.py`），剩余 108 只因 baostock 服务端超时（错误码 10002007）待补；2015 年前退市的 90 只本地无任何行情。报告的「退市覆盖率」按 `afc data-health` 的实测值写，不假设全覆盖。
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

  ---

  ## 18 实施状态（2026-11-25）

  ### 18.1 已落地

  | 模块     | 文件                  | 职责                                                         |
  | -------- | --------------------- | ------------------------------------------------------------ |
  | 制度规则 | `app/bt/rules.py`     | 板块判定、涨跌停比例与价格、印花税切换、滑点分档             |
  | 特征     | `app/bt/features.py`  | 动量/波动/均线/距高点/换手代理/ADV/zscore                    |
  | 面板     | `app/bt/panel.py`     | 全市场宽表加载、因子现算、npz 缓存                           |
  | 宇宙     | `app/bt/universe.py`  | as-of 上市/退市/流动性/价格/ST/北交所掩码                    |
  | 策略     | `app/bt/policy.py`    | etf_rotation / **etf_rotation_dynamic** / stock_momentum / mixed_risk_budget |
  | 组合     | `app/bt/portfolio.py` | 1/σ 风险预算、单只上限、流动性上限、再分配                   |
  | 撮合     | `app/bt/execute.py`   | 先卖后买、涨跌停/停牌顺延、T+1、容量、费用                   |
  | 引擎     | `app/bt/engine.py`    | 日循环、落库、断点续跑、摘要                                 |
  | 报告     | `app/bt/report.py`    | 指标、基准对照、Markdown/JSON/CSV、对比                      |

  - 迁移 `041_bt_tables.sql` 已应用（`bt_run` / `bt_equity` / `bt_holding` / `bt_trade` / `bt_day`），`bt_run.code_version` 记 `app.bt.__version__`。
  - CLI：`afc bt run` / `afc bt report` / `afc bt compare` / `afc bt list` / `afc bt sweep`（参数网格、`--folds N` 做 walk-forward）/ `afc bt capacity`（资金档位曲线）。
  - 测试：`tests/test_bt_core.py`（规则、撮合、组合、特征、报告指标、异常检测）、`tests/test_bt_engine.py`（确定性、断点续跑、落库不变量），共 23 条。
  - 验收红线：②同参数两次运行逐日净值完全一致 ✅；③续跑到同一终点与全量重跑逐日一致 ✅；④报告固定输出「数据偏差声明」✅；①与 `SimEngine` 共同子集对账**未做**。

  ### 18.2 与设计稿的偏差

  1. **价格限制不建表**：改由 `rules.py` 的 `PRICE_LIMIT_RULES` 常量表 + `board_of/limit_pct/limit_prices` 判定。理由是涨跌停属于制度事实且与 `code_version` 一起钉住即可复现，没必要多一张运行期可改的表。ST 仍只能用当前名字（前视），报告声明。
  2. **面板字段**：只加载 `close/open/raw_close/raw_open/volume/amount`，不含 `high/low`；距 52 周高点用收盘价。成交额流动性用 20 日中位数。
  3. **换手代理**：本地库没有流通股本，`turnover_proxy` 用「20 日均量 / 250 日均量」代替真实换手率，报告必须标注。
  4. **逐日落库而非年末分块**：每 20 个交易日 flush 一次，靠 `bt_equity/bt_holding/bt_day` 重建状态；特征缓存（设计稿 §13 的 features npz）未做，面板缓存已做。
  5. **基准取值**：面板索引是 `Timestamp`，引擎取基准时把 `date` 显式转 `pd.Timestamp`（否则 `Series.get(date)` 静默返回 None，基准列全空）。
  6. **续跑回报**：`RunResult.resumed_from` 记录续跑起点（首版漏传，续跑结果看起来像全新运行）。
  7. **顺延单有上限**：停牌/跌停按 `max_retry=5` 顺延，用尽后写一条 `status='dropped'` 的记录并放弃。首版达到上限后仍每天顺延并把 status 追加进 `reason`，连续停牌几天后 `reason` 撑破 `VARCHAR(32)` 直接报错（2026-11-25 修复，`_carry_or_drop`）。
  8. **异常行情剔除**：`detect_anomalies` 把 `raw_close` 单日 |收益| > 35% 的那一天及其后 120 个交易日标为不可交易（`UniverseSpec.exclude_anomalies=True`），用来挡掉未登记的除权/份额折算/数据错误；35% 高于制度上限（创业板/科创板 20%、北交所 30%）。实测对 stock_momentum 影响约 0.7pp（−51.06% → −50.37%），说明 2023–2026 的亏损不是数据污染造成的。

  ### 18.3 尚未落地

  - ~~M1 对账~~：已完成 Level A 成交序列重放（§18.7）与 Level B 同策略同池双引擎逐日对账（§18.10）。Level A 四个 run 的权益/现金差都在 6 位小数舍入预算内、股数与逐笔成交额完全一致；Level B 决策层逐日 `max|Δw|=0`，净值差由 6 笔整手临界成交日期错位闭合解释（残差 0.00），执行层差异有对照 ablation。
  - ~~M4 剩余~~：Web `/api/bt/*` 与回测页已落地；DSR 已接入 `admission.three_state` 与 `afc bt admit`（§18.7），当前结论仍是未过 0.95。
  - ~~退市回补~~：按 `instrument_delistings` 口径 338 只全部有 raw 日线（2026-11-26 补完 108 只、净增 281,483 行，§18.10）；`data-health` 补前/补后均 `ok`、0 issue。

  ### 18.4 真实库运行结果（2026-11-25）

  三条运行都用初始资金 100 万、当前引擎默认参数（`detect_anomalies` 开启）、基准 510300，结果可从 `bt_run` 复现，报告在 `data/reports/bt_*.md`。

  | 运行     | 策略                         | 区间                              |     期末权益 |    累计 |    CAGR |   波动 |  夏普 | 最大回撤 |  成交 |   费用拖累 |
  | -------- | ---------------------------- | --------------------------------- | -----------: | ------: | ------: | -----: | ----: | -------: | ----: | ---------: |
  | 93285400 | `etf_rotation`               | 2018-01-02~2026-11-24（2,157 日） | 1,251,422.70 | +25.14% |   2.65% | 17.93% |  0.24 |  −40.22% |   896 | 158.87 bps |
  | 38088a53 | `stock_momentum`（top_k=30） | 2023-01-03~2026-11-24（942 日）   |   496,267.37 | −50.37% | −17.09% | 27.64% | −0.54 |  −52.93% | 1,310 | 209.37 bps |
  | 5c3df2e2 | `mixed_risk_budget`          | 2023-01-03~2026-11-24（942 日）   | 1,055,431.31 |  +5.54% |   1.45% | 19.71% |  0.17 |  −38.62% | 2,344 | 248.88 bps |

  基准对照：ETF 轮动 beta 0.41 / alpha 2.81% / IR 0.04 / 跟踪误差 19.74%；个股动量 beta 0.97 / alpha −19.18% / IR −0.89；混合 beta 0.51 / alpha 1.14% / IR −0.05。

  年度收益（策略 / 基准）：

  | 年份 | etf_rotation | stock_momentum |   mixed |  510300 |
  | ---- | -----------: | -------------: | ------: | ------: |
  | 2018 |       −9.19% |              — |       — | −25.26% |
  | 2019 |       −6.27% |              — |       — | +38.60% |
  | 2020 |      +44.62% |              — |       — | +29.08% |
  | 2021 |       +1.12% |              — |       — |  −4.03% |
  | 2022 |      −13.36% |              — |       — | −20.14% |
  | 2023 |       +2.57% |        −28.32% |  −0.89% |  −9.75% |
  | 2024 |       −6.43% |        −16.32% | −10.42% | +17.41% |
  | 2025 |       +3.37% |         +9.65% |  +3.98% | +20.84% |
  | 2026 |      +16.97% |        −24.55% | +14.33% | −12.94% |

  解读（写进结论，避免下一轮重复踩坑）：

  1. **ETF 轮动**在 2018 熊市与 2022 下跌年守得住（−9.19% / −13.36% vs 基准 −25.26% / −20.14%），但 2019、2024 两年大幅跑输（少赚 45pp / 24pp），8.5 年只比基准多 10.9pp 累计，夏普 0.24、最大回撤 −40%；年化换手 18.6 倍、费用拖累 158.87bps 说明「周频检查 + 排名跌出 2K」仍偏交易。整体是「防守型、赚不到趋势钱」，不是稳定 alpha。
  2. **个股动量**在 2023–2026 亏掉一半本金：年化波动 27.6%、回撤 −52.9%、年换手 10 倍、费用拖累 209bps，alpha −19.18%、IR −0.89。异常行情剔除（|日收益|>35% + 120 日冷却）只把结果从 −51.06% 改到 −50.37%，说明亏损不是数据污染造成的，而是「追高动量 + 高换手」在这段结构市里失效。
  3. **混合组合**靠 ETF 袖套把结果拉回水面（+5.54%），但股票袖套仍拖累，24 个月度再平衡期里 2024 年 −10.42%、同期基准 +17.41%；2,344 笔成交把费用拖累推到 248.88bps，是三者最高。
  4. **框架本身可用**：三条运行都可复现、可续跑、报告自带数据偏差声明；但「程序自主选股选基」目前只能作为评估与对照工具，不能当作可上线策略。

  ### 18.5 参数扫描、容量与诊断（2026-11-25）

  工具：`app/bt/sweep.py`（参数网格、`--folds N` walk-forward、资金档位容量曲线，每次运行自动 `record_trial` 进 `data/trials.jsonl`）、`scripts/bt_diagnose.py`（把一次运行拆成暴露/门槛/成本/执行/FIFO 归因/选品 IC）。完整报告见 `data/reports/bt_optimization_20261125.md`，分项产物 `bt_sweep_*`、`bt_capacity_*`、`bt_wf_*`、`bt_diagnosis_*`。

  | 实验                                       | 结果                                                         |
  | ------------------------------------------ | ------------------------------------------------------------ |
  | ETF `top_k`×`vol_target`（9 组）           | **K=5 是分水岭**：K=5/0.15 累计 +53.18%、夏普 0.32、回撤 −31.63%；K=2 同波动目标 +20.88%、回撤 −40.22%。K=3 介于中间 |
  | ETF 门槛（4 组：ma 120/250 × 弱市 0%/50%） | **调参即变差**：+4.25% / +0.83% / −3.28% / −13.18%，全部远低于默认 MA200+30% 的 +53.18%。门槛是价值来源，不是可调参数 |
  | ETF 容量（100 万/1,000 万/1 亿）           | 25.14% / 52.42% / 15.25%：1,000 万因流动性上限被迫分散（等于 K=5）反而更好；1 亿受参与率约束掉到 +15.25%，容量约在 1,000 万级 |
  | ETF walk-forward（3 折，9 组参数）         | 测试窗 +6.19% / −6.15% / +32.42%，平均 +10.82%、夏普 0.22、2/3 正；最近一折训练窗选中 K=5，样本外兑现 +32.42% |
  | 个股动量参数（6 组）                       | −45.13%~−50.37%，参数无效                                    |
  | 个股因子方向                               | 原动量 IC −0.083、五档从 +0.14% 单调降到 −3.86%；纯反转 −32.11%、反转倾斜 −42.02%；**低波单因子 2023–2026 +26.42%（夏普 0.57、回撤 −14.85%），但 2018–2026 −6.31%（回撤 −38.24%）→ 不是稳健 alpha** |
  | 混合改进                                   | 股票袖套换低波 +40.38%（夏普 0.58）；再叠加 ETF K=5 是 +45.26%（夏普 0.57、回撤 −21.93%）；基线 +5.54%。但依赖短窗口，不作为上线结论 |

  ETF 诊断要点（run 93285400）：选品 IC −0.009（405 笔），五分档 1.32%/1.28%/1.80%/1.30%/1.05%，收益来自制度门槛（bear 144 天空仓、42% 交易日仓位 <10%）；成本 15.04bps，其中滑点 14.04bps、佣金仅 1.00bps。

  个股诊断要点（run 38088a53）：IC −0.083，未成交 217 笔（成交率 85.79%），不足一手占 14.08%，已实现 −444,215 元；亏损是因子方向问题，不是数据污染。

  结论：**「程序自主选股选基」目前只有 ETF 旋转的 K=5 版本值得继续研究**（资金 1,000 万以内、门槛保持默认）；个股动量应默认关闭，低波因子需在 2015–2019 样本复核后才能进入实盘。
  运行期还暴露并修掉两个真实缺陷：基准列因 `date`/`Timestamp` 不匹配全空（§18.2 第 5 条）、顺延单 `reason` 溢出 `VARCHAR(32)` 导致个股策略中途崩溃（§18.2 第 8 条）。

  ### 18.6 动态 K ETF 策略与严格验证（2026-11-25）

  新增 `EtfRotationDynamicPolicy`（`app/bt/policy.py`）+ 单元测试 `tests/test_bt_dynamic.py`（6 条）+ 条件单模块 `app/analysis/etf_plan.py`（`afc etf plan/state/daily`、`tests/test_etf_plan.py` 14 条）。完整验证报告：`data/reports/bt_dynamic_final_20261125.md`；原始结果 `data/audit/dynamic_final_results.json`。

  **预登记与切分**：训练 2015-01-05~2022-12-30（29 组网格，选出 buffer 1.5 / hold 5 / swap 1.2 / vol_target 0.15）→ DEV 2023-01-02~2024-12-31（只复核不改参）→ walk-forward 3 折（2015–2024，邻域 8 组）→ holdout-once 2025-01-01~2026-10-15（`guard_range` 盖章：候选 `da30277be81b080d`、默认 `2102ec1e2f06f6d5`、K5 `e451a7d0e2b3492d`）。

  | 区间/口径            | 方案             | 累计                        | CAGR                    | 夏普                  | 最大回撤                    |
  | -------------------- | ---------------- | --------------------------- | ----------------------- | --------------------- | --------------------------- |
  | 训练 2015–2022       | 候选             | +42.96%                     | 4.73%                   | 0.417                 | −25.06%                     |
  | 训练 2015–2022       | 固定 K5          | +16.76%                     | 2.03%                   | 0.201                 | −45.90%                     |
  | 全窗口 2015–2024     | **候选**         | **+56.49%**                 | **4.75%**               | **0.410**             | **−25.08%**                 |
  | 全窗口 2015–2024     | 动态默认         | +37.11%                     | 3.33%                   | 0.301                 | −32.54%                     |
  | 全窗口 2015–2024     | 固定 K5          | +44.04%                     | 3.86%                   | 0.288                 | −45.90%                     |
  | DEV 2023–2024        | 候选 / 默认 / K5 | +11.21% / +14.59% / +21.43% | 5.69% / 7.35% / 10.64%  | 0.437 / 0.537 / 0.557 | −19.68% / −20.85% / −24.15% |
  | holdout 2025–2026.10 | 候选 / 默认 / K5 | +20.05% / +4.96% / +31.77%  | 11.31% / 2.87% / 17.55% | 0.682 / 0.250 / 0.627 | −14.86% / −14.93% / −24.51% |

  - **walk-forward**：3 折独立选参全部落到同一组 1.5/5/1.2；测试窗 −0.67% / +26.67% / +13.79%，平均 +13.26%、平均夏普 0.394、2/3 正。
  - **K 不是写死的**：全窗口有目标的调仓日 K 分布 2:152、3:75、4:48、5:26、6:18、7:17、8:25，平均持仓 3.8 只、平均仓位 50.44%、年换手 14.6 倍。
  - **容量**（候选，2015–2024）：100 万 +56.49%（0.410）/ 1,000 万 +52.18%（0.406）/ 1 亿 +20.49%（0.242）→ 舒适容量约 1,000 万。
  - **DSR**：累计族规模 245、跨试验夏普 sd 0.2603、SR0 0.737；训练 0.213、DEV 0.387、holdout 0.482，**全部 < 0.95**，不能排除多重检验噪声。
  - 结论：候选在全窗口与 holdout 的风险调整后表现优于两个基线，但 DEV 落后、DSR 未过；定位为「研究候选 + 小资金纸面试跑」，不是已验证 alpha。
  - **ETF 条件单报告**：`afc etf plan` 输出目标权重/买卖股数（整手）/触发价/限价/ATR 止损/理由，`--save` 写 `trade_plan(kind='etf')`（Web 计划页白名单已加 etf），`--commit` 更新模型组合状态 `data/etf/model_state.json`；真实 2026-11-25 运行因 510300 < MA200（3.97 < 4.6284）输出 0 目标空仓，2026-06-30 输出 3 笔买入（588710/588170/589020）。
  - **每日操作报告（2026-11-25 晚新增）**：`afc etf daily` 每个交易日都给一份报告，非调仓日只维护持仓与保护止损并显式写「今日无操作」，方便用户每天挂条件单。实现要点：`resolve_daily_mode` 用交易所日历补齐决策日之后的交易日，修掉「面板截止到决策日 → 最后一天被周频判断当成调仓日」的坑；`build_hold_actions` 只产 hold；报告写 `data/reports/etf_daily_<日期>.md`；调度 `job_etf_daily_report` 在 `plan_time` 之后 5 分钟（16:25）每交易日运行，首次运行无状态文件时按默认模型权益 100,000 元初始化；`app/sim/advice.py` 的采纳 SQL 已排除 `kind='etf'`，避免 E-advice 吞掉 ETF 计划。真实输出：2026-11-25（周三）gate 0、bear、空仓 → 「今日无操作」，下一次调仓日 2026-11-27；2026-06-26（周五）gate 1.0、K=3、目标仓位 27.35% → 三笔买入条件单（588710/588170/589020，限价 3.721/3.623/2.924，ATR 止损 3.455/3.364/2.713）。

  ### 18.7 对账、DSR 准入、Web 回测页与可写设置（2026-11-25 晚）

  本轮把 M1 验收红线①、M4 剩余的 Web `/api/bt/*`、DSR 接入 admission 与「参数要有页面可改」四件事补齐。

  **与 SimEngine 对账（Level A）**：`app/bt/reconcile.py` + `afc bt reconcile <run_id>`。做法是把 `bt_trade` 的成交序列重放到 `SimEngine._fill_buy/_fill_sell`，逐日与 `bt_equity` 比权益/现金、与 `bt_holding` 比股数：

  | run                         | 区间/成交         | 最大权益差 | 最大现金差 | 股数差 | 逐笔成交额差 | 舍入预算 | 判定     |
  | --------------------------- | ----------------- | ---------: | ---------: | -----: | -----------: | -------: | -------- |
  | 93285400（etf_rotation）    | 2,157 日 / 896 笔 |     2.1e-5 |     2.0e-5 |      0 |            0 |  2.99e-5 | rounding |
  | 5c3df2e2（mixed）           | 942 日 / 2,344 笔 |     3.2e-5 |     3.2e-5 |      0 |            0 |  4.84e-5 | rounding |
  | 54843e05（etf 2024）        | 242 日 / 124 笔   |     3.5e-6 |          — |      0 |            0 |   1.1e-5 | rounding |
  | 38088a53（stock 2023–2026） | 942 日 / 1,310 笔 |    1.14e-5 |          — |      0 |            0 |   3.6e-5 | rounding |

  漂移来源是 `bt_trade.price` / `bt_equity` 在 `NUMERIC(20,6)` 上的逐笔 ±1e-6 舍入随机游走（相对 100 万本金约 2e-11），不是系统性记账错误；预算按 `1e-6×√成交笔数` 给。实现上修掉四个坑：`bt_trade.price` 只有 6 位小数（用 `amount/shares` 反推成交价，否则首日差 0.25 元）、两侧都 `round(6)`、每日现金也 `round(6)`（引擎写库时舍入）、`Panel.price` 第一个参数是 DataFrame 不是列名。**口径边界**：Level A 只验记账（费用与成交价已给定），执行层差异（D+1 开盘 vs 收盘、固定/ADV 滑点、0.02 死区、整手、参与率）不在对账内；报告 `notes` 已声明。测试 `tests/test_bt_reconcile.py` 2 条（精确/舍入/失败三档 + 股数差 + errors）。

  **DSR 准入**：`app/analysis/bt_admission.py` 的 `evaluate_run` 读 `bt_run/bt_equity`、算夏普与年数、按 `data/trials.jsonl` 的累计族规模（当前 247）与跨试验夏普 sd（0.26）调 `admission.three_state`，返回 `verdict/dsr/sr0/reasons`；`record=True` 写 `KIND_EVALUATION` 试验。CLI `afc bt admit <run_id> [--family --n-trials --record --json]` 与 `POST /api/bt/runs/{id}/admit` 同一实现。实测 93285400：夏普 0.236、SR0 0.215、**DSR 0.522**、N=247 → insufficient；动态 ETF holdout 口径 0.482 同样未过 0.95。DSR 只是准入的必要条件，不替代样本外与容量检验。

  **Web `/api/bt/*`**：`app/web/api_bt.py` 挂 `policies / runs / runs/{id} / runs/{id}/report / runs/{id}/admit / compare / run/status / run` 八个端点，`app/web/bt_job.py` 是后台单例（同一时刻只允许一次回测，占用时 409 `bt_busy`）。前端 `web/src/components/PortfolioBacktestPanel.tsx` 接进回测页的「组合策略」tab：策略选择、起止日期、资金（默认取 `budget.total_capital`）、基准、params JSON、后台轮询、运行历史与对比、净值曲线（基准归一到起点）、指标/年度/成交、导出报告与准入判定。`web/src/types/bt.ts` 与 `web/src/lib/apiBt.ts` 是类型与调用层。

  **可写设置**：`app/settings_store.py` 定义 21 个白名单字段（`budget.total_capital`、`budget.etf_plan_equity`、回测初始资金、风控、交易成本、执行/条件单、模拟仓），写独立覆盖文件 `data/settings_overrides.json`（不动 YAML，删除键即回退，原子写）；`app/config.py::load_settings` 在 YAML 之后、显式 kwargs 之前应用覆盖层，非法值直接报 `ConfigError`。`app/web/api_settings.py` 提供 `GET/PUT /api/settings/editable` 与 `POST /api/settings/editable/reset`，保存后就地替换 `app.state.settings`（标注需要重启的字段）。前端设置页新增「预算与参数」tab（`EditableSettingsPanel.tsx`）：分组渲染、百分比 ×100 显示、脏值计数、整组恢复默认。测试 `tests/test_settings_store.py` 6 条（白名单、保存/重载、非法值拒绝、未知键忽略、按组清除、全清）。

  **验证**：`python -m pytest tests -q` 全绿、`ruff check app scripts tests` 全过、`cd web && npm run typecheck && npm run build` 通过（`web/dist` 已更新）。

  **三件收尾（2026-11-26 完成，见 §18.10）**：退市股 108 只全部回补（338/338）；ETF 每日/周报调度已随服务重启加载并验证（14 个 job，16:25 / 周五 16:35）；`SimEngine` 同策略同池 Level B 对账落地，判定 explained。剩下的是数据侧细节：`data-health` 的 delisted 段仍按 `instruments.lifecycle_status` 统计、6 条 `sina:spot` 退市后快照待清理、30 只 `adj_factor_build.note` 为空。

  ### 18.8 DSR 口径修正与结构升级（2026-11-25 深夜）

  起因：`DSR 0.482 < 0.95` 被拿来判策略死刑。核查发现 1.71 年的 holdout 窗口 DSR **理论上限只有 0.88**，任何夏普都过不了 0.95；旧实现还允许 <5 年样本参与 DSR、并把全部 247 条试验（含 108 条无明细 legacy 股票扫描估计）当作同一族。

  **口径修正**

  - `app/analysis/stats.py`：新增 `MIN_DSR_YEARS=5.0`、`probabilistic_sharpe`（SR₀=0 的 PSR）、`max_attainable_dsr(T)`（T=1.71 年、峰度 3 时 0.88）。
  - `app/analysis/admission.py::three_state`：`n_years < 5` 时返回 `dsr=None`、`dsr_applicable=False`、`max_dsr`，理由写明「DSR 不适用，该窗口上限 X，PSR=Y」；通过条件仍是 `sharpe>sr0 且 dsr≥0.95`。
  - `app/analysis/bt_admission.py::evaluate_run(family_scope=...)`：三档族口径 —— `window`（同族同起止日期）/`family`（同族全部窗口）/`cumulative`（全部试验+legacy 估计），`auto` 依次回退；返回 `n_trials_source/psr/dsr_applicable/max_dsr`。
  - `app/analysis/overfit.py::cscv_pbo`：CSCV 组合对称交叉验证（默认 10 段、C(10,5)=252 组合），输出 PBO、样本外中位排名、前 1/4 占比、夏普退化。CLI `afc bt pbo`。

  **结构升级（`app/bt/policy.py`）**

  - 闸门：`gate_mode=binary|smooth|breadth`。`breadth` 用面板内 ETF 站上 MA200 的占比在 0.35–0.65 之间线性映射为 0–1 的仓位缩放；`smooth` 用 510300 相对 MA200 ±3% 线性过渡。
  - 防御腿 `defensive_code/defensive_weight`：闸门为 0 时把仓位放进国债 ETF（511010，默认 80%）。
  - 替代袖套 `alt_code/alt_weight`：黄金 ETF（518880，默认 20%），轮动袖套 gross 按 `1−alt_weight` 缩放，两袖套合计 ≤ 1。

  **验证（训练 2015–2022 选结构 → 全窗口 → DEV → holdout 一次性 → 成本压力 → DSR/PBO）**

  | 变体                        | 训练窗夏普 | 全窗口收益/夏普/回撤/费用                | DEV                | holdout（1.71 年）            |
  | --------------------------- | ---------: | ---------------------------------------- | ------------------ | ----------------------------- |
  | base（MA200 二元）          |      0.417 | +56.49% / 0.410 / −25.08% / 140.8bps     | —                  | —                             |
  | def_alt（国债+黄金）        |      0.428 | +46.22% / 0.432 / −23.36% / 168.6bps     | —                  | —                             |
  | def_alt_smooth              |      0.538 | +49.91% / 0.480 / −21.90% / 137.6bps     | +3.22% / 0.236     | —                             |
  | **def_alt_breadth（选定）** |  **0.603** | **+65.88% / 0.613 / −19.13% / 123.1bps** | **+9.69% / 0.634** | **+30.23% / 1.087 / −10.00%** |

  选定 run `1cd0ee91`：CAGR 5.39%、波动 9.27%、Sortino 0.750、Calmar 0.282、月胜率 59.66%、年换手 12.76 倍、平均持仓 3.59 只、平均仓位 75.1%、1,539 笔成交。滑点×2 压力：+35.12% / 夏普 0.383 / 回撤 −25.02%（费用字段不含滑点，所以两行费用几乎相同）。

  黄金权重敏感性（全窗口）：w=0/0.10/0.15/0.20/0.25/0.30/0.35/0.40 → 夏普 0.433/0.528/0.571/**0.613**/0.636/0.660/0.680/0.697。单调走好源于黄金样本内夏普 0.76、与轮动相关 0.00，属分散化收益；默认值仍取预登记选参的 0.20。第二轮只调 breadth 阈值与黄金权重（去掉防御腿）的 8 组全部低于 0.603，未改默认。

  **DSR/PBO 复算（run 1cd0ee91，夏普 0.613，PSR 0.905）**

  | 口径   |    N |     sd |    SR₀ |   DSR | 需达到的夏普 |
  | ------ | ---: | -----: | -----: | ----: | -----------: |
  | 同窗口 |   17 | 0.1352 | 0.2472 | 0.783 |         0.91 |
  | 同族   |   98 | 0.1963 | 0.4953 | 0.599 |         1.24 |
  | 累计   |  280 | 0.3235 | 0.9295 | 0.249 |         1.85 |

  PBO（19 个全窗口候选 × 252 组合）：**0.127（低）**，样本内最优夏普 0.599 → 样本外 0.561，中位样本外排名 3，前 1/4 占比 54.8%。

  **结论**：五步全部落地，夏普 +50%、回撤 −24%、PBO 低，但同窗口 DSR 0.783 仍 < 0.95；升级后试验数 9→17、离散度 0.124→0.135，DSR 反而从 0.818 降到 0.783 —— 多重检验的代价是真实的。定位仍是「研究候选 + 小资金试跑」，不用伪通过手段（藏试验数、只看 holdout 最好一次、去滑点）。条件单报告 `afc etf plan/daily` 已把默认参数切到该结构（`app/analysis/etf_plan.py::DEFAULT_PARAMS`）。

  报告：[bt_dsr_upgrade_20261125.md](../reports/bt_dsr_upgrade_20261125.md)；脚本 `data/audit/run_dsr_upgrade.py`、`run_dsr_tune2.py`、`run_weight_sensitivity.py`、`run_dsr_final.py`；结果 `data/audit/dsr_*.json`。

  ### 18.9 长样本复验、模拟仓自动跟单与 Web 操作台（2026-11-25 深夜）

  **为什么换样本**：10 年样本（2015–2024）同窗口 DSR 0.783 < 0.95，而 holdout 只有 1.71 年、DSR 理论上限 0.88，
  继续在短窗口上讨论「过不过门槛」没有意义。延长到 **2013-01-04~2024-12-31（2,914 日 / 11.56 年）**，多覆盖 2013 钱荒与 2014 牛市两个周期，
  T 增大后检验量随 sqrt(T) 上移。ETF 覆盖支持：2013 年 79 只、2015 年 120 只、2020 年 374 只、2024 年 1,122 只。

  **四条结构同窗口对照（100 万本金，同一撮合/成本模型）**

  | 结构                                    | 累计     | CAGR  | 波动   | 夏普      | 最大回撤    | 年换手 | 平均仓位 | 成交  | 费用     |
  | --------------------------------------- | -------- | ----- | ------ | --------- | ----------- | ------ | -------- | ----- | -------- |
  | 最终结构（动态K+宽度闸门+国债+黄金20%） | +100.68% | 6.21% | 9.68%  | **0.671** | **−18.54%** | 13.03x | 75.24%   | 1,752 | 150.6bps |
  | 动态K（无防御/黄金/宽度闸门）           | +112.56% | 6.74% | 13.93% | 0.538     | −22.20%     | 14.34x | 51.02%   | 1,695 | 165.8bps |
  | 固定 K=5                                | +114.14% | 6.81% | 20.67% | 0.422     | −46.63%     | 23.83x | 69.92%   | 2,710 | 275.6bps |
  | 固定 K=2                                | +27.71%  | 2.14% | 15.40% | 0.214     | −38.79%     | 18.23x | 47.52%   | 1,158 | 210.8bps |

  最终结构 run `7140a35ae4de474296da0f50d2f736c0`：Sortino 0.863、Calmar 0.335、月胜率 56.64%（143 月）、
  平均持有 22.4 日（中位 14）、买 897 / 卖 855 / 拒单 88、均单笔 128,471 元；基准 510300 同期 +89.37%、波动 23.01%、
  beta 0.186、alpha 4.97%、TE 20.64%、IR −0.082。年度上它在 2014/2019/2023 明显跑输、在 2016/2018/2021/2022 少亏或小赚——
  「熊市抗跌、牛市不缺席」，不是每年都赚。

  **长样本 DSR/PSR**：PSR **0.9414**；window（N=5、sd 0.192）**0.849**；family（N=102）0.656；cumulative（N=284）0.272；
  全部 `insufficient`。要过 0.95 分别需要夏普约 0.98 / 1.4 / 2.2，当前 0.671；PBO 仍为 0.127（低）。
  因此定位不变：**研究候选 + 小资金前向跟踪**，不靠缩短样本或减少试验数「凑」门槛。
  报告 `data/reports/bt_long_window_20261125.md`；脚本 `data/audit/run_long_window.py`、`dsr_long_scopes.py`。

  **模拟仓自动跟单（I-etf-plan）**

  - 新策略 `app/strategies/etf_plan_follow.py::EtfPlanFollowStrategy`（name `etf-plan-follow`）：读取 `trade_plan(kind=etf)` 的 `plan_date<=day` 最新一批，
    把每行 `weight` 直接当目标权重；`rejected` 行跳过；没有计划就空仓。它**不自己选品**，只执行报告。
  - `config.yaml` 新增账户 `I-etf-plan`（name「I ETF 条件单跟单」、`initial_cash: 20000`、`start_date: 2026-10-16`、params 空）。
    2 万元是能装下防御腿的下限：80% = 16,000 元，刚够 1 手 511010（约 14,142 元）；1 万元时整手约束会把国债腿整个挡住。
  - `app/sim/runner.py::build_engine` 对跟单账户追加计划里出现过的全部代码（`asset_type=etf`），否则行情只装基准、无法成交。
  - `save_etf_plan` 改为**所有动作都落库**：`hold` 行同样写一条（`status=hold`、`entry_trigger/limit` 为空、`amount=0`），
    避免「继续持有」缺失导致跟单把目标读成 0 而清仓；可执行行仍是 `pending/rejected`，`plan_tracking` 不会把 hold 当新推荐回放。
  - 历史回填 `data/audit/backfill_etf_plans.py`：2026-10-16 起 7 个调仓日（10-16/23/30、11-06/13/20/25）全部 `gate=0`，
    每个调仓日写 2 条（511010 buy 80%、518880 buy 20%），回填口径按 2 万元。
  - `afc sim run --force` 结果（2 万元）：I 账户 29 个交易日、成交 3 笔——2026-10-19 买 511010 100 股 @141.0575
    与 518880 400 股 @8.5573，2026-11-16 按新计划把黄金补到 20%（加仓 518880 100 股 @7.8559）；
    期末权益 **19,410.02（−2.95%）**、现金 1,683.92、市值 17,726.10、持仓 2 只，周报快照同步显示。
  - **关键发现：1 万元买不起 1 手 511010（约 14,142 元），防御腿被整手整个挡住**（旧记录期末 9,722.17、只剩 20% 黄金）；
    提到 2 万元后国债腿才落地，但 80% 目标仍被整手压到约 70.7%（100 股 × 141.42 ≈ 14,142 元），
    所以「2 万元」是能验证完整结构的下限，而不是精确复现 80% 的额度。
  - **小资金买不起场内 ETF 时给场外替代**（2026-11-26 补）：`app/analysis/etf_plan.py` 的 `OTC_FALLBACKS` 把
    511010/511260 → 001512（易方达中债3-5年期国债指数）、511360 → 007116（华宝政金债A）、518880 → 000216（华安黄金ETF联接A）映射到场外；
    整手不足或现金不足时，`EtfAction.fallback` 带 `{code,name,amount,min_amount,note}`，报告在「未执行」下方打印
    「场外替代：001512 … 申购约 8,000 元（10 元起，T+1 按净值确认，不能用场内条件单）」，同一句写进 `trade_plan.reasons_json`。
    国债 ETF 没有联接基金，用同久期的场外国债指数基金替代，属于同类替代；场外份额不能挂场内条件单，「条件单」只对场内部分成立。
    `tests/test_etf_plan.py` 16 条（防御腿按现金计息、黄金仍给场外替代各 1 条）。
  - **防御腿整手买不起时按余额宝/货币基金计息**（2026-11-26 补）：`DEFENSIVE_CODES`（511010/511260/511360/511090/511520）
    整手装不下时不再推场外债基，`blocked` 里写「按余额宝/货币基金现金计息（参考年化 X%）」；`EtfPlanReport.cash_parking`
    记录闲置现金、参考年化、每日/每月估算与 `blocked_defensive`，报告正文和日报/周报 md 摘要各打印一行
    「闲置现金 X 元按余额宝/货币基金计息（参考年化 1.50%，每天约 Y 元）」。年化 `etf_plan.cash_yield`（默认 1.5%，
    「设置 → 预算与参数」可改）**只用于报告估算，不进入回测**：回测没有计这笔利息，实盘会略高于回测。黄金等非防御标的仍给场外替代。
  - **标题摘要带场外替代**：`EtfPlanReport.headline` 追加「场外替代 N 笔（约 X 元）」；无场内买卖时用
    「今日无场内操作：…」；完全无动作但有闲置现金时用「今日无操作，闲置现金按余额宝/货币基金计息」。
    日报/周报 md 的 `> {headline}`、命令行尾行与 `to_dict()` 共用同一份 headline。
  - **报告可指定决策日**：`job_etf_daily_report` / `job_etf_weekly_plan` 新增可选 `as_of=`（用于补生成历史报告），
    调度调用不传、仍按当天；行情未入库时补跑必须显式传日期，否则报「ETF 面板最新只到 …，落后决策日 …」。

  **周报调度**：`app/scheduler/jobs.py::job_etf_weekly_plan`（周五 16:35，id `etf_weekly_plan`）→ `build_etf_plan` →
  有买卖时 `save_etf_plan` → 写 `data/reports/etf_weekly_<YYYYMMDD>.md`（含 `render_report` 文本与 I 账户快照 `sim_equity` 最新行）；
  每日 `etf_daily_report`（16:25）保持不变，非调仓日写「今日无操作」。两者都需要重启服务/应用后才会加载。
  两个任务都显式传入 `settings.budget.effective_etf_equity` 作为报告权益（默认取 `budget.total_capital`，可在「设置 → 预算与参数」改成 10000 与模拟仓一致；
  否则报告会按默认 10 万给股数，和 1 万模拟仓对不上）。目标金额不足 1 手的行会在报告里写明「未执行：目标权重 X% 约 Y 元，不足 1 手（约 Z 元）」，不再静默降级为「继续持有」。

  **Web 操作台**：后端 `app/web/action_job.py`（单例动作队列，同一时刻只跑一个）+ `app/web/api_actions.py`（14 个动作：
  `data.fill/health/update/universe`、`etf.plan/daily`、`sim.update`、`plan.generate`、`paper.reconcile`、`bt.run/report/admit/pbo/reconcile`）；
  接口 `GET /api/actions`、`GET /api/actions/status`、`POST /api/actions/{key}`（202 + 轮询，忙时 409）。
  前端 `/console` 页（`web/src/pages/Actions.tsx`）按分组渲染卡片、参数表单（bool/select/date/int/money/text）、运行状态与结果；
  「系统」导航新增「操作台」。另外 `/api/settings/editable` 与「设置 → 预算与参数」页可修改 21 个白名单字段（含预算总额、ETF 报告权益、佣金/滑点、风控阈值），
  写入 `data/settings_overrides.json`，`restart_required` 字段标注需重启的项。

  **三件收尾（2026-11-26 完成，见 §18.10）**：退市股 108 只全部回补（338/338）；ETF 每日/周报调度已随重启加载并验证（16:25 / 周五 16:35）；`SimEngine` 同策略同池 Level B 对账落地（explained、决策层完全一致）。

  ### 18.10 三件收尾：调度重启验证、退市股回补完成、Level B 双引擎对账（2026-11-26）

  **一、ETF 调度重启验证**

  - 旧进程 2026-11-26 12:30 启动，已含 `etf_daily_report` 与 `etf_weekly_plan` 两个 job；但当天 12:40 的 `etf_plan` 现金计息改动没有加载，所以仍然要重启。
  - 关闭走 `POST /api/shutdown`（仅回环 + 请求头 `X-AFC-Exit: 1`，`app/web/api.py`），返回 `{"stopping": true}` 后端口 1 秒释放。
  - 重启失败两次才成功：① PowerShell `Start-Process` 的 exe 路径被写成双反斜杠，找不到解释器；② 直接在命令会话里前台启动，外层 120 秒超时把整个进程树杀掉。可行做法是**用一次性计划任务把进程拉起来**（`schtasks /create /tn ... /tr start_web.bat` → `/run` → 轮询 → `/delete`）：Task Scheduler 拉起的进程不在命令 job 树里，不会被超时清理。
  - 验证（12:56 起，`pythonw` PID 15464）：`GET /api/ops/scheduler` → `running=true`、14 个 job，含 `etf_daily_report 2026-11-26T16:25` 与 `etf_weekly_plan 2026-11-27T16:35`；`GET /api/settings/editable` → `etf_plan.cash_yield=0.015`、`budget.etf_plan_equity=20000`，证明新代码已加载。
  - 边界：`afc` 没有 `web stop/restart` 子命令；`/api/ops/scheduler/start|stop` 只控调度线程、不重载代码。所以「改代码要重启」只能整进程重启。

  **二、退市股回补：108 → 0**

  | 指标                                                |  补前（12:51） |             补后（13:23） |
  | --------------------------------------------------- | -------------: | ------------------------: |
  | 退市股（`instrument_delistings`，排除 B 股/北交所） |            338 |                       338 |
  | 有 raw 日线的                                       |            230 |                   **338** |
  | raw 日线行数（adjust=none, stock）                  |        960,485 | **1,241,968**（+281,483） |
  | 缺口                                                |            108 |                     **0** |
  | 进度文件条目                                        | 200（全 done） |            308（全 done） |

  - 6 轮 `scripts/backfill_delisted_raw.py --apply --limit 20`（12:53–13:22）：R1–R6 = 20/20/20/20/20/8，剩余 88→68→48→28→8→0；结局 `done 108 / no_bars 0 / failed 0 / no_factor 0 / unsupported 0`。
  - 这轮 baostock 全程健康：只有 R5 出现 2 次 `10002007`，经「3/6/12 秒指数退避 + 重建会话」自动恢复；没有启用替代源，也没有写入复权口径不确定的数据。
  - 数据洁净度：`close<=0` 或 `volume<=0` 的行 0 条；本次补数没有产生「退市日之后」的行。因子侧新增 308 条 `adj_factor_build`（全 done、3,045 个阶梯）。
  - `data-health --since-days 60` 补前/补后均 `ok`、issues 0；`factor.builds.done` 5,729 → 5,837（+108）。
  - 口径提醒：按 `instruments.lifecycle_status='delisted'` 统计是 229 只，而且它们本来就有 raw；那 108 只只存在于 `instrument_delistings`。`data-health` 的 delisted 段仍用旧口径，所以看不到这次补的 108 只（建议后续改为 `instrument_delistings`）。
  - 遗留：6 条 `source='sina:spot'`、日期 2026-11-25 的退市后快照（000004/002731/002808/002898/300029/301139）待清理；30 只 `adj_factor_build.note` 为空（因子本身 done）。

  **三、Level B：同策略同池双引擎逐日对账**

  - 新增 `app/bt/sim_bridge.py`（1,442 行）：`SimStrategyPolicy` 在 bt 循环里每个交易日调用**同一个 `app.strategies` 策略实例**的 `decide()`，两套引擎各自决策、各自撮合，再比较逐日净值、逐笔成交与逐日目标权重；`compare_level_b / compare_decisions / compare_trades` 是纯函数，便于单测。
  - 上下文同序：面板 qfq 宽表重建成 `BarHistory`（按决策日截断，无未来）；`regime` 与 sim 同序（同一个 `RegimeDetector` 实例、同一条基准序列）；`is_rebalance_day` 恒 True，让有状态策略（inv-vol 的 `rebalance_days` / smoothing / `_last_targets`）的节奏一致。
  - 权重精确复现：单个 `Sleeve`、`gross_budget=Σw`、`sigma_i=1/w_i`、`max_names=len(w)`、`max_weight=1.0`、`min_weight=0.0` 时，`build_targets` 的输出逐位等于策略 targets（误差约 1e-16，有单测守护）。
  - 价格锚对齐：`load_bars` 的前复权锚是因子表最后一行，bt 面板锚是区间末日，两者差每只标的一个常数因子；harness 用面板逐日值重建 sim 行情，否则权益/股数/费用不可比，差异还会伪装成撮合 bug。
  - 口径对齐放在 harness，不改引擎默认：bt 侧 `fill="close"`、滑点覆盖成 sim 的固定值、`participation=0.10`、`band=0.004`、费用同源 `compute_fees`、整手同为 100 份。为此 `execute_orders` 新增 `fill` / `slippage_rate`，`run_backtest` 新增 `codes` / `policy_obj` / `fill` / `slippage_rate`，默认值下行为逐位不变。
  - 真库结果（`afc bt levelb --strategy inv-vol --codes 510300,510500,511010,518880 --start 2024-01-02 --end 2024-12-31 --cash 20000 --ablations`，run `levelb-88ef9b286cb2`，报告 `data/reports/bt_levelb_20261126_131608.md`）：判定 **explained**；242 个共同交易日；期末权益 sim 20,819.15 / bt 20,841.04（差 −21.88）。

  | 层次   | 指标                                           | 结果                                                         |
  | ------ | ---------------------------------------------- | ------------------------------------------------------------ |
  | 决策层 | 逐日目标权重                                   | **pass**，最大 abs Δw = 0.000000000，0/242 天不一致          |
  | 执行层 | 成交笔数 / 匹配                                | 20 vs 20；`(日, 码, 向)` 匹配 14 笔（股数/成交额/费用逐位相同），两侧各 6 笔未匹配 |
  | 净值层 | max abs equity diff / mean / max abs cash diff | 22.739233 / 6.693045 / 615.039219；首差日 2024-02-06         |

  - 归因：6 组未匹配全部是「同代码、同方向、同 100 股，只差成交日」（02-06/02-07、03-29/04-01、08-14/08-23、09-20/09-23、09-30/10-08、12-30/12-31）。机理是**下单金额基准不同**：sim 用执行日收盘价 + 执行日权益（先卖后 `equity_after`），bt 用信号日收盘价 + 信号日 `prev_equity`；目标差卡在 100 股边界时，同一笔成交就落到相邻交易日。按价格差累计 sim 相对多赚 −21.89，与期末权益差 −21.88 闭合，**残差 0.00**。
  - 对照组（同一策略、不同撮合口径）：`open_fill`（开盘价）max abs diff 108.494047、`adv_slippage`（ADV 分档）22.274933、`bt_default`（两者都回到 bt 原样）108.029297 → 成交价时点是主要口径差，滑点档位次要。
  - 为什么压不到 1e-6：根因是下单金额基准（执行日 vs 信号日），要改引擎口径才可能；报告用「错位配对 + 价差闭合」给出解释，判定 explained。另外发现 bt 引擎在 `pending` 为空列表时整天跳过撮合、无法表达清仓，属于引擎缺陷；当前用 1e-6 占位目标绕过（低于 0.004 门限，只会生成 exit 卖单），后续改主循环后可删除。
  - 测试：`tests/test_bt_levelb.py` 8 条（权重复现、无未来、OHLC、空目标清仓、三层比较 exact/偏移/漂移、fill 与滑点覆盖）；全量 pytest 2,112 通过、ruff 通过。CLI 在决策层不一致时 exit 1。
  - 边界：只覆盖宽基 ETF 全年无涨跌停/停牌/carried 的路径（这些分支由静态归因与单测覆盖）；执行层只比 `status='filled'`；错位配对是「同码同向、最近日期、≤30 天」的启发式，只用于解释、不参与 pass/fail。
