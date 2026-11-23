# 胜率 / 期望收益多角度审查报告

- 日期：2026-11-13
- 项目：ashare-fund-copilot（A 股基金/股票投资助手）
- 目标：多角度审查整个项目与各个流程，找出**提高投资真实收益（期望收益/胜率）**的改进点
- 方法：代码实地核查（Explore 全量阅读 `app/analysis`）＋ 回测实证（walk-forward OOS）＋ 策略研究证据（F01–F13 修复记录）

---

## 〇、一句话结论（最重要的反直觉发现）

**系统的问题不在"胜率"，而在"期望收益"。**

当前系统**胜率并不低**（样本内 C-dual-momentum 胜率 92%，2025/2026 OOS 仍有 92.5% / 90.9%），但**盈亏比（profit factor）长期贴近或低于 1，净期望为负**。对趋势/动量类策略，硬把胜率堆到 90% 反而常伴随"小赚大赔"——**盲目提高胜率百分比是个陷阱**，真正要提的是：

> 期望收益（expectancy）= 胜率 × 均赢 − 败率 × 均赔

证据（来自 `data/walk_forward.json`，generated_at 2026-11-11，12 个 OOS fold）：

| 年度/账户 | 胜率 | 盈亏比 PF | 当年收益 | t 值 | p 值 | 显著? |
|---|---|---|---|---|---|---|
| 2023 C-dual-momentum | 33.3% | 0.06 | −6.2% | −1.139 | 0.873 | 否 |
| 2024 C-dual-momentum | 0% | 0.0 | −2.4% | −0.584 | 0.720 | 否 |
| 2025 C-dual-momentum | **92.5%** | **3.60** | **+10.9%** | +1.057 | 0.145 | 否 |
| 2026 C-dual-momentum | **90.9%** | **6.13** | **−2.2%** | −0.198 | 0.579 | 否 |

最终结论句（walk_forward.json `verdict`，全部 12 fold 一致）：

> "OOS 日收益均值未显著大于 0：没有证据支持正收益（样本量物理限制）"

`data/validation.json` 全区间口径：C-dual-momentum `total_return=+6.13%`、`max_drawdown=−20.92%`、`sharpe=−0.084`、`win_rate=92.08%`、`profit_factor=1.166`、p=0.353（不显著）。

**推论**：在 OOS 证据明确"无统计显著超额"的前提下，对**真实账户**最友好的"提高胜率"其实是——**减少无效交易、以低成本宽基为核心长期持有、卫星策略只小仓位**。系统应在日报/总览诚实给出该结论，而不是继续堆信号。

---

## 一、多角度审查（按投资决策流程找漏点）

| 角度 | 现状（已落地的好设计） | 仍漏的、拖期望的点 |
|---|---|---|
| **选股/筛选** | 反追高（overheated_ret_1y=0.30 + 同类前15% 双条件）、周期顶部保护、风险闸门 fail-closed、类别预算 | **纯价格动量偏置**：`InstrumentScreener.score_candidate` 全部是价格动量/收益/回撤类（多窗口+12、中期动量上限+15、指数+8、短中期不背离+6、周期位置），**零估值/质量/红利因子**——只挑"涨得多的"，长期必然买贵 |
| **打分/因子** | 市场温度五因子 + 趋势/资金合并去共线（动量有效权重 45%） | 权重拍脑袋，**从未经过样本外验证**；"估值"只是指数点位 3 年分位代理（market_score.py:325 自述未接 PE/PB），进不了个股 |
| **入场** | 双均线（fast=20/slow=60，confirm_days=2）+ RSI(Wilder, 70/30) + 趋势闸门（stock/etf） | **基金（主持仓）完全没有入场择时**，只在大盘温度>70 时收一条 `rebalance` 信号——等于"看天买，不看标的本身"（signals.py:326-329 明确把 funds 排除在 dual-ma/RSI 之外） |
| **风控/出场** | F01 已把首档盈亏比提到≈2:1、保本位移、3ATR 吊灯、freshness 硬闸门 | 只有**单笔** ATR 风控，**无组合层波动率目标 / 风险平价 / 组合回撤硬止损**；尾部相关性靠静态 60 天 ρ |
| **组合构建** | 风险预算、主题去重框架、三账户分离、budget.target_budget 单一真源 | 无组合波动率目标/风险平价；`instruments.theme` 全库 NULL → 主题上界退化为相关性聚类保守全并，集中暴露未被真正约束 |
| **验证** | F05 walk-forward（年滚动、train 前3/test 第4）+ 失效参数报警 + 双轨 actual/replay 诚实记账 | 结论已是"无显著超额"，但**没有任何机制阻止新增因子用回测漂亮掩盖样本外失效**；且 `target_vol` 在 regime_adaptive 下失效、dual-momentum 多档参数取值完全相同（疑似未生效） |
| **行为/流程** | 待执行清单、程序不下单、红涨绿跌、样本不足显式标注 | 已到位，无缺口 |

---

## 二、提高"真实胜率"（期望收益）的可执行路径，按 ROI 排序

### Tier A · 守住已建好的纪律（别松，零成本）
F01 的 2:1 首档盈亏比、freshness 硬闸门、双轨诚实记账——防止大亏的地基，继续守住，不为"多推信号"而放松。

### Tier B · 本地可落地、不依赖新付费数据源（ROI 最高）— 见 `fix-design-tier-b-2026-11-13.md`
1. **基金/ETF 独立技术择时**：把现有双均线+RSI 直接套到基金 NAV 序列。你的主持仓是基金/ETF，目前它们**完全没有买卖点技术信号**——离账户最近、最该补。
2. **组合波动率目标 + 组合回撤硬止损**：在 equity 袖口做目标波动缩放（默认 12%），并对组合做回撤硬止损（不仅靠单笔 ATR）。直接平滑尾部。
3. **回填 `instruments.theme` + 让主题风险上界生效**：当前因全 NULL 退化为线性求和/保守全并，集中暴露没被约束。

### Tier C · 需要基本面数据（壁垒比想象低，但需拍板）— 可行性见第四节
4. **估值/质量/红利因子进 screener（PE/PB/ROE/股息率）**：提升选股期望的**最大单一杠杆**，且对冲纯动量"买贵"。注意：这**不是新增付费外部源**——项目已在用 baostock（免费、本地、单用户）拉日线，baostock 本身就提供 PE/PB/股息率等指示字段，扩展拉取即可，仍在原有免费本地范畴。是否放开是**策略方向决策**。

### Tier D · 验证纪律（防止越改越差）
5. **把 walk-forward 升级为"新增因子的准入闸门"**：任何新因子/新参数先过 F05 的 OOS，不显著就宁可不下线。F05 基础设施已就绪，关键是把它从"事后报告"升级为"上线前置条件"，并修复 `target_vol` 在 regime_adaptive 下失效、dual-momentum 参数疑似未生效的问题。

---

## 三、本次代码实地核查要点（来自全量阅读 app/analysis）

- **市场温度 `MarketScore`**（market_score.py）：五子因子权重 趋势0.30/量能0.20/估值0.20/资金0.15/情绪0.15；M-24 把趋势+资金合并为动量（有效权重 0.45）。估值因子用"指数点位 3 年分位"代理，自述未接真实 PE/PB。仓位映射：>70 进攻（股票上限 0.80）、<40 防守（股票上限 0.30 + 债券下限 0.40）。
- **入场信号 `signals.py`**：`moving_average_signal`（fast=20/slow=60/confirm_days=2/require_trend）、`rsi_signal`（Wilder，70/30）。`generate_signals`（326-329 行）**只对 stocks/etfs 产出 dual-ma+RSI，funds 不进入**。
- **筛选 `screener.py`**：`InstrumentScreener` 三层漏斗；反追高双条件（ret_1y>0.30 且同类分位≥0.85 才 reject）；`score_candidate` 纯价格动量/收益/回撤类，无估值/质量/红利因子。
- **风控闸门**：screener 层 `_passes_risk_gate`（risk_window_years=5.0、max_drawdown=-0.35、max_vol=0.45、fail-closed、货币豁免波动下限）；计划层 `gates.apply_plan_gates`（趋势/盈亏比1.5/浮亏不加仓/freshness/预算/持仓数上限）。
- **持仓跟踪 `holding_advisor.py`**：`_advise` 优先级 止损>止盈>回踩加仓>超配减仓>兜底(温度)<持有；**对 fund/stock 共用同一逻辑、无 asset_type 分支**；`_item_from_holding` 对基金传入 entry_trigger=None/stop=None/take_profit=[] → 必然落入"兜底"分支，只用 market_score 给方向。
- **组合 `portfolio.py` + `concentration.py`**：`budget.target_budget` 三档大类预算单一真源；`default_target_weights` 类内市值加权 + 裁剪后重归一；无组合 vol target / risk parity / 组合回撤硬止损。`instruments.theme` 列存在但**全代码库无任何写入路径**（只有读取），故恒 NULL，主题去重退化为相关性聚类保守全并。
- **价格数据 `baostock_source.py`**：`query_history_k_data_plus` 当前 fields=`date,code,open,high,low,close,volume,amount,pctChg`，无基本面字段。

---

## 四、Tier C 可行性结论（baostock 拿 PE/PB/ROE）

- **PE（pe_ttm）、PB（pb）、股息率（dv_ttm）：可行** —— 均在 baostock `query_history_k_data_plus` 支持的 fields 内。扩展改动面：
  1. `baostock_source.py` fields 串加入 `pe_ttm,pb,dv_ttm`；
  2. `base.py`：`DailyBar` 加字段 + `COLUMN_ALIASES`（注意驼峰 `peTtm`）+ `_NUMERIC_FIELDS` + `frame_to_bars` 透传；
  3. `models.py` `daily_bars` 加列 + 新 migration SQL；
  4. ETL `app/data/sync.py` 经 `DailyBar.to_row()` upsert 自动入库；
  5. 消费端：market_score 估值因子（替换点位分位代理）、screener 新增基本面因子。
- **ROE：不可行** —— baostock 历史行情接口不提供 ROE，需另接基本面源（akshare 财务接口或基金估值源）；基金 ROE 语义不同（需持仓/财务口径）。
- **资产范围注意**：PE/PB 仅对**个股**有效；ETF/基金走 akshare/同花顺等其它源才有估值/质量类数据。当前 fund_rank.py 已在用同花顺源。
- **诚实约束**：新增基本面字段必须标注"来源=baostock 指示值/非实时"；样本不足（如上市<400 天）的标的仍按现有 fail-closed 规则剔除或显式标注，不冒充。

---

## 五、下一步

推荐顺序：**A（守纪律）→ B（Tier B 设计 → 落地）→ C（基本面因子，需拍板是否放开）**。

- Tier B 详细设计规格见 [`fix-design-tier-b-2026-11-13.md`](./fix-design-tier-b-2026-11-13.md)。
- Tier C 需用户拍板"是否放开基本面数据"；若放开，先核实 baostock 字段落地 + 评估个股与基金分别的数据源路径。
- 无论哪一步，**双轨 actual/replay 诚实记账 + walk-forward 上线前置**两条不变量必须保留。

---

## 后续（2026-11-13 晚）：Tier B 已落地并过准入闸门

- 基线 walk-forward 已按修复后的 `target_vol`/敏感性脚手架重跑：均值 **−1.05%**、t=−0.664、p=0.747，
  **"OOS 无显著正收益"的结论不变**（`data/walk_forward.json`，generated_at 2026-11-13）。
- Tier B 三项均已实施；A/C 的组合风控 overlay 与基金双均线择时通过"未显著变差"闸门，
  且基金择时最差回撤 −7.6% vs 等权买入持有 −24.1%。
- 途中修复了**场外基金分批赎回 gross 翻倍**（卖出回款近乎 2 倍）、`target_vol` 被 regime 覆盖、
  敏感性扫描丢账户配置、债券基金被套股票式止盈止损等问题。
- 详细实施清单、逐 fold 数字与诚实边界见
  [`fix-design-tier-b-2026-11-13.md`](./fix-design-tier-b-2026-11-13.md) 的「实施与验证结果」。

---

## 后续（2026-11-17）：专业性 / 胜率 / 体验三维度打磨落地

本轮不改策略参数、不启用 Tier C，只做「把已有的诚实口径暴露给用户 + 修真实缺陷」。

### 专业性

- **指标口径单一披露源**：新增 `web/src/lib/metricMethod.ts`（`METRIC_METHOD_NOTE`），
  在回测 / 模拟仓 / 总览样本外卡片三处渲染同一段说明：1 年按 **244** 个交易日年化、
  年化波动 = 日收益标准差 × √244、夏普 =（**算术**日均收益 × 244 − 无风险利率 2%）÷ 年化波动。
  只披露全口径一致的约定；**年化收益口径并不统一**（股票/基金/模拟仓/双均线网格 = days/244 复利 CAGR，
  定投 annual_return = XIRR、twr_annual = 365 自然日 TWR；样本门槛 60 / 30；
  `compute_metrics` 样本不足时 sharpe 给 0.0 而非 None）。这些差异逐条记入
  [`TRADING_STANDARDS.md`](./TRADING_STANDARDS.md) §12，统一它们属**口径变更**（先改文档→代码→重测），本轮不做。
- **补深入口纠正**：旧看板已退役，设置页「补深任务」与 `app/web/jobs.py` 两条横幅不再指向
  已删除的「旧看板设置页 / 继续补全扩池」按钮，改为真实控制面：`afc deepen`
  （`--dry-run` 预览、`--limit` 分批）、终端 Ctrl+C 停止、幂等可断点续跑；
  并明示「运行中/空闲」徽标只反映网页托管线程，命令行是独立进程（进度照常推进、徽标可能仍空闲）。

### 投资胜率（诚实披露，而非抬高胜率数字）

- 系统级样本外结论上页面：总览新增「样本外检验」卡片、回测 / 模拟仓页脚注同结论——
  12 折滚动、OOS 各折总收益均值 **−1.05%**、单尾 t 检验 **p=0.7465 / t=−0.664 → 未显著**，
  并写明「这是 A/B/C 策略族结论，**不等于当前这组参数 / 账户已通过显著性检验**」。
  胜率≈92% 但盈亏因子≈1 的背景下，把「未显著」摆到台面比美化胜率更专业。
- 短期赎回成本口径补文档：`config.example.yaml` 显式列出惩罚性赎回档
  （<7 天 1.5%、7~29 天 0.5%、≥30 天免费），与 `app/sim/broker.py` 三档逻辑同源；
  漏掉惩罚档会低估短期换手成本、让频繁申赎策略期望虚高。**未启用 Tier C 基本面因子**（待拍板）。

### 操作体验

- 行情 / 回测净值曲线坐标轴强制首末刻度，区间端点不再被抽稀抽掉。
- 基金池 4433 判定展开四窗口（近 1 年前 40% / 近 2、3 年前 33% / 近 6 月前 33%）
  逐窗「第 x / 共 y — 前 z% — 达标/未达标」+ 口径与排名截至；缺排名记「未判定」≠「未通过」。
- 操作台账「明细」下钻：选中某日在表下展开当天成交 / 被拒流水（旧版是跳回本页的死链）。
- 日报徽章按 `has_narrative` 条件渲染：无叙述段显示「程序生成 · 无 AI 要点」，不谎挂 AI 徽章。

### 本轮巡检新发现并修复的真实缺陷

- **台账 / 标的详情序列化乱码**：`/api/sim/journal`、`/api/sim/position` 用 `_as_dict` 只转最外层，
  嵌套 `TradeRow` / `SkippedRow` dataclass 被 `_clean` 兜底 `str()` 成
  `"SkippedRow(code='…')"` 整行字符串，前端按对象取键渲染出 0…9 列 + 逐字母乱码表。
  改用文件内既有的递归出口 `_model_dict`（`dataclasses.asdict`）；
  前端下钻 / 按拒绝原因视图显式指定中文列（含「依据」），ObjectTable 补
  佣金 / 印花税 / 过户费标签，单价保留 4 位、费用保留 2 位（基金净值 1.2146 不再显示成 ¥1）。
  回归测试：`tests/test_sim_journal.py::TestWebJournalSerialization`（锁两个出口调用点）。

### 验证证据

- `pytest` 全量 exit 0（含新增回归）；`ruff check app/ tests/ scripts/` 全过；`tsc -b && vite build` 过。
- `scripts/verify_pages_contract.py` 43/43；`scripts/audit_api.py` 实跑 52 个 GET：**0 失败、0 慢**
  （仅存的两个 400 是通用探针缺必填参数，非本轮改动接口）。
- 浏览器逐页实测（只读服务、`AFC_SCHEDULE__ENABLED=false` 不触发网络补全）：
  总览样本外卡片 / 回测指标与页脚 / 模拟仓口径注 / 台账下钻与按拒绝原因 / 标的详情成交表 /
  基金池四窗口 / 设置补深文案 / 日报条件徽章 / 行情刻度，console 无 error。
- 边界：未改 `config.yaml`（含密钥）；数据仍 stale（行情截至 2026-10-19），页面如实告警不掩饰。
