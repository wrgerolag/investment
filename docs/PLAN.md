# 实施方案与交付说明 · ashare-fund-copilot

> 个人自用、本地运行的 A 股为主 / 基金为辅投资研究与组合管理程序
> 状态：**第一阶段（MVP）已完成并本机实测通过**，第二阶段骨架已落地
> 最后更新：2026-11-17（新增 §4.2 条件单跟单闭环）
> 注意：§2 文件树与 §3 表结构是 **MVP 期快照**，不代表当前规模。
> **当前真相源是 [CHARTER.md](CHARTER.md)**（目的 / 设计 / 功能 / 缺点总纲，随代码同步更新）；
> 本文只记录**实施过程与历史决策**，各专项评审文档是**历史证据**，不再是现状描述。

---

## 1. 实施计划

### 1.1 总体思路

把「每天收盘后该做的事」做成一条**幂等、可中断、可续跑**的流水线，
数据全部落在本机 PostgreSQL，程序停多久都能自己补齐：

```
                  ┌──────────────────────────────────────────┐
   启动 ─────────►│ 读 sync_state 水位                        │
                  │ 交易日历算缺口 (last_date, target]        │
                  │ 多源降级拉取 → 归一化 → ON CONFLICT 写入   │
                  └──────────────────┬───────────────────────┘
                                     │
   每交易日 15:30 ───────────────────┤
                                     ▼
                  ┌──────────────────────────────────────────┐
                  │ 五因子市场温度(0-100) → 进攻/均衡/防守     │
                  │ 双均线信号 + RSI 确认                     │
                  │ 组合再平衡建议（只建议，不下单）           │
                  │ 每日报告（Markdown + JSON 入库存档）      │
                  └──────────────────┬───────────────────────┘
                                     ▼
                        CLI（15 个业务命令） + 本地 Web 看板（9 页）
```

### 1.2 分层与依赖方向

```
config.py ─► db.py ─► models.py         （配置 → 连接/事务/迁移 → 表定义）
                 │
                 ├─► data/               （日历、多源、增量同步）
                 ├─► analysis/           （评分、信号、组合、基金、回测、日报）
                 ├─► scheduler/          （到点调用 analysis）
                 └─► web/ + cli.py       （只做展示与编排，不含业务规则）
```

硬性约束的落实位置：

| 约束 | 落实方式 |
| --- | --- |
| 只用 PostgreSQL | 连接串固定 `postgresql+psycopg`，无其他数据库依赖 |
| SQLAlchemy 2.0 **Core** | `models.py` 全是 `Table`；全项目无 `Session` / `declarative` / `relationship` |
| 驱动 psycopg3 | `postgresql+psycopg://`，建库时用 psycopg 原生连接 |
| 不用 Alembic | 迁移是 `migrations/*.sql` + `schema_version` 表，启动自动执行 |
| 统一数据库访问层 | 所有 SQL 都经 `app/db.py`（引擎/事务/迁移/upsert/查询/质检） |
| 金额不用浮点 | 建表 `NUMERIC(20,6)` / `NUMERIC(24,2)`；有集成测试断言列类型与精度 |
| 连接池 | `create_engine(pool_size=5, max_overflow=10, pool_pre_ping=True)` |
| 长任务独立连接 | `get_engine(for_long_task=True)` 走独立小池；`batch_size` 分批提交 |
| 幂等写入 | `upsert()` 封装 `ON CONFLICT DO UPDATE/NOTHING`，重复运行行数不变 |
| 不自动下单 | 全项目**没有任何**下单/券商接口；回测与建议都是纯计算 |
| 中文注释与文档 | 所有模块 docstring、CLI 帮助、README、模板文案均为中文 |

### 1.3 关键技术决策（及理由）

| 决策 | 理由 |
| --- | --- |
| **交易日历落库时写入区间内每一天**（开盘 True / 休市 False） | 否则无法区分「周末」与「数据没拉到」，缺口计算会出现歧义 |
| **水位 = "截至这天数据已确认完整"** | 缺口计算、失败重试、无数据跳过三者都靠这一个语义；太激进会丢数据，太保守会永远追不上 |
| **数据源缺尾分三档处理**：全缺→保守停、缺 1 天→推进并留说明、缺多天→保守停 | 区分「数据源出故障」与「当日披露延迟」这两种完全不同的情况 |
| **指数与 ETF 统一按不复权入库** | AKShare 的新浪兜底链路只有不复权数据；若按复权入库，同一标的会在两个主键下各存一份，口径随数据源漂移 |
| **复权口径由 `prices.load_bars()` 单点实现** | 2026-11-24 方案 A 后：库里只存不复权价，前复权在读取层用 `adj_factor_step` 阶梯因子现算；`adjust_for_asset()` 保留为请求口径。写读不共用规则会出「已同步但回测查不到」的静默失败（本项目真踩过） |
| **「无数据」不算失败** | 停牌/未上市/基金未更新是业务状态，必须推进水位，否则每次启动都反复拉同一段空区间 |
| **市场温度缺数据记中性 50 并写明原因** | 不让缺失数据把评分推向极端；警告会出现在页面与日报里 |
| **4433 筛选同时输出「池子多大、排第几」** | 个人候选池常常只有十几只，排名没有统计意义；给出虚假精确排名比不给更糟 |
| **资金因子用量价配合代理** | 两融/北向接口变动频繁、易失效；宁可明确标注「代理」，也不假装有真数据 |
| **Jinja2 显式 `encoding="utf-8"`** | Windows 中文系统下 Jinja2 默认按 GBK 读模板，导航栏会乱码 |
| **错误信息脱敏** | psycopg 的连接异常消息里带完整连接串（含口令），必须 `from None` 屏蔽并显式脱敏 |

---

## 2. 文件树

```text
ashare-fund-copilot/
├── app/
│   ├── __init__.py                  # 版本号
│   ├── main.py                      # 入口（CLI 转发 + ASGI app 工厂）
│   ├── config.py                    # 配置：YAML/.env/环境变量 + 连接串 + 复权规则
│   ├── db.py                        # SQLAlchemy Core：引擎/连接池/事务/迁移/upsert/查询/质检
│   ├── models.py                    # 11 张表的 Core Table 定义（无 ORM）
│   ├── schemas.py                   # pydantic 数据契约
│   ├── cli.py                       # Typer CLI（15 个业务命令 + doctor/status/quality）
│   ├── data/
│   │   ├── __init__.py
│   │   ├── calendar.py              # 交易日历：本地缓存 / 联网 / 离线文件 / 工作日兜底
│   │   ├── sync.py                  # 增量同步、启动补全、水位推进、同步简报
│   │   └── sources/
│   │       ├── __init__.py          # SOURCE_CLASSES 注册表
│   │       ├── base.py              # 统一接口 + 字段归一化 + SourceRegistry 降级
│   │       ├── akshare_source.py    # 主源：日历/基金净值/ETF/指数（含新浪兜底链路）
│   │       ├── efinance_source.py   # 备用：东财公开接口
│   │       └── baostock_source.py   # 备用：证券宝（含会话锁）
│   ├── analysis/
│   │   ├── __init__.py              # 对外接口 + 日报渲染 + 每日流水线
│   │   ├── prices.py                # 价格/净值加载 + 通用指标（夏普/回撤/波动）
│   │   ├── market_score.py          # 五因子市场温度 0-100
│   │   ├── signals.py               # 双均线 + RSI + 温度联动信号
│   │   ├── portfolio.py             # 持仓/盈亏/成交/目标权重/再平衡建议
│   │   ├── fund.py                  # 基金指标、4433 筛选、对比、仓位内部分配
│   │   └── backtest.py              # 双均线 / 定投 / 网格回测
│   ├── scheduler/
│   │   ├── __init__.py
│   │   └── jobs.py                  # APScheduler：启动补全 + 15:30/16:00/18:10 三档
│   ├── web/
│   │   ├── __init__.py
│   │   ├── app.py                   # FastAPI 工厂
│   │   ├── routes.py                # 9 个页面 + 6 个只读 JSON API
│   │   ├── filters.py               # Jinja2 过滤器（数字/百分比/涨跌色/信号徽章）
│   │   ├── templates/               # base/index/positions/market/signals/score/
│   │   │                            # funds/backtest/reports/settings
│   │   └── static/style.css
│   └── utils/
│       ├── __init__.py
│       ├── logger.py                # loguru 按天滚动（app + error 双通道）
│       └── retry.py                 # 限流器 / 指数退避重试 / 异常类型
├── migrations/
│   └── 001_init.sql                 # 建表 SQL（唯一权威，与 models.py 同步）
├── data/
│   └── trade_calendar.txt           # 离线交易日历缓存（8797 个交易日 + 占位）
├── scripts/
│   ├── make_config.py               # 从模板生成 config.yaml（UTF-8 安全）
│   ├── build_calendar_cache.py      # 重新生成离线日历
│   └── backfill_scores.py           # 回填历史市场温度（让趋势图有内容）
├── tests/
│   ├── conftest.py                  # 离线 fixture + 假数据源 + SQLite upsert 对照实现
│   ├── test_calendar.py             # 交易日计算
│   ├── test_sync.py                 # 增量补全 / 幂等 / 水位 / 失败隔离
│   ├── test_idempotent.py           # 幂等写入（SQL 形状 + 语义 + NUMERIC 精度）
│   ├── test_sources_fallback.py     # 多源降级 / 归一化 / 重试
│   ├── test_analysis.py             # 评分阈值 / 信号 / 回测指标 / 复权一致性
│   └── test_config_cli.py           # 连接串 / 配置校验 / CLI / 脱敏 / Web 渲染
├── docs/
│   ├── PLAN.md                      # 本文件
│   └── dashboard_overview.png       # 仪表盘实拍
├── config.example.yaml              # 配置模板（含逐项中文说明）
├── requirements.txt
├── pyproject.toml                   # 打包 + pytest/ruff 配置
├── .gitignore                       # 已忽略 config.yaml / .env / logs/
└── README.md                        # 安装、建库、配置、运行、补全机制、排查
```

---

## 3. 数据库设计说明

### 3.1 建库策略

```
init-db  →  psycopg 连维护库 postgres
         →  SELECT 1 FROM pg_database WHERE datname='ashare_fund'
         →  不存在则 CREATE DATABASE "ashare_fund" ENCODING 'UTF8' TEMPLATE template0
         →  CREATE DATABASE 必须在 autocommit 下执行（不能在事务里）
         →  库名做白名单校验（^[A-Za-z_][A-Za-z0-9_]*$）后再拼 SQL，防注入
```

用 `TEMPLATE template0` + 显式 `ENCODING 'UTF8'`，保证不受实例默认编码影响。

### 3.2 迁移机制

- 文件命名 `NNN_描述.sql`，按序号升序执行；
- `schema_version(version PK, applied_at)` 记录已应用版本；
- **每个迁移文件一个事务**，失败整体回滚并抛 `MigrationError`；
- 启动时自动执行未应用的迁移（`init-db` / 每个命令的 `_ensure_schema`）；
- `schema_version` 自身由 `001_init.sql` 创建（自举），首次运行的"表不存在"被正常处理；
- 语句切分器会忽略 `--` 注释与字符串字面量里的分号；
- 所有 DDL 都是 `IF NOT EXISTS`，可重复执行。

### 3.3 表结构（11 张）

| 表 | 用途 | 主键 / 唯一键 | 说明 |
| --- | --- | --- | --- |
| `instruments` | 标的基础信息 | PK `code` | asset_type: stock/etf/index |
| `trade_calendar` | 交易日历 | PK `trade_date` | **区间内每天一行**，is_open 区分开/休市 |
| `daily_bars` | 日线（股票/ETF/指数） | UNIQUE `(asset_type,code,trade_date,adjust)` | 036 起资产类型进主键；现有行以不复权为主，qfq 行只作回退归档 |
| `sync_state` | 逐标的同步水位 | UNIQUE `(code,data_type,adjust)` | **补全机制的核心** |
| `portfolio` | 当前持仓 | UNIQUE `(code,asset_type)` | 加权平均成本 |
| `trades` | 成交流水 | 自增 PK | 仅记录，不代下单 |
| `signals` | 每日信号 | UNIQUE `(trade_date,code,signal_type,strategy)` | 保证同日重复生成不重复 |
| `market_score` | 市场温度 | PK `trade_date` | 五因子分 + 仓位建议 |
| `daily_reports` | 每日报告 | PK `trade_date` | Markdown + 结构化 JSON |
| `schema_version` | 迁移版本 | PK `version` | 由迁移自举创建 |

**类型约定**：金额/净值 `NUMERIC(20,6)`｜量额 `NUMERIC(24,2)`｜比率 `NUMERIC(12,6)`｜
权重评分 `NUMERIC(8,4)`｜时间 `TIMESTAMP`（Asia/Shanghai 语义）｜
自增主键 `BIGINT GENERATED BY DEFAULT AS IDENTITY`。

### 3.4 幂等写入

`app/db.py` 的 `upsert()` 是唯一写入口：

```python
upsert(table, rows, conflict_cols, update_cols=None, *, conn=None,
       do_nothing=False, chunk_size=500) -> int
```

- `update_cols=None` 时自动取「表的所有列 − 冲突键 − 不可变列」，
  避免把主键/创建时间覆盖掉；
- `_prepare_rows()` 过滤掉表里不存在的字段（数据源字段漂移时不炸）；
- 行数按 `chunk_size` 分批，长任务不会一次塞进几十万参数；
- 返回值按 **`RETURNING <冲突键首列>` 的行数**计：`DO UPDATE` 下每行都算（新增或更新），
  `DO NOTHING` 下只算真正插入的行。**不能用 rowcount**——psycopg 对多行 VALUES 的
  `ON CONFLICT` 返回 `-1`、SQLite 返回 `0`，早先直接累加 rowcount 导致
  `save_action_plan` / `save_universe` 恒报「落库 0 条」而库里确实写进了行；
- 调用方需要**精确新增行数**（而不是受影响行数）时，仍用 `_count_keys()` 前后计数
  （`sync.py`、`news.py`、`news_event.py`、`fund_profile.py` 都是这么做的）。

### 3.5 事务与连接池

| 场景 | 做法 |
| --- | --- |
| 单标的写入 | `with engine.begin() as conn:` — 失败回滚，不影响其他标的 |
| 长任务 | `get_engine(for_long_task=True)` 独立小池（pool_size=1），避免占满主池导致看板查不动 |
| 分批提交 | 每 `batch_size`（默认 500）行一个事务 |
| 只读查询 | `fetch_all/fetch_one/fetch_scalar/read_df`，各自借还连接 |
| 连接健康 | `pool_pre_ping=True`，自动剔除被服务端断开的连接 |

### 3.6 数据质量检查（`afc quality`）

- **重复记录**：同 `(code, trade_date, adjust)` 出现多行；
- **异常价格**：close ≤ 0、high < low、high < open/close、low > open/close；
- **缺失交易日**：用 `trade_calendar` 计算相邻两条日线之间缺失的交易日数；
- **基金净值**：单位净值为空或 ≤ 0 的记录数；
- 输出 `是否健康` 汇总，并在 Web「设置」页展示明细与修复命令。

---

## 4. 分阶段交付顺序

| 阶段 | 范围 | 状态 |
| --- | --- | --- |
| **Phase 1 · MVP** | 配置加载+连接串、`db.py`（引擎/事务/迁移/upsert）、`001_init.sql` 与 `init-db`、交易日历、AKShare 拉取、增量同步与启动补全、CLI、日志与重试、单元测试、README | ✅ **已完成并实测** |
| **Phase 2 · 分析与信号** | 五因子市场温度、双均线+RSI 信号、组合收益与再平衡建议、成交流水 | ✅ 已完成并实测（较原计划提前） |
| **Phase 3 · 基金模块** | 净值更新、4433 筛选、夏普/回撤/波动、定投回测、网格回测、仓位联动 | ✅ 已完成并实测 |
| **Phase 4 · Web 仪表盘** | FastAPI + Jinja2 + Bootstrap + ECharts，9 个页面 + 只读 API | ✅ 已完成并实测 |
| **Phase 5 · 回测** | 双均线 / 定投 / 网格，含年化、回撤、夏普、胜率、买入持有对照 | ✅ 已完成并实测 |
| **Phase 6 · 定时任务** | APScheduler，启动补全 + 三档定时 + 非交易日跳过 + 失败重试 | ✅ 已完成并实测（`--once` 模式亦可用） |
| **Phase 7 · 后续可做** | 见下方「已知问题与后续」 | ⏳ 待办 |

### 4.1 本机实测记录（Phase 1~6）

环境：Windows / Python 3.12.10 / PostgreSQL 16.10（127.0.0.1:5432）


## 2026-11-23 增量：三条收敛路线

> 决策见 `docs/CHARTER.md` D11–D13 与 §8 R7–R9、§10。本节只写**怎么执行**。
> 执行细节见 `docs/design/` 三篇：[data-package-import.md](design/data-package-import.md)（037）、[etf-only-migration.md](design/etf-only-migration.md)（P0-P5 + 039）、[sim-experiment-lab.md](design/sim-experiment-lab.md)（038）。本节只留路线与阶段顺序。
> 仓库已于 2026-11-23 建 git（`git init -b main`，首个提交 `91bdff6`）：回滚 = `git revert` + `pg_dump` 表级备份。**先 036 身份 → 037 导入 → 再做 P4 重标**，因为 `universe` 里 2,785 行误标 ETF 要用数据包清单才能可靠重标。

### R7 ETF-only 迁移（P0→P5）

| 阶段 | 动作 | 关键位置 | 验收命令 |
| --- | --- | --- | --- |
| P0 冻结 | F-pool-fund 置 `paused`、`otc_slots: 0`、`watchlist.funds` 清空、基金定时任务开关默认关 | `config.yaml:385-410`、`:397`、`:53` | `afc sim status` 里 F 为 paused；定时任务步骤无 `universe_fund`/`peer_rank` |
| P1 拔入口 | 删 6 个 CLI 命令、`/api/funds*`、前端基金池页与选基模式、`sync_fund` 运维操作 | `cli.py:498-505/1858-1957/3313-3317/3376-3477`；`api_pages.py:643-659`；`api_evidence.py:1193-1247`；`api.py:1098-1108`；`App.tsx:45/55` | `grep -rn "fund-screen\|fund-test\|add-fund" app/cli.py` 为空；`GET /api/funds` 返回 404 |
| P2 停摄取 | `sync.py` 的 fund_nav 分支、4 个源的 `fetch_fund_nav`、`universe` 场外写入、automation steps | `sync.py:34/53/61/637-639`；`sources/base.py:332-677`；`universe.py:519-576/1234-1324`；`automation/__init__.py:643` | 跑一轮 `afc sync` 后 `SELECT count(*) FROM fund_nav` 不增 |
| P3 拆实现 | 先把 `fund_metrics`/`window_return` 迁出 `fund.py` 再删其余；`broker` 逐条件收窄成 `== "etf"`；`sim/pool` 与 `engine` 去场外分支 | `fund.py`(962 行)、`broker.py:123/168/317-320/407-426`（保留 `:96`）、`pool.py:32-61/424-439`、`engine.py:221/317/334-339/934-953` | `pytest tests/ -q` 全绿；同 code 同区间 ETF 回测 `total_return` 与改造前误差 <1e-6 |
| P4 处置数据 | `pg_dump -t fund_nav` 归档 → F 的 3 只场外按最后净值折现金 → 重标 universe 里 2,785 行误标 ETF | `config.yaml:397`、DB | `SELECT count(*) FROM universe WHERE asset_type='fund' AND code IN (SELECT DISTINCT code FROM daily_bars)` = 0 |
| P5 删表 | `039_drop_fund_tables.sql`：CSV 归档后 DROP 三表（无 `*_archive` 表） | `migrations/`（**001-035 永不修改**） | `afc migrate` + `afc doctor` 通过 |


**执行状态（2026-11-24 13:20）**：**P0-P5 全部完成。** P0/P1/P2（`c020484`）、P3 拆实现（指标上移 `81aaee5` + 其余代码路径删除）、P4 数据处置（`bac8ba3`）、P5 删表（迁移 `039_drop_fund_tables.sql` 已应用）。三张场外表已 DROP：`fund_nav` 94,095 行 / `fund_profile` 8 行 / `fund_peer_rank` 8 行，CSV 归档在 `data/backups/etf_only_p4_20261124-123423_fund_nav.csv` 与 `data/backups/etf_only_p5_fund_profile.csv` / `etf_only_p5_fund_peer_rank.csv`。回滚脚本 `migrations/rollback/039_down.sql` 只能重建空表。
与原计划的偏差见 [etf-only-migration.md](design/etf-only-migration.md) §14：

- 选基页不是删掉，而是改成「选 ETF」（`assetTypes: ["etf"]`）——`/api/pick` 的契约是选股页 `stock`、选基页 `fund,etf`，删掉会连 ETF 筛选一起消失。
- `fund-screen` / `fund-test` / `add-fund` 保留命令名，执行即红字提示并退出码 2（彻底删函数留给 P3）。
- `fund_*` 配置键与 `watchlist.funds` 键留到 P3：删键必须与 `AppSettings` 字段删除同一次提交。
- 账户 `default_universe` / `news_event_account` 里的场外代码换成同类 ETF（511010 国债 / 518880 黄金 / 513100 纳指）。

`pytest tests/ -q` 全绿；`web` 已删 `/funds` 路由与「基金池」导航，`npm run build` 通过。

**铁律**：P1 之前不碰任何表（入口没拔就删表，定时任务会立刻报错并写脏水位）；P4 必须早于 P5；`sim_trade` 判场外不能按 `code IN fund_nav`（会误命中 000411 这类重码股票），只能按 `sim_position.asset_type`。

### R8 模拟仓 → 策略试验场

1. **先修脏口径**（阻断污染）：去掉场外净值 T-1 豁免；缺价时不写 equity 或标 `price_source='stale'` 且当日不推进；净值补齐后可重算 `sim_equity`。
2. **实验臂**：新表 `sim_experiment` / `sim_experiment_arm` / `sim_arm_metrics`（038）；**臂 = 账户**——每个臂在 `sim_account` 建一行（`kind='experiment'`），复用现有 `broker`/`engine`，不建第二套撮合引擎（设计稿最初写 `restore=False` 的独立引擎，已改为复用账户，理由是不产生第二份撮合逻辑）。
3. **统一评估**：`compare_accounts` 加基准列、同期对齐、超额与 IR，DSR 走 `app/analysis/admission.py`。
4. **多臂同轴**：一次装载行情、外层按交易日、内层按臂；预算触发即 `failed` 且不再补跑。
5. **登记与回放**：每臂跑完追加一条 `param_trial` 到 `data/trials.jsonl`；结论只在 `paper_tracking` 前向记录上晋级。

> **执行状态（2026-11-24）**：R8 五步全部落地。038 三张表已应用；`afc sim-lab` 五命令可用；每臂 `done` 即登记 `data/trials.jsonl`（`kind=sim_experiment`，`ff01549`）；REST 五端点与 Sim.tsx「策略实验 · 预注册」卡片已补齐（运行走后台单例线程 + 轮询，评估同步）。验收测试：`tests/test_sim_lab.py`、`tests/test_api_lab.py`。

### R9 回测边界

- `afc backtest` 拒绝落在 `2025-01-01~2026-10-15`（holdout，已被 `data/validation.json` 吃掉）的调参用途；允许 2020-01-02~2024-12-31。
- 输出头部打印区间与「本次不构成样本外证据」提示；每次运行登记 trials。

| 验收项 | 结果 |
| --- | --- |
| 自动建库建表 | ✅ `init-db` 新建 `ashare_fund`，11 张表，`schema_version=001_init` |
| 首次拉取 | ✅ 8 个标的（2 股票 / 2 ETF / 2 基金 / 2 指数） |
| **全量历史** | ✅ `backfill` 从 `start_date=2018-01-01` 拉齐：每个标的 **2129 个交易日**、零缺口 |
| **重复运行不重复** | ✅ 再跑 `sync`：缺失 0 日、**写入 0 行**、8 标的全部「已是最新」、0.0s |
| 交易日计算 | ✅ 国庆区间只识别出 10-08 为交易日；日历覆盖 2018-01-01 起共 2445 个开市日 |
| 多源降级 | ✅ 东财 `push2his` 在本机被重置，自动降级到 baostock / 新浪成功取数（日志有完整尝试链） |
| 数据质量 | ✅ 重复 0、异常价格 0、缺失交易日 0 → 结论「数据健康」 |
| 市场温度 | ✅ 41.5 / 100 → 均衡；250 天历史曲线；五因子拆解与数据提示都如实展示 |
| 调仓建议 | ✅ 权益 84.8% vs 目标 50% → 触发再平衡（偏离 34.8%），给出买卖清单与风险提示 |
| 日报 | ✅ Markdown 入库，含温度、建议、持仓、信号、基金、备注 |
| 回测 | ✅ 双均线（000001）、网格（510300）、定投（110022）均可跑通 |
| 基金筛选 | ✅ 4433 输出「池子只有 2 只，结论不可当真」的诚实说明 |
| Web 看板 | ✅ 9 个页面全部 200，中文正常，图表渲染正常 |
| 无下单接口 | ✅ 全项目无券商/下单 API（grep 验证，命中项全是 `ORDER BY` 与"不会下单"注释） |
| schema 一致性 | ✅ `check_schema.py`：11 张表的列与 `models.py` 完全一致 |
| 单元测试 | ✅ 203 个用例通过（含 7 个真实 PostgreSQL 集成测试） |

### 4.2 条件单跟单闭环（2026-11-17 交付）

用户诉求：**不投真钱也要试出策略可用不可用、哪里不足**。
做法是把系统自己给出的条件单推荐（`trade_plan`）拿去纸面跟单：

```
T-1 日收盘后生成推荐 ──► 逐日冻结成 sim_advice_order（参数快照，此后不可变）
                          │
T 日开机补跑 / 16:15 定时 ─┤  sync 完成 → 模拟仓推进
                          ▼
              E 账户按冻结条件单自动撮合：触发/限价/T+1/整手/涨跌停/现金
                          ▼
              台账 + 诊断（触发率、拒单分类、已平仓胜率、费用拖累、策略短板）
```

| 项 | 落实 |
| --- | --- |
| 新账户 | **E · 条件单跟单**（`simulation.advice_follow`，默认开启，初始 10 万）；A/B/C/D 行为与历史结果逐位不变 |
| 新表 | `sim_advice_order`（迁移 `021`，含 `rollback/021_down.sql`）；账户/持仓/成交/权益仍用既有 `sim_*` 表，因此模拟仓页、台账、绩效对比、收益率双口径自动适用 |
| 无前视 | 执行日严格晚于计划日（`plan_date < T`），当天生成的推荐当天绝不成交 |
| 采纳口径 | **不按 `trade_plan.status` 过滤**（它会被兑现追踪改成 `expired`/`done`，按它过滤会在离线几天后静默漏掉历史推荐）；只读 `trade_plan`，绝不回写 |
| 自动触发点 | 复用既有三处：开机补跑、每交易日 16:15、手动完整流水线。**不新增调度、不改 cron** |
| 消费入口 | `GET /api/sim/advice`、`afc sim advice`、模拟仓页「条件单跟单」卡片 |
| 诚实边界 | 过期未触发**不算亏损**、不进胜率分母；拒单是「执行不了」不是「没执行」；短板分**结构性事实**（小样本也成立）与**统计结论**（需已平仓 ≥ 30 条） |
| 实测结论 | 7 条 `2026-10-16` 推荐 → 3 成交 4 过期；毛盈亏 **+10.54 元**、费用 **189.56 元**、净 **−179.03 元**；4 条结构性短板、0 条统计结论 |
| 验证 | 全量 pytest 退出码 0（1600 项 / 69 文件，其中 `test_sim_advice.py` 83 项）、ruff 全通过、`tsc + vite build` 通过、schema 29 表一致、页面契约 44 项 0 失败、API 巡检 53 接口 0 失败、浏览器实测启用/停用两态控制台无告警 |

设计与完整证据：`docs/sim-advice-follow-design-2026-11-17.md`；
口径并入 `docs/TRADING_STANDARDS.md §10`。

---

## 5. 已知问题与后续计划

### 5.1 已知限制（不是 bug，是取舍）

1. **情绪因子样本依赖自选池规模**：只有 2 只股票时样本不足，情绪因子记中性 50 并给出提示。
   把自选股扩到几十只后该项才有意义。
2. **两融/北向资金未接入**：资金因子用量价配合代理，页面与日报都标注了这一点。
3. **估值因子用点位分位代理 PE/PB**：长周期上相关，但不是真实估值分位。
4. **回测按当日收盘价成交**：没有盘中滑点与停牌建模，用于策略比较而非收益承诺。
5. **AKShare 的东方财富链路在部分网络不可达**：不影响使用（baostock + 新浪链路顶上），
   但会让日志里出现重试告警。
6. **`503` 类接口可能随上游变动**：数据源适配层做了字段归一化与多链路，但无法保证上游永不改版。

### 5.2 后续可做（按价值排序）

| 优先级 | 事项 | 说明 |
| --- | --- | --- |
| 高 | 接入真实两融余额与北向资金 | 补全资金因子，替换代理指标 |
| 高 | 接入指数 PE/PB 历史分位 | 替换点位分位代理，估值因子更准 |
| 中 | 组合层面的风险平价 / 全天候权重 | 目前类内是等权 + 用户显式权重 |
| 中 | 每日净值曲线与收益归因 | 需要引入 `portfolio_snapshot` 表记录每日市值 |
| 中 | 打新、分红、送转的持仓调整 | 目前需手工改 `portfolio` |
| 低 | 定时任务守护（Windows 服务 / 计划任务模板） | 已有 `scheduler --once` 可对接 |
| 低 | 导出 Excel / PDF 年报 | 目前日报是 Markdown |

### 5.3 使用提醒

- 默认 `start_date: 2018-01-01`，首次 `sync` 会拉 8 年数据，耗时几分钟属正常
  （本次实测用 `2024-01-01` 起，23 秒完成）。
- 数据库口令建议放 `.env`（`AFC_DATABASE__PASSWORD=...`），不要写进 `config.yaml`。
- `localhost` 在部分机器上解析到 IPv6 `::1`，若服务只监听 IPv4 会连不上，改用 `127.0.0.1`。
- Windows PowerShell 5.1 改含中文的配置文件会因 ANSI 代码页把 UTF-8 弄乱码，
  请用 `python scripts/make_config.py` 或显式 UTF-8 的编辑器。
