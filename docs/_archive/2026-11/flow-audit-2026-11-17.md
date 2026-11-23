# 全功能与功能流程审查 · 2026-11-17

> 触发：用户「再从多角度审查一下所有功能和功能流程，优化一下」。
> 方法：只读检索 + 只读 SQL + 真实数据源对拍 + 三路并行代码审查，
> 每条缺陷都给「触发条件 / 观测证据 / 根因位置」。
> 口径变更遵循「先改文档 → 再改代码 → 再重跑受影响评测」。

---

## 0. 一句话结论

**数据层在静默丢数，而水位与简报都说「已完整」；价值链的自动链路又只同步自选池，
于是「选股 → 条件单 → 模拟仓跟单」整条链停摆了一个月。**

前者让所有结论建立在有洞的价格序列上，后者让新结论根本产不出来。
两者都必须先修，其余优化才有意义。

---

## 1. P0-A：内部空洞被判定为「已覆盖」，水位永久越过缺失日

### 观测证据（可复现，非历史遗留）

本轮为测量同步吞吐，对 30 只停在 `2026-10-19` 的个股做了一次增量同步。
同步简报报 `成功 30 / 失败 0 / 写入 600 行`，水位全部推到 `2026-11-17`、
`last_error = None`。随后 `afc quality` 报出：

```
缺失交易日：50 条
  001201  prev_date 2026-10-19 -> trade_date 2026-10-21  missing_days 1
  001202  prev_date 2026-10-19 -> trade_date 2026-10-21  missing_days 1
  ...
```

`2026-10-20` 在 `trade_calendar` 里 `is_open = True`。直接向数据源核对该日：

| 代码 | 数据源返回 2026-10-20 | 库里是否有 | 水位 | last_error |
|---|---|---|---|---|
| 001201 | ✅ close 14.51 / volume 149821 | ❌ 无 | 2026-11-17 | None |
| 001202 | ✅ close 13.60 / volume 29752 | ❌ 无 | 2026-11-17 | None |
| 600011 | ✅ close 7.48 / volume 1083551 | ❌ 无 | 2026-11-13 | None |

**不是停牌**——源有数据，是我们没写进去，而且系统认为已经补齐了。
001201 的收盘序列因此从 10-19 的 14.06 直接跳到 10-21 的 15.96。

全库规模（水位已过该日、前后都有行、该日无行）：

| 交易日 | 内部空洞标的数 |
|---|---|
| 2026-10-19 | **78** |
| 2026-10-20 | **66** |
| 10-16 / 10-21 / 10-22 / 11-13 / 11-16 | 0 |

### 根因

`app/data/sync.py:645-657`：

```python
stored_max = self._stored_max_date(...)      # ← 在 _write_rows 之后读，已经是新最大值
covered = set(fetched_dates)
if stored_max is not None:
    covered |= {d for d in missing if d <= stored_max}   # ← 把全部缺口都判成已覆盖
tail_missing = [d for d in missing if d not in covered]  # ← 恒为空
```

`stored_max` 取的是**写入之后**的最大日期。只要本次返回的数据覆盖到缺口最后一天，
`missing` 里**所有**日期都 `<= stored_max`，于是内部空洞一律被判为「已覆盖」，
水位推到 `target`、`error=None`、`status=ok`，**此后再也不会回补**。

注释里写的意图是「库里已有的 + 本次拿到的并集」，但实现用「≤ 最大值」代替了
「真实存在的日期集合」——这两者在有内部空洞时不等价。

### 修复口径

`covered` 必须由**真实存在的日期**构成，不能用最大值推断：

```
covered = 本次返回的日期集合 ∪ 库里该 (code, adjust) 在缺口区间内真实存在的日期集合
```

后者一次索引范围查询即可（缺口通常 1~20 天），成本可忽略。
修好后内部空洞会让 `tail_missing` 非空 → 走「缺尾多天保守推进」分支，
水位停在真正有数据的地方，下次继续补。

**存量空洞需要显式修复**：对已确认的 78 + 66 只标的按缺口日定向回补，
不整表重拉（最小爆炸半径）。

### 落地时又挖出的三条同源路径（同一个「越过空洞」错误的其它出口）

改完 `covered` 之后水位仍然会越过空洞，因为下游还有三个分支各自绕过了它：

| # | 位置 | 错误行为 | 修法 |
|---|---|---|---|
| 1 | 定向回补的 `else` 分支 | 注册器**请求失败时返回 FetchResult 而不是抛异常**，所以 `try/except/else` 的 `else` 照样执行，把缺口日记成「源确认没有」 | 只在 `patch_rows or patch.no_data` 时才认定 `proven_absent` |
| 2 | 披露延迟判定 `len(blocking) == 1` | **单个内部空洞**也满足「只剩一天」，被当成「源尚未披露最新一天」→ 水位跳到 target | 追加 `blocking[0] == missing[-1]`：只有缺的那一天**正好是最后一天**才算披露延迟 |
| 3 | 缺尾多天分支 `max(latest_in_data, missing[0])` | 取两者较大值，等于允许跨过中间的空洞 | 水位 = **第一个未证实缺口的前一个开市日** |

三条都补了回归（`tests/test_sync.py::TestInteriorHole`）。
「内部空洞」这一类缺陷的正确判据是「**这一天真的在库里 / 真的被源否认**」，
任何用「最大值」「只剩一天」「较大值」代替这个判据的写法都会重新打开同一个洞。

---

## 2. P0-B：传输故障被包成「无数据」，失败也推进水位

### 根因链（三处）

1. `app/data/sources/baostock_source.py:136-137`：`except Exception` 一律
   转成 `NoDataError`——网络中断、登录失效、超时都算「无数据」。
   `:162-163` 把 baostock 的**任意非 0 error_code** 也转成 `NoDataError`。
   `app/data/sources/akshare_source.py:161` 同型。
2. `app/data/sources/base.py:622-629`：`NoDataError` 记 `no_data=True`
   且**不计入熔断**（这个设计本身是对的：北交所 920xxx 三源全无数据，
   不该把好源熔断掉）。
3. `app/data/sync.py:590`：`if not rows:` **从不读 `fetch_result.no_data`**，
   只按「缺口离现在多近」分档。缺口全是较早日期的那一档（`:620-623`）
   直接 `_advance_watermark(..., target, no_data=True)`。

合起来：**源全线故障时，历史缺口被推到 target，成为永久空洞，
简报记为「无数据」不算失败，熔断也不触发。** 这违反 README 的
「出错不推进水位」契约。

### 修复口径

区分两件事，判据锚定**行为本身**：

| 情形 | 异常类型 | 水位 | 熔断 |
|---|---|---|---|
| 源明确回答「没有这只标的的记录」 | `NoDataError` | 按现有两档推进 | 不计 |
| 请求失败（网络/登录/超时/系统错误码） | `SourceError` | **不动**，走 `_mark_failure` | 计入 |

`_sync_one` 在 `not rows` 时先判 `fetch_result.no_data`：
为 False（即所有源都是真失败）→ `_mark_failure`，不推进水位。

---

## 3. P0-C：写入成功也累加退避计数，三天后永久跳过

### 观测证据

```
code 000411  data_type fund_nav  last_date 2026-11-13
last_success_at 2026-11-16 00:01     retry_count 3
last_error 「无数据：…缺口含最近交易日 2026-11-16，水位保持在 2026-11-13 以便下次重试」
```

`000411` 是**自选池里的基金**（`watchlist.funds` 8 只之一）。
它最近成功过，却因 `retry_count = 3` 命中 `sync.py:552` 的退避闸门被永久跳过，
净值停在 11-13，而其余自选基金已到 11-16。

### 根因

`sync.py:800`：`retry_count = sync_state.retry_count + 1 if error else 0`。
而 `:666` 与 `:677` 在 **`result.status = "ok"`、行已写入成功**的路径上，
把**业务说明**当 `error` 传进去：

- `:665` 「数据源尚未披露 X（当日数据延迟），水位已推进到 target」
- `:674` 「数据未覆盖到 target，缺少 N 个交易日」

这两条是正常的披露延迟/缺尾说明，不是失败。它们累加退避计数，
连续三天就把一个健康的标的判成「数据源不支持」。

### 修复口径

`_advance_watermark` 把「留痕说明」与「失败原因」分成两个参数：
`note` 写 `last_error` 但 `retry_count = 0`；`error` 才累加。
成功写入的路径一律传 `note`。

---

## 4. P1-D：水位可后退

`sync.py:795` 用 `ins.excluded.last_date` 直接覆盖，**没有 GREATEST**；
而同一文件的 `_touch_success:825` 明确写了
`GREATEST(COALESCE(sync_state.last_date, :wm), :wm)` 并注释「水位永不后退」。
两个写入口口径不一致。

配合 `:611-615` 的 `recent_gap` 分支（`watermark = missing[0] - 1 天`），
从未取到数据的标的会被反复写回 `FULL_HISTORY_START - 1`：
实测 8 只 `920xxx` / `689009` 的 `stock_daily` 水位停在 **1989-12-29**，
4 只基金停在 **2017-12-29**，此后每轮都按 37 年缺口重新请求。

修复：`_advance_watermark` 的 `last_date` 同样取 GREATEST。
`recent_gap` 分支保持「不前进」语义即可，不需要把水位写得更早。

---

## 5. P0-E：全市场模式下自动链路不推进个股行情 → 计划整月不生成

### 观测证据

| 输出表 | 最新日期 |
|---|---|
| daily_bars / market_score / signals / sim_equity | 2026-11-16 ~ 11-17 |
| **trade_plan** | **2026-10-16**（7 条） |
| **action_plan** | **2026-10-15**（14 条） |

`watchlist` 实际内容：**stocks = 0**、etfs 2、funds 8、indices 2，共 12 个标的。
而 `job_startup_backfill` / `job_update_market_data` / `run_daily_pipeline`
全部走 `sync_watchlist(...)`，默认 `all_instruments=False`。
全市场 5193 只个股的日线**只有手动入口**会推进
（`sync --all-stocks`、Web「立即刷新」全市场档、`expand-sample --all-stocks`）。

个股 per-code 最新日期分布（`universe.asset_type='stock'`）：

| 最新日期 | 标的数 |
|---|---|
| 2026-10-19 | 2267 |
| 2026-10-20 | 1236 |
| 2026-10-16 | 1167 |
| 2026-11-13 | 271 |
| 2026-10-21 | 250 |

`sync_state` 水位与之逐档吻合——**不是水位撒谎，是真的没同步**。
`universe` 三类资产的 `returns_as_of` 全部停在 **2026-10-21**。

于是 `check_freshness()` 如实返回 `stale`，实跑开机补跑：

```
_plan_catch_up -> {'状态': '已跳过', '原因': '数据新鲜度 stale',
  '说明': '行情 截至 2026-10-19（落后 21 个交易日）；收益快照 截至 2026-10-21（落后 19 个交易日）…'}
should_update('stock') -> (True, '上次生成于 2026-10-16，股票推荐每日更新')
```

**频率闸门不是原因，新鲜度闸门才是；而新鲜度闸门说的是真话。**
后果一路传导：计划不生成 → 昨日交付的 E 账户条件单跟单没有新推荐可采纳 → 闭环空转。

在途的 3 只股票推荐 `600011 / 600018 / 600027` **都不在 watchlist**，
行情停在 10-21，所以兑现追踪与 E 账户撮合对它们也只能回放至 10-21。

### 为什么不能「每天全市场同步」

实测 30 只补 20 个交易日：73.2 秒（含 baostock 登录 32 秒），
稳态 **1.37 秒/只** → 5193 只约 **2 小时**。塞不进 15:30 流水线。

### 修复口径：股票线补齐基金线已有的「粗筛 + 精算」两层

`docs/TRADING_STANDARDS.md §8.4` 早已为基金写明两层：
「初筛用 universe 区间收益（零网络成本）；精算对入围的少数标的拉 NAV」。
**股票线没有照搬**：`trade_plan.py:365-370` 用 `with_nav=False` 纯快照筛选，
之后直接算价格，没有任何逐只精算。

因此本轮把闸门按**层**分开，判据锚定「这个结论用的是哪一层的数据」：

| 层 | 数据 | 新鲜度要求 | 落后时 |
|---|---|---|---|
| **执行层**（触发价/止损/止盈/ATR/数量） | 入围候选 + 持仓 + 在途条件单的**最新日线** | **硬闸**：不新鲜就不出计划 | 冻结（沿用现有 fail-closed） |
| **排名层**（多因子打分/区间收益排名） | `universe` 全市场快照 | **软闸**：不冻结 | 计划与页面显式写「排名基于 X 日快照，落后 N 个交易日」 |

落地三件事：

1. **候选精算同步**：`build_trade_plan` 拿到候选后、算价格前，对候选代码
   （≤15 只）逐只增量同步（约 20 秒）。拿不到最新行情的候选**剔除并记 risk**，
   绝不用旧价算止损。
2. **自动链路纳入执行层标的**：每日同步范围 = watchlist ∪ 持仓 ∪ 在途条件单
   ∪ 模拟仓持仓。数量级是几十只，秒级完成。
3. **闸门分层**：`check_freshness` 增加执行层判定；计划层按上表分别处理。
   全市场快照刷新仍是手动/低频入口，**不新增每日 2 小时的重任务**。

这是**口径变更**：先改本文与 `TRADING_STANDARDS.md`，再改代码，再重跑受影响评测。

### 实际落地（三项全部完成）

| 项 | 落点 | 实现要点 |
|---|---|---|
| 候选精算同步 | `app/analysis/trade_plan.py::_refresh_candidates` | 对候选调 `sync_watchlist(only=asset_type, codes=..., reset_backoff=True)`；随后逐只读最近 2 根 K 线，**最后一根的 `trade_date` 必须达到要求日**（基金 T-1、场内 T）才留下。同步整体失败 → 返回空集合 + risk 说明，**剔除全部候选**而不是拿旧价照算 |
| 自动链路纳入执行层 | `app/data/sync.py::execution_layer_codes` | 一条 SQL 并集 `portfolio(shares>0)` ∪ `trade_plan(status='pending')` ∪ `sim_position(shares>0)` ∪ `sim_advice_order(status='pending')`；`_build_jobs` 在 `wanted is None`（默认档）时追加这批代码 |
| 闸门分层 | `app/data/freshness.py::check_execution_freshness` | 执行层取**每只标的最新日期的最小值**（最差的那只说话），不是全市场众数；缺行的标的直接判 stale 并列出代码；告警文案点名落后的标的 |

`build_trade_plan` 新增 `execution_freshness` 参数：给了它就**只**用它做硬闸，
`freshness`（全市场众数）降级为披露项，写进 `holding_ctx.ranking_freshness_level`。
四个调用方全部接上：`scheduler/jobs.py`（`_plan_catch_up` 与 `job_trade_plan`）、
`web/plan_job.py`、`cli.py`、`analysis/__init__.py`。

> **更正（同轮复查）**：上面这句当时只对了一半。`web/plan_job.py` 里
> `generate_trade_plan()` 确实传了 `execution_freshness`，但**它外层的
> `PlanGenManager._run` 入口闸仍用 `check_freshness`（排名层）判 stale 就 return**，
> 前端 `Pick.tsx` 的按钮禁用判据也用排名层 level。于是页面这条最常用的入口
> 根本走不到 `build_trade_plan`。详见 §6 的 **P0-G**。

**真库验证（修复后、同步前）**：执行层 = 10 只（6 基金 + 3 个股 + 1 ETF），
其中 `600011 / 600018 / 600027` **不在 watchlist**——正是在途条件单那三只，
默认同步任务数 12 → 15。`check_execution_freshness` 如实报 stale 并点名
`600011`（个股）与 `008163`（净值落后 1 天）。

---

## 6. 其余已核实缺陷（本轮新增 P0-F / P0-G + 原 P1 表）

### P0-F：模拟仓「任一标的有行情即推进」→ 成本价估值 + 权益永久陈旧

**观测证据（真库，修复前）**

| 账户 | 2026-10-22~11-16 共 22 个交易日里权益纹丝不动的天数 | 当时持仓 |
|---|---|---|
| A 慢趋势跟踪 | 21 | 009267（场外基金） |
| B 逆波动率配置 | 20 | 510050 + 009267 |
| C 双动量 | 0 | 588000（场内 ETF，行情齐） |
| E 条件单跟单 | 2 | 009267 |

A 账户权益恒为 `20578.99`，而它唯一持仓 009267 的净值同期由 `1.2169` 跌到 `1.2075`。
四个账户 `last_settle_date` 都已推到 `2026-11-16`——**这段历史永远不会被重算**。

**根因**：`SimRunner._last_day_with_data` 的判据是「区间内最后一天，
只要有**任一**标的在该日有价就算可结算」，并隐含假设「行情逐日装载，
同一天所有标的一般同时有/同时没有」。这个假设在本项目不成立：
场外基金净值（`fund_nav`）与个股/ETF 日线（`daily_bars`）是两条独立同步链路，
一只基金被退避闸门跳过时其余标的照常前进。缺价那天：

* `SimPositionState.market_value(price)` 在 `price is None` 时回退 **cost_price** → 权益不动；
* 买单在 `engine.py:1049` 被拒成「当日无行情（停牌/未上市）」→ 该买的没买；
* 水位照常前进 → 错误被固化成历史。

**修复口径**（`app/sim/runner.py::_settle_horizon`）

1. 逐只取自身最新行情日，再取 **min**（最旧的那只说话），与执行层新鲜度同一哲学。
2. 豁免必须**同时**满足两条，缺一不可：
   * 该标的的**同步水位已越过它自己最后一根行情**（`sync_state.last_date > max(bars)`）
     —— 源头证明「后面确实没有数据」= 停牌/退市，不是没同步；
   * 且落后 **> 1 个交易日** —— 基金 T-1 披露、当日未披露必须**等**，不能豁免。
3. 水位按 `(code, data_type, adjust)` **精确匹配**：ETF 510300 存量还有
   `none`（10-22）/ `qfq`（11-17）双键，只按 code 取会把旧键当成水位而误豁免。
4. 推进不到底时**点名落后标的**并给可照做的下一步（`_horizon_laggards`）。

**为什么不用「区间内逐日内部空洞」做判据**（第一版设计，已证伪）：
基金早期存在真实封闭期周净值——008163 在 2020-01-21→02-25 有 5 段缺口、
018846 在 2023-09-08→09-13 有 1 段。按内部空洞判会把全历史回放冻在 2020-01-22。
min-over-per-code-latest 只看尾部，天然忽略早期真实缺口。

**重建与实测（修复后）**

先导出 6 张 sim 表到 CSV 以便回滚，再 `sim run --backtest --reset`（exit 0），
随后发现 5 只 ETF（159915/510050/511010/511260/588000）日线只到 11-11、
水位也停在 11-11 → 新判据如实把回测截在 11-11 并点名这 5 只。
`sync --codes` 补齐 20 行（5 只 × 4 日，0 失败）后 `sim run` 增量补跑：

| 核查项 | 结果 |
|---|---|
| 增量推进 | 11-12~11-16 共 3 天，止于 **2026-11-16**，说明点名「009267 行情只到 2026-11-16」（基金 T-1，正确等待） |
| 四账户水位 | 全部 `last_settle_date = 2026-11-16` |
| 「无行情」拒单 | 8 个文本列（`sim_decision.skipped_json/orders_json/notes`、`sim_trade.reason`、`sim_advice_order.last_reject_reason/notes/outcome`、`sim_account.notes`）全表搜「无行情」= **0 条** |
| B / C 权益 | 2026-10-01~11-11 窗口内最长连续相同权益 = **1 天**（逐日变动） |
| A 权益恒定 | 已证伪为缺陷：`position_count = 0`、`market_value = 0`，2026-07-20 趋势破坏退出后一直空仓，现金态权益本就不动 |
| E 两日权益相同 | 已证伪为缺陷：009267 在 10-22 与 10-23 的 `unit_nav` 都是 **1.2170**，净值真的没变 |
| E 策略闭环 | 11-13 触及止损 1.2134 卖出 3948.01 份，实现 **-33.43（-0.70%）**——纸面验证终于产出真实止损结论，而不是冻在成本价 |

### P0-G：页面「生成计划」仍被排名层软闸硬拦（P0-E 的漏网出口）

**观测证据**：横幅已写明「交易计划另有**执行层硬闸**，不随本告警冻结」，
但 `trade_plan` 最新 `plan_date` 仍是 **2026-10-16（7 条）**；
浏览器实测点「生成计划（立即重算）」**按钮是 disabled**，`/api/plans/generate/status`
返回空状态（`running=false, message=""`）——请求根本没发出。横幅与按钮互相打脸。

**三处根因（同一条口径的三个出口）**

| 位置 | 问题 |
|---|---|
| `app/web/plan_job.py::_freshness_gate` / `_run` | 入口闸用 `check_freshness`（排名层）判 stale 就 return，走不到已修好的 `generate_trade_plan` |
| `web/src/pages/Pick.tsx:368` | `dataTooOld = freshnessLevel === "stale" \|\| "unknown"`，用的是排名层 level → 按钮直接禁用 |
| `app/web/events.py::freshness_snapshot` | SSE `hello` 会**整体覆盖**前端 `["freshness"]` 缓存；只给排名层就会让新加的执行层判据在每次重连后丢失 |

**修复口径**

* 硬闸只看 `check_execution_freshness`；排名层落后转为 `summary.ranking_stale`
  + `ranking_note` 披露，**不冻结生成**。查不出来仍 fail-closed（unknown 拦下）。
* 新增 `freshness.execution_payload(settings)`：REST `/api/freshness` 与 SSE
  `freshness_snapshot` **共用同一形状**（含 6 个必需键），失败按 unknown 且不抛。
* 前端 `Freshness` 拆出 `FreshnessLayer`，`execution?: FreshnessLayer`；
  按钮判据改为 `executionLevel !== "ok" && !== "warn"`（**缺失也禁用**，兼容旧后端）；
  `freshnessKey` 纳入执行层 level/lag，只同步持仓标的时也能让按钮及时恢复。
* 排名层落后但执行层就绪：按钮可用 + 琥珀色说明「可以生成，但入选顺序基于旧快照」；
  生成完成后 toast 用新增的 `warn` 色调（`ToastTone` 三态 → 四态），
  `Plan.tsx` 同样按产出条数分态，不再无条件报「计划已生成」。
* `_run` 成功/失败都覆盖 `action_ok` / `action_message`，不再让接口在跑完后仍说「已启动」。

**文案口径同步修正**：新增 `RANKING_STALE_DISCLAIMER`
（「选股/选基的排名与区间收益结论建立在这批旧快照上」）。排名层 stale 不再沿用
`STALE_DISCLAIMER`（「所有信号与交易计划都建立在这批旧数据上」）——那是**执行层硬闸**
的话，用在软闸上会让用户去等一个不会发生的冻结。`STALE_DISCLAIMER` 仍保留在
`freshness.py:401`（还没有任何行情）、`:541`（执行层告警）、`analysis/gates.py`、
`analysis/trade_plan.py`、`analysis/__init__.py` 这些**确实冻结**的场合。

### P1：其余已核实缺陷

| 编号 | 缺陷 | 证据 | 根因 | 修复 |
|---|---|---|---|---|
| F | 基金信号按**股票前复权价**算 | `000411` 股/基双身份，11-16 信号 MA60=9.83，而基金净值实为 2.747；7 只自选基金 6 只无日线 → 信号静默不产出 | `signals.py:62` 经 `market_score._load_bars` 只查 `daily_bars` | 基金走 `load_price_frame(nav="acc")`；空序列告警而非静默 |
| G | 分红被当暴跌打进择时与风控 | `008163` 历史 31 次分红（每月 0.005~0.01/份），除息假跌进入 daily_vol / 峰值 / 回撤代理 → 假移动止损、假压缩 | `holding_advisor.py:136`、`portfolio.py:362/427` 用 `load_price_frame` 默认 `nav="unit"` | 收益/波动/峰值/回撤用 `acc`，展示价与申赎仍用 `unit` |
| H | 显式锁定期**恒不生效** | `portfolio.py:143-154` 的 select 漏 `min_holding_days`，`:287` 的 `row.get(...)` 恒 None；`afc lock` 写进去的天数全链路被忽略 | select 漏列（表里有该列，`models.py:197`） | select 补列 |
| I | 浮动盈亏按**最早买价**估值 | `plan_tracking.py:1021` `last_price = _num(first.get("price"))`，而 rows 按 `trade_date, id` 升序（`:978`），注释 `:1031` 却称「最近成交价」 | 取错端点 | 取 `rows[-1]` 的价 |
| J | **日志泄露凭据** | `build_registry` 收到非字符串 iterable 时，`:706` `logger.warning(f"未知数据源 {name!r}…")` 把 `('database', DatabaseSettings(...password=...))`、`('data_sources', ...api_key=...)` 整条 repr 进日志。本轮误传 settings 即触发 |  warning 直接 repr 未知元素 | 只打印**类型名与键名**，绝不 repr 值；非字符串元素直接拒绝 |
| K | 前端「缺行情」显示 **+0.00%** 冒充没亏 | `portfolio.py:277` 取不到现价时按成本估值、profit=0；`Positions.tsx:354-371` 无视后端 `price_source`，`Overview:149` 汇总同污染 | 前端未读 `price_source` | 标「成本估值」、盈亏显「—」，汇总排除。**复查更正**：首次只落了「现价」列的成本估值标注，盈亏「—」与汇总排除并未落地；本轮补齐 `Positions.tsx` 与 `Overview.tsx` 的浮动盈亏单元格、KPI、合计行三处（`priced` / `costValued` 双集合），并浏览器实测 |
| L | 回测**每按一键全量跑 ×3** | `Backtest.tsx:181` queryKey 含 form，`:251/260/269` 即改即查；后端每请求跑 3 策略（`api_pages.py:765`）。输 6 位资金 = 6 请求；清空 → 0 触发 400 闪现 | 无防抖/无提交触发 | 改提交触发 + 防抖 |
| M | 模拟仓快照 `name` **恒为空串** | `engine.py:302` `name = ""` → `:335` `market.add(name=name)` → `:256` 建快照时读 `self.names.get(code, "")`，而名称在循环**之后**（`:340-360`）才补 | 名称解析晚于快照构造 | 名称解析提到装载循环**之前**，删掉循环后的冗余补名块 |
| N | 次日跌停锚取 **T-1** 收盘价 | `order_plan.py:648` `prev_close = float(close.iloc[-2])`；次日（T+1）涨跌停按 **T 日**收盘价算，锚点整体错开一天 | 取错端点 | `prev_close = last`（即 `close.iloc[-1]`） |
| O | 执行层净值用**股票的 T 日**判新鲜度 | 真库：`008163` 净值到 `2026-11-16`（场外基金 T-1，**按时**），`check_execution_freshness` 却报「执行层净值 落后 1 个交易日」→ 整体 warn。只要执行层含场外基金就**永久 warn**；基金真落后 1 天时按此口径算成 lag 2 → stale → 硬闸冻结本不该冻结的计划 | `freshness.py:517` 对 `daily_bars` 与 `fund_nav` 传同一个 `expected`，而 `trade_plan.py:403` 的候选精算明确用 `prev_trading_day(expected)`——同一份口径两处不一致 | 净值源改用 `calendar.prev_trading_day(expected)`；detail 文案标注「场外基金 T-1 口径」 |
| P | 计划风险把**层级 warn** 写成「本标的滞后 1 天」 | `601998 中信银行` 日线已到 `2026-11-17`（= 要求日，零落后），risks 里却有「行情数据滞后 1 天，建议先同步数据再执行」；落后实际来自基金净值层 | `gates.py:251` 在 `level == "warn"` 时无条件 append 写死天数的文案，既不看本标的日期也不看真实 lag | 用 `bars` 最后一根日期与**本资产类型要求日**比较，落后才提示并给真实日期/天数；要求日由 `holding_ctx` 传入 |
| Q | `upsert()` 返回值**恒为 0** → 页面对用户说「可执行方案 0 条」，库里其实有 | 真库 `action_plan` 有 `2026-11-17` 的 2 条 pending（id 35 `open` / id 36 `dca`，`created_at 22:10:13.711648`）；同一轮服务器日志先写「[方案] 生成 6 条可执行方案（市场温度 20.7933）」、紧接着写「[Web 计划生成] stock 线落库 **0** 条」，页面 toast 同样报「可执行方案 0 条（stock 0 条）」。`save_universe` 走同一条 upsert，修复前同样恒 0；修复后真库实跑 `sync_stock_universe_from_bars(codes=['601998','600011'])` 报「[标的池] 入库 **2** 行」、返回 2 | `db.py:649-652` 累加 `result.rowcount`，而 psycopg 对**多行 VALUES** 的 `INSERT ... ON CONFLICT` 返回 -1、SQLite 返回 0。临时表实测：`upsert` 首次/重复都返回 0，表内实际 2 行；同一条语句加 `RETURNING` 后 PG 报 2/2、DO NOTHING 混合报 1，SQLite 报 2/2/1 | 语句加 `RETURNING <冲突键首列>`，按 `fetchall()` 行数计（`DO UPDATE` 算受影响行、`DO NOTHING` 只算真插入行）。要「**真新增**」的四处（`news.py` / `news_event.py` / `sync.py::_write_rows` / `fund_profile.py`）继续用写前写后计数差——口径不同，不能互换；这些位置的注释与 `README.md` / `docs/PLAN.md` 一并更正 |

### 前端一并落地（原列 P2，但与 K/L 同属「显示与事实不符」，同批修更省事）

| 位置 | 缺陷 | 修法 |
|---|---|---|
| `Pick.tsx:447` | 任务结束就报「计划已生成」，闸门全拦、零产出时也一样 | 按 `summary.trade_plan + action_plan` 分三态：失败 / 产出 N 条 / 结束但零产出 |
| `Plan.tsx:241` | 录完成交只失效 `["plans"]`，跟踪列表仍显示刚打过的那条 | 同时失效 `action-plans` 与 `tracking` |
| `SimJournal.tsx:205` | 零被拒被写成「每一笔计划都成交了」，零台账时也一样 | `days.length === 0` 时改说「没有台账，也就没有被拒记录」 |
| `AuditFindings.tsx:9-11` | 零矛盾被写成「目标与成交一致」，零台账时也一样 | 后端 `/api/sim/audit` 新增 `checked`（窗口内台账天数），`checked === 0` 时改说「没有可审的台账」 |
| `Positions.tsx:59` | `toISOString().slice(0,10)` 是 UTC，东八区 08:00 前默认成交日错一天 | 改用本地年月日拼接 |

---

## 7. 本轮范围与延后项

**本轮落地**：P0-A / P0-B / P0-C / P1-D / P0-E / **P0-F** / **P0-G**
+ F / G / H / I / J / K（含复查补齐）/ L / M / N / **O** / **P** / **Q**
+ 上表五项前端「显示与事实不符」。

**明确延后（给理由，不是待用户表态）**：

> **2026-11-18 更新：下表五组已全部落地**（用户指令「全部落地实现」）。
> 口径、修法、实测证据与回滚演练见
> [`docs/deferred-landing-design-2026-11-18.md`](deferred-landing-design-2026-11-18.md)。
> 延后理由保留作历史记录，不再是当前状态。

| 项 | 延后理由（可核查） | 落地结果（2026-11-18） |
|---|---|---|
| efinance 成交量单位差 100 倍 | 需三源同日对拍实测确认换算系数，且 efinance 是第三优先级源；本轮先修 P0 数据完整性，避免同时改单位口径导致空洞修复结果无法归因 | **已落地**：三源对拍确认东财系返回**手**、新浪兜底返回**股/份**；适配层按接口换算 + 迁移 022 归一存量 **62,029 行**（5,380 组 Decimal 精确对账）；隔离库回滚演练 **24 项全过**。附带修掉 numeric NaN **9,027 行**（迁移 025）。见该文 §1 |
| 看门狗「自动重来」死代码（`jobs.py:510/387/430/438`） | 只影响补深长任务的重启语义，不影响结论正确性；与 P0 同改会让补深行为变化混入本轮回归 | **已落地**：拆出 `_abort` 事件与用户停止标志分离，有界自动重来 + 诚实文案，原不可达分支现已可达并有单测。见该文 §3 |
| SSE 每连接独占线程 600s | 属并发容量问题，需压测确认线程池上限后再定方案 | **已落地**：查出**两层**根因（同步生成器占线程；改异步后每连接仍各自重算同一份快照，`task_snapshot` 单次 ≈2000ms）。改异步生成器 + **进程级共享快照 hub**（单飞 + TTL）。三组同机同端口压测：REST P95 相对基线由 **155.07×** 降到 **1.00×**；60 并发下 REST 完成数 3→**50**、线程峰值 60→**22**、hello 20→**60**/60。浏览器实测「实时」。见该文 §4 |
| ETF 遗留 `none` 双键 38130 行 | 属 M-12 已修口径的**存量遗留**，清理需单独迁移与回滚脚本 | **已落地**：先修 ETF 补数缺陷 → 回补 qfq 全历史（净增 16,150 行）→ 全行归档 → 迁移 023 **只删被 qfq 覆盖的 none**（38,130 行），未覆盖的历史一行未删。真链路验收 **26/26**，隔离库 `ashare_fund_drill023` 回滚演练 **16/16**（含逐列还原与二次迁移幂等）。见该文 §2 |
| P2 余项（净值线错位、温度阈值写死、调仓日 cap 短暂突破、亏损平仓标已止盈、10 个月窗口标近 3 年） | 均为展示/体验层，不影响资金结论；集中在下一轮 UX 切片 | **五项全部落地**：折线改按原始索引画（现网逐点偏差 **0.0000px**）；阈值改由后端下发并**双向实测**跟随配置（62/28 ↔ 70/40）；cap 作用于全部正目标权重（新入选也被缩）；真实成交配对改记 `closed_actual`「已平仓（真实成交，未判定了结机制）」，不再把亏损平仓标成已止盈；窗口披露改纯函数 `valuation_window_text`，**评分逐位不变**（20.7977）。见该文 §5 |

**落地轮新查出并同轮修掉的缺陷**（编号接本报告）：

| 编号 | 缺陷 | 结果 |
|---|---|---|
| #26 | ETF 补数把**盘中实时快照**当日线落库（13 只 ETF 的 qfq 末日被写成运行当天） | 已修：落库前按确认日单一真源 `expected_trade_date` 裁剪并逐代码披露；污染行已清理，行数恒等式对账通过 |
| #27 | 行情页把**池外**标的一律判成 `stock`（13 只 ETF 里 11 只中招，价格精度 3 位掉到 2 位） | 已修：池外走 `resolve_asset_type` 查真实类型；前端把当前标的补进下拉首位，`<select>` 与图表不再错位 |
| #28 | 模拟仓把**计划天数**当**已推进天数**上报（INFO「已推进 4 天」紧跟 WARNING「没有任何账户被推进」） | 已修：只取引擎实际结算天数，为 0 时状态改「未推进」并透传真实原因、点名未运行账户 |
| #29 | 行情图**成交量柱**中心偏离蜡烛轴 `slot*0.15`（n=250 时 0.4992px） | 已修：偏移取自身宽度一半，实测 250 根量柱与 250 根蜡烛中心偏差均 **0.0000px** |
| — | 测试隔离泄漏：CLI 测试把 `AFC_CONFIG_FILE` 留在进程环境，开 `RUN_DB_TESTS=1` 跑全量时污染后续 `load_settings()` | 已修：`monkeypatch.setenv` 登记原值；全量由 `1 failed / 1748 passed` 变为 **1749 passed** |

落地轮全量验证：pytest **1749 passed / 0 failed**（`RUN_DB_TESTS=1`）、ruff 全过、
前端 build exit 0 + node --test **7/7**、check_schema **33 张表一致（001–025）**、
页面契约 **44/44**、接口巡检 **53 个 GET / 0 失败 / 0 慢**（最慢 2.76s）、
浏览器实测 console **0 条**。逐项证据见落地设计文档 §7 验证矩阵。

---

## 8. 验证方式与本轮实测

| 项 | 方式 | 本轮实测结果 |
|---|---|---|
| P0-A | 纯函数单测：构造「本次返回含首尾但缺中间日」的输入，断言 `tail_missing` 非空、水位停在真实最大日；真库对拍 001201/001202 的 10-20 空洞修复前后 | `tests/test_sync.py::TestInteriorHole` 全过；真库 10-20 空洞已定向回补（§1） |
| P0-B | 单测：源抛传输异常 → `SourceError` → `_mark_failure`、水位不变；源抛真无数据 → 按两档推进 | 全过（全量 pytest） |
| P0-C | 单测：披露延迟/缺尾说明路径 `retry_count == 0`；真失败路径累加 | 全过；真库 000411 退避已重置并补到 11-16（§3） |
| P1-D | 单测：已有水位较新时传入较旧水位，断言不后退 | 全过 |
| P0-E | 单测：执行层新鲜 + 排名层落后 → 出计划且带披露；执行层落后 → 冻结。真库跑一次计划生成，断言 `trade_plan.plan_date` 前进 | 全过；真库 `trade_plan` 2026-11-17 共 15 条（修复前停在 10-16） |
| P0-F | 真库重建 + 增量补跑；8 个文本列全表搜「无行情」；逐日权益连续性核查 | 四账户 `last_settle_date = 2026-11-16`；「无行情」拒单 0 条；B/C 最长连续相同权益 1 天；E 产出真实止损 −33.43（−0.70%）（§6） |
| P0-G | 浏览器实测按钮可用性 + 生成 + toast 色调；REST 与 SSE 形状对拍 | 按钮 enabled；琥珀提示「可以生成，但入选顺序基于旧快照」；toast DOM `class="toast warn"`、左边框 `rgb(181,71,8)`，文案「计划已生成 17 条…但排名层快照落后」；`summary.gate="execution"`、`ranking_stale=true` |
| P1-O | 单测 4 条（净值 T-1 按时 / 落后 1 天 warn / 落后 2 天 stale / 行情仍按 T 日）+ 真库 `/api/freshness` | 执行层 **ok、lag 0**；`sources.执行层净值.expected = 2026-11-16`（T-1）、`执行层行情.expected = 2026-11-17`；文案带「场外基金 T-1 口径」 |
| P1-P | 单测 4 条（warn 不拦 / 不冤枉新鲜标的 / 点名落后标的给真实日期 / 基金按净值要求日）+ 真库 risks 全表搜 | 15 条计划中 `LIKE '%行情数据滞后 1 天%'` = 0、`LIKE '%未达到要求日%'` = 0；601998 只剩跳空成交口径提示 |
| P1-Q | 单测：SQLite 常跑 4 条（首写 3 / 重复写受影响 3 / DO NOTHING 混合 1 / 分批累加 7）+ `RUN_DB_TESTS=1` 真 PostgreSQL 6 条（返回值与查库计数双断言）；真库点按钮看文案 | 25/25 过（含 PG）；页面与接口从「可执行方案 0 条（stock 0 条）」变为「**可执行方案 2 条（stock 2 条）**」，与库内 2 条 pending、页面表格 2 行一致；`save_universe` 真库实跑报「入库 2 行」、返回 2 |
| F/G/H/I | 各自纯函数/真库单测 | 全过 |
| J | 单测：传入含敏感字段的对象，断言日志文本不含口令与 key | 全过 |
| K/L | `tsc + vite build`、页面契约巡检、浏览器实测 | 本轮 `tsc --noEmit` 与 `vite build` 均 exit 0 |
| 验证链自身 | `tests/test_validate_script.py` 的子进程编码 | 修复前父进程 UTF-8 读子进程 GBK 输出，reader 线程抛 `UnicodeDecodeError`（4 条 `PytestUnhandledThreadExceptionWarning`），**子进程 stderr 被静默丢弃**；给子进程加 `-X utf8`、`subprocess.run` 加 `encoding="utf-8"` 后 20/20 过、告警 0 |
| 全量 | pytest 全量、ruff、`check_schema.py`、`verify_pages_contract.py`、`audit_api.py`（对活服务器）、浏览器控制台 | 见下方汇总 |

**全量汇总（2026-11-17 晚，活服务器 127.0.0.1:8899）**

* `pytest` 全量：exit 0，**1645 项 = 1638 过 + 7 跳过**（6 条为默认关闭的 PostgreSQL 集成项、1 条网络项），告警 0；
  另以 `RUN_DB_TESTS=1` 单跑 `tests/test_idempotent.py`：25/25 过（PG 集成项真跑）。
* `ruff check app tests scripts`：All checks passed。
* `scripts/check_schema.py`：29 张表与 `app/models.py` 完全一致（迁移 001–021）。
* `scripts/verify_pages_contract.py`：**44 项全过，失败 0**。
* `scripts/audit_api.py --base http://127.0.0.1:8899`：53 个端点，**0 错误、0 慢接口（>5s）**，最慢 2.14s；
  仅有的两个 400 是缺必填参数的正常校验（`/api/funds/profiles` 缺 `codes`、`/api/sim/position` 缺 `code`），
  响应体给出明确中文原因。
* 浏览器：重载后连续 3 次「生成计划」，控制台 **0 条消息**（无 error / warning）。