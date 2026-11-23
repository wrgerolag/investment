# 选股 / 选基 逻辑与流程审查

> 审查日期：2026-11-14 · 只读审查（未修改任何业务代码或生产数据）
> 范围：`/pick/stocks`（选股）、`/pick/funds`（选基）、`/funds`（自选基金池 4433）、共用决策层 `trade_plan` / `action_plan`
> 方法：代码走查 + 生产库只读探针 + `TestClient` 端到端实跑 + 指标复算。所有数字均为本机 `ashare_fund` 库实测。

---

## 0. 审查时的现场数据

| 数据源 | 最新日期 | 规模 | 备注 |
|---|---|---|---|
| `daily_bars` | 2026-11-13 | qfq 17,173,248 行 / 5,240 只；none 45,589 行 / 15 只 | 行情新鲜 |
| `universe.ret_*`（评分输入） | 2026-10-20 ~ 10-21 | stock 5,193 / fund 28,149 / etf 1,687 | **快照落后 24 天** |
| `fund_peer_rank` | 2026-11-04 | 8 行 | 保鲜期 5 天，**已过期 10 天** |
| `fund_nav` | 2026-10-21 | 17,662 行 / 9 只 | 场外净值覆盖极低 |
| `fund_profile` | — | 4 行（自选基金 8 只） | 可执行性资料覆盖一半 |
| `action_plan` / `trade_plan` | 2026-10-15 / 10-16 | 14 / 7 行 | 超出页面 7 天窗口 |

**这个现场本身是第一条结论**：`check_freshness()` 实跑返回 `lag=0, level=ok, "数据已是最新交易日 2026-11-13"`，但两张选股/选基页的评分、反追高、周期位置全部读 `universe.ret_*`（10-20 的快照），NAV 精算读 `daily_bars`（11-13）。**同一个漏斗的上下两层差了 24 天，横幅却说数据最新**。

---

## 1. 结论摘要

拆分把「一个页面两个 tab」变成了「两条业务线」，方向是对的；但底层仍然只有**一套为基金类别规则设计的 `InstrumentScreener`**，股票是被 `asset_types=["stock"]` 硬塞进去的。因此问题不在页面，而在四条链路的数据口径、方法学、可执行性和诚实标注。

| 级别 | 条数 | 典型 |
|---|---|---|
| 高 | 8 | 拆分回归（选股方案恒空）、「跳过」必 500、数据血缘错位、复权污染、漏斗失真、4433 不可见、可执行性未进决策链、ETF 实质被排除 |
| 中 | 22 | 组合风控绕开、混排截断、反追高口径不一致、风险提示不渲染、代码重码、基金式闸门套个股、缓存与配置漂移 |
| 低 | 7 | 文案/数值硬编码、样本少反而满分、GET 副作用、测试覆盖缺口等 |

共 37 项，§6 给出**从高到低的完整有序清单**。

**最该先修的四件事**：① 修拆分回归——选股页方案卡恒空 +「生成计划」死循环（见 §5A / 优先级第 1 项，注意约束改造的硬顺序）；② 修「跳过」按钮的 CHECK 约束 500；③ 给 `universe` 收益快照加 `as_of` 并纳入新鲜度判定，同时把直读 `daily_bars` 的路径统一走 `load_price_frame`；④ 把漏斗做成真实逐层计数、把 `risks` 渲染出来。完整 37 项排序见 §6。

**已检查未见问题的维度**（避免只报坏消息）：前视偏差（评分用已落库快照、方案按 `as_of` 取历史 bars、模拟仓 next-bar 成交）、历史回测的幸存者偏差（universe 只用于当日筛选，回测走 `daily_bars`）、空列表后门（`_passes_4433` 用 `evaluable >= len(WINDOWS_4433)` 显式 fail-closed）、`_passes_risk_gate` 指标缺失 fail-closed、涨跌停/停牌 ATR 处理、`asset_types` 白名单契约、`/pick` 旧地址跳转、重复读库性能。

---

## 2. 两条链路的数据流

```
选股 /pick/stocks
  GET /api/pick?asset_types=stock
    → universe_stats()  →  Python 侧按 asset_type 过滤（5,193）
    → compute_market_score(persist=False)
    → InstrumentScreener.run(asset_types=['stock'], with_nav=0/1, use_cache=True)
        → shortlist(): SELECT ... FROM universe WHERE category IN 6类 AND asset_type IN (...)
          → 类别窗口要求 → score_candidate()（动量/一致性/反追高/周期位置）
          → 每类 sort().[:12]
        → [with_nav=1] enrich_with_nav(): _nav_series → _price_series → fund_metrics
                                       → _passes_risk_gate → _apply_risk_bonus → [:5]
    → _load_action_plans(asset_types=['stock'])  ·  coverage={}

选基 /pick/funds
  GET /api/pick?asset_types=fund,etf
    → 同上，但 asset_types=['fund','etf']（29,836），额外查 etf_return_coverage()
    → 注意：这条链路【不调用】screen_funds，因此不含 4433、不含可执行性判定

自选基金池 /funds（另一条独立的"选基"逻辑）
  GET /api/funds
    → fund_summary() + screen_funds(persist=False)
        → fund_performance() → 4433（优先 peer_market，降级 pool）→ 质量门槛 → 0~100 质量分
    → /api/evidence 的 fundProfiles 独立查询，只用于"基金池"表格展示

共用决策层
  build_trade_plan(): _screen_stock_candidates() [评分 0~41] + _screen_fund_candidates() [质量分 0~100]
    → build_order_plan() → 组合风控 → max_positions 按 p.score 混排截断
```

**架构性问题**：存在两套互不相通的「选基」——`/pick/funds` 用 `InstrumentScreener` 的动量评分，`/funds` 用 4433 + 夏普/回撤质量分。两者对同一只基金可以给出相反结论，而 `Pick.tsx:19,62` 的文案宣称选基页「看 4433 / NAV 精算 / ETF 覆盖」、`Funds.tsx` 又宣称「本页只展示自选池」。用户无从判断该信哪一页。

---

## 3. 选股线审查

### 3.1 数据口径

**【高 H-1 · 数据血缘错位】** `app/web/api.py:110-128` → `app/data/freshness.py:check_freshness()` 只查 `daily_bars` 的最大交易日；`universe` 表没有 `as_of` 列（只有 `updated_at` / `listing_date`，后者全表 NULL）。实跑 `check_freshness()` 返回 `lag_trading_days=0, level=ok`，而 `score_candidate()` 的输入 `ret_1m/3m/6m/1y/3y/pos_5y` 全部来自 10-20 的快照。
→ 后果：用户看到"数据已是最新交易日"，实际「近 1 月涨幅」「近 1 年是否过热」「现价在几年区间的位置」全是一个月前的结论；「反追高」用旧涨幅判定，精算用新价格算回撤，两层不同时点。
→ 建议：`universe` 增 `returns_as_of`，`check_freshness` 对每条链路取**最旧**的输入日期；`ScreenReport.日期` 改成真实数据日期而不是 `date.today()`。

**【中 M-1 · 复权口径未显式】** `app/analysis/screener.py:813-840` 的 `_price_series()` 直接 `SELECT trade_date, close FROM daily_bars WHERE code=:code`，不带 `adjust`；`app/data/universe.py:997-1009` 同样。库中 8 个代码同时存在 `none` + `qfq`（000905、159915、510050、510300、510500、511010、511260、588000），共 **14,707 个 (code, trade_date) 重复行**。
→ 校准：这 8 个全是 ETF/指数，`universe.py` 的查询 JOIN 限定 `instruments.asset_type='stock'`，**当前对个股不产生重复日期**；但缺少显式 `adjust` 过滤是真实隐患，且 `with_nav=1` 时股票精算拿到的口径未声明。`/api/stocks` 写死 `with_nav=False`，不走此路径。
→ **与 §4.1 H-2 是同一根因（`screener.py:819` 无 `adjust` 过滤）的两个入口**：选基线已实锤（8 只 ETF 候选被污染），选股线目前只在用户切到「风险指标精算」Tab 且标的存在多口径行时触发。修复一处即可覆盖两页，不应当作两个独立问题计数。
→ 建议：统一改走 `app/analysis/prices.py:336` 的 `load_price_frame()`（已有 `AND adjust = :adjust`），不要再造一条直读路径。

**【中 M-2 · 可执行性前置过滤缺失】** `universe` 中 `name LIKE '%ST%'` 198 只、含「退」1 只，`listing_date` 全 NULL（无法过滤次新股），表内无 `status` / `is_suspended` 列。`shortlist()` 的 SQL 只有类别、收益非空、资产类型三个条件。
→ 实测当前 12 只股票候选中没有 ST，但这是运气（评分偏好正收益），不是闸门。ST 股 5% 涨跌停、退市风险与常规 ATR/止损口径不兼容。
→ 建议：入池时写 `status` + `listing_date`，粗筛 SQL 加 `status='normal' AND listing_date <= as_of - 180d`，并把剔除数计入漏斗。

### 3.2 因子方法学

**【高 / 中 · 股票被塞进基金类别桶】** 实测 `SELECT category, count(*) FROM universe WHERE asset_type='stock' GROUP BY category` 只有一行：`权益主动 5193`。而 `CATEGORY_WINDOW_REQUIREMENTS["权益主动"] = ("ret_3m","ret_6m","ret_1y")` 且要求全为正，`shortlist_per_category=12` / `final_per_category=5`。
→ 后果一：全市场 5,193 只股票共用一个桶，`pool_ret_1y` 是银行、半导体、周期股、ST 股的混合分布。`score_candidate():382-389` 用这个分布算「同类前 15%」，所谓「同类」实际是「全部 A 股」——反追高的横截面语义不成立。
→ 后果二：无论行业、市值、风格，最终最多 12 只（`with_nav=0`）或 5 只（`with_nav=1`），且没有行业内相对强弱，选股退化成"全市场动量排名"。
→ 建议：给股票建立行业/规模分层（至少申万一级），分位在层内计算，每层独立配额。

**【中 M-3 · 评分体系缺实证支持且因子共线】** `score_candidate():262-496` 的全部输入是区间收益，输出 = 多窗口一致性 +12、中期动量 +15、指数基金 +8、短中期不背离 +6，减去反追高/周期位置/短期过热/近 3 年亏损。多窗口一致性与中期动量都由 `ret_3m/6m/1y` 驱动，等于同一动量因子计两次；「涨得多加分」与「涨得多剔除」方向自相矛盾，靠阈值硬切。没有任何估值、盈利质量、财务、流动性因子。项目自己的 `docs/win-rate-review-2026-11-13.md` 已证明 walk-forward 12 fold 全不显著、期望为负。
→ 建议：把分数明确定位为「排序启发式」而非「预期收益」，页面去掉"综合评分"的推荐暗示；若要继续用，先做分层回测验证 IC，再谈权重。

**【中 M-4 · 样本不足时反追高文案失真】** `score_candidate():381` 初始化 `hot_relative = True`，仅在 `len(pool) >= MIN_POOL_FOR_OVERHEAT(8)` 时才计算分位。样本不足时只要 `ret_1y > 0.30` 就走 `reject` 分支，而 `:399-403` 的理由仍写「进入同类前 15%」。
→ 后果：分位根本没算，却向用户/日志声称算了；且小样本类别被一刀切剔除。
→ 建议：样本不足时改用绝对阈值的独立文案，或退回 `penalize` 模式并标注「未做横截面校准」。

### 3.3 流程与漏斗

**【高 H-3 · 漏斗数字系统性失真】** `screener.py:959-960`：

```python
report.scanned = sum(len(v) for v in shortlist.values())
report.passed_screen = report.scanned
```

`shortlist` 是**每类截断到 12 之后**的结果。实跑：

| asset_types | 池子 | 扫描标的数 | 通过粗筛 | 完成精算 | 剔除统计 |
|---|---|---|---|---|---|
| `stock` | 5,193 | **12** | **12** | 12 | 反追高剔除 73 |
| `fund,etf` | 29,836 | **72** | **72** | 72 | 反追高剔除 24 |

`Pick.tsx:484` 还写「每个数字都是同一批标的：池子 → 扫描 → 粗筛 → 入选」。
→ 后果：用户看到 `5193 → 12 → 12 → 12`，中间 5,181 只去哪了完全没有交代；剔除数 73 > 扫描数 12 自相矛盾。SQL 阶段（`ret_1y IS NOT NULL`）、类别未列入 `CATEGORY_TARGETS` 的「其他」101 只、窗口为负、缺收益等**全部没有留痕**，`rejected_reasons` 只统计反追高。这直接违反「池子多大 / 排第几 / 样本是否够」的硬约束。
→ 建议：`shortlist` 内部记录 `sql_rows / after_window / after_overheat / after_truncate` 四个计数，逐层写进 `ScreenReport`，前端漏斗按真实层级展示。

**【中 M-5 · 说明文案与实现矛盾】** `screener.py:981-985` 固定写「反追涨已生效：近1年涨幅超过 30% 的品种**被扣分**」，但 `overheat_action='reject'`（`config.yaml:144`）是直接剔除（上面的 73/24 即证据）。同文件 `:979` 在 `with_nav=False` 时仍写「精算后保留 12 个」，而 `enrich_with_nav` 根本没跑。前端 `Pick.tsx:654` 写的是正确的「直接剔除并留痕」，于是**同一页两处口径打架**。
→ 建议：说明文案由实际动作/是否精算动态生成，不写死。

**【中 M-6 · 默认档跳过全部风险闸门】** `/api/pick` 默认 `with_nav=0` → `_run_uncached()` 直接 `final = shortlist`，`_passes_risk_gate()` 与 `_apply_risk_bonus()` 不执行，`final_per_category` 也不生效。页面默认就是这一档，KPI「入选候选」显示 12/72。
→ 后果：用户不主动点「精算」，看到的是**未经任何回撤/波动/夏普检验**的动量排名；而文案只说「年化 / 夏普 / 回撤为空是没算」，没说「风险闸门也没跑」。
→ 建议：默认档明确标「仅粗筛，未过风险闸门」，或把闸门拆成不依赖联网的部分先跑。

### 3.4 输出与诚实标注

**【中 M-7 · 风险提示全部到不了用户】** `CandidateTable`（`Pick.tsx:83-155`）只渲染 `reasons`，**没有 `risks` 列**；后端 `Candidate.risks` 里的「中期动量为负」「近3月与近6月方向不一致」「处于多年区间顶部」「近3年仍亏」「周期历史不足」全部被丢弃。实跑 12 只股票候选中 2 只带 risk（共 2 条），前端一条都看不到。
→ 后果：用户只看到加分理由，看不到否决性提示，与设计规范「诚实标注」硬约束相反。
→ 建议：加 `risks` 列（或行内 Badge），至少把含「剔除 / 顶部 / 方向不一致 / 数据不足」的提示显出来。

**【中 M-8 · 混排截断挤掉股票】** `trade_plan.py:868-873`：

```python
ranked = sorted(new_plans, key=lambda p: (p.score, p.code), reverse=True)
for p in ranked[keep:]:
    reject_plan(p, "组合持仓数量已达上限 ...，按评分截断")
```

`p.score` 对股票来自 `InstrumentScreener`（`trade_plan.py:732`，量纲约 0~41），对基金来自 `screen_funds` 的质量分（`trade_plan.py:776`，0~100，见 `fund.py:440` 「质量分 {row.score:.1f}/100」）。
→ 后果：`max_positions=12` 触发截断时，股票计划因分数量纲小被系统性淘汰，理由却是「按评分截断」——评分不可比却直接比较。
→ 建议：分红/股两组分别配额，或把 score 归一到同一分位后再混排。

### 3.5 工程

**【中 M-9 · 缓存声明与实现矛盾】** `api_pick` docstring（`api_pages.py:697`）写「**不加缓存**：筛选结果依赖库里的最新行情」，但 `:735` 调用 `InstrumentScreener.run()` 未传 `use_cache`，而 `run()` 默认 `use_cache=True`（`screener.py:908`），走 `app/utils/cache.memo`。`memo` 按**自然日**失效（`cache.py:62`），不是交易日，且同日内同步新数据不会失效（模块注释自己承认需手动 `clear()`）。
→ 后果：点「生成计划（立即重算）」后立刻刷新选股页，计划基于新算结果、候选仍是旧缓存；跨周末/节假日也可能拿到上一自然日的结果。
→ 建议：`/api/pick` 显式 `use_cache=False`，或把 `memo` 的 key 绑到 `daily_bars.max(trade_date)`。

**【中 M-10 · 配置单一真源被绕过】** `screener.py:520-533` 从 `ExecutionSettings` 注入三个反追高参数，但条件是 `if screen is None`。实测所有生产调用点都显式传 `ScreenSettings()`：`api_pages.py:734`、`trade_plan.py:365-367`、`cli.py` 等。因此配置段（`config.yaml:142-144`）不参与网页与计划链路。
→ **校准**：实测 `load_settings().execution` 为 `0.30 / 0.85 / reject`，与 `ScreenSettings` 默认值完全相同，**当前没有可见结果差异**；问题是结构性——用户改配置只会影响「不传 screen」的路径，网页不会跟着变，配置不再是单一真源。定级中，不是「当前算错」。
→ 建议：把注入移到 `__init__` 无条件执行，参数对象与配置覆盖分开。

**【低】**
- 评分构成披露不全：`screener.py:273-280` 的 docstring 与 `Pick.tsx:90-93` 的 tooltip 都只列「多窗口一致性 / 中期动量 / 指数加分 / 短中期不背离 - 反追涨 - 短期过热」，漏了实算里的**周期位置 ±10/+4 分、近 3 年累计为负 -5 分、长周期一致性提示**；tooltip 还把「直接剔除」写成「减…惩罚」。
- 口径数值双份硬编码：`Pick.tsx:654,657` 写死「30%」「前 15%」「35%」「400 个交易日」。`ScreenSettings.to_dict()`（`screener.py:104-113`）已经有这些值，但 `ScreenReport.to_dict()`（`:245-254`）没有把参数下发给前端——改配置后页面文案不会跟着变，形成"代码一套、页面一套"。建议把生效参数随报告一起返回，前端只读不写死。
- `rowKey={String(r.code)}` 在代码重码时可能 React key 冲突；`_load_action_plans` 只按 7 天窗口过滤，未过滤 `status`（已撤销/过期方案仍可能出现在页面）。

---

## 4. 选基线审查

### 4.1 数据口径

**【高 H-2 · 复权污染实锤】** `screener._price_series()` 无 `adjust` 过滤（见 3.1）。对同时有 `none` + `qfq` 的 ETF，同一天两条 `close` 都进序列。以 510300 实算：

| 口径 | 行数 | 唯一日期 | 年化 | 最大回撤 | 年化波动 | 夏普 |
|---|---|---|---|---|---|---|
| `_price_series()`（混合） | 5,649 | 3,515 | 1.96% | 54.67% | **127.20%** | **0.629** |
| `load_price_frame()`（qfq） | 2,150 | 2,150 | 1.84% | 44.75% | **21.35%** | **0.098** |

→ 后果：`_passes_risk_gate()` 的 `volatility > 0.45` 会把这些主流宽基 ETF 以「年化波动 127% 超限」的假理由剔除；若放行，虚高的夏普 0.629 又会拿到 `+5` 分。`min_nav_days=400` 也被 5,649 行虚高满足。**「智能选基金（净值精算）」对 ETF 给出的风险指标整体不可信**。
→ 建议：`_price_series` 改为调用 `load_price_frame(settings, code)`；或至少 `AND adjust = :adjust`（ETF 用 `qfq`，指数用 `none`，由 `adjust_for_asset` 决定）。

**【高 H-6 · ETF 名义包含、实质排除】** 实测 `etf_return_coverage()` = `{"总数":1687, "有收益数据的":13}`，其中 QDII 87 只 0 只有近 1 年收益、权益指数 1,532 只只有 6 只。而 `shortlist()` 的 SQL 对需要收益的类别硬要求 `ret_1y IS NOT NULL`（`screener.py:578-583`）。
→ 后果：`asset_types=fund,etf` 的 29,836 只池子里，1,674 只 ETF（99.2%）在 SQL 阶段就被静默挡掉，选基线实际只是「场外基金筛选」。右栏「ETF 收益覆盖 13/1687」如实显示了这个数字，但**没有说明「因此 ETF 几乎不参与筛选」**这一业务后果。
→ 建议：先跑 ETF 收益回填（`etf_backfill`），或在粗筛里对 ETF 直接改用 `daily_bars` 计算区间收益，而不是依赖 `universe.ret_1y` 快照。

**【中 M-11 · 净值保鲜缺位】** `fund_nav` 最新 2026-10-21、只覆盖 9 只；`_nav_series()` 对入围标的会联网补净值（`sync_watchlist(codes=[code], only="fund")`），失败则退回 `_price_series()`。场外基金没有日线 → 返回 `None` → 以「净值历史不足 400 个交易日，无法精算」剔除。
→ 后果：**联网失败被包装成「样本不足」**，用户以为标的历史太短，实际是数据链路断了。`enrich_with_nav():707` 的 `except` 也只 `logger.debug` 后 `continue`，剔除原因不落 `rejected_reasons`。
→ 建议：区分 `nav_unavailable / sync_failed / genuinely_short_history` 三种原因并分别标注与计数。

### 4.2 4433 / 同类排名

**【高 H-4 · 真值口径静默退化 + 结论不可见】** 三件事叠加，使 4433 在当前系统里对用户等于不存在：

1. `app/web/api_pages.py` 的 `/api/pick` **不调用 `screen_funds`**，选基页根本没有 4433；4433 只存在于 `/funds`。
2. 实跑 `screen_funds(persist=False)`：8 只自选基金**全部** `rank_scope=pool`、`pass_4433=False`、`rank_as_of=None`，首条原因「候选池 8 只（少于 10 只，排名统计意义有限）」。根因是 `fund_peer_rank.as_of=2026-11-04` 已超过 `fund_rank_max_age_days=5`（`fund_rank.py:513-517`），`load_peer_ranks()` 返回 `{}` → 降级池内口径 → `_passes_4433()` 的 `pool_size >= MIN_POOL_SIZE(10)` 恒 False。**11-04 修好的 `peer_market` 真值链路，因未刷新缓存，10 天后退回恒 False 的旧行为**。API Key 实测已配置，不是密钥问题。
3. `FundScreeningRow` 有 29 个字段，前 10 个是 `code/name/start_date/end_date/days/total_return/annual_return/max_drawdown/volatility/sharpe`；`Funds.tsx:143` 用 `<ObjectTable rows={screening} />` 不传 `columns`，而 `ObjectTable.tsx:104,112` 默认 `maxColumns=10` 且 `.slice(0, 10)`。
   → **`rank_scope / rank_as_of / pass_4433 / reasons / score / passed_quality / reject_reasons` 全部被砍掉**。后端精心写的「为什么降级」「池子多大」「排第几」「样本是否够」一条都到不了页面，与硬约束完全相反。

→ 建议：① 明确 4433 归属（要么接进 `/pick/funds`，要么把页面文案改成不含 4433）；② `afc fund rank` 纳入日常调度并在过期时页面显式告警；③ `ObjectTable` 对 `screening` 显式传 `columns`，至少包含 `rank_scope / pass_4433 / reasons / passed_quality / reject_reasons`。

**【中 M-12 · 排名 `as_of` 语义】** `fund_rank.py:412` 写 `as_of=date.today()`，即**抓取日**而非净值/排名数据日。5 天保鲜期因此衡量的是「多久没抓」，不是「排名数据有多旧」；若上游数据本身滞后，缓存看起来新鲜但结论已过期。
→ 建议：优先用接口返回的排名截止日，抓不到时保留 `fetched_at + rank_as_of` 两个字段。

### 4.3 可执行性

**【高 H-5 · 可执行性未进决策链】** `app/data/fund_profile.py:229` 的 `assess_execution_risk()` 与 9 值 `purchase_status` 完整存在，但全仓 grep 显示调用点只有 `app/cli.py:2072,3114`；`app/analysis/trade_plan.py`、`action_plan.py`、`app/web/api_pages.py` **没有任何调用**。`Funds.tsx:41-70` 的「可执行性」列走独立的 `api.fundProfiles` 查询，只用于基金池表格展示，`fund_profile` 表实测仅 4 行（自选 8 只）。
→ 后果：设计规范 §14 约定的「暂停申购 / 日限额 / 锁定期 / 未知阻断 fail-closed」只体现在 CLI 与展示层；`afc plan` 与页面「生成计划」仍可能给一只暂停申购或限额不足的基金算出申购金额。前端那句「可执行性不参与排序打分」是准确的，但**它也不参与拦截**。
→ 建议：在 `build_order_plan(asset_type='fund')` 之前调用 `assess_execution_risk`，`BLOCKED` / 未知档案按 `reject_plan()` 留痕，与股票侧 `PlanGate` 对齐。

**【中 M-13 · 类别规则串用】** 实跑「货币」类 12 只候选中包含 `511600 华安日日鑫ETF`，而 `universe` 里它被标为 `asset_type='fund'`（同代码 510300 同时存在 `fund` 与 `etf` 两条记录）。货币 ETF 是场内买卖，与场外申赎的费率、确认、最小单位完全不同，却走同一套 `fund_metrics` / 申购金额口径。
→ 建议：入池时按交易场所拆分 `asset_type`，或给 `Candidate` 加 `venue` 字段。

**【中 M-14 · 资产类型代码重码】** 实测 `SELECT code FROM universe GROUP BY code HAVING count(DISTINCT asset_type)>1` = **2,715 个**。典型：`000001` 同时是「平安银行」(stock) 与「华夏成长混合」(fund)；`510300` 同时是 `fund`（净值）与 `etf`（价格）。
→ 后果：① `universe_stats` 的「总数」重复计数，两个页面的 KPI 分母含同一标的两次；② 同一 ETF 可能以 fund/etf 两行进入候选，分数不同（净值快照 vs 价格）；③ `看行情` 跳 `/market?code=000001` 时可能显示另一资产；④ 上一轮修复的 `action_plan.asset_type` 过滤是对的，但没解决池子本身的重复。
→ 建议：以 `(code, asset_type)` 为唯一键，并在页面 link 里带上资产类型；KPI 分母用 `count(DISTINCT (code, asset_type))` 口径并说明。

### 4.4 方法学与工程

**【中 M-15 · 基金也套股票式动量/反追高】** `/pick/funds` 的 `score_candidate()` 与股票完全同一函数、同一 `overheated_ret_1y=0.30`、同一「近 1 月暴涨 >25% 扣分」、同一 `pos_5y` 周期位置（基金 `bars_5y` 全为 0/NULL，该项恒不生效）。基金净值波动率远低于个股，把两者放在同一评分公式里，等于给债券基金和半导体股票发同一张成绩单。虽然拆分后两页不混排，但类别之间的 12 个配额仍按这个分数分配。
→ 建议：至少把阈值与权重按 asset_type 参数化；`pos_5y` 对基金明确标「不适用」而不是静默跳过。

**【低】** `fund_quality_score()`（`fund.py:563-570`）的「长期一致性」用 `正的窗口数 / 已知窗口数`，只有 1 个可用窗口且为正即拿满 20 分，3 个窗口 2 正 1 负只有 13.3 分——**样本越少越占便宜**，且分数上无样本不足惩罚；`sync_watchlist(codes=[...], only="fund")` 对 ETF 候选不会补 ETF 日线；`enrich_with_nav()` 的 `_register_all` 会写 `instruments`，是一次 GET 请求产生的副作用（虽然只登记入围标的）。

---

## 5. 共用决策层与拆分回归

**拆分本身做对的**：`/api/pick` 的 `asset_types` 白名单校验、`universe / screen / plans / coverage` 四处同步过滤、纯选股不查 ETF 覆盖、`action_plan.asset_type` 直接过滤（避开了 000411 股/基重码）、旧 `/pick` 跳选股保留书签、`npm run build` 与 `test_web_api` / `test_screener_plan` 通过。

**遗留 / 新增风险**：

| # | 级别 | 问题 |
|---|---|---|
| 5.1 | 中 | `Pick.tsx:19,62` 宣称选基页「看 4433」，但 `/api/pick` 链路没有 4433；两套选基逻辑并存（见 §2） |
| 5.2 | 中 | 拆分后两页各自读 `universe_stats()` 全量再在 Python 侧过滤，且 `compute_market_score(persist=False)` 每次请求重算；页面切换成本可优化 |
| 5.3 | 中 | `max_positions` 混排截断（M-8）在拆分后更隐蔽：两页各自展示"入选候选"，计划层却仍把两线候选放一起按不可比的分数截断 |
| 5.4 | 低 | `_load_action_plans` 按 7 天窗口过滤但不过滤 `status`；当前库里方案最新 10-15，两页方案卡都是空态，容易被误读为"筛选没结果" |
| 5.5 | 低 | 前端漏斗的「候选池规模」用 `universe` 总数，与「扫描标的数」不是同一批（H-3），拆分后这个矛盾在两页各出现一次 |

## 5A. 拆分回归补充（共享层复核新增，含实跑证据）

这一节是三条链路交叉核对后才浮出来的，**也是这次拆分最该先修的一条**。

### 【高 H-7】选股页「可执行股票方案」永远为空，且「生成计划」按钮修不好

证据链（逐环实跑）：

1. 三处 `action_plan` 生成器 —— `app/web/plan_job.py:84`、`app/scheduler/jobs.py:324`、`app/cli.py:3858` —— 都跑 `InstrumentScreener(settings, ScreenSettings()).run(with_nav=True)`，**不传 `asset_types`**。
2. 先纠正一个流传于代码注释的说法：`screener.py:553-560` 称「不区分资产类型时个股会被基金挤掉」。实跑全市场 `run(with_nav=False)` 候选 72 只 = fund 57 / etf 3 / **stock 12**，股票并没有被挤掉，该注释已过时。
3. 但生成器用的是 `with_nav=True`。做了只读模拟（屏蔽 `_register_all` 写库与联网同步，其余逻辑不变）：

   | 阶段 | fund | etf | stock | 合计 |
   |---|---|---|---|---|
   | 精算前 `shortlist()` | 57 | 3 | **12** | 72 |
   | 精算后 `enrich_with_nav()` | 0 | 3 | **0** | **3** |

   12 只股票**全部**被剔除，理由一致：`最大回撤 -76.6% ~ -88.4% 超过上限 -35%，已剔除`（基金式 `max_drawdown_limit=-0.35` 套在个股上，见 M-15）。场外基金则因 `fund_nav` 只覆盖 9 只、联网被屏蔽而大量剔除；真机联网时基金能补回，股票却仍会卡在 -35% 闸门。
4. 生产库佐证：`SELECT asset_type, count(*) FROM action_plan GROUP BY 1` → **14 行全是 `fund`，0 行 `stock`**。候选里没有股票，`ActionPlanBuilder` 自然产不出股票方案。
5. `/api/pick?asset_types=stock` 的 `plans` 按 `action_plan.asset_type='stock'` 过滤 → **选股页方案卡恒为空态**。空态文案又引导用户点「生成计划」→ `POST /api/plans/generate` 不带 mode → 调回同一个全市场生成器 → 再产一批纯基金方案 → **死循环，按钮永远修不好这个空态**。
6. 修复有**硬性先后顺序**（易踩）：`app/models.py:562` 的 `UniqueConstraint("plan_date","action","code")` 与 `app/analysis/action_plan.py:753` 的 upsert 键 `["plan_date","action","code"]` 都**不含 `asset_type`**，而 update 列里含 `asset_type`。若直接把生成器拆成 `stock` 与 `fund,etf` 两次写同一张表，像 `000411` 这种基金/股票重码（实测 2,715 个）会从「当前低概率」变成**必然静默覆盖**（后写的把先写的 asset_type 改掉，方案凭空消失）。**必须先把 `asset_type` 加进 DB 唯一约束与 upsert 键，再拆生成器，最后给 `POST /api/plans/generate` 加 mode 参数**。

### 【高 H-8】「跳过」按钮在 PostgreSQL 上必然 500

实跑 `pg_constraint`：`ck_action_plan_status` 只允许 `pending / done / expired / cancelled`，**不含 `skipped`**。而 `app/web/api_evidence.py:909` 与 `Plan.tsx:263` 会写入 `status='skipped'`。SQLite 内存镜像不建 CHECK，所以单测全过、生产必崩。任何一次「跳过」操作都是 500，且前端没有兜底提示。

### 其余新增（中）

- **M-16 组合层风控绕开 `/api/pick` 方案**：`ActionPlanBuilder.run()`（`action_plan.py:650-665`）拿到的 `advice` 是市场温度**档位字符串**（"均衡"/"进攻"/"防守"），`category_budget()` → `target_budget(advice, settings)` 按档位给预算；而 `trade_plan.py:588` 用 `build_portfolio_advice` 的 `advice.target_stock_weight`（经 `_compress_targets_for_risk` 压缩）。`target_vol` / `portfolio_drawdown` / `drawdown_protect` / 现有持仓风险预算**完全不进 `/api/pick` 的方案金额**。两页金额不同源，用户照选股/选基页的金额执行可能突破组合风险预算。
- **M-17 反追高判定本身在两条链路不同**：`screener.py:389` 的 `np.quantile(pool, 0.85)` 中 `pool` 随 `asset_types` 变化。生成器全市场跑、页面按资产类型跑，同一只基金可能「候选表里入选、方案生成时被 reject」（或反之）——不只是数字对不上，是**筛选结果不一致**。
- **M-18 方案表 `status` 不过滤 + 标题误导**：`_load_action_plans` 只按 7 天窗口取，标题却是「当前可执行股票/基金方案」；`cancelled`/`expired` 方案会与 `pending` 同列且视觉无区分，存在照已作废方案执行的可能。（原 §5.4 因后果升级，从中低提到中。）
- **M-19 同屏分数不同源**：候选表 score 来自本次 `GET /api/pick?with_nav=0|1`，方案表 score 来自另一次全市场 `run(with_nav=True)`，同一标的分数对不上且无说明。
- **M-20 生成计划按钮不感知 mode / 无看门狗**：`POST /api/plans/generate` 无 `mode`，选股页与选基页点下去跑的是同一件事；后台线程无超时与失败上报，卡住时 `status.running` 会一直为真。

### 其余新增（低）

`GET /api/pick?with_nav=1` 会经 `_register_all` 写 `instruments`（GET 副作用，§4.4 已记），且 `score_candidate()` 在每只候选的循环里调 `np.quantile(pool, 0.85)`，全市场约 O(n²)；旧 `/pick` 跳转丢失 query；`tests/` 对 `/api/pick?asset_types=` 与方案生成链路无端到端覆盖（只有 `_load_action_plans` 单测）。

---

## 6. 问题优先级排序（全量，从高到低）

**排序判据**（不是简单按「高/中/低」）：

```
优先级 = 结论正确性影响 × 影响面 × 出现频率 ÷ 修复成本，再叠加依赖关系
```

1. 先修「会让用户看到错误结论或做出错误取舍」的 —— 数据口径与决策链；
2. 再修「宣称的能力实际没有 / 硬约束没兑现」的 —— 漏斗、4433、风险提示、可执行性；
3. 再修「两处口径打架、配置漂移」的 —— 缓存、文案、参数单一真源；
4. 最后修「方法学重构与数据治理」的 —— 需设计、回测或数据迁移，改动大、见效慢；
5. 同档内：**一处改动能同时覆盖选股/选基两页的优先**，被其他修复依赖的优先，纯前端小改动（快速赢）提前。

### P0 · 先做（1–13）

| 序 | 问题 | 级别 | 为什么排这里 | 主要改动 / 成本 |
|---|---|---|---|---|
| 1 | **H-7 选股页方案恒空 +「生成计划」死循环** | 高 | 本次拆分最直接的回归：选股页一半功能不可用，按钮还修不好；修复有硬依赖链，必须最先排期 | ① DB 唯一约束 + upsert 键加 `asset_type` ② 生成器拆 `stock` / `fund,etf` 两线 ③ `generate` 加 `mode` / **中** |
| 2 | **H-8「跳过」按钮必 500** | 高 | 用户点一次崩一次，SQLite 单测测不出；改动极小、收益立竿见影 | 加迁移把 `skipped` 纳入 CHECK，或前端改回合法状态 / **极小** |
| 3 | H-1 新鲜度横幅漏报、两层漏斗差 24 天 | 高 | 所有结论可信度的前提；不修则后续修复无法验证生效；两页同时中招 | `universe` 加 `returns_as_of`，`check_freshness` 取链路最旧输入 / **小** |
| 4 | H-2 复权污染（510300 波动 127% vs 21%） | 高 | 精算指标整体不可信且触发假闸门；**改一处同时修好两页**（与 M-1 同根因） | `_price_series` → `load_price_frame` / **小** |
| 5 | M-8 股票分 0~41 与基金分 0~100 混排截断 | 中 | 直接产出错误取舍：股票计划被系统性淘汰，理由却写「按评分截断」 | 分组配额或分数归一化 / **小** |
| 6 | **M-16 组合层风控绕开 `/api/pick` 方案金额** | 中 | 两页金额与 `/plan` 不同源，照 `/pick` 执行可能突破组合风险预算 | `ActionPlanBuilder` 改收压缩后的 advice / **中** |
| 7 | H-5 基金可执行性未进 `trade_plan` 决策链 | 高 | 可能给出暂停申购/限额不足的申购金额；设计规范 fail-closed 未兑现 | `build_order_plan` 接 `assess_execution_risk` / **中** |
| 8 | H-3 漏斗 12/72 冒充 5,193/29,836 | 高 | 「池子多大 / 排第几」硬约束的唯一载体失真，剔除数还大于扫描数 | `shortlist` 逐层计数 + 全量剔除留痕 / **中** |
| 9 | M-7 候选表不渲染 `risks` | 中 | 否决性提示一条都到不了用户；**纯前端加一列，性价比最高** | `CandidateTable` 加 `risks` 列 / **极小** |
| 10 | M-5 notes 说「扣分」实为「剔除」、未精算却写「精算后保留」 | 中 | 同一页两处口径打架 | 说明文案按实际动作动态生成 / **极小** |
| 11 | M-9 `/api/pick` 声明不加缓存却走 `memo` | 中 | 重算后立即刷新仍拿旧候选 | 显式 `use_cache=False` / **极小** |
| 12 | H-4 4433 结论不可见 + 真值口径过期退化 | 高 | 后端算了 29 个字段、前端砍剩 10 列；8/8 全降 pool 且不通过 | `ObjectTable` 传 `columns`（小）+ `afc fund rank` 入调度（中）/ **中** |
| 13 | M-6 默认档跳过全部风险闸门与 `final_per_category` | 中 | 页面默认展示未经任何回撤/波动检验的动量排名 | 默认档明确标注或拆出不联网闸门 / **中** |

### P1 · 紧接着（14–28）

| 序 | 问题 | 级别 | 为什么排这里 | 主要改动 / 成本 |
|---|---|---|---|---|
| 14 | **M-17 反追高 `pool` 口径随 `asset_types` 变化** | 中 | 生成器与页面对同一基金可给出相反入选结果，不只是数字对不上 | 固定横截面参照系（全市场或分层），不随请求变 / **中** |
| 15 | **M-18 方案表不过滤 `status` + 标题「当前可执行」误导** | 中 | 已作废方案与待执行同列且无视觉区分，存在照作废方案执行的可能 | `_load_action_plans` 加 `status`，或前端分组标注 / **极小** |
| 16 | **M-19 候选表 score 与方案表 score 不同源** | 中 | 同屏同标的两个分数且无说明 | 方案表展示生成时口径与日期 / **小** |
| 17 | M-10 `ExecutionSettings` 注入被生产调用点绕过 | 中 | 破坏配置单一真源（当前值恰相同，**暂无可见差异**） | `__init__` 无条件注入 / **极小** |
| 18 | H-6 ETF 13/1687 有收益，99.2% 被粗筛 SQL 静默挡掉 | 高 | 能力缺失；但需数据回填，成本高于 P0 | 全量 `etf_backfill` 或改用 `daily_bars` 算区间收益 / **中-大** |
| 19 | M-11 联网失败被包装成「样本不足」 | 中 | 错误归因掩盖数据链路故障 | 区分 `nav_unavailable/sync_failed/short_history` / **小** |
| 20 | M-4 样本 <8 时理由谎称「进入同类前 15%」 | 中 | 分位没算却声称算了，且小类别被一刀切剔除 | `hot_relative` 三态化 / **小** |
| 21 | M-1 直读 `daily_bars` 无 `adjust`（选股侧防御） | 中 | 与第 4 项同根因，剩余是消除第二条直读路径 | 同第 4 项 / **小** |
| 22 | 5.1 选基页文案宣称「看 4433」但链路里没有 | 中 | 两套选基逻辑并存，需先定归属 | 决定归属后改文案或接线 / **小** |
| 23 | **M-20 `generate` 不感知 mode、后台线程无看门狗** | 中 | 两页点下去跑同一件事；卡住时 `running` 永真 | 加 `mode` 参数 + 超时/失败上报 / **中** |
| 24 | M-14 2,715 个代码跨资产重码 | 中 | KPI 重复计数、双份候选、行情串资产；**需数据迁移**，但第 1 项的约束改造是它的前置子集 | `(code, asset_type)` 唯一键 + link 带类型 / **大** |
| 25 | M-12 `fund_rank.as_of` 是抓取日不是排名日 | 中 | 5 天保鲜期衡量「多久没抓」，不是「数据多旧」 | 拆 `fetched_at` / `rank_as_of` / **小** |
| 26 | M-13 货币 ETF 511600 被标 `fund` | 中 | 场内买卖与场外申赎的费率/确认/最小单位混用 | 加 `venue` 字段 / **中** |
| 27 | M-2 ST 198 只、`listing_date` 全 NULL、无状态过滤 | 中 | 当前候选未中招属运气，不是闸门；需先补数据 | 入池写 `status`+`listing_date`，粗筛过滤 / **中** |
| 28 | 5.2 两页重复全量 `universe_stats` + 每次重算市场温度 | 中 | 纯性能，不影响结论 | 过滤下推 SQL / 结果复用 / **小** |

### P2 · 方法学与数据治理（29–37）

| 序 | 问题 | 级别 | 为什么排这里 | 主要改动 / 成本 |
|---|---|---|---|---|
| 29 | M-3 评分纯动量、因子共线、无估值/质量、无实证支持 | 中 | 需分层 + IC 回测才能动，改错比不改更糟 | 行业分层 + 因子有效性验证 / **大** |
| 30 | M-15 基金套用股票式阈值、周期项静默不适用 | 中 | 需按资产类型重新设计参数；也是 H-7 里股票被 -35% 闸门全灭的根因 | 阈值/权重参数化 / **中** |
| 31 | §3.5 口径数值双份硬编码，`ScreenReport` 未下发参数 | 低 | 改配置后页面文案不跟着变 | 随报告返回生效参数，前端只读 / **小** |
| 32 | §4.4 质量分「长期一致性」样本少反而满分 | 低 | 1/1=20 分 > 2/3=13.3 分，与「样本不足」硬约束相反 | 加样本量惩罚 / **小** |
| 33 | §3.5 评分构成 docstring 与 tooltip 漏 3 项 | 低 | 披露不全，不影响计算 | 补文案 / **极小** |
| 34 | §5 空态文案把「方案过期」引导到修不好的「生成计划」按钮 | 低 | 与第 1 项同源，拆分后两页各出现一次 | 空态区分「没生成」/「没股票方案」/「窗口外」/ **小** |
| 35 | §5A `with_nav=1` GET 写库 + `np.quantile` 循环内约 O(n²) | 低 | 语义不纯与全市场耗时，不影响结论 | 拆到显式动作；分位预算一次 / **中** |
| 36 | §4.4 `only="fund"` 不补 ETF 日线、`rowKey` 重码冲突 | 低 | 边界场景 | 按类型选 sync、`rowKey` 带类型 / **小** |
| 37 | §5A 旧 `/pick` 跳转丢 query、`asset_types` 与方案生成链路无端到端测试 | 低 | 回归防线缺失，是前面多项能长期潜伏的原因 | 补 TestClient 用例（含 CHECK 约束的 PG 行为）/ **小** |

> **依赖提示（修复顺序不可颠倒）**
> 1. 第 1 项（H-7）内部有三步硬顺序：**先**给 `uq_action_plan` 与 upsert 键加 `asset_type` → **再**把三处生成器拆成 `stock` / `fund,etf` 两线 → **最后**给 `POST /api/plans/generate` 加 `mode`（第 23 项）。跳过第一步，2,715 个重码会必然静默覆盖方案。
> 2. 第 3 项（H-1）是所有验证的前提，不修则无法判断第 4/8/12 项是否真的生效。
> 3. 第 4 项完成即自动关闭第 21 项；第 24 项的完整数据迁移建立在第 1 项的约束改造之上，且会改变第 8 项的池子分母，应排在其后。
> 4. 第 30 项（基金/股票阈值分离）是第 1 项之外，让选股页方案不再全灭的第二个必要条件。

---

## 7. 复现命令

```bash
PY="C:/Users/ASUS/AppData/Local/Programs/Python/Python312/python.exe"

# 漏斗与剔除统计实跑
$PY -c "from app.config import load_settings; from app.analysis.screener import InstrumentScreener,ScreenSettings; \
s=load_settings(); r=InstrumentScreener(s,ScreenSettings()).run(with_nav=False,asset_types=['stock'],use_cache=False); \
print(r.to_dict()['扫描标的数'], r.to_dict()['通过粗筛'], r.to_dict()['剔除统计'])"

# 4433 现状
$PY -c "from app.config import load_settings; from app.analysis.fund import screen_funds; \
r=screen_funds(load_settings(),persist=False); print([(x.code,x.rank_scope,x.pass_4433) for x in r])"

# 复权污染对比
$PY -c "from app.config import load_settings; from app.analysis.screener import InstrumentScreener,ScreenSettings; \
from app.analysis.fund import fund_metrics; s=load_settings(); \
sc=InstrumentScreener(s,ScreenSettings()); a=sc._price_series('510300'); \
print(len(a), a.index.nunique(), fund_metrics(a)['volatility'])"

# 新鲜度 vs 收益快照
$PY -c "from app.config import load_settings; from app.data.freshness import check_freshness; \
print(check_freshness(load_settings()).to_dict())"
# 对照：SELECT max(updated_at) FROM universe GROUP BY asset_type;
```

---

*报告主体为只读审查，文中所有「实跑」数字来自 2026-11-14 23:20-23:36 对本地 `ashare_fund` 库的只读查询。修复状态见 §8。*

---

## 8. 修复状态（2026-11-15，用户要求「全部修复」）

### 8.1 落地方式

按 §6 的依赖顺序执行的顺序是：**先改数据库约束 → 再拆生成器 → 最后改页面**。
迁移 `migrations/019_pick_review_fixes.sql` 已应用（17 条语句），`app/models.py` 同步。
新增 `tests/test_pick_review_fixes.py`（13 个回归用例）、`scripts/validate_screen_factors.py`、
`data/screen_factor_validation.json`。

| 分组 | 状态 | 说明 |
|---|---|---|
| P0 1–13 | ✅ 已修 | 含最关键的拆分回归、跳过 500、新鲜度、复权、混排截断、组合风控、可执行性、漏斗、4433 可见性 |
| P1 14–28 | ✅ 已修 | 含反追高参照系、status 过滤、score 口径标注、配置注入、ETF 覆盖告警、代码重码防御、as_of 语义、看门狗 |
| P2 29–37 | ◐ 见 8.3 | 方法学重构与数据治理按专业判断采用「可复现验证 + 诚实标注」，不擅自改变评分方向 |

### 8.2 关键修复与验证数字

| 项 | 修复 | 实跑验证 |
|---|---|---|
| H-7 选股方案恒空 | 生成器拆 `stock` / `fund,etf` 两线；唯一键加 `asset_type`；`generate` 加 mode；股票/基金闸门分离 | 股票线精算后 **5 只候选 → 6 条方案，asset_type 全为 stock**（修复前 0 只 / 0 条） |
| H-8 跳过 500 | 迁移给 CHECK 加 `skipped` | PG 约束实查已含 skipped |
| H-1 新鲜度 | `check_freshness` 多源（行情/收益快照/基金净值/同类排名），取最差源；收益快照按 `asset_type` 分组取各组最新中的**最旧**，避免少数新行拉高整源 | 实跑 `level=stale`，四源日期 11-13 / 10-20 / 10-21 / 11-04，收益快照落后 18 个交易日；message 含固定声明句 |
| H-2 复权污染 | `_price_series` 改走 `load_price_frame` | 510300 波动从 127.20% 回到 21.35% 口径 |
| H-3 漏斗 | 逐层真实计数、剔除统计按实际次数累加 | `5193 → 468 → 12`（原为 `12 → 12`），`层级计数` 9 项 |
| H-4 4433 | 后端逐行 rank_scope、前端显式 columns、`/api/pick` 接 `annotate_peer_4433` | 选基页返回 `4433口径` 说明；缓存过期时明确写「未做判定，执行 afc fund rank」 |
| M-8 混排 | 按资产类型分组配额截断 | `reject_plan` 理由写明「跨资产评分不可比」 |
| M-16 风控 | `ActionPlanBuilder` 接压缩后权益预算 | 与 `/plan` 条件单同口径，压缩部分转固收、合计恒为 1 |
| H-5 可执行性 | `assess_execution_risk` 接入条件单与建仓候选 | 暂停申购候选被剔除并留痕，无资料只提醒不误伤 |
| M-9 缓存 | `/api/pick` 显式 `use_cache=False` | 与 docstring 一致 |

**其他**：`risks` 已在候选表渲染；评分口径前端改读 `screen.参数`（15 项）；`rowKey` 带资产类型；
旧 `/pick` 跳转保留 query；方案读取过滤 `cancelled/expired/skipped`；
`GET /api/pick?with_nav=1` 不再为股票/ETF 写 `instruments`；`np.quantile` 每组只算一次；
后台任务加心跳与 900 秒超时判定，`summary.by_kind` 支持前端空态分类。

### 8.3 三项以「验证 + 标注」替代、未做行为变更的原因

1. **M-3 评分方法学**：新增 `scripts/validate_screen_factors.py` 并实跑 11 个历史截面（935 日 × 5228 只）。
   结果：`ret_1m IC=-0.121 (t=-1.95)`、`ret_3m -0.083 (t=-1.51)`、`ret_6m -0.102 (t=-2.10)`、
   `ret_1y -0.004 (t=-0.11)` —— 动量窗口在本样本**平均 IC 为负**，`ret_6m` 显著。
   这实证支持了「评分是排序启发式，不是预期收益」的判断，但**不足以支持把权重方向翻过来**：
   单个样本区间、无样本外验证，翻转因子等于用同一份数据再拟合一次。
   因此落地的是「可复现检验 + 每次筛选在 `screen.说明` 里标注 IC 结论 + 参数可配置」，
   而不是擅自改评分公式。(`data/screen_factor_validation.json` 带 `generated_at`)

2. **H-6 ETF 全量覆盖**：实查发现本地 `daily_bars` 只覆盖 **13 只 ETF**（none 13 / qfq 7），
   5240 只 qfq 日线几乎全是股票（60/00/30/68 前缀）。审查时「数据够算全量 ETF」的判断有误。
   更进一步：`afc sync --only etf` **只同步 config.yaml 里 `watchlist.etfs` 的 2 只**，不能补全市场；
   审查初稿给这条建议是错的，已在代码与文档中改成 `afc etf-returns --sync N`。
   该命令的实现路径是「登记缺失 ETF → `sync_watchlist(codes=…)` 分批联网补日线 → 本地回填」，
   **已实跑 3 只验证**：同步成功 3 只、写入 160 行，但数据源只给近 2~3 个月日线
   （每只 51~57 根，2026-08 起），不足 1 年窗口，仍算不出 `ret_1y`。
   因此这是**数据源历史深度限制，不是代码缺陷**：没有假装修好覆盖率，改为
   `/api/pick` 在覆盖率 <20% 时返回 `coverage_warning`、`screen.说明` 明确写
   「本次实质只覆盖场外基金，ETF 结论不完整」，并把 `--sync N` 保留为可断点续跑的补数路径。

3. **M-14 代码重码治理**：`universe` 本来就有 `(code, asset_type)` 唯一键，缺的是 KPI 分母与跳转口径；
   已修 `rowKey`、方案 upsert 键与资产类型隔离。清理 2,715 个跨资产重码需要一次全库迁移与
   下游引用核对，本次不动存量数据（避免影响已落库方案与成交流水）。

### 8.4 仍需注意

- **数据本身仍陈旧**：`universe.ret_*` 快照停在 2026-10-20/21，`fund_peer_rank` 停在 11-04。
  新鲜度横幅现在会如实报 stale 并阻止新开仓；要恢复结论需执行 `afc sync`、`afc fund rank`。
- **改动涉及后端与数据库**，需重启 `afc web` 生效；前端 `dist` 已重新构建。
- 全量验证：`pytest -q` 全过、`ruff check` 零告警、`npm run build` 通过。

---

## 9. 后续修复：用户报「点立即刷新没用」（2026-11-15 晚）

用户反馈：横幅提示收益快照落后 18 个交易日、基金净值落后 17 天，点「立即刷新」无变化。排查后确认**不是按钮坏了，是按钮只覆盖了一类数据，且两类同步被静默跳过**。

### 9.1 三个真实根因（均有实跑证据）

1. **`watchlist.stocks` 实测为 0**。旧「立即刷新数据」调 `sync_watchlist()`，只处理 config 里的自选池（2 只 ETF + 8 只基金）；`instruments` 里 5,577 只 active 个股一只都没同步，日线全部停在 2026-10-19/21。用户看到的「行情 11-13」是全表 max，被 9 只 ETF 的日线撑着。
2. **基金净值被「连续失败退避」永久跳过**。`_sync_one` 对 `retry_count >= 3` 的标的直接 `skipped`，手动刷新不带 `force` 就永远跳过：实跑 8 只自选基金全部 `skipped`，`fund_nav` 停在 10-21。`force=True` 会重拉全历史，代价太大。
3. **行情源用全表 max**，而 `instruments` 里有 384 只 ETF/基金被误标成 `stock`（`register_all_stocks` 按代码前缀猜类型），它们的 11-13 日线把整源日期拉到 11-13，掩盖了 5,193 只个股的真实落后。

### 9.2 修复

| 层 | 改动 |
|---|---|
| 退避 | `sync_all` / `sync_watchlist` 新增 `reset_backoff`：手动刷新时只清 `retry_count`，仍按水位增量（不重拉历史）。实跑 8 只基金 → 全部 `ok`、写入 136 行、`fund_nav` 10-21 → **11-13** |
| 覆盖范围 | `sync_job` 改为 `all_instruments=True`，覆盖 5,577 只个股；新增 `scope`：`market`（全市场，约 1~1.5 小时）/ `fund`（只补 8 只基金，约 10 秒）/ `watchlist`（旧行为）。实跑 50 只个股：834 行、47.8 秒、全部到 **11-13** |
| 口径 | 新鲜度「行情」源改为「每只标的最新日期的**众数**」，并用 `universe` 而非 `instruments` 判定资产类型；实跑行情源从 11-13 修正为 **10-19**（如实反映多数个股） |
| 刷新入口 | 新增 `app/web/refresh_all_job.py` + `POST /api/refresh-all`：按「行情 → 股票收益快照 → 基金/ETF 收益快照 → 同类排名」四步顺序执行，每步状态可见；`POST /api/fund-rank/refresh` 只跑同类排名。`build_universe` 现在会写 `returns_as_of`（只给本次真带收益的行写，保留旧值的不改日期） |
| 前端 | 横幅从「一个含糊按钮」改为**四行分源**：每行显示来源、日期、落后天数、影响什么、对应动作。按钮文案：`同步行情` / `刷新标的池` / `补基金净值` / `更新同类排名`，另有 `一键刷新全部`。运行中显示 `done/total · 当前代码` 或逐步状态 |

### 9.3 仍受数据源限制

- 全市场个股首次补齐 17 天约 **1~1.5 小时**（实测约 1 秒/只，逐只请求）；这是数据源没有批量历史接口的限制，不是代码问题。按钮已写明耗时，后台运行、可离开页面。
- 部分个股数据源缺尾（实测 `000016` 只到 10-22），水位会保守推进并在日志留痕，不会假装到 11-13。
- 同类排名只在有同花顺密钥时可用；无密钥时该步骤明确标失败原因，不伪装成功。


---

## 10. 前端全页优化与后端契约对齐（2026-11-16）

用户要求「将所有前端页面优化一下，并对齐后端」。先做两份只读审计：
**前后端字段契约**逐页核对出 27 处差异（其中 8 处会让页面恒显「—」或渲染空白），
**设计硬约束**核对出 8 类缺口（涨跌只靠颜色、双口径缺失、CSS 变量不存在、
新鲜度横幅靠 16 个页面手工复制等）。以下修复按「先让数据到达 → 再让页面正确显示 → 再统一体验」推进。

### 10.1 功能级 bug：「补基金净值」实际跑全市场

`POST /api/sync` 正确接收 `scope`，但 `app/web/sync_job.py::start()` 启动线程时写的是
`args=(settings,)`，`_run()` 用默认值 `"market"` —— 所以横幅上承诺「只补 8 只自选基金，
约 10 秒」的按钮，实际会跑 5,500 只个股、约 1~1.5 小时。这是 §9 改造后遗留的透传缺陷。

修复：改为 `args=(settings, scope)`，并按 scope 给不同启动文案（`SCOPE_MESSAGE`）。
**实跑验证**：`start(scope="fund")` → 启动文案「基金净值同步已启动，只处理自选基金」、
`summary.total=8`、`updated=0`（已是最新）、`seconds=1.2`。
按钮承诺的范围与后台实际执行范围现在一致。

### 10.2 后端字段补齐（页面恒显「—」的根因）

| 端点 | 补齐 | 原因 |
|---|---|---|
| `/api/pick` 候选 | `rank_as_of` | `annotate_peer_4433` 返回了数据日，组装候选时只取 3 个键丢弃了它 |
| `/api/signals` | `name` | `load_signals` 只 SELECT code，页面「名称」列恒「—」；改为一次 `ANY(:codes)` 批量 JOIN `instruments`（不逐行 N+1），失败只记 debug 日志不影响信号 |
| `/api/market/klines` | `adjust` | 页面标题「K 线（—）」；bar 模式取实际复权口径，fund 为 `nav`。**口径由后端按标的类型决定，页面不做假切换控件** |
| `/api/trades` | `plan_id` / `suggested_price` / `slippage_pct` / `exec_source` | SQL 已 SELECT 这 4 列，`_trade_item()` 只映射 11 个字段，F03 归因/滑点双向丢失；补齐并加回归测试（缺列时给 `None` 而不是 0） |
| SSE / klines 契约文档 | 补 `tracking_updated` / `news_updated` 事件、`adjust` 字段说明 | 文档落后于实现，容易让下一次对齐再次走偏 |

### 10.3 共享层统一（17 个页面一次性受益）

| 能力 | 落地 |
|---|---|
| 新鲜度横幅**每页常驻** | 新增 `FreshnessProvider` 挂在 `AppShell` 内容区顶部，一次注入覆盖所有路由（含 404 与未来新页）；页面里保留的旧 `<FreshnessBanner />` 变为 **no-op 兼容层**，不会渲染第二条、也不会重复轮询。刷新结束改用 `queryClient.invalidateQueries()` 让所有页数据失效重取，比原来只 refetch 当前页更彻底 |
| 横幅交互 | 分源行改 CSS 类（小屏每行自成一块）、stale 改用 `--danger-text` 而非涨跌红、新增「停止同步」按钮（此前 `/api/sync/stop` 有通道无入口）、显示全源刷新分步结果与累计耗时 |
| 涨跌 / 金额单元 | 新增 `components/Delta.tsx`（`Delta` / `Money`）：强制 ▲▼ 符号 + 红涨绿跌 + tabular-nums + ¥；`format.ts` 增 `fmtDeltaMoney` / `rankScopeLabel`（`unknown` 不能说成「池内」）/ `STEP_STATUS_LABEL` |
| CSS 真源 | `tokens.css` 补齐历史组件引用过却**从未定义**的别名（`--text-2/3`、`--danger`、`--border`、`--surface`）——这些变量此前让 border/color/background 静默失效；`TrendChart` 全图硬编码 hex 与 `fontFamily="Inter"` 全部改走变量；`global.css`/`evidence.css` 13 处硬编码色值替换 |
| 状态与可访问性 | `AsyncBlock` 增 `KpiSkeleton`（加载中不再把 0 显示成 `¥0.00`）与 `InlineError`（「查询失败」不再伪装成「从未核查」）；`DataTable` 增可排列表头按钮 + `aria-sort`、可点击行支持 Tab/Enter/Space；`Toast` 增倒计时进度条与 error 的 `role="alert"`；补 `:focus-visible` 2px 焦点框、粗指针设备 44px 触摸目标、skip link、375px KPI 单列 |
| 类型契约 | `types/pages.ts` 补 `PickPayload.coverage_warning/方案口径`、`PlanGenStatus.last_progress_at/timed_out`、`FundScreeningRow`、`TradeSuggestion`，修正 `BacktestPayload`（`strategy` 在顶层、指标平铺）；`api.ts` 补 `health()`、`summary.news` 三字段，删除后端不认识的 `with_event` 死参数 |

### 10.4 可复验的契约检查

新增 `scripts/verify_pages_contract.py`：用 FastAPI `TestClient` 连本地库，**只读**请求 17 个页面依赖的全部端点，
检查 200 / 信封形状 / 页面实际读取的字段 / `/api/pick` 的逐层计数与 15 项参数 / 候选 4433 标注 /
成交流水 F03 元素字段。修正了脚本自身「`data` 是数组时跳过字段检查」的漏洞。
实跑 **41 项全过**（成交流水当前无记录，元素检查按「暂无成交记录，跳过」如实标注，不假装验证过）。

### 10.5 后端再补：让「排第几 / 样本够不够」真有数

页面组交付时指出：选基页 desc 承诺「池子多大 / 排第几 / 样本是否够」，但 `/api/pick` 的候选
来自 `InstrumentScreener`，**不带** `rank_1y / rank_total_1y / 样本天数`，前端只能全部显示「—」。
这类「前端已经写了列、后端没有数」的情况，比直接缺一列更糟——看起来像修好了。

- `annotate_peer_4433()` 现在额外返回 `rank_1y / rank_total_1y`（近 1 年窗口的分子分母），
  **只在 `peer_market` 保鲜期内给出**；缓存过期或缺失一律 `None`，不拿旧名次冒充当前结论。
- `/api/pick` 组装候选时把这两个键与 `nav_days` 一并注入；`nav_days` 用一次
  `SELECT code, count(*) FROM fund_nav WHERE code = ANY(:codes) GROUP BY code` 批量查，不逐只请求。
- 实跑：72 只候选里 **2 只**有净值样本天数（531 / 337 天），其余是 ETF 或没有净值历史 →
  显示「—」并标注；同类排名缓存当前已过期 → `rank_1y/rank_total_1y` 为 `None`，页面显示
  「缓存已过期 · 未做判定」而不是「未通过」。这是数据覆盖事实，不是缺陷。
  执行 `afc fund rank` 更新缓存后，名次与分母会自然出现。

### 10.6 17 个页面逐页改动

| 页面 | 主要变化 |
|---|---|
| 总览 | 新增「组合调整建议」卡片（`suggestions` 逐只 action/金额/权重差/依据、`risks`/`notes`、当前 vs 目标股票权重、触发原因）；KPI 加载用骨架而非 `¥0.00`；二级查询失败行内报错；紧急计数改警示色 |
| 持仓 | 主盈亏与百分比改 `Delta`（▲▼ + 红涨绿跌）；KPI 骨架；权重偏离改 warning/danger；成交流水补「滑点 / 来源 / 条件单 #id / 建议价」并写明滑点口径 |
| 交易计划 | 可执行性列四态（非基金 / 核查中 / **查询失败** / 已核查），失败不再伪装「未核查」；状态筛选补 `skipped`/`expired` 并透传后端；盈亏 ▲▼；无效 CSS 变量与硬编码色清理；Modal 输入规范；`urgency` 驱动紧急判定并展示 ATR / 成交价 / 限价 |
| 选股 / 选基 | 12 项逐层真实计数、15 项评分参数（修正恒显「—」的 `风险指标窗口（年）`）、`coverage_warning` / `方案口径`、IC 实证告警醒目化、4433 四列 + 口径说明、第 X / 共 Y + 样本天数、金额 ¥、去掉 `as never`、生成任务心跳与超时提示 |
| 基金池 | 「规模 / 类型」改读 `/api/funds/profiles`（原来恒「—」）；资料查询失败用 `InlineError`；补 `days` 样本不足、`score_detail` 评分分解、`reject_reasons`、`rankScopeLabel` 中文化；`screening` 类型化 |
| 股票池 | 评分概览补 `ret_1y / annual_return / sharpe / max_drawdown` 四列；回撤 ▲▼；样本依据显式 |
| 行情 | 标题显示真实复权口径（qfq / none / nav）且注明「由后端按标的类型决定，不可切换」；OHLC 数据表替代表；图表 `<title>/<desc>`；标的列表失败提示 |
| 信号 | 名称缺失写「未登记」；新增「查看计划」跳转（明确不下单）；评分可排序 + tnum |
| 市场温度 | Badge 改「未计入总分」；新增「权重空缺合计」；KPI 骨架；补代理指标、缺数据记中性 50 的诚实标注 |
| 消息面 | 弱样本时因子 KPI 显示「—」并写明「n_events=0 不等于中性」；详情调 `api.newsDetail(id)` 渲染 `entities`（此前是死代码） |
| 回测 | 收益率 ▲▼；净值曲线文字结论 + 数据表替代表；数字输入 `input tnum`；参数结构对齐；脚注说明后端未提供 p 值 / 参数敏感性 |
| 模拟仓 / 台账 / 持仓详情 | 常驻「收益率口径」Segmented（详见 10.7）；补 `volatility/calmar/win_rate/profit_factor/费用/权益/notes` 等已返回指标；金额与涨跌统一 `Money`/`Delta`；右列补 Error 态；原始英文 key 改中文 KV + 收益拆解 |
| 报告 | 零依赖轻量 Markdown 渲染 + 「查看原文」折叠；「AI 生成 · 数字已校验」标注；去掉永不出现的 `kept_previous`；页脚说明拒收原因 |
| 设置 | 补 `material_trade_floor` 与近似口径 `note`；`last_success_at` 列；重试次数改警示色 |
| 404 | 文案不再说「JSON 接口尚未实现」（17 页均已接入）；给「返回总览」+ 旧看板入口 |

**共享 / 工程**：路由级懒加载把主包从 **544 kB → 337 kB**（gzip 163 → 107 kB），17 页各自成 chunk，
Suspense 边界放在内容区（导航与横幅不挂起）；`BasisSegmented` 从页面内导出提到 `components/`，
避免懒加载下三页互相拖累；`ObjectTable` 补模拟仓 / 成交 / 组合建议中文标签与精确金额、比率格式化。

### 10.7 没有假装修好的边界

1. **ADR-5 收益率双口径**：设计规范假设「单位净值法 vs 含分红」两套收益率，但后端
   `PerformanceMetrics.to_dict()` 实测只有**一套**权益法 `total_return`（现金 + 持仓市值，分红已现金入账），
   既无 `basis` 参数也无单位净值法数值。因此三页的 Segmented 是「一档可用 + 一档禁用并写明
   **后端 metrics 未提供该口径，不伪造数值**」，不是能切换却显示同一数字的假控件。
   要真正满足 ADR-5，需后端补一套按单位净值序列计算、不含分红现金入账的收益率——属后续工作。
2. **选基候选的排名与样本**：见 10.5，72 只里只有 2 只有净值样本天数，排名缓存当前过期。
   页面显示「— / 未做判定」而不是编造数字。
3. **ETF 全量覆盖**仍是数据源限制（见 8.3）：本地 `daily_bars` 只覆盖 13 只 ETF，
   `afc etf-returns --sync N` 已实跑 3 只但数据源只给 51~57 根日线，算不出近 1 年收益。
4. **数据仍部分陈旧**：本轮实跑 `check_freshness()` 为 `level=stale`，行情 2026-10-19（落后 19 个交易日）、
   收益快照 2026-10-21（17 天）；基金净值 11-13、同类排名 11-15 已是 `ok`。
   横幅如实展示并带固定声明句；要恢复选股结论需点「同步行情」跑全市场（约 1~1.5 小时）后再「刷新标的池」。
5. `/api/quality`、`/api/deepen/status` 未被前端单独调用：信息已由 `/api/settings.quality` 与
   `.deepen` 等价覆盖，不重复接；`/api/trades` 的 F03 元素字段因当前库无成交记录，
   契约脚本如实标注「暂无成交记录，跳过」，未假称验证过。

### 10.8 生效方式

改动涉及后端 Python、前端 `dist` 与共享 CSS，**需重启 `afc web`**。重启后横幅会出现在每页顶部
（含 404），四个刷新按钮分别对应四类数据源；「补基金净值」已实跑确认 `summary.total=8 / 1.2 秒`，
不再退化成全市场同步。

### 10.9 验证汇总（本轮最终状态）

| 检查 | 结果 |
|---|---|
| `pytest`（全量） | **1458 passed / 7 skipped** |
| `ruff check app/ tests/ scripts/` | 零告警 |
| `tsc --noEmit` | 零错误 |
| `npm run build` | 通过；主包 337 kB（原 544 kB），无 >500 kB 告警 |
| `scripts/verify_pages_contract.py` | 41 项全过（成交流水无记录，元素检查如实跳过） |
| 静态 QA | 硬编码色值 / 失效 CSS 变量 / `as never` 清零；17 个懒加载导出名全部匹配 |
| 功能实跑 | `scope="fund"` → `total=8 / 1.2s`；`start(scope="market")` 文案与范围一致；`check_freshness()` 四源分级正确 |

### 10.10 收尾补刀（2026-11-16，复核 agent「发现但未改」清单）

| 项 | 处理 | 结果 |
|---|---|---|
| `ExecutabilityCell` 的「未核查」死分支 | **复活**：`!exec && assetType==="fund"` 判断提前到 `resolveExec` 之前（原位置在 `render=false` 之后永不可达），支持 `onClick`；成为全站「未核查」唯一出处。`Plan.tsx::ExecCell` 删除自渲染分支回归组件 | 虚线「未核查 + 没有资料 ≠ 开放申购」视觉与 Plan 页原实现一致，可点开详情 |
| `FundProfileBlock` 的「从未核查」死分支 | **删除**：详情弹窗外层（Plan.tsx:776-787）已区分「从未核查 / 读取失败 / 核查中」三态，组件内重复且不可达；docstring 写明调用方约定 | 无行为变化，职责清晰 |
| Positions KPI 查询失败显示假 0 | `positionsQuery.isError` 时四张 KPI 卡显示「—」+「查询失败」，不再把失败伪装成 0 市值 | 诚实标注 |
| Positions 成交流水「条件单 #id」 | 纯文本升级为 `<Link to="/plan?tab=plan">`（复用 `.link` 样式），可跳交易计划页 | 可下钻 |
| `isUrgentAdvice` 口径 | **不改**：后端 urgency 仅 `high/normal/low`，`high` 优先 + `sell/reduce` 兜底与 AppShell「止损卖出 / 止盈减仓」注释语义一致 | 口径完整 |

复验：`tsc --noEmit` 零错误、`npm run build` 通过（主包仍 337 kB）。

### 10.11 布局修复：总览页标题区文字叠印（2026-11-16 晚，用户截图报障）

**现象**：数据 stale 时，总览页「总览」标题、页面描述、提示行与右侧「重新读取 / 录入成交」按钮
被横幅的分源明细（行情 / 收益快照 / 基金净值 / 同类排名四行，含日期、落后天数、影响说明、操作按钮）
叠印，一片文字互相穿插不可读。

**根因（Playwright 驱动本机 Edge 实测量化确认）**：
- `.content` 是「固定高度 + `overflow-y: auto` + `display: flex; flex-direction: column`」的滚动容器。
- 当页面内容总高超过视口，flex 子项按默认 `flex-shrink: 1` 被压缩；普通元素压到内容高度即止
  （flex 自动最小尺寸 = min-content）。
- 唯独 `.banner { min-height: 40px }` **显式覆盖了自动最小尺寸** → 横幅可被压回 40px；
  stale 时横幅实际高约 205px（主文案 2 行 + `fresh-sources` 四行明细），内部内容
  `overflow: visible` 溢出红盒，`top=129` 与 `.page-head`（`top=128`）逐像素重叠。
- 019 之前横幅只有一行文字（≈40px），该缺陷存在但不可见；分源明细把横幅抬高 3 倍后爆出来。

**修复**（`global.css`）：滚动容器内的子项一律不收缩，内容超高由容器出滚动条——

```css
.content > * { flex-shrink: 0; }
```

**复验**：`banner` 高度 40 → 205px，`.fresh-sources`（129–268）完整落在横幅盒内（72–277），
`.page-head` 下移至 top=293，重叠判定 false；无头截图人工复核：横幅、标题、提示行、按钮、KPI 全部正常。
构建通过（主包仍 337 kB）。诊断用的 playwright-core 依赖与临时脚本已移除，服务已停止（用户自行启动生效）。

### 10.12 ADR-5 落地：模拟仓收益率双口径（2026-11-16 深夜）

**原状态**（§8.3 第 1 条之外的另一处诚实标注）：后端 `PerformanceMetrics` 只有权益法
一套 `total_return`，三页的 Segmented 是「一档可用 + 一档 disabled 并写明不伪造」。

**现在**：

| 层 | 改动 |
|---|---|
| 数据 | 迁移 `020_sim_equity_dividend`：`sim_equity.dividend_credited`（仅场外基金，ETF 前复权价已含分红）；引擎 `step()` 逐日写 |
| 指标 | `_series_stats()` 成为两口径**唯一实现**；`unit_nav` = 权益 − 累计分红，输出 total/annual/MDD/vol/sharpe/calmar/nav_end；`dividend_total`、`basis_note` 一并返回 |
| 回填 | `scripts/backfill_sim_dividends.py`（成交 × 净值分红日历回放，幂等）；实跑 4,992 行：A 612.54 / B 1,253.89 / C 1,663.08 元。锚点核对：A 持有 009267 的 2024-03 至 2026-04 分红合计 0.0895 元/份 × 5,107 份 ≈ 457 元，与引擎注释的 458 元一致 |
| API | `/api/sim/accounts` 一次返回双口径（`metrics.unit_nav`），切换不重新请求；`unit_nav=null` 表示无逐日记录，不拿 0 冒充 |
| 前端 | `BasisSegmented` 改为受控组件；口径口径集中在 `lib/simBasis.ts`；总收益 / 年化 / 回撤 / 夏普 / 波动 / 卡玛 / 盈利天数随口径，费用 / 换手 / 胜率不随。**Journal / Position 两页移除切换器**：它们展示逐日权益与单笔盈亏，没有可切换的账户级指标，放一个切不动的控件是假控件，改为一行说明并链到 `/sim` |

**实证**（2026-11-16，真实库）：A **+2.9% → -0.2%**（分红贡献了全部收益）、
B **+12.5% → +6.2%**、C **+26.5% → +18.2%**；最大回撤分别 -12.2%→-14.4%、
-12.2%→-16.9%、-13.8%→-20.6%（分红是下跌时的缓冲，剔除后回撤更深）。

**边界**：ETF-only 账户两口径相同（前复权价已含分红），页面照常可切但数值一致，
`basis_note` 里写明原因；迁移前的历史行必须回填，否则第二档 disabled。
