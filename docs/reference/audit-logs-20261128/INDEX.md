# 数据核查与迁移记录归档（2026-11-28）

这两份是**实施记录**，不是设计稿，所以单独归档。它们的上级文档分别是
`docs/design/full-market-backtest.md`（数据核查口径）与
`docs/design/etf-only-migration.md`（ETF-only 迁移设计）。

| 文件 | 内容 | 为什么留 |
| --- | --- | --- |
| `data-audit-log.md` | 历史库核查：退市股、ETF 份额折算、异常涨跌等 6 类问题的逐条记录 | 设计文档只写「要查什么」，这里写着「查到了什么、怎么处理的」 |
| `etf-migration-log.md` | 场外基金下线的实际迁移过程与数据处置 | 同上，含 `fund_nav/fund_profile/fund_peer_rank` 三表的删除依据 |

## 曾经放在这个目录、已被官方文档取代的三份

2026-11-28 首次归档时，另一个工作区的五份文档被放在 `external-workbench-20261128/`，
并注明了「本仓库尚未实现」。2026-11-29 合并 `7559770` 后，其中三份已被官方文档取代，
副本已删除：

| 原归档文件 | 现在看这里 |
| --- | --- |
| `readme-external.md`（140KB 手册） | 根 `README.md`（已同步更新） |
| `real-use-guide.md`（36 行） | `docs/real-use.md`（127 行，更完整） |
| `frontend-design.md`（15 行） | `docs/design/workbench.md` |

当初判断「这些文档引用的命令本仓库没有」，现在都已落地：
`scripts/account_backup.py`、`scripts/check_market_sources.py`、`afc bt run --etf-plan-defaults`。
