# 真实账本：交割单导入与组合归因（设计）

> 状态：**P1-P4 已实施（迁移 042）· 2026-11-28**
> 后续：**2026-11-29 合并 `7559770` 后，账本落库模型以该版本为准，本文档的历史设计部分不再单独演进。**
> 关联：`docs/VISION.md` L4（归因）、`docs/REFACTOR-DESIGN.md` W3、`docs/CHARTER.md` §6 缺点 5
> 结论一句话：**现在卡住的不是交割单，是落库位置**——`portfolio` 只有「现在」，没有任何历史。

---

## 0.0 现状（2026-11-29）：两套账本表并存，以 GitHub 版为准

合并 `7559770` 后，产品里有**两组**真实账本表，各自被不同模块使用：

| 表族 | 迁移 | 使用方 | 用途 |
| --- | --- | --- | --- |
| `real_account` / `real_event` / `real_snapshot` / `real_position_snapshot` / `real_day_lock` | 042（本文档设计） | `app/ledger/*` | `afc ledger` 命令、收盘复盘、投资簿、券商对账 |
| `account_ledger` / `account_day` / `etf_plan_batch` / `plan_execution_event` | 043–053 | `app/analysis/real_account.py`、`app/web/api_account.py`、`scripts/account_backup.py`、`tests/test_real_account.py` | Web「真实账本」页、券商流水与计划执行关联、备份恢复 |

**2026-11-29 决定：以上 GitHub 版本（`account_ledger`/`account_day` 为账户主账）为准，
不再推进两套账本的合并重构。** 本文档的 P1-P4 保留为历史设计记录，说明当时为什么这样建；
阅读实现请直接看代码与 `docs/real-use.md`。

⚠️ 对后续开发的约束：**不要新增第三套账本表**。要加字段就加到 043 那一族；
在 `app/ledger/*` 里改 `real_*` 只影响 CLI 侧，不会同步到 Web 账户页。

---

## 0 现状：真实账户只有「现在」

| 现有 | 有什么 | 缺什么 |
| --- | --- | --- |
| `portfolio` | 当前持仓（code / shares / cost_price / buy_date） | 无历史、无现金、无成交流水 |
| `sim_equity` | 模拟仓每日权益（cash / market_value / equity / drawdown） | **真实账户没有对应物** |
| `app/sim/broker.py:646` | 缺价时 `market_value = shares × cost_price` | 账面永远不亏，回撤恒为 0 |
| `app/analysis/backtest.py` | `_xirr()` / `_annualize_twr()` 已实现且处理过多次符号翻转 | **从未接到真实账户** |

后果很具体：问「这季度赚了多少、跑赢沪深 300 没有」，当前代码答不出来。
`CHARTER §6` 把这条列为缺点 5，`VISION` 把它列为 L4 未达标。

**所以「四周并行对账」不能从交割单开始，要从建表开始。** 拿到交割单也只是第一步输入，
没有 `real_trade` / `portfolio_snapshot`，导入器无处落库。

---

## 1 目标与非目标

**目标（按优先级）**

1. 每日净值曲线：给定交割单 + 日线，能算出逐日权益与回撤。
2. TWR / IRR / 基准超额：回答「这段时间赚亏多少，是不是靠入金撑起来的」。
3. 四桶归因：选股 / 择时 / 仓位 / 行为，回答「赚的钱来自哪里」。

**非目标（明确不做）**

- 不接券商 API、不做自动下单（与项目硬边界一致）。
- 不做分钟级估值、不做 T+0 日内盯市。
- 不改 `portfolio.cost_price` 的摊薄算法——它是「当前成本」，不是账本。

---

## 2 数据模型（4 张表）

### 2.1 `real_trade` — 成交流水（只追加）

| 列 | 类型 | 说明 |
| --- | --- | --- |
| `id` | bigserial PK | |
| `account_alias` | text not null | 用户自定义别名，如 `main` / `gf`；**不存真实账号** |
| `trade_date` | date not null | 成交日（券商「成交日期」） |
| `settle_date` | date null | 交割日，A 股 T+1；仅用于现金可用性判断 |
| `code` | text not null | 6 位代码 |
| `asset_type` | text not null | stock / etf / bond / fund |
| `side` | text not null | `buy` / `sell` / `dividend` / `fee` / `transfer_in` / `transfer_out` |
| `shares` | numeric(18,4) | 成交数量（股/份）；现金类为 0 |
| `price` | numeric(18,6) | 成交价；现金类为 0 |
| `amount` | numeric(18,2) | 成交金额（不含费） |
| `commission` / `stamp_tax` / `transfer_fee` | numeric(18,2) | 三费分开存，券商口径不一 |
| `total_fee` | numeric(18,2) | = 三者之和（导入时校验） |
| `source` | text not null | 券商标识，如 `gf` / `ht` |
| `source_ref` | text | 券商成交编号；无编号时由 (日期/代码/方向/数量/价) 生成 sha256 |
| `raw` | jsonb | 原始行，争议时复核 |
| `created_at` | timestamptz | |

唯一键 `(account_alias, source, source_ref)`——重复导入不翻倍，这是账本的第一道防线。

### 2.2 `cash_flow` — 外部现金流

分红、利息、入金、出金、代扣费。与 `real_trade` 分开的原因：它们是**外部资金进出**，
不是交易，混在一起会让换手率与胜率统计失真。

| 列 | 类型 | 说明 |
| --- | --- | --- |
| `account_alias` | text not null | |
| `flow_date` | date not null | |
| `kind` | text not null | `deposit` / `withdraw` / `dividend` / `interest` / `fee` |
| `amount` | numeric(18,2) not null | **正数=流入，负数=流出** |
| `code` | text null | 分红对应标的 |
| `source` / `source_ref` / `raw` | | 同上 |

唯一键 `(account_alias, source, source_ref)`。

### 2.3 `portfolio_snapshot` — 每日快照

对齐 `sim_equity` 的列，避免两套口径：

| 列 | 说明 |
| --- | --- |
| `account_alias`, `trade_date` | 联合唯一键 |
| `cash` / `market_value` / `total_equity` | 与 `sim_equity` 同名同义 |
| `position_count` | 持仓只数 |
| `status` | `complete` / `incomplete`（见 §4.1） |
| `source` | `statement`（券商对账单直接给） / `computed`（由流水+行情算） |

### 2.4 `portfolio_position_snapshot` — 每日持仓明细

| 列 | 说明 |
| --- | --- |
| `account_alias`, `trade_date`, `code`, `asset_type` | 联合唯一键 |
| `shares` / `close` / `market_value` / `cost_price` | |

有了明细，才能做「哪只贡献了多少收益」的分解；只存总市值是不够的。

---

## 3 幂等与脱敏

**幂等**：三张账本表都按 `(account_alias, source, source_ref)` 做 `ON CONFLICT DO NOTHING`。
冲突键必须进 `models.CONFLICT_KEYS`，并用 `tests/test_idempotent.py::TestConflictKeysMatchConstraints`
那条不变式测试守住——2026-11-28 刚因为 `instruments` 的冲突键写错踩过一次。

**脱敏**：

- 导入时读一次原始资金账号 → 只存 `acct_fingerprint = sha256(账号)[:12]`，用于「两份对账单是不是同一账户」的校验。
- 界面上只显示 alias，任何 API 响应都不返回原始账号（沿用 `maintenance_dsn(mask_password=True)` 的思路）。
- `raw` 里若含敏感字段（身份证、银行卡），导入时按黑名单剔除再落库。

---

## 4 口径（这一节是设计重点，写错就全错）

### 4.1 估值：缺价 fail-closed，不回退成本价

现状 `broker.py:646` 在缺价时用 `shares × cost_price`，等于**假设价格永远不动**，
账面永远不亏、回撤恒为 0。这是错的：

- 该日 `portfolio_snapshot.status = 'incomplete'`，**不写 `total_equity`**；
- 净值曲线出现断点，界面显式标注「缺价 N 只，该日不计入净值」；
- 不允许用前一日价格填充而不标记——那会造出「零波动日」，把波动率算低。

### 4.2 TWR：单位净值法

每笔外部现金流按**当日单位净值**申购/赎回份额，净值不受申赎影响：

```
unit_nav_t = total_equity_t / shares_outstanding_t
shares_outstanding_t = shares_outstanding_{t-1} + flow_t / unit_nav_t   (flow 为外部现金流)
twr = unit_nav_end / unit_nav_start - 1
```

年化复用 `_annualize_twr(twr_total, days)`（自然日 365 天，与 IRR 同口径）。

**为什么不用简单收益**：定投账户每期入金，简单收益会把「本金变大」当成「赚了」。

### 4.3 IRR：XIRR

直接复用 `app/analysis/backtest.py::_xirr`，输入 `(日期, 金额)`，投入为负、收回为正。
它的二分法已经处理了「多次符号翻转有多个根」的问题，不要另写牛顿法。

**TWR 与 IRR 的分工**：TWR 衡量策略本身（剔除择时入金的影响），IRR 衡量「你的钱实际赚了多少」。
两个都要给，只给一个会误导。

### 4.4 基准与超额

- 基准：`510300`（沪深 300ETF），用**前复权**收益，与账本同一交易日历。
- 超额 = TWR − 基准同期收益；同时给 IR（超额均值 / 超额标准差 × √244）。
- 基准缺价的交易日：整段超额标记 `incomplete`，不静默跳过（沿用项目「不静默降级」的约束）。

### 4.5 四桶归因（P4）

| 桶 | 定义 | 依赖 |
| --- | --- | --- |
| 选股 | 持仓相对基准的成分选择贡献 | 每日持仓明细 + 基准成分（**当前无成分表，只能近似**） |
| 择时 | 仓位偏离目标带来的贡献 | 目标仓位记录（`trade_plan` / `signals`） |
| 仓位 | 总仓位高低带来的贡献 | 同上 |
| 行为 | 实际成交与信号的偏离（追高、提前卖） | `real_trade` × `trade_plan` 对照 |

**诚实前提**：没有指数成分表（CHARTER §6 硬缺口），「选股」这一桶只能用「持仓 vs 基准收益率差」
近似，必须在报告里写明口径与不可比性，不能包装成标准 Brinson 归因。

---

## 5 交割单导入

### 5.1 格式差异用映射表吃掉，不写死解析

券商导出列名差异极大（「成交日期」/「发生日期」/「日期」），编码也不同（GBK 居多）。
用一份 per-broker 映射：

```yaml
# config/statements/gf.yaml
encoding: gbk
skip_rows: 3
columns:
  trade_date: 成交日期
  code: 证券代码
  side: 买卖标志        # 值映射见下
  shares: 成交数量
  price: 成交均价
  amount: 成交金额
  commission: 佣金
  stamp_tax: 印花税
  transfer_fee: 过户费
values:
  side:
    证券买入: buy
    证券卖出: sell
```

解析器只认 canonical 字段，新券商加一个 yaml 即可，不改代码。

### 5.2 余额闭合校验（导入的第一道闸）

对每个账户、每个对账区间必须成立：

```
期初现金
+ 入金 − 出金
− Σ(买入金额 + 买入费用)
+ Σ(卖出金额 − 卖出费用)
+ 分红 + 利息 − 其他费用
= 期末现金
```

误差 > 0.01 元即**拒绝整批导入**，并输出差额与可疑行（不能用「差一点就算了」的方式放过——
账本一旦有静默误差，后面所有归因都是垃圾）。

### 5.3 与快照对账

券商对账单通常直接给每日总资产，可与 `computed` 的快照逐日比对：

| 差异 | 归因 |
| --- | --- |
| 权益差 < 1 元 | 四舍五入 |
| 权益差大但持仓股数一致 | 收盘价口径（券商用均价/最新价） |
| 股数不一致 | 漏记成交，回到 §5.2 找 |
| 现金差但股数一致 | 费用漏记或分红未计 |

差异分类必须显式输出，**不允许只报一个总数**——这与项目「对账差异不是 bug，但必须归因」的既有做法一致
（见 `afc bt levelb` 的归因思路）。

---

## 6 分期与验收

| 期 | 内容 | 验收 | 工时 |
| --- | --- | --- | --- |
| **P1** | 4 张表（迁移 042）+ 交割单解析 + 余额闭合校验 | 导入一份真实交割单，闭合误差 = 0.00 元；重复导入行数不翻倍 | 3–4 天 |
| **P2** | 每日估值 + 净值曲线（依赖行情，缺价 fail-closed） | 与券商 App 的期末总资产差 < 1 元；缺价日显式标 `incomplete` | 2–3 天 |
| **P3** | TWR / IRR / 基准超额 + 日报一行 | 手工复现一遍收益率，误差 < 1bp | 2 天 |
| **P4** | 四桶归因（选股只能用近似口径） | 四桶之和 = 区间总收益，残差 < 0.1pp | 2–3 天 |

**P1 不依赖行情**，只要有交割单就能做完——这也是为什么先把表建起来，而不是等数据。

---

## 7 明确不做

- 不解析图片/PDF 交割单（先只做 CSV/Excel 导出）。
- 不做多币种、不做融资融券（`side` 枚举里没有 `margin_buy`，需要时再加）。
- 不做自动推断账户归属：一份交割单对应一个 alias，多账户由用户显式指定。
- 不改 `sim_*` 任何表：模拟仓与真实账本口径可以不同，但**不能混表**，否则「模拟 = 真实」的对比就假了。

---

## 8 风险

| 风险 | 影响 | 缓解 |
| --- | --- | --- |
| 券商对账单不连续（中间缺月） | 余额闭合必然失败 | 导入前检查区间连续性，缺月显式报错 |
| 除权除息导致股数变化 | 股数与流水对不上 | 用 `adj_factor_step` 反查事件日，标记「非交易性股数变动」 |
| 场外基金申赎 T+1 净值确认 | 当日无价 | 该日标 `incomplete`，不猜净值 |
| 用户手工记账错误 | 账本失真 | 余额闭合是第一道闸；差异必须归因到具体行 |

---

## 9 实施记录（2026-11-28，P1-P4 全部落地）

迁移 `042_real_ledger.sql`，代码在 `app/ledger/`，命令 `afc ledger *`。

### 9.1 与本文设计的差异（三处，都是有意的）

| 项 | 原设计 | 实际 | 理由 |
| --- | --- | --- | --- |
| 表结构 | `real_trade` + `cash_flow` 两张 | 合并为 **`real_event`** 单事件流；另加 `real_account`、`real_day_lock`，共 5 张 | 交割单本来就是一条时间序列，拆两表要在回放时归并，而且「同一天先入金还是先买入」的次序会丢 |
| 归因可加性 | 四桶之和 ≈ 区间总收益，残差 <0.1pp | **逐日分解**：当日四项之和 == 当日收益，差额归行为桶 | 按累计量凑可加性会把复利误差算进某个桶；逐日分解后残差只剩复利项，四周窗口通常 <0.1pp |
| 现金拖累 | 放进行为桶 | **不进桶**，单独给 `cash_drag` | 它是相对基准的机会成本。99% 空仓的账户放进绝对桶会凭空多出 −3.4% 的「行为亏损」，可加性直接崩 |

### 9.2 顺带修掉的一个既有缺陷

`app/analysis/backtest.py::_xirr` 的二分上界固定 10（年化 1000%）。**短窗口会误判无解**：
两周赚 10%，即使年化到 1000% 折现仍为正，区间里没有根 → 返回 `None`。
改成上界逐次放大到 1e9（只在原区间无根时生效，不影响长窗口）。
ledger 侧再加一道：**窗口 <30 天不给 XIRR**——几天赚 10% 年化出来是 3000 万%，
数学正确但会误导，改用累计收益。

### 9.3 实施中发现并修掉的自身 bug

| bug | 后果 | 修法 |
| --- | --- | --- |
| `apply_event` 在买入分支提前 `return` | 现金检查被跳过，「账上 10 元买 100 股」能记账成功 | 所有分支收敛到函数末尾统一检查 |
| `rebuild` 会覆盖已对账日期 | 重算值把券商的权威现金冲掉 | 重建时跳过 `status='reconciled'` 的日期 |
| 对账只比总股数 | 两只各差 100 股、总数相等会误判通过 | 逐只比对，任何一只不一致即 `shares_diff>0` |

### 9.4 验收对照

| 期 | 验收标准 | 实测 |
| --- | --- | --- |
| P1 | 导入真实交割单，闭合误差 0.00，重复导入不翻倍 | 4 条事件导入 → 现金 19,996.00（手算一致）；重复导入新增 0 条 |
| P2 | 与券商权益差 <1 元；缺价显式标 incomplete | 对账通过（差 0.00）/ 故意造 7 元差异 → 正确判不通过并列出差额 |
| P3 | 手工复现收益率，误差 <1bp | 5 日 TWR −0.02%，逐日链接手算一致；基准 +3.58%（4.018→4.162） |
| P4 | 四桶之和 = 区间收益，残差 <0.1pp | 合计 −0.02%，残差 −0.00% |

测试：`tests/test_real_ledger.py` 30 条纯函数用例（解析/回放/估值/对账/绩效/归因）。

### 9.5 当时列为「尚未做」、已在 043–053 落地的部分

以下四条本节写作时还没有，2026-11-29 合并后由另一套实现补齐
（注意：它们建在 `account_ledger` 那一族上，不是本文的 `real_*` 表）：

- ~~前端「真实账本」页~~ → `web/src/pages/Account.tsx` + `app/web/api_account.py`
- ~~计划关联的偏差汇总~~ → `etf_plan_batch` / `plan_execution_event`（046、051）
- ~~备份恢复脚本~~ → `scripts/account_backup.py`
- ~~交割单 per-broker 列名映射~~ → 仍未做，仍要求先转标准模板（`event_id,date,kind,...`）
