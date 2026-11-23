# 模拟仓「条件单跟单」闭环设计（2026-11-17）

用户原话：

> 模拟仓功能优化一下，比如自动在前一天自动采用你的条件单推荐，然后第二天我打开程序
> 更新数据后自动根据条件单操作，这样即使我不使用真钱投入，也能试出策略是否可用，
> 也可以试出策略哪里不足。

目标：把**系统自己给出的条件单推荐**（`trade_plan`）拿去纸面跟单，形成
「T-1 日冻结条件单 → T 日更新数据后自动按条件单成交 / 拒单 → 台账与诊断暴露策略短板」
的闭环。全程只读本地行情、只在模拟账户里记账，**不下真单、不接券商**。

---

## 1. 现状与缺口（只读核查证据）

| 事实 | 证据 |
| --- | --- |
| 条件单推荐已落库，字段齐全 | `trade_plan` 现有 7 条（`plan_date=2026-10-16`，股票 3 / 基金 4，`action=buy`），`entry_trigger`/`entry_limit`/`stop_price`/`shares`/`weight`/`expires_on` 全部有值；`take_profit_json` 为两档阶梯；`exit_rules_json`/`trailing_json` 为 NULL |
| 模拟仓**不消费**这些条件单 | `app/strategies/registry.py` 只注册 trend-guard / inv-vol / dual-momentum / risk-overlay / news-event；`SimRunner.accounts()` 装配 A/B/C（+ 闸门通过的 D）。没有任何账户读 `trade_plan` |
| 引擎是「目标权重」模型 | `SimEngine.step()`：T 日 `strategy.decide()` 给目标权重 → T+1 日 `_execute()` 按权重差下单，成交价 = 当日收盘价 ± 滑点（`_fill_buy`/`_fill_sell` 的 `reference = snap.close`） |
| 推荐兑现追踪只回放、不建仓 | `app/analysis/plan_tracking.py::track_plans/track_one/_track_structured` 回放触发价/止损/止盈，输出胜率与盈亏因子，但**没有现金、没有 T+1、没有整手约束、没有权益曲线** |
| 开机补跑顺序：模拟仓在计划之前 | `app/scheduler/jobs.py:172-203`：sync → 消息面 → **模拟仓** → 分析补全 → **计划补全** |

结论：缺口不是「模拟仓不会自动跑」（`job_sim_update` 16:15 + 开机补跑 + 完整流水线都已存在），
而是**模拟仓跑的不是给用户的建议**。用户无法用现有 A/B/C 账户回答「我照你的条件单做，到底行不行」。

顺序缺口尤其关键：T 日开机时计划补全排在模拟仓之后，若把「采纳」绑在计划生成之后、
把「执行」绑在策略决策日当天，T 日生成的计划会被 T+1 日的决策错过，永远晚一天。
本设计用「**冻结快照 + 执行日严格晚于计划日**」把两件事解耦（见 §3）。

---

## 2. 账户与配置

新增 **E 账户 · 条件单跟单**，A/B/C/D 的行为与历史结果**逐位不变**。

`app/config.py::SimulationSettings` 增加：

```yaml
simulation:
  advice_follow:
    enabled: true            # 默认开启（用户明确要求自动跟单）
    account_id: E-advice
    name: E · 条件单跟单
    initial_cash: 100000     # 见下方「资金规模」说明
    auto_adopt: true         # 自动采纳 trade_plan 推荐，无需人工确认
    max_positions: 8         # 同时持有的条件单标的数上限
    per_position_cap: 0.20   # 单标的占模拟权益上限
    max_invested: 0.95       # 总仓位上限（留现金应对赎回/费用）
```

资金规模默认 10 万而不是 `cash_per_strategy` 的 2 万：条件单头寸是按
`weight ≈ 4.8%` 推导的，2 万账户每笔只有 960 元，高价股会大量撞上「不足 1 手」，
**拒单会被资金规模主导，掩盖策略本身的问题**。10 万量级与推荐头寸推导所用的组合规模同量级，
且该值可配置；诊断面会把「资金/整手约束拒单」与「触发价未达到」分开计数，两者含义不同。

E 账户装配条件：`simulation.enabled` 且 `advice_follow.enabled`。
它**不需要** `research_trial` 闸门（那不是新因子策略，而是把已有推荐拿去纸面执行）。

---

## 3. 闭环口径（核心）

### 3.1 采纳 = 冻结快照

`app/sim/advice.py::adopt_plans(settings, account_id, as_of, *, existing=None, since=None)`：

* 读 `trade_plan` 中 `plan_date <= as_of`、`blocked IS NULL`、
  `entry_trigger > 0`、`action IN ('buy','add')` 的行；
* **不按 `status` 过滤**（口径修订，证据见下）。`status` 是台账/追踪的**可变产物**，
  不是"这条推荐在生成时是否成立"的判据：
  - `plan_tracking._persist_outcomes` 会把超过 `expires_on` 的计划写成
    `status='expired'`（`plan_tracking.py:830` 产出 `expired_plan`、`:1234` 回写）；
  - `mark_plan_executed` 会把用户手工确认执行的计划写成 `status='done'`（`:1168`）。

  若按 `status='pending'` 采纳，则：① 用户几天没开程序、追踪先把计划判过期，
  E 账户就**永远采纳不到那批历史推荐**（静默漏样本，实验直接空转）；
  ② 用户在真实台账里点了"已执行"，模拟仓反而不跟了——而模拟仓的目的正是
  "**不投真钱也要试出策略可用不可用**"，样本不该随真实操作而变。
  过期与否由 E 自己的 `expires_on` 判定（§3.3），与追踪报告各算各的、互不污染。
  生成时就该排除的只有 `blocked`（闸门判定不可执行）与无触发价/非买入动作。
* 逐条写入 `sim_advice_order`，**把条件单参数快照下来**（触发价/限价/止损/止盈阶梯/
  吊灯/时间止损/有效期/建议权重）。此后 `trade_plan` 再怎么改，已冻结的单不变——
  这是「可复现」的前提；
* 幂等：唯一键 `(account_id, plan_id)`，重复采纳不产生第二张单（`do_nothing=True`，
  **绝不覆盖已冻结参数**）；
* 同一标的已有未平仓条件单时，新推荐记为 `cancelled`，原因写明「已持有该标的的条件单」；
* **只读 `trade_plan`，绝不回写**（那是用户真实计划的台账，`outcome_source='actual'`
  的双轨记账不能被模拟污染）。

采纳时机：**逐日采纳**，由 `SimEngine.run(..., on_before_day=hook)` 在每个交易日
`step()` 之前回调 `SimRunner._advice_hook`，`as_of` = 当天。
`since` = 已冻结单据里最大的 `plan_date`（采纳水位），把每天的查询缩到"新推荐"；
`existing` 传引擎内存里的单据列表，新单直接追加进去，采纳与执行共用同一份真相。

为什么不能"开跑前一次性全采纳"：同一标的会在不同日期被反复推荐，一次性全采纳会把
后来那些全判成「重复标的」而作废——尽管按时间顺序前一张单早已平仓。逐日采纳让去重
发生在正确的时间点上，**回测与日常增量因此同口径**。

执行侧另有 `plan_date < T` 守卫（§3.2），所以计划生成排在模拟仓之前还是之后都不影响
正确性：当天生成的推荐当天冻结、次一交易日起才可成交。

### 3.2 执行日严格晚于计划日（无前视）

`step(T)` 只消费 `plan_date < T` 的冻结单。计划是 T-1 日收盘后生成的，
T 日才有它的行情——这与引擎既有「D 决策 / D+1 成交」约定一致，
也与 `plan_tracking.track_one` 的「从计划日的下一个交易日开始观察」一致。

`plan_date == T` 的单**当天绝不成交**（当天收盘后才生成，当天不可能挂单）。
这条由纯函数 + 单测锁住。

### 3.3 入场触发判定（与 `plan_tracking` 同源）

| 情形 | 判定 | 成交价 |
| --- | --- | --- |
| 当日无行情 | 不成交，保持 pending | — |
| 场内（股票/ETF）`low <= entry_trigger` | 触发 | `open < trigger` → 开盘价（跳空低开）；否则触发价 |
| 场外基金 `close(净值) <= entry_trigger` | 触发 | 当日净值（基金只有一个价，不存在跳空） |
| 触发但成交价 > `entry_limit` | 不成交（限价单不保证成交） | — |
| `T > expires_on` 仍未触发 | `expired` / `not_filled` | — |

**没成交不是亏损**：过期未触发的单不计入胜率分母，诊断面单列。

### 3.4 出场状态机（与 `_track_structured` 同顺序）

对已成交的单，逐日推进（状态落库，跨进程可续）：

1. **止损优先**：`stop_confirm='intraday'` 时 `low <= effective_stop`；
   `'close'` 时 `close <= effective_stop × (1 − buffer)`。
   跳空低开（`open < stop`）按开盘价结算——实盘不可能成交在止损价上。
   同日既触止损又触止盈，按**止损**记（日线无法判断先后，取最坏情况）。
2. **逐档止盈**：`high >= tier.price` → 卖 `sell_fraction`；
   跳空高开按开盘价（比止盈价更好）。每档后 `effective_stop` 上移到该档 `stop_after`。
   `exit_rules_json` 缺失时（现有 7 条计划即如此）退化为**首档全平**，
   与 `track_one` 旧计划口径一致，并在单据 notes 里写明这一退化。
3. **吊灯离场**：`close <= running_max − trailing_distance`（`trailing_json` 给出才启用；
   `holding_mode='long_term'` 不启用）。
4. **时间止损**：`bars_held >= max_holding_days`（`resolve_execution(settings).max_holding_days`，
   默认 None = 关闭；`long_term` 不启用）。

未触发任何出场规则就**继续持有**（模拟仓不像追踪报告那样在观察期末强制结算），
浮动盈亏单独披露。

### 3.5 约束与成本（沿用既有撮合层，不另造一套）

* `OrderGuard.plan_buy/plan_sell` 负责 T+1 可卖、整手（基金 0.01 份）、涨跌停近似判定、
  停牌、最小交易金额、现金不足；被拒原因原样进 `skipped_json`，台账显式呈现。
* **T+1 与条件单的交互**：当日触发买入、当日又打到止损时，卖单会被
  「无可卖份额（T+1）」拒掉，次日再评估。这是真实约束，追踪报告没有建模，模拟仓必须有。
* **日内三段顺序（实现口径，必须显式写明）**：`_execute_advice` 按
  ① 先评估**昨日及以前已成交**单的出场 → ② 再评估待触发单的入场 →
  ③ 对**当天刚成交**的单再跑一次出场评估。
  第 ③ 段不是冗余：若只做 ①②，"当天买入当天打到止损"会因为出场先于入场而
  **完全不出现在台账里**，看起来像"这一天什么都没发生"。加上 ③ 之后，它会以
  「T+1 无可卖份额」拒单的形式显式留痕——这正是**止损给得太近**的策略短板证据，
  是用户要的"试出策略哪里不足"，不能静默吞掉。
* **止损确认口径统一取 `resolve_execution(settings)`**（默认 `stop_confirm='intraday'`、
  `buffer=0.003`），冻结进单据。默认值下与 `track_one` 旧计划口径逐位一致；
  用户改成 `'close'` 时两边一起改，不产生第二套口径。
* 费用走 `compute_fees`（佣金/印花税/过户费/申赎费/按 FIFO 批次的赎回费），
  与 A/B/C 账户同一套。
* **条件单成交不另叠滑点**：成交价就是触发价或跳空开盘价，
  再叠 5bp 会重复惩罚（与 `plan_tracking._fee_adjusted_return` 的口径一致）。
  实现上给 `OrderGuard.plan_*` 与 `engine._fill_*` 增加可选 `reference_price`，
  并用 `slippage_rate=0` 的成本副本；`reference_price=None` 时行为与现在逐位相同。

### 3.6 头寸缩放

`target_amount = plan.weight × 当前模拟权益`，再依次夹到：
单标的上限 `per_position_cap × equity`、总仓位剩余空间 `max_invested × equity − 已投市值`、
可用现金。`weight` 缺失时退化为等权 `1 / max_positions`（写明假设）。
持仓数达 `max_positions` 时新单被拒，原因显式记账。

---

## 4. 数据模型

迁移 `021_sim_advice_order.sql`（幂等 `IF NOT EXISTS`，附 `rollback/021_down.sql`）：

```
sim_advice_order(
  id, account_id, plan_id, plan_date, kind, code, name, asset_type,
  entry_trigger, entry_limit, stop_price, take_profit_json, exit_rules_json,
  trailing_distance, max_holding_days, stop_confirm, stop_confirm_buffer,
  plan_weight, plan_shares, plan_amount, expires_on, holding_mode,
  status,            -- pending/filled/closed/expired/cancelled
  outcome,           -- not_filled/stopped/taken_profit/trailing_exit/time_stop/duplicate/rejected
  target_amount, fill_date, fill_price, filled_shares,
  tier, effective_stop, running_max, bars_held, remaining_fraction,
  resolve_date, resolve_price, cost_basis, realized_pct, realized_amount, fees,
  reject_count, last_reject_reason, last_eval_date, adopted_at, notes,
  UNIQUE(account_id, plan_id)
)
```

`cost_basis` = 买入成交额 + 买入费用，是 `realized_pct` 的分母。实现时补上这一列：
模拟仓的收益率必须按**真实现金流**算（`Σ(卖出净回款 − 对应比例的买入成本) ÷ 买入成本`），
而不是追踪报告那种「分档加权毛收益折算等效结算价」——后者是为了复用
`_finalize` 的扣费口径，模拟仓有真实成交与费用流水，不需要等效价。

`app/models.py` 同步声明（`scripts/check_schema.py` 会校验模型与库不漂移）。
账户/持仓/成交/决策/权益仍用既有 `sim_account`/`sim_position`/`sim_trade`/
`sim_decision`/`sim_equity`——因此**模拟仓页、台账页、标的详情页、绩效对比、
收益率双口径全部自动适用 E 账户**，不需要新造展示链路。

---

## 5. 集成点（最小改动面）

| 文件 | 改动 |
| --- | --- |
| `app/sim/advice.py`（新） | 冻结/采纳、触发与出场纯函数、单日执行、诊断聚合、短板判定 `strategy_weaknesses` |
| `app/strategies/advice_follow.py`（新）+ `registry.py` | 注册 `advice-follow` **占位策略**：账户装配/恢复都走 `build_strategy(name)`，必须有注册名；`decide()` 返回空目标，引擎对本策略走条件单分支，**不会把空目标当清仓信号** |
| `app/sim/engine.py` | `step()` 对 advice 账户走条件单执行分支（日内三段，见 §3.5）；`_fill_buy/_fill_sell` 增加 `reference_price`/`costs`；`_persist_day` 同事务落条件单状态；`restore_pending_decisions` 跳过 advice 账户（它不用目标权重接力）；`run()` 增加 `on_before_day` 回调；`load_advice_orders`/`advice_orders` 装载与共享单据 |
| `app/sim/broker.py` | `plan_buy/plan_sell` 增加可选 `reference_price`（默认 None = 现行为） |
| `app/sim/runner.py` | `_with_advice_account` 装配 E；`advice_codes()` 把推荐标的纳入行情装载（`universe_of` 对 E 不退回 `default_universe`）；`advice_start()` 让 E 首次起点=最早推荐日（否则上千天补跑会撞上限并**整批拦掉 A/B/C**）；`_advice_hook` 逐日采纳；`reset_accounts` 一并清 `sim_advice_order` |
| `app/config.py` | `AdviceFollowSettings` + `SimulationSettings.advice_follow` |
| `app/web/api_evidence.py` | `GET /api/sim/advice?account=` → 单据生命周期 + 诊断 |
| `web/src/pages/Sim.tsx` + `components/evidence/AdviceFollowCard.tsx`（新） | 「条件单跟单」卡片：诊断 KPI + 短板清单 + 单据表（含被拒/过期原因）；类型契约 `types/pages.ts`、取数 `lib/api.ts::simAdvice` |
| `app/cli.py` | `afc sim advice [--account] [--no-notes]` 查看诊断与台账（**采纳由逐日 hook 自动完成，不需要手工命令**）；`sim run` 无需新参数 |
| `config.example.yaml` | 新增 `advice_follow` 段与注释 |

自动执行触发点**复用现有三处**，不新增调度：开机补跑 `job_startup_backfill`、
每交易日 16:15 `job_sim_update`、手动完整流水线 `job_full_pipeline`。
用户「第二天打开程序更新数据」走的就是开机补跑：sync 完成后模拟仓推进，
E 账户按昨日冻结的条件单自动成交/拒单。

---

## 6. 诊断口径（回答「可用吗 / 哪里不足」）

按账户聚合 `sim_advice_order` + `sim_trade`：

* **采纳 / 触发 / 未触发**：采纳条数、已成交条数、触发率 = 已成交 ÷（已成交 + 过期未触发），
  过期未触发单列并标注「没成交不是亏损」。
* **拒单分类**：资金/整手/最小金额一类，T+1 一类，涨跌停/停牌一类，仓位/持仓数上限一类，
  限价未满足一类。分类计数直接指出短板是「策略价格给得不现实」还是「账户规模不够」。
* **已平仓结局分布**：止损 / 止盈 / 吊灯 / 时间止损 各几条。
* **胜率、盈亏因子、期望收益**：只用**已平仓**单据；
  期望 = 胜率 × 平均盈利 − (1 − 胜率) × 平均亏损；盈亏因子 = Σ盈利 ÷ Σ亏损。
* **费用拖累**：费用合计 ÷ 成交金额，以及「毛收益 vs 扣费收益」的差。
* **持仓中**：条数与浮动盈亏（不与已平仓混算）。
* **样本量提示**：已平仓 < 30 条时明确写「样本不足，不足以判定策略可用」，
  与本项目 OOS 披露口径一致（不拿小样本胜率当结论）。
* 账户级收益率/回撤/夏普仍由 `sim.metrics` 给出，与基准对比在既有绩效对比表里。

### 6.1 短板判定：显式规则 + 性质分级（已实现）

「哪里不足」不靠人读数字猜，由纯函数
`app/sim/advice.py::strategy_weaknesses(...)` 按显式阈值判定，输出
`{code, label, detail, kind}` 列表；`diagnose()` 同时返回 `weakness_kinds`
（`WEAKNESS_KINDS` 的中文标签）供 CLI 与前端共用。

**性质分级是诚实边界**，不是排版：

| kind | 中文 | 样本要求 | 含义 |
| --- | --- | --- | --- |
| `structural` | 结构性事实 | 无（小样本也成立） | **机制**问题：费用吃光毛利、止损近到当日触发、账户撑不起仓位 |
| `statistical` | 统计结论 | `closed_count >= MIN_CLOSED_SAMPLE`（30） | 胜率/期望/盈亏因子层面的判断，样本不足时**一律不输出** |
| `insufficient` | 样本不足 | — | 「还测不出来」，**不是**「策略无效」 |

规则表（阈值即代码，改动须同步本表与单测）：

| code | 触发条件 | kind | 指出的短板 |
| --- | --- | --- | --- |
| `no_closed_sample` | `adopted > 0` 且 `closed == 0` | insufficient | 尚无已平仓样本，无法判定 |
| `fee_erosion` | `gross_realized > 0` 且 `realized_amount < 0` | structural | 进出场距离相对交易成本过窄 |
| `stop_too_tight` | `reject_by_class['t1'] > 0` | structural | 止损距离小于日内波动，当日买入当日触损、T+1 卖不掉 |
| `size_too_small` | `reject_by_class['cash_lot'] >= 2` | structural | 单标的目标金额相对账户规模过小 / 高价股不足一手 |
| `low_fill_rate` | `fill_denom >= 5` 且 `fill_rate < LOW_FILL_RATE`(0.5) | structural | 触发价太远或有效期太短，推荐停留纸面 |
| `all_stopped` | `closed >= 3` 且 `outcomes['stopped'] == closed` | structural | 止盈阶梯相对止损过远，或入场选在回落途中 |
| `negative_expectancy` | `closed >= 30` 且 `expectancy < 0` | statistical | 期望收益为负 |
| `low_win_rate` | `closed >= 30` 且 `win_rate < 0.4` | statistical | 胜率过低 |
| `profit_factor_below_one` | `closed >= 30` 且 `profit_factor < 1.0` | statistical | 盈利总额盖不住亏损总额 |

两条实现纪律：

* `gross_realized` 由 `realized_net + fees_paid` 反推。**毛盈亏本身为负时不报
  `fee_erosion`**——那是选股/择时问题，不是费用问题，混报会把根因指错。
* 纯函数：不读库、不取当前日期，同输入同输出；每条规则的边界（4 vs 5 样本、
  2 vs 3 已平仓、1 vs 2 次资金拒单、29 vs 30 条统计闸）都有单测锁住。

---

## 7. 明确不做

* 不下真单、不接券商、不改 `trade_plan` 任何字段。
* 不改 A/B/C/D 账户的策略、参数与历史结果。
* 不启用 Tier C（PE/PB/ROE 基本面）——仍需用户拍板。
* 不统一各路径年化/夏普口径（`TRADING_STANDARDS §12` 已记录为已知设计差异）。
* 不新增调度任务、不改 cron 时刻。

---

## 8. 验证计划

1. 纯函数单测：入场触发（含跳空/基金/限价未满足/过期）、出场优先级（止损优先、
   逐档止盈、吊灯、时间止损）、`plan_date < T` 无前视守卫、头寸缩放与上限。
2. SQLite 镜像集成测试（沿用 `test_sim_cross_process.py` 手法）：
   冻结 → 次日成交 → 现金/持仓/T+1 正确；**每日一进程**与单进程连跑结果一致；
   重复推进幂等（不重复成交、不重复采纳）；`persist=False` 不落库。
3. 全量 `pytest`、`ruff check app/ tests/ scripts/`、`tsc -b && vite build`、
   `scripts/check_schema.py`、`scripts/verify_pages_contract.py`、
   `scripts/audit_api.py`（含新端点）。
4. 真实库端到端：用现有 7 条 `2026-10-16` 条件单，把 E 账户推进到行情水位，
   核对成交/拒单/过期与 `plan_tracking` 回放结论方向一致；浏览器实测 Sim 页新卡片与台账。
5. 文档同步（本文件 + `docs/PLAN.md` + `config.example.yaml` 注释），清理临时产物。

---

## 9. 已交付面（2026-11-17 实测）

### 9.1 三个消费入口，同一份诊断

| 入口 | 位置 | 内容 |
| --- | --- | --- |
| HTTP | `GET /api/sim/advice?account=`（`app/web/api_evidence.py`） | `{account, config, diagnostics, orders, labels}` 五键信封。**未装配 E 账户时同样返回完整结构 + `config.enabled=false`，不是 404**——前端才能区分「没开」与「坏了」 |
| CLI | `afc sim advice [--account] [--no-notes]` | 账户水位/权益 → 单据流转 → 触发率 → 已平仓样本（含 ⚠ 样本不足）→ 拒单分类 → 持仓浮盈 → 策略短板（带性质徽章）→ 单据台账 → 逐单说明 → 口径说明 |
| 前端 | `web/src/components/evidence/AdviceFollowCard.tsx`，挂在 `web/src/pages/Sim.tsx` | 6 个 KPI + 样本不足横幅 + 短板清单（按 kind 着色）+ 拒单提示 + 持仓浮盈 + 单据表 + `<details>` 逐单说明 |

`labels`（`status` / `outcome` / `reject` 三组中文标签）由后端常量
`STATUS_LABELS` / `OUTCOME_LABELS` / `REJECT_CLASSES` 提供，CLI 与前端共用，
避免两处各写一套译名。类型契约在 `web/src/types/pages.ts`
（`AdviceFollowPayload` / `AdviceDiagnostics` / `AdviceOrderRow` / `AdviceWeakness`），
取数在 `web/src/lib/api.ts::simAdvice`。

### 9.2 实现期发现：共享序列化器按**列名**强转，会吃掉标签

`app/web/api.py::_jsonable(key, value)` 是按**键名**决定类型的：
`key == "id"` → `int()`、`key in _PLAN_NUMERIC` → 有限化、`key == "filled"` → `bool()`。
`api_pages.py::_clean` 先递归 dict/list 再调它。

于是 `labels.status.filled`（值为中文「已成交（持仓中）」）被 `bool()` 变成 `true`，
前端会把一个布尔值当中文标签渲染。这是真实缺陷，不是理论风险：
`trade_plan.filled` 是布尔列，规则本身没错，错在**标签字典复用了同名列**。

处置（最小改动面）：`sim_advice` 路由里把 `labels` 单独构造成显式 `str→str`
字典、**不过 `_clean`**，并就地写明根因；**不改共享序列化器**——那条规则对
`trade_plan.filled` 是正确的，改它会波及所有既有端点。
回归由 `tests/test_sim_advice.py::TestAdviceApi::test_status_labels_stay_strings` 锁住
（走真实 `advice_report` → 真实路由 → 真实序列化，断言标签仍是字符串）。

配套踩坑记录：HTTP 层测试的 SQLite 镜像必须
`create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)`。
`TestClient` 在 portal 线程里跑 ASGI，默认内存库每连接一份，app 线程看到的是空库
（表现为 500 / `no such table`），与 `tests/test_web_api.py` 既有手法一致。

### 9.3 真实库端到端结论（7 条 `2026-10-16` 推荐）

E 账户推进到行情水位 **2026-11-16**，权益 99,820.97 / 初始 100,000.00（−0.18%）：

| 项 | 实测 |
| --- | --- |
| 单据流转 | 采纳 7 → 已平仓 3 / 过期作废 4 / 在挂 0 / 持仓中 0 / 撤销 0 |
| 触发率 | 42.9%（3/7）；4 条过期未触发**不进胜率分母** |
| 已平仓样本 | 3 条，胜率 0.0%、盈亏因子 0.00、期望收益率 −1.25% |
| 盈亏拆解 | 已实现 **−179.03 元** = 毛盈亏 **+10.54 元** − 费用 **189.56 元**；换手 28,766.68 元、费用占比 0.66% |
| 拒单 | 2 次，全部为「T+1 可卖限制」（110022 / 161725 于 2026-10-21 当日买入当日触损，次日 2026-10-22 才卖出） |
| 短板判定 | **4 条结构性事实**（`fee_erosion` / `stop_too_tight` / `low_fill_rate` / `all_stopped`）+ **0 条统计结论**（3 < 30，样本闸生效）+ ⚠ 样本不足横幅 |
| T+1 留痕 | `sim_decision.skipped_json` 里能查到 2026-10-21 的拒单原文，证明 §3.5 第 ③ 段出场评估确实落库 |
| A/B/C 隔离 | 三账户水位与历史结果未被本次推进改动 |

**这就是用户要的答案**：不投真钱也能看出——毛收益其实是正的（+10.54 元），
是**交易费用把毛利全部吃掉**（189.56 元），且止损近到当日就触发、多数推荐根本没成交。
短板是机制层面的，3 条样本就足以成立；而「胜率 0%」这种统计结论被样本闸拦住，
没有拿小样本当结论。

### 9.4 验证结果（全绿）

| 检查 | 结果 |
| --- | --- |
| `python -X utf8 -m pytest -W ignore -q` | 退出码 0；**1600 项用例 / 69 个文件**，其中 `tests/test_sim_advice.py` **83 项**（含 `TestStrategyWeaknesses` 16 项、`TestAdviceApi` 5 项） |
| `ruff check app/ tests/ scripts/` | All checks passed |
| `cd web && npm run build`（`tsc -b` + vite） | ✓ built in 1.53s，`Sim-5GzUu2GY.js` 17.58 kB |
| `scripts/check_schema.py` | 29 张表与 `app/models.py` 完全一致（迁移 001–021） |
| `scripts/verify_pages_contract.py` | 合计 **44 项，失败 0 项**；含新增 `[PASS] 模拟仓·条件单跟单 /api/sim/advice keys=5` |
| `scripts/audit_api.py --base http://127.0.0.1:8899` | 探测 **53 个 GET 接口：失败 0、慢于 5s 的 0**（仅缺参接口的预期 400） |
| 浏览器实测（`/app/sim`） | 启用态：6 KPI / 7 行单据 / 4 条短板 / 样本不足横幅，主表 5 个账户；停用态（浏览器内 fetch 打桩）：显示「未启用」+ 解释性空态。两态控制台均无 error/warn，打桩已移除并确认真实数据回归 |

注意 SPA 是 `BrowserRouter basename="/app"`，页面地址是 **`/app/sim`**，不是 `/app/#/sim`；
React Query `staleTime=30s` 会跨 SPA 导航缓存打桩响应，验证停用态后需硬刷新才能清掉。