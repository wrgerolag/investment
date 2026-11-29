# ETF 行情数据包（ETF-only，2026-11-28）

**为什么放在仓库里而不是只走 Release**：42 MB 比完整包的 531 MB 小一个数量级，
`git pull` 就到位，不消耗 GitHub API 的匿名配额（60 次/小时），也不受企业代理对
`objects.githubusercontent.com` 的拦截影响。

> 仓库已于 2026-11-28 转为公开，Release 的资产直链现在也可以匿名下载
> （`data-2026.11.28`，531 MB，含股票日线）。两条通道都能用，按需选择。

## 内容

| 文件 | 行数 | 说明 |
| --- | ---: | --- |
| `etf_daily/etf.csv.gz` | 1,738,774 | ETF 不复权日线，2005-02 起，**截至 2026-11-27** |
| `index_daily/index.csv.gz` | 34,261 | 指数日线（6 只） |
| `factors/adj_step_etf.csv.gz` | 1,073 | ETF 阶梯复权因子（稀疏事件） |
| `calendar.csv.gz` | 10,227 | 交易日历，2000-01-01~2027-12-31 |
| `instruments.csv.gz` | 7,552 | 标的表（含 list_date / delist_date，回测池依赖它） |

合计 42.1 MB，单文件最大 40.8 MB（低于 GitHub 100MB 上限）。

> **2026-11-28 16:37 重导**：11-27 当天补全后共 **1,717 只** ETF 有行情（补数前只有 1,233 只）。
> 本包已包含补齐结果；股票侧的 5 只 *ST 当日停牌，按「停牌日无行」不落库。

**没有股票日线**：项目已 ETF-only（ADR D11），个股袖套 `enable_stock=False` 关闭。
需要跑 `stock_momentum` 才要股票包，那要另走完整包（Release 或网盘）。

清单的 `coverage` 保留了源库统计。该目录实际包含的文件与行数以清单的 `files` 为准。

## 口径（与项目读层一致，不要自行改动）

- 价格是**不复权原始价**，不能直接算收益。
- 前复权 = `close × factor / factor_latest`，因子取 `adj_step_etf` 的阶梯值。
- 没有阶梯的代码 = 无除权事件，因子恒为 1.0。
- **首条阶梯之前取首条因子值**，不要回落 1.0（否则出现假跳变）。
- 停牌日**没有行**；估值为缺价时必须显式标 `incomplete`，不能用成本价兜底。

## 导入

```bash
python -m app.cli migrate
python scripts/load_data_package.py --from packages/etf-20261128 --verify
python -m app.cli data-health
```

导入是幂等的（`daily_bars` 四列唯一键 `asset_type, code, trade_date, adjust`），
重复跑新增 0 行。`--verify` 会先核对 manifest 里的 md5 与字节数。

## 已知缺口（这个包补不了）

- 退市股只有 2025 年那批；2019 及更早退市的代码不在内 → 长样本回测有幸存者偏差。
- 无指数成分表、无行业 PIT → 行业中性化与标准 Brinson 归因做不了。
- 无停牌、无 ST、无涨跌停标志 → 撮合只能近似。
- ETF 最早 2005-02，再早的区间 ETF 池为空。

## 更大的包

完整包（含股票 1,766 万行）在 Release `data-2026.11.28`，531 MB，但**私有仓库需要带 token**
才能下载。需要的话要么把仓库转公开，要么走网盘。
