# 任务清单：数据源按资产类型排序 + 基金/ETF 快照补齐

对应规格：`docs/specs/source-priority/spec.md`
状态：待批准

## [x] T1. 配置层：新增按资产优先级

- 文件：`app/config.py`
- 内容：
  - 新增 `DEFAULT_PRIORITY_BY_ASSET`（stock/etf/index/fund 四组，东财系置底）；
  - `DataSourceSettings.priority_by_asset` 字段 + 归一化校验；
  - 保持 `priority` 与 `AFC_DATA_SOURCES__PRIORITY` 兼容。
- 验收：
  - `AppSettings()` 默认即带四组顺序；
  - 环境变量 JSON 可覆盖；
  - `python -m pytest tests/test_config_cli.py -q` 通过。

## [x] T2. 注册表层：按资产排序

- 文件：`app/data/sources/base.py`
- 内容：
  - `SourceRegistry.__init__` 接收 `priority_by_asset`；
  - 新增 `_ordered(asset_type)`；
  - `available()` 先排序再过滤，熔断逻辑不变；
  - `_try_each` 的熔断留痕循环按 `_ordered()` 顺序；
  - `build_registry()` 透传参数。
- 验收：
  - 同一组源在 `stock` / `etf` / `index` / `fund` 下顺序不同；
  - 未知资产回落全局 `priority`；
  - 全部熔断时仍能返回可尝试源。

## [x] T3. akshare 内部链路：非东财优先

- 文件：`app/data/sources/akshare_source.py`
- 内容：
  - 股票：新浪 → 东财；
  - ETF：`none` 时新浪 → 东财；`qfq/hfq` 只东财，失败仍拒绝冒充；
  - 指数：新浪 → 腾讯 → 东财；
  - `DailyBar.source` 记录 `akshare:sina` / `akshare:tx` / `akshare:em`；
  - `name="akshare"` 与 `fund_nav.source="akshare"` 不变。
- 验收：
  - 新浪成功时东财零调用；
  - 空响应仍记为失败而非无数据；
  - ETF qfq 失败时不调用新浪。

## [x] T4. 雪球指数口径

- 文件：`app/data/sources/xueqiu_source.py`
- 内容：
  - 指数不做 `adjust != qfq` 拒绝；
  - 指数 bar 一律 `adjust="none"`；
  - 股票/ETF 仍只提供 qfq。
- 验收：
  - 指数返回值 `adjust="none"`；
  - 股票 `adjust="none"` 仍抛 `NotImplementedError`（由注册表跳过）。

## [x] T5. 基金快照本地兜底

- 文件：`app/data/universe.py`、`app/web/refresh_all_job.py`
- 内容：
  - 新增 `sync_fund_universe_from_nav(settings, min_points=5)`；
  - 只更新已存在的 fund 行，保留名称/分类；
  - `_step_universe_fund` 在排行榜重建后调用它，并把结果写进步骤消息。
- 验收：
  - 本地净值足够的基金 `returns_as_of` 前进到 11-20；
  - 净值不足的基金被跳过并计数，不写入假收益；
  - 全 FIFO 幂等：重复执行结果一致。

## [x] T6. 调用点接线

- 文件：`app/data/sync.py`、`app/cli.py`
- 内容：`build_registry(..., priority_by_asset=settings.data_sources.priority_by_asset)`。
- 验收：启动日志打印的源顺序与配置一致。

## [x] T7. 配置文档

- 文件：`config.yaml`
- 内容：新增 `priority_by_asset`，更新注释中的链路与代价说明。
- 验收：`AppSettings` 能从 `config.yaml` 正确读取四组顺序。

## [x] T8. 测试

- 新增：`tests/test_source_priority.py`（见规格 7.1 的 10 条）。
- 更新：受旧链路顺序 / `source="akshare"` 断言影响的既有测试。
- 验收：
  - `python -m pytest tests/test_source_priority.py -q` 全绿；
  - `python -m pytest -q` 通过数不低于 1,936、跳过 8，无新增失败。

## [x] T9. 基线快照（只读）

- 确认无同步/计划/补深任务在跑；必要时停调度器。
- 记录：
  - `universe` 各 `asset_type` 的 `count(*)` / `count(ret_1y)` / `max(returns_as_of)`；
  - `daily_bars` 各 `asset_type,adjust` 的 `max(trade_date)` / 行数 / `source` 分布；
  - `fund_nav` 行数与 `max(nav_date)`。
- 验收：基线数据落盘到 `logs/source-priority-baseline.json`（临时产物，报告后保留）。

## [x] T10. 网络探测（只读）

- 按规格 7.2 的样本逐源探测，记录成功源、失败原因、耗时。
- 必测：新浪股票/ETF/指数、腾讯指数、雪球股票/ETF/指数、东财排行/日线、baostock 登录。
- 验收：每类资产至少有一个非东财源成功，或明确记录「无」及原因。

## [x] T11. 补齐数据

- 执行：
  1. `backfill_etf_returns(settings, only_missing=False)`；
  2. `build_universe(settings, include_stocks=False)`；
  3. `sync_fund_universe_from_nav(settings)`。
- 验收：
  - ETF `max(returns_as_of)=2026-11-20`；
  - fund `max(returns_as_of)=2026-11-20`（若仍有落后，列出代码与原因）；
  - 覆盖率（`ret_1y` 非空占比）前后对比有数字。

## [x] T12. 新鲜度与口径复查

- 运行 `check_freshness(settings)`，确认「基金池未就绪」消失。
- 口径对比：
  - ETF：至少 20 只，库内 qfq vs 新浪不复权，列出比值/最大偏离/除息日；
  - 股票：至少 20 只，雪球 qfq vs 东财 qfq，列出重叠区间最大相对偏差。
- 验收：报告中明确回答「不复权能否算区间收益」「换源是否影响已有 qfq 序列」。

## [x] T13. 产出报告

- 内容：
  - 调整前后每种资产的源优先级表；
  - 实际命中源与占比（样本探测 + 历史 source 分布）；
  - 基金/ETF 最新快照日期与覆盖率；
  - 换源口径差异；
  - 无可靠源/绕不开东财的资产类型（预期：场外基金）。
- 验收：所有数字可追溯到 T9/T10/T11/T12 的输出。
