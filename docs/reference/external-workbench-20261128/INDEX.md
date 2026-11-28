# 外部工作区文档归档（2026-11-28）

这五份文档来自**另一个 Linux 云工作区**的同一项目副本，不是本仓库生成物。
归档目的是保留「目标形态」与「数据核查结论」，**不是**本仓库的功能说明。

## 为什么单独放一份、不覆盖根目录 README

`readme-external.md` 是同一项目的更新版手册（140KB vs 本仓库 124KB），但它引用了
**本仓库尚不存在的命令**：

| 命令 / 参数 | 本仓库状态 |
| --- | --- |
| `python -m scripts.account_backup backup-and-verify` | 不存在 |
| `python -m scripts.check_market_sources --day ...` | 不存在 |
| `afc bt run --etf-plan-defaults` | 不存在 |

直接覆盖会把根 README 变成「写了但跑不通」的手册，比不更新更糟。等这些能力在
本仓库落地后，再合并进根 README。

## 文件清单

| 文件 | 原名 | 内容 |
| --- | --- | --- |
| `readme-external.md` | README.md | 该工作区的操作手册（含真实账本、备份恢复、上线验证章节） |
| `real-use-guide.md` | 实盘使用说明.md | 真实账户日常流程：交割单 → 日终对账 → 净值；四项上线验收 |
| `data-audit-log.md` | 历史库核查记录 .md | 历史数据核查记录（退市股、ETF 份额折算、异常涨跌等 6 类问题） |
| `etf-migration-log.md` | ETF迁移记录.md | 场外基金下线（ETF-only）的迁移过程与数据处置 |
| `frontend-design.md` | 前端设计说明.md | 工作台前端重设计的页面布局与信息架构 |

## 与本仓库的关系

- **已经对齐**：真实账本的 CSV 契约（`event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id`）、
  日终对账「份额一致 + 现金差 <0.01」的通过条件、TWR 外部现金流期初计入、
  XIRR 用实际现金流日期——本仓库 `app/ledger/` 按同一口径实现（迁移 042）。
- **尚未对齐**：前端「真实账本」页、计划与实际成交的偏差汇总、备份恢复脚本、
  行情源探测脚本。这些在该工作区已实现，本仓库还没有。

## ⚠️ 合并提醒

该工作区也占用了**迁移 042**。本仓库的 042 是 `042_real_ledger.sql`；
合并两个分支前必须先确认对方的 042 文件名与内容，冲突时本侧改号 043
（并同步 `schema_version`），否则迁移会互相覆盖。
