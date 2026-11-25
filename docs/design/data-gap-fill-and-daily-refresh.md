# 数据缺口补全与每日自动补全（设计 v1）

> 状态：设计稿（2026-11-25）。对应 037 切读（方案 A）之后的前置数据工作，
> 以及全市场回测（`docs/design/full-market-backtest.md`）的数据地基。
> 前置阅读：`docs/design/data-package-import.md` §7.3（方案 A）。

## 0. 结论摘要

1. **退市股行情可以补齐**：baostock `query_history_k_data_plus(adjustflag=3)` 对退市股仍保留
   全历史（sh.600001 1998-01-22~2009-12-29 共 2,885 行；sz.000005 1990-12-19~2024-04-26 共 8,146 行），
   `query_adjust_factor` 也保留其阶梯因子。脚本 `scripts/backfill_delisted_raw.py` 已实现并开跑。
2. **指数缺口可补**：baostock 可取 000001 / 000300 的 2005 年起全历史；库里目前只有
   000300（2018 起）、000905（2005 起）、1B0016（2018 起）。
3. **ETF 份额折算厂商因子表不覆盖**（159220 在 2025-11-10 由 1.240→0.627，
   baostock 的 qfq 与 raw 完全相同）。可用「单日 |收益|>15% 且非上市首日」检测，
   人工确认后写成事件并合成阶梯因子。
4. **带日期的 ST 历史暂无可验证来源**（akshare 只给名称列表、不给日期；东财 F10 无该字段）。
   回测先按「ST 未知 = 非 ST」并披露偏差，不伪造。
5. **每日全市场补数可行且便宜**：新浪 `stock_zh_a_spot` 一次抓取 70 页、约 25 秒，
   覆盖 5,580 只 A 股（含北交所），字段含开高低收/成交量/成交额/昨收；
   ETF 新浪分类只有 927 只（不全），按代码补（1,824 只 ≈ 15 分钟）；
   因子用 baostock `query_daily_adjust_factor(date)` 每天 1 次调用。
6. 现状的日更是 **watchlist（19 只）**，全市场只有手动 `afc auto --deep`（约 2 小时）才更新。
   → 新增「收盘后全市场补一天」的固定作业，见 §3。

## 1. 缺口清单（2026-11-25 实测）

| # | 类别 | 现状 | 影响 | 处置 |
|---|------|------|------|------|
| P0 | 退市股 | 368 只退市股中：2020 年后退市 244 只里 30 只有不复权行、214 只只有腾讯前复权行；另有 124 只完全无行情 | 早期截面系统性缺失（幸存者偏差），全市场回测不成立 | 本设计 §2.1，脚本已跑 |
| P1 | 基准指数 | 只有 000300（2018-01-02 起 2,157 行）、000905（2005-01-04 起 5,316 行）、1B0016（2018 起）；缺上证指数、缺 000300 的 2005-2017 | 超额收益、择时基准在 2018 前算不出来 | §2.2 |
| P1 | ETF 份额折算 | 2020 年以来 ETF 单日 |收益|>15% 共 407 处 / 234 只；baostock 因子表无对应事件 | 折算日出现假跌（如 159220 −49%），直接污染动量/波动/回测净值 | §2.3 |
| P1 | 生命周期 | instruments 5,226 active / 244 delisted / 351 unknown；ETF 1,694 active / 21 unlisted / 3 unknown；无每日刷新 | 退市/上市状态滞后 → universe 选到已退市标的、新股漏选 | §2.4 |
| P2 | ST 历史 | 无带日期的 ST 区间；涨跌停规则需按 ST 历史动态调整 | 5% 涨跌停判定错误（ST 与非 ST 不同） | §2.5 先用「未知按非 ST」并披露 |
| P2 | 数据质量 | 无体检：缺口、异常跳变、重复、零成交、因子覆盖 | 缺陷只能靠人肉发现（本次 036 三列 ON CONFLICT 就是典型） | §2.6 |
| P0 | 日更范围 | 15:30 任务只跑 watchlist 19 只；全市场靠手动 deep（2 小时） | 任何全市场策略的 T-1 数据都是旧的 | §3 |

## 2. 一次性补全方案

### 2.1 退市股行情（P0，进行中）

脚本：`scripts/backfill_delisted_raw.py`

* 候选：`instrument_delistings` 中排除 B 股（`2%`/`9%`）的 345 只，且满足
  「无不复权行」或「有不复权行但因子未落库（上一轮半成品）」。
* 取数：baostock 不复权日线（`adjustflag=3`）+ 阶梯因子，清洗掉退市后占位行
  （`trade_date > delist_date`）与零成交行。
* 落库：`daily_bars(adjust='none', source='baostock:delisted')`，冲突键四列
  `(asset_type, code, trade_date, adjust)`；因子写 `adj_factor_step` +
  `adj_factor_build`（note=「退市股回补（baostock）」）。
* 续跑：`data/repairs/delisted_raw_progress.json`；`done/no_bars/no_factor/unsupported` 跳过，
  `failed` 下次重试。B 股/无数据在 3 次内终止并记录。
* 实测：000005 7,178 行（1991-01-02~2024-03-05）+ 25 步因子；000023 7,215 行/21 步；
  600001 2,753 行/12 步；约 0.05 只/秒 → 345 只约 2 小时。
* 验收：368 只全部有 `adj_factor_build` 结论；抽 10 只用 baostock 前复权序列对拍，
  共同交易日相对误差中位数 < 1e-6（口径差异单列）。

### 2.2 基准指数（P1）

* 目标：`000001`（上证指数）2005-01-04 起、`000300` 2005-04-08~2017-12-29。
* 方式：baostock `query_history_k_data_plus('sh.000001'/'sh.000300', adjustflag=3)`，
  `asset_type='index'`、`adjust='none'`（指数无复权），冲突键同上。
* 同时登记 `instruments`（asset_type=index, status=active）。
* 验收：`trade_calendar` 内指数缺失日 < 0.1%；`SELECT max(trade_date)` 到最新交易日。

### 2.3 ETF 份额折算事件（P1）

厂商因子表不覆盖份额折算，而折算会让净值腰斩，必须显式建模。

* 检测：对每只 ETF 的不复权收盘序列，逐日 `ret = close_t / close_{t-1} - 1`；
  若 `|ret| > 0.15` 且 `t` 不是上市首日 → 候选事件（ETF 日涨跌停制度是 10%，
  除折算/数据错误外不可能超过 15%）。
* 二次判别（减少误报）：
  1. 成交量是否放大（折算通常伴随份额变化，但非必然）；
  2. 折算比例是否接近整数/常见档（如 1:2、1:10）→ `ratio = close_{t-1} / close_t`；
  3. 与交易所公告/基金公司公告人工核对。
* 落库：新表 `adj_factor_event`（code, asset_type, ex_date, factor, kind, source,
  confirmed, note）；`kind='split'` 的 `factor` = 折算比例。
* 合成：`adj_factor_step` 在折算日插入 `factor = 前值 × ratio` 的阶梯（与厂商因子合并，
  同日同值则跳过）；折算日之后的前复权价格即连续。
* 现状（2026-11-25 已实施）：`scripts/detect_etf_splits.py` 扫描全部 ETF 不复权日线
  （2005 起）。判定规则简化为「单日跌破 -21% 即份额折算」——ETF 日价格限制最宽 20%
  （双创类），这种跌幅不可能来自行情，与比例是否整数无关（折算比例常是任意小数，
  如 1:3.073）。再用「次日回弹 >25% 视为坏点」排除单日错误价格。
  已写入 153 条合成阶梯（143 只 ETF，`adj_factor_step.src='etf-split'`），
  折算日前自动补一条 1.0 起点阶梯；折算日 qfq 日收益连续（159220 2025-11-10、
  159320 2026-07-15、159582 2026-07-13 均已核验为 0）。剩余 120 处候选全部是
  -12%~-21% 的双创 ETF 行情（如 2025-04-07 关税暴跌日），不写入。
  候选清单：`data/reports/etf_split_candidates_<stamp>.csv`。

### 2.4 生命周期刷新（P1）

* 来源：`ak.stock_info_sh_delist()`（161 行，列：公司代码/公司简称/上市日期/暂停上市日期）、
  `ak.stock_info_sz_delist()`（213 行，列：证券代码/证券简称/上市日期/终止上市日期）。
* 动作：每晚刷新 `instrument_delistings`；据此更新 `instruments.status`
  （active → delisted）与 `delist_date`；新上市标的下一次全市场补数时自动登记。
* 验收：退市名单与交易所公告逐条一致；`universe` 不再选到已退市标的。

### 2.5 ST / 涨跌停 / 停牌（P2）

* ST 历史：暂无带日期的可信来源。约定：回测与选股一律按「ST 未知 = 非 ST」，
  并在报告里披露该偏差；未来若引入付费源，只替换 `instrument_status_history` 表。
* 涨跌停规则：按板块 + 是否 ST + 上市前 5 日 计算，做成纯函数表
  （主板 10%、创业板/科创板 20%、北交所 30%、ST 5%）；ST 未知时用非 ST 阈值。
* 停牌：`volume=0` 或当日无行 → 不可成交；回测执行层统一按「停牌不能成交」处理。

### 2.6 数据质量巡检（P2，已实施）

`afc data-health [--since-days 60] [--out-dir] [--json-only]`（只读，实测约 20 秒）输出
`data/reports/data_health_<stamp>.md/.json`；结论 `fail` 时退出码 2，供定时任务告警。
实现在 `app/data/health.py`，六项：

1. 覆盖率：各资产类型 `active` 标的在**全市场最新日**有行的比例；低于 98% 记问题，
   stock 低于 90% 直接判 `fail`。北交所标的（`app.data.tradable.is_bse_stock`，
   43/83/87/88/92 段）**不计入分母**：系统按策略不交易北交所，`sync` 的
   `_build_jobs` 也会跳过它们，行情本就不会推进——计入只会让分母多出 356 只
   920xxx，把股票覆盖率永久压在 93%。
2. 退市覆盖：`lifecycle_status='delisted'` 的标的是否有本地日线、最后一根是否落在
   退市日前 7 天内；缺失清单只列前 20 条。
3. 行情缺口：按 `trade_calendar` 交易日算，`active` 标的落后全市场最新日 > 5 个交易日的清单。
4. 价格异常：近 N 天 |日收益| > 35% 且当天没有 `adj_factor_step`。
   阈值取 35% 而非 20%：创业板/科创板日限 20%、北交所 30% 都是制度内波动，
   20% 会把 108 处正常涨跌报成异常；35% 以上基本只剩未建模的除权/份额折算/重新上市。
5. 因子台账：`adj_factor_build` 状态分布、因子水位（`__adj_factor__`）与行情最新日的差。
6. 快照水位：`__snapshot__` 最后成功日。

调度：`job_update_market_data` 每周一顺带跑一次（全量日线扫描 20-30 秒），
`summary["数据体检"]` 只放 verdict / issues / 报告路径，失败只告警。

**北交所口径（2026-11-25 明确）**：北交所标的不参与选股与交易，`sync` 的
`_build_jobs` 会打印「跳过 N 个北交所标的（不参与交易）」，因此它们的最后一根
日线停在 2026-11-20 是**策略选择**，不是数据缺口；体检查覆盖率/缺口/价格异常
三项时统一排除（数量写进报告的 `excluded_bse`）。同期修掉 `sync._market_of`
把 920xxx 判成 SH 的缺陷（92/4/8 段先判 BJ），并一次性把 351 行
`instruments.market` 纠正为 BJ。北交所若要进回测，必须补因子表与 30% 涨跌停规则，
见 [full-market-backtest.md](full-market-backtest.md) 的宇宙约束。

**B 股口径（2026-11-25 晚补充）**：深市 `200xxx`、沪市 `900xxx` 是 B 股，以港币/美元
计价。本系统统一按人民币计价与结算，混入会凭空产生汇率损益，因此 **B 股与北交所同样
排除**：判定在 `app.data.tradable.is_b_share` / `is_out_of_scope_stock`，`sync._build_jobs`
跳过、体检的覆盖率/缺口/价格异常/退市覆盖不计入、回测宇宙始终掩码、重建标的池时打
`tradable=false`（理由「B 股以港币/美元计价，不进入人民币组合」）。现实影响：库内只有
15 只**退市** B 股（200016、200018、200054、200152、200160、200168、200413、200613、
200706、200771、200986、900951、900953、900956、900957），只有 2020 年起的 qfq 行、
没有 none 行；排除后 `data-health` 的「退市标的完全无行情」从 15 降到 **0**，
2026-11-25 20:31 复跑结论由 warn 转为 **ok**（退市 244 只、有日线 229 只、覆盖到退市日
附近 118 只；stock 覆盖率 100%、ETF 99.76%、指数 100%）。

## 3. 每日自动补全（T 日收盘后）

### 3.1 目标

保证**每个交易日收盘后 30 分钟内**，全市场（全部 A 股 + 全部 ETF + 基准指数 + 阶梯因子）
的 T 日数据入库，且失败可见、可重跑、不重复。

### 3.2 时序（接在现有 15:30 任务之后）

| 时间 | 步骤 | 实现 |
|------|------|------|
| 15:30 | 全市场股票快照（1 次请求） | 新增 `fetch_stock_spot()`：新浪 `stock_zh_a_spot`（70 页/25 秒/5,580 只，含北交所） |
| 15:31 | ETF 补数 | 新浪分类只有 927 只 → 其余按代码走腾讯/baostock（≈900 只，7-8 分钟） |
| 15:40 | 指数 | 3 个代码，逐个补 |
| 15:42 | 阶梯因子 | 已有 `factor.maintain_daily_factors`（baostock 全市场日接口，1 次/天） |
| 15:43 | 生命周期（每周一） | SH/SZ 退市名单 → `instrument_delistings`/`instruments` |
| 15:45 | 体检 + 告警 | `data-health` 轻量版；异常写 `data_health_run`，日报带一行 |

现状的 15:30 `job_update_market_data` 只跑 watchlist；改为「全市场快照 + watchlist 深补」
（watchlist 仍走多源，保底冗余）。

### 3.3 幂等与水位

* 行情：沿用 `sync_state(code, data_type, adjust='none')`；快照写入是 upsert（四列冲突键），
  重复跑不翻倍。
* 快照日：新增 `sync_state(code='__snapshot__', data_type='stock_spot', adjust='none')`
  记录最后成功日；同日重跑直接跳过。
* 因子：已有 `sync_state('__adj_factor__','adj_factor','none')`。
* 生命周期：按周记录 `__lifecycle__`。

### 3.4 失败与重试

* 每个源独立成败：股票快照失败不影响 ETF/指数/因子。
* 失败落 `data_audit_log`（已有）与 `data/audit/data_fill_<date>.json`；
  水位不推进，下一次启动（`job_startup_backfill`）自动补。
* 重试：源级 3 次指数退避；全作业失败由 `_guarded` 重试（已有）。

### 3.5 告警

* 复用 `app/data/freshness.py`：新增 `stock_spot` 与 `index_daily` 源；
  日报/首页显示「全市场数据：T 日已入库 / N 只缺失」。
* 缺口 > 50 只或关键源连续失败 2 天 → 日报顶部红字。

### 3.6 成本预算

| 步骤 | 请求数 | 实测耗时 |
|------|--------|----------|
| 股票快照 | 70（内部分页） | 25 秒 |
| ETF 补数 | ≈900 | 7-8 分钟 |
| 指数 | 3 | < 5 秒 |
| 因子日更 | 1 | < 5 秒 |
| 体检 | 0（库内） | 10-20 秒 |
| 合计 | ≈1,000 | **10-12 分钟** |

对比现状 `afc sync --all-stocks`（按代码逐只补 2 年，4 小时）与 `afc auto --deep`（2 小时），
日更成本下降两个数量级。

### 3.7 与现有机制的关系

* 不新写调度器：加在 `app/scheduler/jobs.py::job_update_market_data` 内，
  与 `maintain_daily_factors` 同级；`afc auto` / 开机补全 / 网页「刷新全部」自动继承。
* `afc sync` 保持「按代码/按池」语义；`afc data-fill` 是「按天全市场」语义，两者不互相替代。
* 全量重建（退市股、历史缺口）仍用一次性脚本；日更只处理最新一天。

### 3.8 实施状态（2026-11-25）

已落地（M2 完成、M3 完成一半）：

| 能力 | 实现 |
|------|------|
| 全市场股票快照 | `app/data/daily_fill.py::fetch_stock_spot`（新浪 `stock_zh_a_spot`，实测 5,580 行 / 26 秒） |
| 快照行清洗 | `spot_rows`：滤掉成交量为 0（停牌）、收盘为 0、B 股（2/900 开头）、场内基金（5 开头）；**920 开头是北交所，保留**（曾被「9=B 股」误杀） |
| ETF / 指数缺口 | `missing_codes` + `sync_watchlist(only=..., codes=...)`，按缺失名单逐只补 |
| 复权因子 | 复用 `factor.maintain_daily_factors`（`fill_day(factors=False)` 可跳过） |
| ETF 份额折算 | `scripts/detect_etf_splits.py`：单日跌破 -21% 判折算、次日回弹 >25% 判坏点；已补 153 条阶梯 / 143 只 |
| 水位 | `sync_state('__snapshot__','stock_spot','none')`，只进不退 |
| 审计 | `data/audit/data_fill_<YYYYMMDD>.json`（每段耗时、写入行数、错误） |
| CLI | `afc data-fill [--date] [--force] [--skip-etf] [--skip-index] [--skip-factor]` |
| 调度 | `job_update_market_data` 在 watchlist 同步与因子日更之后调用（`factors=False` 避免同进程跑两遍），失败只告警 |
| 生命周期刷新 | `app/data/lifecycle.py`：沪深退市名录 → `instrument_delistings`/`instruments`，再用最后行情日 + 120 天流动性规则判定 active/delisted/unlisted/unknown；`fill_day` 每日调用、7 天节流；实测 7,545 只 / 20.5 秒 |
| 数据体检 | `app/data/health.py` + `afc data-health`（六项、fail 退出码 2）；`job_update_market_data` 每周一执行 |

实际行为与设计的两处偏差：

1. **同日重跑不跳过**：设计写的是「同日重跑直接跳过」，实现选择**幂等重写**——
   快照重抓一次仍然只有 26 秒，而部分失败（例如 ETF 段超时）时能靠重跑补齐，
   跳过反而需要额外判断「上次是否完整」。
2. **收盘前拒绝**：`resolve_day` 在 15:05 前抛错（除非 `--force`），避免把盘中价
   当成收盘价落库；`--date` 只接受当天——历史快照接口不存在，历史缺口必须走 `afc sync`。

未落地：M3 余项（freshness / 日报里的「全市场数据」一行）。ETF 份额折算已按上面的简化规则落地，
但没有单独的 `adj_factor_event` 表——合成阶梯本身带 `src='etf-split'` 前缀，
已足够追溯；需要人工复核时用候选清单 CSV。

首次体检（2026-11-25 13:15）结论 `fail`，暴露的正是待补缺口而不是代码问题：
stock 覆盖率 76.41%（4,259/5,574）、etf 76.31%（1,295/1,697），缺口标的最后一根日线
都停在 2026-11-20（stock 1,186 只、etf 396 只）——2026-11-23/24 两个交易日尚未做全市场补齐；
另有 124 只退市标的无日线（回补任务进行中）。

### 3.9 收益快照读取口径（2026-11-25 修复）

2026-11-23 之后 `daily_bars` 的 `adjust='qfq'` 行不再前进（复权行只在事件日重算），
而 `app/data/universe.py` 原先把 qfq 当数据源——于是 `returns_as_of` 冻结在 2026-11-23，
`afc plan` 以「全量池未就绪，收益快照落后 2 个交易日」停止出结果（宁缺勿滥的保护是对的，
但根因在读口径而不是数据本身）。

改为**只读 `adjust='none'` + 阶梯因子现算**：

* 一次 `SELECT code, trade_date, hfq_factor FROM adj_factor_step WHERE asset_type='stock'`
  取全市场阶梯（O(标的数 × 事件数)，不逐只查）；
* `scale = step_factor / 组内最后一条因子`，用 `np.searchsorted` 定位，与 `app/data/factor.py::factor_for`
  的 merge_asof 公式同构（首条阶梯之前用首条因子兜底）；
* 区间收益与周期位置用复权价算，展示价（nav）用不复权最新收盘（两者末端相等：
  前复权以最后一根为锚）。

实测：`saved 5734`、`max(returns_as_of)=2026-11-25`，耗时 2 分 40 秒；随后
`afc plan --stocks 5 --risk 0.02 --force` 落库 9 条（trade_plan 共 59 行）。
同一口径也是回测面板（`app/bt/panel.py`）的取数方式，两处从此一致。

同时修掉一个自动化误报：`app/automation/__init__.py::_plan_due` 原先同时按
股票（每日）与场外基金（每周）判 due，而场外基金已停用（ETF-only）、`save_trade_plan`
只写股票计划——旧基金计划停在 2026-11-17 却永远没有新记录可写，导致 `afc auto` 的
plan 阶段永远显示未补齐。改为只判股票后 `afc auto --dry-run` 七个阶段全部 `done=True`
（level=ok、lag=0）。

## 4. 接口

```bash
# 每日全市场补一天（默认今天；幂等）
python -m app.cli data-fill --date 2026-11-25

# 只体检，不写库
python -m app.cli data-health

# 因子日更（已有）
python -m app.cli factor-sync --days 5

# 一次性：退市股历史
python scripts/backfill_delisted_raw.py --apply
```

## 5. 实施计划

| 里程碑 | 内容 | 工作量 |
|--------|------|--------|
| M1（当天） | 退市股脚本跑完 + 指数补齐 + 抽查对拍 | 0.5 天 | 指数已完成；退市股后台进行中（308 只候选，约 1.5 小时） |
| M2 | `fetch_stock_spot` + `data_fill` 模块 + CLI | 1 天 | 已完成 |
| M3 | 接入 15:30 作业、freshness、日报一行；单元测试 | 0.5 天 | 15:30 作业与单元测试已完成；freshness / 日报未做 |
| M4 | ETF 折算候选检测 + 人工确认表 + 合成因子 | 1 天 | 已完成（自动判定代替人工确认表，见 §2.3） |
| M5 | 生命周期刷新 + data-health 六项 | 1 天 | 已完成 |

## 6. 验收标准

1. 任意交易日 15:45 后，`stock`/`etf` 最新日行数 ≥ 在册标的数 × 99%。
2. 同一天重复跑 `data-fill`，行数不变（幂等）。
3. 断网/单源失败时水位不推进，恢复后自动补齐（跨 3 天验证）。
4. 退市股 368 只全部有因子台账结论；抽样 10 只与 baostock 前复权对拍通过。
5. 全市场回测的 universe 在 2010-2025 每年 1 月 1 日都 ≥ 当期在册数的 95%。

## 7. 已知限制

* ST 历史缺失 → 涨跌停与选股存在未知偏差（已在报告中披露）。
* ETF 折算依赖人工确认，未确认前该类基金仍可能出现假跳变（候选清单每日生成）。
* 新浪快照只覆盖 A 股 + 部分 ETF；新三板/港股/美股不在范围。
* 厂商因子在早期事件上仍有缺失（如 001914 的 2012-05-17），baostock 自身 qfq 也含该跳变。
* 东财系接口在本网络不可用（`RemoteDisconnected`），故不采用 `stock_zh_a_spot_em`。

## 8. 数据源验证记录（2026-11-25）

| 源 | 接口 | 结论 |
|----|------|------|
| baostock | `query_history_k_data_plus` | 退市股全历史可用；北交所 10004011 不支持 |
| baostock | `query_adjust_factor` | 阶梯因子可用；不含份额折算 |
| baostock | `query_daily_adjust_factor(date)` | 全市场当日事件，1 次调用 |
| akshare/新浪 | `stock_zh_a_spot` | 5,580 行 × 14 列，70 页 25 秒，含北交所 |
| akshare/新浪 | `fund_etf_category_sina('ETF基金')` | 927 行，覆盖不全 |
| akshare/腾讯 | `stock_zh_a_hist_tx` | 退市股可取（000005 到 2024-03-05），单位手/股需核对 |
| akshare/东财 | `stock_zh_a_spot_em`、`stock_zh_a_hist` | 本网络不可用（RemoteDisconnected） |
| akshare | `stock_info_sh_delist`/`stock_info_sz_delist` | 161/213 行，含上市与终止上市日期 |
| akshare | `stock_info_change_name` | 只有名称、无日期 |
