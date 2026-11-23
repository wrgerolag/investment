# Tier B 落地设计规格（提高期望收益 · 本地可落地）

- 日期：2026-11-13
- 依赖审查：[`win-rate-review-2026-11-13.md`](./win-rate-review-2026-11-13.md)
- 范围：**不新增付费外部数据源**，全部复用现有 baostock 日线 / NAV、现有信号与风控模块
- 不变量（必须保留）：双轨 `actual`/`replay` 诚实记账；`walk_forward` 仍是上线前置；红涨绿跌；程序不下单；样本不足显式标注、fail-closed

---

## 总览

| 编号 | 改造 | 解决的痛点 | ROI | 风险 |
|---|---|---|---|---|
| **F-TB1** | 基金/ETF 独立技术择时 | 主持仓（基金/ETF）仅靠大盘温度联动，无自身买卖点信号 | 最高（离账户最近） | NAV 非实时、无盘中 |
| **F-TB2** | 组合波动率目标 + 组合回撤硬止损 | 只有单笔 ATR 风控，无组合层波动/回撤控制 | 高（平滑尾部） | 估计误差、相关性假设 |
| **F-TB3** | 回填 `instruments.theme` + 主题去重生效 | theme 全 NULL 致集中度去重退化、集中暴露未约束 | 中（防御性） | 关键词误分类 |

三项都**不依赖新数据源**，可独立上线、各自过 walk-forward 后再合并。

---

## F-TB1 基金 / ETF 独立技术择时

### 现状（核查结论）
- `signals.generate_signals`（signals.py:326-329）只对 `watch.stocks` / `watch.etfs` 产出 dual-ma + RSI；`funds` 被排除。
- `holding_advisor._item_from_holding`（holding_advisor.py:234-271）对基金传入 `entry_trigger=None, entry_limit=None, stop_price=None, take_profit_prices=[]` → 必然落入"兜底"分支（market_score<35 减仓 / >65 加仓），**无独立止损/止盈/建仓区**。
- `_advise`（holding_advisor.py:111-185）对 stock 与 fund 共用同一逻辑、无 asset_type 分支。

### 目标
让基金/ETF 拥有与股票**同权的独立技术信号**：买点（双均线金叉+确认）、卖点（死叉/RSI 超买）、止损（3ATR 吊灯）、止盈阶梯、建仓区。信号来源 = 基金 NAV 序列（已能经 `load_price_frame` 取到，qfq 已含分红，见 M-12）。

### 设计
1. **信号层**（signals.py）：`generate_signals` 计划列表追加 `watch.funds`，资产类型标 `"fund"`；dual-ma / RSI / 趋势闸门逻辑复用，基金用更长周期参数（见阈值），因 NAV 平滑、噪声低。
2. **持仓跟踪层**（holding_advisor.py）：
   - `_item_from_holding` 对 fund 来源也计算 `entry_trigger / entry_limit / stop_price / take_profit_prices`（由基金 NAV 的 dual-ma + RSI + 3ATR 吊灯给出，复用 stock 的 `_compute_plan_levels` 之类既有函数，新增 asset_type 分支）。
   - `_advise` 增加 `asset_type` 分支仅用于"基金无盘中跳空"的微调（如跳空低开按开盘价成交的 M-7 对 fund 不适用），其余决策一致。
3. **前端**：持仓跟踪 tab 的 fund 行现在也能显示 建议/现价/关键价位（止损价、止盈价、建仓区）；Plan 页「持仓跟踪」聚焦卡片对 fund 同样显示技术价位；行情页 `/market?code=`（基金）显示双均线+RSI 技术面板。
4. **诚实标注**：fund 信号基于**日频 NAV（T 日收盘，T+1 可见）**，非实时盘中价；UI 在基金技术信号旁加 `NAV·T-1` 角标，明确滞后。

### 阈值（沿用现有信号口径，基金放宽周期）
- 双均线：`fast=20, slow=60`（stock/etf 现有）；**fund 用 `fast=60, slow=120`**（NAV 平滑，短周期噪声无意义）。
- `confirm_days=2`；`require_trend=True`（站上慢线才确认买入）。
- RSI：`RSI_OVERBOUGHT=70 / RSI_OVERSOLD=30`（Wilder，M-11 已修正）。
- 止损：3ATR 吊灯（Chandelier），与 F01 单笔风控一致；保本位移同 F01。
- 止盈：阶梯（每档份数），同 F01/M-3。

### 验收
- `tests/` 新增 `test_fund_timing.py`：构造一只已知 NAV 序列的基金，断言 `generate_signals` 产出 fund 信号、`holding_advisor` 对 fund 持仓给出非"兜底"的 stop/take_profit。
- 对真实基金代码（如 000001.OF 或持仓中的基金）跑 `afc plan`/`/api/tracking`，确认 fund 行出现技术价位、非仅温度方向。
- `walk_forward` 加入 fund 账户路径，确认基金择时未使 OOS 显著变差（准入闸门：不显著可保留，显著变差则回滚）。

### 风险 / 边界
- NAV 滞后导致信号天然慢半拍——已在 UI 标注，不因滞后而"假装实时"。
- 货币基金/短债基金 NAV 近乎直线 → dual-ma 无意义；按 `universe.classify` 类别豁免（货币/固收类不进择时，沿用现有豁免）。

---

## F-TB2 组合波动率目标 + 组合回撤硬止损

### 现状（核查结论）
- `portfolio.budget.target_budget` 只给三档大类（equity/fixed_income/cash）预算，单一真源、合计=1。
- `default_target_weights` 类内市值加权 + 裁剪后重归一；有 `max_single_weight`（单标的集中度上限）、`rebalance_drift_threshold`（再平衡偏离）。
- **无组合波动率目标、无风险平价、无组合最大回撤硬止损**；组合层尾部风险靠静态 60 天 ρ。

### 目标
在组合层引入两个**防御性**控制，平滑尾部、改善风险调整后收益（直接对抗"小赚大赔"）：
1. **目标波动率缩放（Vol Targeting）**：把组合预期波动拉向目标值（默认 12% 年化），超目标则整体降权并加现金，不足则允许提权（不超大类预算）。
2. **组合回撤硬止损（Portfolio DD Hard Stop）**：组合自高点回撤超过阈值（默认 −15%）时，强制把权益仓位压到防御档（股票上限 0.30 + 债券下限 0.40，复用市场温度防守档定义），并显式提示"已进入回撤保护"。

### 设计
1. **组合波动估计**（`portfolio.py` 新增 `estimate_portfolio_vol`）：用持仓日收益（来自 `daily_bars` / NAV）协方差矩阵 → 年化σ；无足够历史时用个股权重×个股 vol 近似（保守）。估计结果写入建议 payload 的 `portfolio_vol_annualized`。
2. **目标波动缩放**（`build_portfolio_advice` 内）：
   - `scale = clamp(target_vol / est_vol, 0, 1)`（不放大超过 1，避免加杠杆）；
   - 权益袖口权重 ×scale，释放出的空间转为现金；结果仍受 `target_budget` 大类上限约束（缩放不突破温度档位预算）。
3. **组合回撤硬止损**（`build_portfolio_advice` 内，或 gates 层）：
   - 读取组合自高点回撤（来自 `portfolio`/持仓市值序列，复用现有 `max_drawdown` 计算）；
   - 若 `dd <= portfolio_max_dd`（如 −0.15）→ 触发 `enforce_reduce_only` 同类逻辑 + 把权益压到防御档，建议 payload 加 `drawdown_protect=True` + 理由。
4. **前端**：总览/计划页新增"组合波动 X%（目标 12%）""组合回撤 Y%（硬止损 −15%）"两个指标卡；触发保护时横幅提示（复用数据新鲜度横幅样式，改色为告警红）。

### 阈值
- `target_vol = 0.12`（年化，与 walk_forward 中 `target_vol=0.12` 对齐）；
- `portfolio_max_dd = -0.15`（落在 C 历史最大回撤 −20.9% 的容忍带内、贴近上限，触发偏早以保命）；
- 缩放上限 `scale_cap = 1.0`（绝不杠杆）；
- 回撤保护解除条件：回撤收敛回 `portfolio_max_dd × 0.5`（如 −7.5%）且市场温度重回均衡/进攻档。

### 验收
- `tests/` 新增 `test_portfolio_vol_target.py`：给定一组高波动持仓，断言 `estimate_portfolio_vol` 合理、`build_portfolio_advice` 输出权益权重被缩放、现金占比上升。
- 给定模拟回撤 −18% 的组合，断言触发 `drawdown_protect`、权益压到防御档。
- `walk_forward` 把组合层 vol 控制作为账户层 wrapper 重跑，确认未显著恶化 OOS（准入闸门）。

### 风险 / 边界
- 波动估计在低样本下偏差大——fallback 到个股 vol 近似并显式标注"估计基于 N 日"。
- 相关性用历史 60 天 ρ，危机期相关性跳升会低估组合风险——已在 F01 单笔 ATR 之外作为**组合层第二道防线**，不声称替代。
- 缩放不突破温度档位大类预算，避免与现有 `target_budget` 冲突。

---

## F-TB3 回填 `instruments.theme` + 主题去重生效

### 现状（核查结论）
- `universe.infer_theme`（universe.py:328）已实现，设计用于写 `instruments.theme`（`theme_source` 区分 manual/keyword，无法命中返回 None 保持 NULL）；
- 但**全代码库无任何 `.theme=` 写入路径**（仅 concentration.py / trade_plan.py 读取）→ `instruments.theme` 恒 NULL；
- `concentration.dedupe_candidates`（343 行 `if theme is not None` 恒 False）"有主题"分支永不触发，退化为 `_cluster_no_theme`（相关性聚类 + missing 保守全并），在新标的上等价于强制只留 1 只。

### 目标
让主题风险上界（`theme_risk_upper_bound`）真正生效，约束同质抱团暴露。

### 设计
1. **写入**：`screener.register_candidates`（screener.py:1017-1025）写 instruments 时调用 `infer_theme(code, name)` 并写入 `theme` / `theme_source`；或在 `universe` 同步阶段统一回填（更集中）。
2. **读取**：concentration 现有读取路径无需改，theme 非 NULL 后自动走"有主题"分支，按组内最大风险保守上界约束。
3. **报表**：主题分布进入现有持仓/选股报表（"已标注 N 只 / 未标注 M 只 / 主题集中度 Top"）。

### 验收
- `tests/` 新增 `test_theme_backfill.py`：构造带明确主题关键词的标的一批，断言 `register_candidates` 后 `instruments.theme` 非空、`dedupe_candidates` 走主题分支且同类上界生效。
- 无法命中的标的保持 NULL，报表计入"未标注"，**不假装已分类**（沿用 universe.py:275 的诚实约定）。

### 风险 / 边界
- 关键词误分类（如"消费"跨行业）→ `theme_source='keyword'` 在报表可区分，用户可手动覆盖为 manual。
- 不改变"相关性聚类"作为兜底，主题缺失仍靠相关系数约束。

---

## 统一验收 & 上线门槛

1. **双轨记账**：所有新信号/权重改动同时在 `actual` 与 `replay` 路径验证，不破坏诚实口径。
2. **walk-forward 准入**：F-TB1/2/3 任一上线前，先以该改造为 wrapper 重跑 `scripts/validate_strategies.py`，确认 OOS 未显著变差；显著变差则回滚该改动。
3. **修复既有验证漏洞**（Tier D 前置）：`target_vol` 在 `regime_adaptive=True` 下失效、dual-momentum 多档参数取值相同——F-TB2 的 vol 缩放若依赖该参数，需先确认参数真正生效，否则缩放无效。
4. **回归**：全量 `pytest` + `ruff` 零告警 + `npm run build` 通过；改动需重启服务生效。
5. **诚实标注**：所有新指标（NAV 滞后、波动估计样本、主题来源）在 UI 显式标注，不冒充实时/精确。

---

## 实施与验证结果（2026-11-13）

### 1. 实施清单

| 项 | 落点 |
|---|---|
| F-TB1 基金择时 | `signals.generate_signals` 纳入 `watchlist.funds`（fund 用 60/120）；`holding_advisor._position_levels` 给基金真实 entry/stop(3×日波动, 3%~20%)/tp(+8%/+15%)；**债券基金/债券 ETF/货币类按名称豁免**，回落温度兜底 |
| F-TB2 组合风控 | `StrategySettings.target_vol/portfolio_max_drawdown/portfolio_drawdown_release`；`portfolio.estimate_portfolio_vol`（Σwσ×分散因子，近似）+ `portfolio_drawdown_proxy`（**覆盖率<80% 不估计**）+ `_compress_targets_for_risk`（**只压权益袖口**）；`GET /api/portfolio-advice`；总览 `.kpi-row.risk` 两卡 + 红色告警横幅 |
| F-TB2 验证 wrapper | `app/strategies/risk_overlay.py`（注册名 `risk-overlay`）：内层策略 + 波动目标 + 带迟滞的回撤硬止损 |
| F-TB3 主题回填 | `sync.register_instruments` 写 `theme/theme_source` + `universe.backfill_instrument_themes`；生产库已回填 309 只 |
| Tier D 前置修复 | `target_vol` 改为「regime 相对档位 × 配置系数」（三策略）；敏感性扫描叠加账户真实配置；失效报警区分「代码失效」与「当前池/市况不可识别」 |
| 验证脚本 | `scripts/validate_tier_b.py`（内存验证账户、`persist=False`、固定参数 A/B、基金 vs 等权 B&H、回撤硬止损压力测试） |

### 2. 验收结果

**单元测试**：`tests/test_tier_b.py` 20 个（含基金窗口、NAV 价位、固收豁免、波动/回撤压缩、覆盖率、主题去重分支、wrapper 三态）。

**F-TB2 准入闸门**（`data/tier_b_validation.json`，固定参数、4 个 OOS fold）：

| 对比 | 平均收益差 | 最大回撤差 | p_worse | 结论 |
|---|---|---|---|---|
| A 组合风控 vs 基线 | **+0.17pp** | **+0.67pp（更浅）** | 0.575 | 无显著差异；3/4 fold 改善 |
| C 组合风控 vs 基线 | −0.19pp | **+0.32pp（更浅）** | 0.380 | 无显著差异；1/4 fold 改善 |

**F-TB1 准入闸门**（基金双均线 vs 等权买入持有）：

| 年份 | 基金择时 | 买入持有 |
|---|---|---|
| 2023 | −6.43%（MDD −7.61%） | −12.98%（MDD −24.11%） |
| 2024 | −6.16%（MDD −6.26%） | +4.25%（MDD −22.43%） |
| 2025 | +6.94%（MDD −6.00%） | +3.54%（MDD −11.05%） |
| 2026 | −5.80%（MDD −7.12%） | −18.67%（MDD −19.33%） |

均值 −2.86% vs −5.97%（**+3.11pp**），p_worse=0.631；**最差回撤 −7.61% vs −24.11%**。
结论：收益未显著变差，回撤显著更浅（代价是 2024 少赚）。

**回撤硬止损机制压力测试**（阈值调到 −6% 强制触发，不代表建议值）：

- A：平均收益差 −2.27pp，p_worse=0.109；
- C：平均收益差 −1.24pp，**p_worse=0.033（显著变差）**。
- 结论：硬止损的代价是「过早触发、错过反弹」；**正式阈值必须保持 −15%**，不要为了"更安全"调紧。

**基线 walk-forward**（`data/walk_forward.json`，2026-11-13 重跑）：

- OOS 逐年：`[-5.2%, -0.9%, -6.2%, -2.0%, +0.2%, -2.4%, +1.8%, +1.1%, +10.9%, -7.7%, -0.2%, -2.2%]`
- 均值 **−1.05%**，t = −0.664，p = 0.747 → **仍无证据支持正收益**（与 2026-11-11 结论一致）。
- 失效参数 10 条 → **6 条**，且全部标注 `unidentifiable_in_universe`（C 的 top_n/switch_buffer、B 的 vol_window）；`target_vol` 不再被判失效。

### 3. 途中发现并修复的缺陷

1. **场外基金分批赎回 gross 翻倍**（`engine._fill_sell`）：先赋「全额」再累加各批次 gross，卖出回款近乎 2 倍。ETF 无 lots 不受影响；生产库最后一笔基金卖出是 2026-10-19（早于 L-6 批次计费），**历史数据未被污染**，但未来基金卖出会中招。已修 + 回归测试（`test_sim_engine.py::TestFundRedemptionFeeByLot` 增加 amount/cash 断言）。
2. **`target_vol` 在 regime_adaptive 下被完全覆盖**（三策略）：参数失效导致敏感性扫描三档同值。改为档位×系数，默认值下行为不变。
3. **敏感性脚手架丢账户配置**：`_run_with_param` 只传 `{param: value}`，其余回落类默认值。已改为叠加账户完整参数。
4. **债券基金被套股票式止盈止损**：009267 曾出现 +15% 止盈；已按名称豁免（债券基金/债券 ETF/货币），回落温度兜底。
5. **验证脚本自身的单尾 t 检验方向错误**：`t_test_mean_zero` 的 H1 是"均值>0"，用它判"显著变差"会把显著为负也判成"未恶化"。已改为 `p_worse = Φ(t)`。

### 4. 上线判断（诚实版）

- **F-TB1 保留**：基金 NAV 路径 + 双均线择时未显著变差，回撤显著更浅；2024 少赚是真实代价。
- **F-TB2 保留，但阈值不调紧**：−15% 在 4 年 OOS 从未触发；−6% 压力测试证明过早触发会显著伤害 C。波动目标在 OOS 层近似中性（小幅改善回撤），价值在尾部保护而非提升收益。
- **F-TB3 保留**：主题分支已由单测覆盖；生产回填 309 只，基金/ETF 覆盖 72%/69%，个股覆盖低是关键词法固有限制。
- **总体**：Tier B 改善的是**风险形状**（回撤更浅、更可控），**没有改变"OOS 无显著正收益"的结论**。任何"提高胜率/提高年化"的说法仍不成立。

### 5. 遗留与边界

- 基金择时验证用的是 `trend-guard` 跑 NAV（双均线），**不是** `signals.generate_signals` 的 RSI 组合；要严格等价需再写一个 fund 专用模拟策略。
- 波动/回撤都是**近似代理**（无协方差矩阵、回撤按个股离高点加权）；覆盖率 <80% 时宁可不估计。
- wrapper 的回撤保护迟滞状态在进程重启后会按当日回撤重新判定（不落库）；若重启时回撤已从 −15% 收敛到 −10%，会提前解除。
- 生产模拟仓的历史权益**未受**赎回 bug 影响（无基金卖出落在 L-6 之后）；若后续回放/重跑 2026-10-24 之后的基金卖出，修复后的口径才对。
