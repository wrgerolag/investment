# 模拟仓资金统一 2 万 · 重跑记录

- 日期：2026-11-26
- 口径：**所有仓只用 2 万可用资金**（A/B/C/S/E/I 各 2 万，F 已随 ETF-only 冻结）
- 结算日：2026-11-26

## 1. 配置改动

| 位置 | 项 | 旧值 | 新值 |
| --- | --- | --- | --- |
| `config.yaml` | `strategy.backtest_initial_cash` | 100,000 | 20,000 |
| `config.yaml` | `S-pool-stock.initial_cash` | 100,000 | 20,000 |
| `config.yaml` | `F-pool-fund.initial_cash` | 100,000 | 20,000（仍 disabled） |
| `config.yaml` | `advice_follow.initial_cash`（E） | 100,000 | 20,000 |
| `data/settings_overrides.json` | `budget.total_capital` | 100,000 | 20,000 |
| `data/settings_overrides.json` | `budget.etf_plan_equity` | 20,000 | 20,000 |
| `data/settings_overrides.json` | `strategy.backtest_initial_cash` | — | 20,000 |

## 2. 重跑前后对比

| 账户 | 旧本金 | 旧权益 | 旧收益 | 新本金 | 新权益 | 新收益 | 旧/新成交 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| A-trend-guard | 20,000 | 19,424.18 | −2.9% | 20,000 | 19,495.03 | −2.5% | 76 / 78 |
| B-inv-vol | 20,000 | 20,194.54 | +1.0% | 20,000 | 20,208.78 | +1.0% | 56 / 56 |
| C-dual-momentum | 20,000 | 21,079.98 | +5.4% | 20,000 | 21,488.45 | +7.4% | 357 / 357 |
| E-advice | 100,000 | 99,133.42 | −0.9% | 20,000 | 19,950.63 | −0.2% | 12 / 4 |
| F-pool-fund | 100,000 | 94,524.65 | −6.3% | — | — | — | 15 / 已删除 |
| I-etf-plan | 20,000 | 19,410.02 | −2.9% | 20,000 | 19,457.52 | −2.7% | 3 / 3 |
| S-pool-stock | 100,000 | 100,000.00 | 0.0% | 20,000 | 20,000.00 | 0.0% | 0 / 0 |

## 3. 怎么读这些变化

- **A/B/C 也变了**（C 5.4% → 7.4%）：本金没变，变的是价格口径与数据。旧曲线用 qfq 行/较早的数据，重跑用「不复权 + 阶梯因子」并补齐了退市股/指数。这是口径修正，不是策略改动。
- **E 从 12 笔降到 4 笔**：2 万本金下，很多推荐目标金额买不起 1 手，被撮合层拒绝。这是 2 万最真实的约束。
- **S 零成交不是买不起**：策略的 regime 闸门在下降趋势里不允许开仓，2 万与 10 万都会是 0 笔。
- **F 已删除**：场外基金池已随 ETF-only 下线，无法按 2 万重跑；旧账（10 万、−6.3%）已备份到 `data/backups/sim_before_2w_20261126.json`，配置保留 2 万且 `enabled: false`。

## 4. 复现命令

```bash
# 全量重跑（从各自起点）
python -m app.cli sim run --backtest --reset --end 2026-11-26

# 单账户重跑（2026-11-26 新增）
python -m app.cli sim run --backtest --reset --account S-pool-stock --start 2026-10-16
python -m app.cli sim run --backtest --reset --account E-advice --start 2020-01-02
python -m app.cli sim run --backtest --reset --account I-etf-plan --start 2026-10-16
```

> 单账户重跑时，池化账户必须显式给 `--start`；否则会按全局 `simulation.start_date`（2020-01-02）回填，S 的 4,983 只池会把一次重跑拖到数小时。
