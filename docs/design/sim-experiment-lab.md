# 模拟仓实验臂设计（ADR D12）

> 状态：设计稿 · 2026-11-23
> 决策来源：用户 (m00098)「要充分发挥模拟仓的试错和测试策略等作用」；CHARTER ADR D12
> 关联：REFACTOR-DESIGN §4（D3 账本）、`docs/design/etf-only-migration.md`（F 账户处置）
> 一句话：**不新建一个模拟器，而是把现有模拟仓从「一个账户跑一个策略」升级为「一个实验管多臂，臂就是账户」，再补上它一直缺的三件事：统一评估、预算停止、登记回放。**

---

## 0 为什么现在不行

现有模拟仓是**真实约束的撮合账本**，方法学上很扎实（T+1、涨跌停、整手、费用、分红、场外赎回费），但它不是实验室：

| 缺口 | 证据 |
|---|---|
| 一个账户只能跑一个策略 | `sim_account.strategy` 单列（`migrations/002_simulation.sql:21`）；`app/sim/engine.py:766`、`:1531` 都是 `strategy = self._strategies[account_id]` 单值 |
| 没有「实验/臂/参数档」的概念 | `migrations/002_simulation.sql:18-35` 全表无 experiment/trial/arm/param_hash 列；`app/sim` 不 import `app/analysis/trials` |
| 缺价按成本价兜底 | `app/sim/broker.py:646-647` `market_value(price) = shares * (price if price else cost_price)` —— 缺价被伪装成「不涨不跌」 |
| 场外允许落后 1 交易日结算 | `app/sim/runner.py:404-439`；实测 F 账户净值只到 11-20 却已结算 11-23，补齐后不自动重算 |
| 对比只有一个排序键 | `app/sim/metrics.py:375-388` `out.sort(key=lambda m: m.total_return, reverse=True)`，无基准、无同期对齐、无 IR、无 DSR |
| 重跑即脏 | `app/sim/runner.py:760-768` 已有成交流水就 RuntimeError；`:941-957` reset 是整账户 DELETE |
| 方法学齐全但没接上 | `app/analysis/trials.py:43 make_trial_id`、`:67 param_hash`、`:97 record_trial`、`:216 family_breakdown`；`app/analysis/admission.py:32 ACCEPT_DSR=0.95`；`app/analysis/holdout.py`；`app/analysis/paper_tracking.py`；`scripts/validate_strategies.py` 的 `run_segment(..., persist=False)` |

**结论**：不需要新引擎，需要三张表 + 一个评估模块 + 一个编排命令 + 一次兜底修复。

---

## 1 概念定义（先统一语言）

| 概念 | 定义 | 载体 |
|---|---|---|
| 实验（experiment） | 一个可被证伪的假设 + 一个固定窗口 | `sim_experiment` 一行 |
| 臂（arm） | 实验里的一个（策略 × 参数 × 池 × 资金）组合 | `sim_experiment_arm` 一行 + 一个 `sim_account` |
| 运行（run） | 臂在窗口内的一次完整撮合 | 复用 `sim_equity` / `sim_trade` |
| 评估（metrics） | 臂在窗口内的统一口径成绩 | `sim_arm_metrics` 一行 |
| 登记（trial） | 结论写进假设登记册 | `data/trials.jsonl`（`record_trial`） |

不变式：
1. **臂 = 账户**。臂不新建撮合逻辑，直接给 `sim_account` 建一行（`id = "EXP-<exp>-<param_hash前8>"`）。
2. **实验臂默认 `status='experiment'`**，不进入生产看板（`compare_accounts` 过滤）。
3. **一个实验的所有臂必须同窗口、同池、同初始资金**，否则不可比（写进约束检查）。
4. 臂的结论只能写登记册与 `sim_arm_metrics`，**不能写回 `config.yaml`**（CHARTER「反馈不自动改参」）。

---

## 2 表设计（迁移 038）

    -- 038_sim_experiment.sql
    CREATE TABLE IF NOT EXISTS sim_experiment (
        id            VARCHAR(48)  PRIMARY KEY,          -- EXP-20261123-01
        name          VARCHAR(128) NOT NULL,
        hypothesis    TEXT         NOT NULL,             -- 可被证伪的一句话
        kpi           VARCHAR(64)  NOT NULL,             -- 预注册的主指标，如 "excess_return_1y"
        decision_rule TEXT         NOT NULL,             -- 什么结果算成功/失败
        pool          VARCHAR(32)  NOT NULL,             -- pool-stock / pool-etf / 全市场
        window_start  DATE         NOT NULL,
        window_end    DATE         NOT NULL,
        initial_cash  NUMERIC(20,6) NOT NULL,
        status        VARCHAR(16)  NOT NULL DEFAULT 'draft',  -- draft/running/done/aborted
        sample_out    BOOLEAN      NOT NULL DEFAULT FALSE,    -- 窗口是否落在 holdout 内
        created_at    TIMESTAMP    DEFAULT now(),
        notes         TEXT,
        CONSTRAINT ck_exp_window CHECK (window_end > window_start)
    );

    CREATE TABLE IF NOT EXISTS sim_experiment_arm (
        experiment_id VARCHAR(48) NOT NULL,
        account_id    VARCHAR(64) NOT NULL,              -- 指向 sim_account.id
        strategy      VARCHAR(64) NOT NULL,
        params_json   TEXT,
        param_hash    VARCHAR(32) NOT NULL,              -- 复用 trials.param_hash
        overrides     JSONB,                             -- 仅记录与实验默认值的差异
        status        VARCHAR(16) NOT NULL DEFAULT 'pending', -- pending/running/done/failed/skipped
        fail_reason   TEXT,
        PRIMARY KEY (experiment_id, account_id),
        CONSTRAINT uq_arm_hash UNIQUE (experiment_id, param_hash)
    );

    CREATE TABLE IF NOT EXISTS sim_arm_metrics (
        account_id      VARCHAR(64) PRIMARY KEY,
        experiment_id   VARCHAR(48) NOT NULL,
        window_start    DATE,
        window_end      DATE,
        total_return    NUMERIC(12,6),
        annual_return   NUMERIC(12,6),
        benchmark_return NUMERIC(12,6),
        excess_return   NUMERIC(12,6),
        sharpe          NUMERIC(12,6),
        dsr             NUMERIC(12,6),
        max_drawdown    NUMERIC(12,6),
        volatility      NUMERIC(12,6),
        ir              NUMERIC(12,6),                   -- 超额 / 超额波动
        win_rate        NUMERIC(12,6),                   -- 已成交口径
        turnover        NUMERIC(12,6),
        fee_ratio       NUMERIC(12,6),
        trades          INTEGER,
        gap_days        INTEGER,                         -- 估值缺口天数
        computed_at     TIMESTAMP DEFAULT now()
    );

设计说明：
- **不新增成交流水表**：`sim_trade` / `sim_equity` 复用，臂的区别只在 `sim_account` 一行。这样 `broker` / `engine` 零改动（除兜底修复）。
- `sim_account` 需加一列 `kind VARCHAR(16) DEFAULT 'production'`，取 `production/experiment`（`ALTER TABLE` 可空加默认，PostgreSQL 11+ 不重写表）。所有生产看板按 `kind='production'` 过滤。
- `sim_experiment_arm.param_hash` 唯一：**同实验内不允许重复臂**，这是防止「悄悄跑 20 遍挑最好」的第一道闸。
- `sample_out` 由 `app/analysis/holdout.py` 判定（HOLDOUT 2025-01-01～2026-10-15 已被 C 账户吃掉；唯一干净区间是 2026-10-16 之后）。

---

## 3 运行器

### 3.1 命令

    # 建实验（不跑）
    python -m app.cli sim-lab new --id EXP-20261123-01 --name "ATR 止损档位" \
        --hypothesis "3×ATR 止损优于 2×ATR" --kpi excess_return \
        --pool pool-stock --start 2024-01-02 --end 2024-12-31 --cash 200000
    # 加臂（参数差异自动算 hash，重复即报错）
    python -m app.cli sim-lab arm EXP-20261123-01 --strategy dual-ma --param fast=20 --param slow=60
    # 跑（多臂顺序执行，独立账户）
    python -m app.cli sim-lab run EXP-20261123-01 --max-arms 8 --max-seconds 1800 --fail-fast
    # 评估与登记
    python -m app.cli sim-lab evaluate EXP-20261123-01 --register
    # 只读回放
    python -m app.cli sim-lab show EXP-20261123-01

### 3.2 执行细节

1. **建臂**：`sim_account` 插入 `id=EXP-<exp>-<hash8>`、`kind='experiment'`、`strategy`、`params_json`、`initial_cash`、`status='active'`；`sim_experiment_arm` 写一行。
2. **跑臂**：调用现有 `SimRunner.run(start, end, persist=True, reset=True)`（`app/sim/runner.py`）。`reset` 只清该臂账户，**不碰其它账户**——当前 `reset_accounts()` 是整账户 DELETE（`:941-957`），必须改为按 `account_id` 精确清理。
3. **失败即停**：任一臂 `failed` 且 `--fail-fast` → 实验 `status='aborted'`，不再跑后续臂，并在结果里写明失败臂与原因。
4. **预算**：`--max-arms`、`--max-seconds` 双上限；超限写 `aborted(budget)`。理由：连续跑 20 臂 × 6 策略是 `FWER` 爆炸的直接来源（CHARTER §4.2，27 档 FWER≈75%）。
5. **幂等**：已 `done` 的臂跳过；`--force` 单臂重跑（会 `DELETE` 该臂流水，与现有 `--reset` 语义一致）。
6. **确定性**：跑完记录 `param_hash` + 窗口 + 池 + 初始资金 + `git rev-parse --short HEAD`（写入 `sim_experiment.notes`），用于复现。

### 3.3 必须同时修的兜底（P0，不修则所有评估都不可信）

| 位置 | 现状 | 改法 |
|---|---|---|
| `app/sim/broker.py:646-647` | 缺价按 `cost_price` 算市值 | 改为返回 `None` 并由上层记 `gap_days`；权益计算遇到 `None` 时**沿用上一有效价并在 `sim_equity` 标 gap**，不静默兜底 |
| `app/sim/runner.py:404-439` | 场外允许落后 1 交易日 | ETF-only 后该分支只对 `asset_type='etf'`；ETF 缺价直接 fail-closed，不推进结算 |
| `app/sim/runner.py:941-957` | reset 整账户 DELETE | 改 `DELETE ... WHERE account_id=:id` |

---

## 4 统一评估口径（`app/sim/evaluate.py`）

对每个 `done` 臂计算并写 `sim_arm_metrics`：

1. **同期对齐**：取 `[window_start, window_end]` 内 `sim_equity` 序列；若首末日期与窗口不一致，先裁到共同区间并记 `gap_days`。
2. **基准**：`daily_bars WHERE asset_type='index' AND code='000300'`（缺失时 `000905`），同窗口 buy&hold。基准缺失 → `benchmark_return=NULL` 且**不判优**（不允许用 0 代替）。
3. **收益**：`total_return`；`annual_return = (1+total)^(365/days)-1`；同时给 TWR（复用 `app/analysis/backtest.py:812 _annualize_twr` 的口径）与 IRR（`:762 _xirr`）——注意二者在无外部现金流时相等，臂内无现金流，**默认只报 total/annual，TWR/IRR 留给真实账户**（REFACTOR-DESIGN W3）。
4. **风险**：`sharpe = (annual_return - rf) / volatility`（rf 与现有 `metrics.py` 同源，不另设）；`max_drawdown`；`ir = mean(excess_daily)/std(excess_daily)*sqrt(252)`。
5. **DSR**：调用 `app/analysis/admission.py` 同一实现（`ACCEPT_DSR=0.95`），输入 `sharpe`、`n_years`、`family_size = 实验臂数 + trials.jsonl 中同族历史试验数`。**family_size 必须含历史**，否则每个实验都「首次检验」。
6. **交易质量**：`win_rate` 用「已成交」口径（未成交不进分母，与 `TRADING_STANDARDS.md` 一致）；`turnover`、`fee_ratio` 从 `sim_trade` 聚合。
7. **三态判定**：复用 `admission.three_state`（：43）→ `accept / observe / reject`，写入 `sim_arm_metrics` 的展示层（不新增列，评估时现算）。

> 关键取舍：**不引入新的绩效库**。所有指标都能从 `sim_equity` + `sim_trade` + 基准序列算出；引入 `quantstats` 之类会让口径与生产账本分裂。

---

## 5 登记与回放

1. `--register` 时对每个 `done` 臂调用 `app/analysis/trials.py:97 record_trial`，`family` 用实验 id，`kind='sim_experiment'`（现有 kind 枚举需扩展，见下）。
2. **修已知缺陷**：`family_breakdown()`（`:216`）当前只统计 `param_trial`，pool-size 的 8 条评估不进 SR0 → 必须先把 `sim_experiment` 计入，否则新增实验臂会继续抬高 FWER 而不进分母，等于自欺。
3. 回放：`sim-lab show` 只读渲染「实验 → 臂 → 净值曲线 → 指标 → 交易清单」，不触发任何写入。
4. 与 `paper_tracking.py` 的关系：纸面跟踪是**向前**验证，实验臂是**向后**验证；同一假设应先实验臂、后纸面。设计上不合并，但 `trials.jsonl` 里用 `kind` 区分。

---

## 6 UI（`web/src/pages/Sim.tsx` 增一个 Tab）

| 列 | 内容 |
|---|---|
| 实验 | id + 名称 + 状态 + 窗口 |
| 臂 | strategy + 关键参数（差异高亮） |
| 总收益 / 年化 | 数字 + 相对实验均值的正负色 |
| 基准 / 超额 | 基准缺失显示「无基准」而不是 0 |
| 夏普 / DSR / 三态 | DSR ≥0.95 绿、0.5–0.95 灰、<0.5 红 |
| 回撤 / 换手 / 费用占比 | 数值 |
| 缺口 | `gap_days` > 0 显示黄标（「此臂估值不完整」） |

约束：实验臂默认不出现在 `Overview` / 生产对比里；生产看板只查 `kind='production'`。

---

## 7 与生产账本的隔离（否则实验会污染历史）

1. `compare_accounts`（`app/sim/metrics.py:381`）改为 `WHERE status <> 'closed' AND kind = 'production'`。
2. `sim_account` 的 `kind` 列必须 NOT NULL 默认 `production`，实验插入时显式 `experiment`。
3. 实验臂不计入「S1 纪律闭环」统计（生产决策执行率不能被实验摊薄）。
4. 实验臂的净值曲线不写 `sim_equity` 之外任何生产表——尤其不写 `trade_plan`、`action_plan`。

---

## 8 验收

    # 1) 三臂同窗口跑通，指标可复现（同 hash 两次结果一致）
    python -m app.cli sim-lab new --id EXP-T1 ... && python -m app.cli sim-lab arm ...
    python -m app.cli sim-lab run EXP-T1 --max-arms 3
    python -m app.cli sim-lab evaluate EXP-T1
    # 2) 重跑同臂报错而不是翻倍
    python -m app.cli sim-lab run EXP-T1 --max-arms 3   # 期望：全部 skipped
    # 3) 生产账户不受影响
    SELECT count(*) FROM sim_account WHERE kind='production';   # 与迁移前一致
    # 4) 登记册
    tail -3 data/trials.jsonl   # 含 3 条 kind='sim_experiment'
    # 5) 缺价不再兜底
    pytest -q -k "sim and (gap or market_value)"
    # 6) 全部测试
    pytest -q

---

## 9 明确不做

1. 不建第二套撮合引擎（`broker` / `engine` 复用）。
2. 不做自动参数搜索（网格/贝叶斯在 `scripts/validate_strategies.py` 侧，且必须登记）。
3. 不自动把胜出臂写入 `config.yaml`（CHARTER「反馈不自动改参」）。
4. 不做 59 流派 Agent 赛马 / 256 维组合——N 增会把 SR0 抬到 0.692（CHARTER §4.2）。
5. 不让实验臂共享账户（一个臂一个账户，避免互相污染现金与持仓）。
6. 不在 `sim_equity` 上加实验列——臂的身份来自 `sim_account.kind` + `sim_experiment_arm`。

---

## 10 工时

| 阶段 | 工时 | 内容 |
|---|---|---|
| P0 修兜底 | 0.5 天 | broker 缺价、runner reset 精确清理、ETF 缺价 fail-closed |
| P1 表与命令 | 1.5 天 | 038 迁移、`sim-lab new/arm/run`、账户筛选 |
| P2 评估 | 1.5 天 | `evaluate.py`、基准对齐、DSR 接 admission |
| P3 登记与 UI | 1 天 | `--register`、family_breakdown 修复、Sim.tsx Tab |
| **合计** | **4.5 天** | 与 REFACTOR-DESIGN R8 的 4-6 天一致 |

---

## 11 遗留风险

1. **样本外**：实验窗口若落在 2025-01-01～2026-10-15，`sample_out=TRUE` 但已不干净；唯一干净窗口是 2026-10-16 之后，长度不足一年，DSR 的 `n_years` 会很小 → 结论只能进 `observe`，不能进 `accept`。这是**设计的诚实**，不是缺陷。
2. **基准缺失**：000300 只从 2018 起；更早窗口只能无基准，超额不可算。
3. **实验数量**：`--max-arms` 是硬闸，但人可以选择跑很多实验——每个实验都要在 `trials.jsonl` 留痕，否则「未登记试验=无效试验」（CHARTER M2）。
---

## 12 实施状态（2026-11-23）

已落地（提交 `5e612ea`）：

| 交付 | 位置 | 状态 |
|---|---|---|
| 038 迁移（三表 + `sim_account.kind`） | `migrations/038_sim_experiment.sql`、`migrations/rollback/038_down.sql` | 已应用（2026-11-23 23:06:55，9 条语句） |
| 实验/臂/评估逻辑 | `app/sim/lab.py`（1,535 行） | 已实现；`create_experiment` / `add_arm` / `run_experiment` / `evaluate_experiment` / `show_experiment` |
| 命令 | `app/cli.py` 的 `sim-lab` 组 | `new` / `arm` / `run` / `evaluate --register` / `show` |
| 生产看板隔离 | `app/sim/metrics.py:compare_accounts` | 已加 `COALESCE(kind,'production')='production'` |
| 登记册 | `app/analysis/trials.py` | 新增 `KIND_SIM_EXPERIMENT`；`family_breakdown` / `cumulative_family_size` 已把 `sim_experiment` 计入族规模 |
| 单测 | `tests/test_sim_lab.py` | 20 个 test 函数 / 23 个参数化用例，全绿（FakeDB，不连库） |

使用顺序（必须先登记再跑）：

    python -m app.cli sim-lab new --id EXP-20261123-01 --name "均线参数" \
        --strategy dual-ma --start 2026-10-16 --end 2026-11-20 \
        --hypothesis "20/60 优于 10/30" --kpi excess_return
    python -m app.cli sim-lab arm EXP-20261123-01 --param fast=10 --param slow=30
    python -m app.cli sim-lab arm EXP-20261123-01 --param fast=20 --param slow=60
    python -m app.cli sim-lab run EXP-20261123-01 --max-arms 2
    python -m app.cli sim-lab evaluate EXP-20261123-01 --register
    python -m app.cli sim-lab show EXP-20261123-01

**尚未实现（与本文设计的差距）**：

1. `sim_experiment` 没有 `strategy` / `params` / `universe` 列，实现把规格写进 `notes` 尾部的 `__spec__:{json}` 行；迁移加列后可移除该权宜。
2. 引擎 `_persist_account` 不写 `kind`，`reset=True` 重建账户后 `kind` 会退回默认 `production`；lab 在建臂/跑完后用 `INSERT ... ON CONFLICT DO UPDATE SET kind` 修正（不动现金与净值）。根治要在 `app/sim/models.py` 加列并让引擎写入。
3. `--register` 只能从 CLI 触发，`sim-lab` 的 5 个 Python API 不自动登记；`trials.record_trial` 仍需调用方传 `kind=KIND_SIM_EXPERIMENT`。
4. UI（`web/src/pages/Sim.tsx` 的实验 Tab）未做——当前只读回放走 `sim-lab show`。

