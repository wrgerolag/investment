# 重构设计：让三个概念各自只有一个出处

> 状态：设计稿 v1 · 2026-11-23
> 关联：CHARTER §8（问题视角整改清单）、§10（回测能力边界）；VISION §4（三层一循环）、§5（六个机制）、§6（Q1-Q4）
> 本文**只定义结构，不实施**。任何一节落地前，必须先满足 §7 的基线条件。

## 0. 边界与三条铁律

这个项目不缺功能，缺的是**概念在代码里没有唯一归属**：同一个代码可能指三种资产，同一笔收益有五种算法，同一次判断散在四张表里。重构要修复的正是这个，而不是把代码搬得更整齐。

三条铁律：

1. **只改结构，不动结论**。重构前后，同一份输入的输出必须逐位一致；数字变了说明发现的是 bug，单独记录、单独验证，不能混进重构提交。
2. **删除优先**。每个改动必须满足「删除行数多于新增行数」或「消灭一类已知错误」之一，否则不做。
3. **一个概念一个出处**。身份只有 AssetKey 定义，收益只有账本口径定义，判断只有 decision 定义。其他地方要么调用，要么不写。

## 1. 三个失控的概念

| 概念 | 现状证据 | 后果 | 目标 |
|---|---|---|---|
| **身份** | instruments 主键是 code（001_init）；daily_bars 键为 (code, trade_date, adjust)，asset_type 是 031 才补的普通列；引擎按 code 取数 | 000016 / 000411 / 000960 三只场外基金与股票重码，只能整体排除基金池；指数 000300 与股票同码靠约定躲避 | AssetKey = (asset_type, code)，全库唯一 |
| **账本口径** | 真实账户只有 portfolio 当前持仓，无任何历史快照；sim 有 sim_equity 而真实账户没有；broker.py:646 缺价时 market_value = shares × cost_price | 真实账户无法计算 TWR / IRR / 基准超额；账面永远不亏（缺价兜底） | portfolio_snapshot + 单一估值函数 |
| **决策** | 判断散在 trade_plan、sim_decision、research_trial、daily_reports，无公共键 | 无法回答「我为什么这么想、后来对没对」；VISION 的三层一循环无从挂接 | decision 表 + decision_id 贯穿 |

三层的关系可以用一句话概括：

    身份（我在说什么资产） → 账本（它值多少钱） → 决策（我做了什么、对不对）

现在这三层各自独立演化，所以任何一层修 bug 都可能被另一层绕过。

## 2. D1 身份：AssetKey

### 2.1 目标模型

AssetKey 是字符串，形如 资产类型:代码：stock:000001 / etf:510300 / index:000300 / fund:000016。

解析只允许一个入口：

    resolve_asset(code, hint=None) -> AssetKey

规则：
- code 已在 instruments 中出现且唯一 → 直接取
- 出现多次（重码）→ 必须由 hint（来源表、调用方上下文）消歧，禁止默认取第一条
- 未登记 → 抛 UnknownAsset，由调用方决定是否忽略（对应「无数据不算失败」）

### 2.2 迁移 036（四步，每步可回滚）

    步骤 1  建表 asset(asset_type, code, name, list_date, delist_date,
                    listing_status, PRIMARY KEY(asset_type, code))
            从 instruments + universe 回填；误标 ETF 的 2,785 行在此修正
    步骤 2  daily_bars ADD COLUMN asset_type text，按 instruments 回填
            建唯一索引 ux_bars(asset_type, code, trade_date, adjust)
    步骤 3  仓储层切换：所有取数函数签名为 (key, ...)
            过渡期保留只读视图 v_bars_by_code 供旧脚本使用，视图内对重码行返回 asset_type 以便报错
    步骤 4  删除旧唯一索引；清理只按 code 的查询（grep 白名单见 §2.4）

回滚：步骤 1-2 只加不删，回滚即 DROP；步骤 3-4 依赖 git revert + 反向 DDL。

### 2.3 为什么必须现在做

ETF-only 迁移（R7）会删掉场外基金，看似重码问题自动消失，但**指数与股票的重码还在**（000016 既是上证 50 也是深物业A）。先修身份，ETF-only 的 P4 数据处置才有唯一依据；顺序反了要返工一次。

### 2.4 验收

- 三个重码资产可同时存在、各自取到自己的行情与净值
- grep 全库（app/ web/ scripts/）：除 asset 表与解析入口外，不再出现仅按 code 的 SQL 条件
- 回测 / 模拟仓 / 计划三处对同一资产取到的收盘价完全相同

### 2.5 实施状态（2026-11-23 已落地）

- `migrations/036_asset_identity.sql` 已应用：asset 表 36,012 行（etf 1,717 / fund 28,471 / index 3 / stock 5,821），
  daily_bars 唯一键升级为 `ux_daily_bars_asset_code_date_adjust (asset_type, code, trade_date, adjust)`，旧 `uq_daily_bars_code_date_adjust` 已删除。
- 实测 2,808 个代码有多条身份：000905 = stock + index + fund 三条可同时存在；000016 = stock（已退市）+ fund。
- 解析入口 `app/data/asset.py`（`AssetKey` / `resolve_asset` / `candidates_for` / `is_ambiguous`），12 个单测 `tests/test_asset_identity.py` 全绿。
- **尚未接线**：`app/analysis/prices.py:resolve_asset_type` 仍走原四段证据链。原因：universe 里 28,471 行 fund 中约 2,785 行其实是 ETF，
  若现在把注册表当兜底，误标的 ETF 会被判成场外基金、改读 fund_nav 而返回空序列。等 037 导入包的 ETF 清单完成 P4 重标后再接线。
- 回滚脚本放在 `migrations/rollback/036_down.sql`；`app/db.py:discover_migrations` 已加护栏，根目录出现 `*_down.sql` 会被跳过并告警
  （踩过：down 文件被当正向迁移执行，asset 表建完立刻被删）。

## 3. D2 复权：存原始价 + 因子

### 3.1 现状

daily_bars.adjust 直接存 qfq（前复权）。每次新分红都会改写全部历史价格，因此：

- 同一段回测在不同月份跑出不同结果（违反 VISION L2「结论 60 秒可复现」）
- 无法区分「策略失效」与「数据被重述」

### 3.2 目标

    存：adjust='none' 的原始 OHLCV + amount
    存：adj_factor(asset_type, code, ex_date, factor, factor_type)
    读：adjust_for_asset(key, trade_date, adjust) 单点计算 qfq / hfq / none

adjust_for_asset 是唯一复权点，任何调用方不得自行乘因子（可 grep 约束：出现 close * factor 即违规）。

### 3.3 迁移与校验

- 身份用 036，复权与数据包导入合并为 037（036 必须先落地）：导入方提供因子（累计后复权，锚点=上市首日 1.0），本地回补方按分红送转记录生成
- **不能**以「与库内 qfq 一致」做验收：2026-11-23 实测三种口径对同一只票同一天互不相等（000001.SZ @2020-01-02：库内 0.7684、后复权归一 0.7956、厂商前复权因子 0.8174；600519.SH 两者差 12.5%），说明旧 qfq 的口径本身不明
- 改为：抽 50 只近 3 年，输出差异分布报告（`data/reports/adj_basis_diff_YYYYMMDD.csv`），并在 `trials.jsonl` 追加 `basis_switch` 记录；差异是**发现**，不是错误
- 校验通过后，qfq 行降级为派生缓存（`src='legacy-qfq'`），可随时重建
- 详细契约（字段、单位、编码、导入器、十条校验）见 [docs/design/data-package-import.md](design/data-package-import.md) §4-§7

### 3.4 附带收益

去掉「qfq 存库」之后，历史价格成为不可变事实，回测可复现，数据版本快照（VISION M6）才有意义。

## 4. D3 账本：快照 + 单一估值

### 4.1 缺口

真实账户目前只有「现在」：portfolio 存当前持仓，没有逐日记录。于是

- TWR 无法计算（需要日频净值序列）
- 基准超额无法计算（需要对齐区间）
- 行为归因无法计算（需要「那天你本可以做什么、实际做了什么」）

代码里其实已经有算法：app/analysis/backtest.py:762 的 _xirr() 与 :812 的 _annualize_twr()，连现金流符号多次翻转都处理了，只是从未接到真实账户上。

### 4.2 表设计

    portfolio_snapshot(
      account_id text not null,
      trade_date date not null,
      cash numeric(24,2) not null,
      market_value numeric(24,2) not null,
      total_value numeric(24,2) not null,
      nav_per_share numeric(20,6),
      source text not null,            -- close / manual / estimate
      gap_flag text,                   -- 缺价等数据问题，非空即该日不可用于指标
      PRIMARY KEY(account_id, trade_date)
    )

    position_snapshot(
      account_id text not null,
      trade_date date not null,
      asset_type text not null,
      code text not null,
      shares numeric(20,2) not null,
      close numeric(20,6),
      market_value numeric(24,2),
      cost numeric(24,2),
      unrealized numeric(24,2),
      PRIMARY KEY(account_id, trade_date, asset_type, code)
    )

### 4.3 生成规则

- 触发：收盘后（15:40）一次，与模拟仓结算同一时点、同一份行情
- 幂等：同日重跑覆盖同日，不累加
- fail-closed：任一持仓缺当日收盘价 → 该日 gap_flag='missing_price'，**不写成本价兜底**，指标层跳过该日并在页面明示
- 同时修复 broker.py:646 的兜底：缺价返回 None，由调用方决定降级，而不是静默按成本估值

### 4.4 指标口径（唯一定义）

| 指标 | 定义 | 实现位置 |
|---|---|---|
| TWR | 日收益链式相乘，外部现金流用 Modified Dietz 当日加权 | 复用 _annualize_twr |
| IRR | 现金流序列求根 | 复用 _xirr |
| 基准超额 | TWR − 基准同期 TWR，基准默认 000300 | 新增 portfolio_metrics |
| 四桶归因 | 见 4.5 的降级说明 | 新增，标注为近似 |

### 4.5 四桶归因的降级说明（必须写进页面）

学术归因需要指数成分与行业 PIT 数据，本项目两者都没有（CHARTER §10.3）。因此「选股 / 择时 / 仓位 / 行为」四桶只做**可解释代理**：

- 选股桶：信号组收益 − 同池非信号组收益（不是与指数比）
- 择时桶：实际仓位收益 − 恒定仓位收益
- 仓位桶：恒定仓位收益 − 满仓基准
- 行为桶：实际执行收益 − 计划执行收益（这是唯一干净的一桶）

页面上必须标注「近似归因，不可与机构报告对比」。

### 4.6 验收

- 与券商 App 的账户总资产差 < 0.5%
- TWR 与手工 Excel 差 < 0.1 个百分点
- 断一天行情 → 该日不进指标，页面显示缺口而非静默平滑

## 5. D4 决策中台

### 5.1 表设计

    decision(
      decision_id text primary key,        -- 全局唯一，沿用现有 plan 编号风格
      decided_at timestamptz not null,
      asset_type text, code text,          -- 允许空（组合级判断）
      kind text not null,                  -- buy / sell / hold / skip / allocate
      source text not null,                -- plan / advice / manual / sim
      rationale text,
      state text not null,                 -- proposed/planned/executed/missed/skipped/reviewed
      expected jsonb,                      -- 决策时预期：目标价、止损、持有期
      outcome jsonb,                       -- 事后结果：实际价、盈亏、是否触发止损
      decided_by text
    )

挂接列（可空，逐步回填）：

    trade_plan.decision_id / sim_decision.decision_id / trades.decision_id / research_trial.decision_id

### 5.2 状态机

    proposed ──> planned ──> executed
       │            │            │
       │            └──> missed  └──> reviewed
       └──> skipped

- missed = 计划了但没成交（不是没执行；没执行是 skipped）
- skipped = 看到了、明确决定不做（现在 Plan 页已有区分，本表把它固化）

### 5.3 行为标签规则（阈值先写死，可配置）

| 标签 | 判定 | 阈值的来源 |
|---|---|---|
| 追涨 | 买入价高于信号日收盘价 > 1×ATR | TRADING_STANDARDS 入场规则的反面 |
| 早止盈 | 在 +2×ATR 之前卖出 | 与三档止盈规则对比 |
| 漏执行 | planned 且当日有成交价，但未成交且未记 missed | 数据缺失与人为遗漏的区分 |
| 超预算 | 单笔亏损金额 > 权益 × 2% | TRADING_STANDARDS 风险预算 |

标签只用于复盘展示，**不参与任何自动决策**（对应 VISION M4：只置观察，不自动改参）。

### 5.4 验收

- 任取一天，能从页面回答「系统建议了什么、我做了什么、为什么、后来涨跌多少」
- 三个币种表（trade_plan / sim_decision / trades）的同一决策可互相跳转

## 6. D5 闸门与审计

现在 fail-closed 只覆盖部分入口。目标：

- 单一入口 gates.check(kind) → 返回 ok / blocked(reason) ，所有写库与出结论的路径必须先过
- 语义表：缺数据、水位不满、样本内调参、预算已尽 各自对应「拒绝 / 降级 / 仅观察」，写进一个枚举，不在各处分支
- afc doctor --full 覆盖 12 项：数据库、迁移版本、水位缺口、行情覆盖、复权完整性、基金净值、模拟仓估值缺口、计划生成、API 健康、磁盘、任务时间表、备份可恢复

## 7. D0 基线（必须先做，约半天）

没有基线就没有重构，只有赌博。仓库虽已入 git，但数据库仍是不可回滚的资产。

固定样本（文件名与结果存 tests/golden/）：

    回测 1  510300 dual-ma 2020-01-02~2024-12-31 --fill next_open  → 26 笔 / -3.15%
    回测 2  某 ETF grid 同期
    回测 3  某个股 dip-buy 同期
    模拟仓  A/B/C/E/F 各账户逐日净值（26 天）序列 hash
    接口    /api/overview /api/plan /api/portfolio /api/sim/summary 等 8 个响应的规范化 JSON hash

命令：python -m scripts.golden --check（差异即失败，附 diff 文件）

容忍：浮点 1e-6；故意容忍的字段（时间戳、随机 id）列入白名单。

同时：pg_dump 一份全库到 data/backups/（已 gitignore），每步重构前再 dump 一次。

## 8. 顺序与提交纪律

    周次  内容                                    git 提交              验证
    W1    基线 harness + 全库备份                 test: golden 基线      golden --check 通过
    W2    036 身份 → 037 复权/导入                 refactor(identity)     §2.4 + §3.3
    W3    portfolio_snapshot + TWR/IRR/基准       feat(ledger)           §4.6
    W4    decision 表 + 挂接 + 闸门单入口         feat(decision)         §5.4 + doctor
    之后  ETF-only P0-P5（数据处置另议）          chore(etf-only)        P 阶段验收命令

每个提交必须能独立回滚（数据库侧靠 pg_dump，代码侧靠 git revert）。

## 9. 明确不做的重构

- 全量重写 / 换语言 / 换框架：126k 行里 33k 是测试，重写等于把证据清零
- 引入 ORM 或 Alembic：CHARTER D2 已否决，*.sql + schema_version 是资产
- 目录大搬家（app/ → src/）：纯 churn
- 微服务 / 多进程 / 消息队列：单人单机，收益为零
- 为「未来可能的多用户」预留租户字段：现在没有第二个用户

## 10. 与 VISION 五条标准的映射

| 标准 | 由哪个改动达成 | 状态 |
|---|---|---|
| L1 日更 3 分钟 | 不在本次重构内（需自动化同步 + 后台任务） | 未覆盖 |
| L2 结论 60 秒可复现 | D2 复权不可变 + D0 基线 | 本设计覆盖 |
| L3 错误可见、fail-closed | D3.3 生成规则 + D5 单入口 | 本设计覆盖 |
| L4 归因可答 | D3 快照 + 指标 | 本设计覆盖（选股桶为近似） |
| L5 12 个月不重写 | D1-D4 一次到位，后续只加不拆 | 本设计覆盖 |
