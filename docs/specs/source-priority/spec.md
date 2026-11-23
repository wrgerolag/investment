# 规格：按资产类型调整数据源优先级并补齐基金/ETF 收益快照

日期：2026-11-22
状态：**待批准**（批准前不改代码、不改数据）
范围：`app/data/sources/*`、`app/config.py`、`config.yaml`、`app/data/sync.py`、`app/cli.py`、`app/data/universe.py`、`app/web/refresh_all_job.py`、`tests/*`

## 1. 问题

- 四个源名义上互相备份，实际大部分请求都压在东方财富：
  - `akshare` 的股票/ETF/指数/场外基金主链路全部先走东财；
  - `efinance` 本身就是东财公开接口的另一套封装；
  - `baostock` 账号被拉黑（`10001011`）；
  - `xueqiu` 只在前两者都失败后才会被请求。
- 结果：东财 `push2his.eastmoney.com` 一限流/断连（`RemoteDisconnected`），整条链路一起卡住。
- 基金/ETF 收益快照停在 `2026-11-18`，计划流水线因此报「基金池未就绪」。
  （股票快照已到 `2026-11-20`；ETF 行情已到 `2026-11-20`。）

## 2. 目标

1. 东财系（`akshare` 内的东财接口、`efinance`）在**每种资产类型**里都降到最后一档，仅作兜底。
2. 按资产类型分别排序，而不是一套顺序硬套全局。
3. `baostock` 保留在链路中；当前黑名单只由熔断器临时跳过，冷却后半开重试，**不写死排除**。
4. 保留既有正确行为：
   - 不复权数据不冒充前复权；
   - 空响应不当作「无记录」；
   - 逐只按基准日校验后再写入（ETF 历史已有保护不得放宽）。
5. 用新顺序补齐基金/ETF 收益快照，使 `returns_as_of` 落后归零。
6. 报告：调整前后优先级、实际命中源与占比、补后日期与覆盖率、换源口径差异、是否存在无可靠源的资产类型。

非目标：
- 不重写筛选/收益算法；
- 不新增数据库迁移；
- 不删除 `efinance` / `baostock`；
- 不改 `fund_profile` 对「数据源事实」的信任判定。

## 3. 决策：按资产类型的源顺序

全局 `data_sources.priority` 保留为「未知资产类型的默认顺序」；新增
`data_sources.priority_by_asset` 覆盖股票/ETF/指数/场外基金四类。
`akshare` 仍是**一个注册表源**（`name="akshare"` 保持不变，避免污染
`daily_bars.source` 契约与 `fund_profile` 信任判定），但它内部的链路顺序同步调整。

| 资产 | 调整后顺序 | 实际可用链路 | 代价 / 边界 |
|---|---|---|---|
| 股票 stock | `baostock → xueqiu → akshare → efinance` | baostock（独立源，qfq/hfq/none；当前黑名单，熔断冷却后自动重试）→ 雪球 `type=before`（**仅 qfq**）→ akshare：新浪 `stock_zh_a_daily`（qfq/hfq/none）失败后东财 `stock_zh_a_hist`（手→股）→ efinance（东财） | 雪球只有前复权，请求 none/hfq 时自动跳过；新浪对北交所可能无数据，最终仍可能落到东财；东财处于「baostock + 雪球 + 新浪」之后 |
| ETF | `xueqiu → baostock → akshare → efinance` | 雪球 qfq（与库内 qfq 逐日一致）→ baostock（qfq/none）→ akshare：`none` 时新浪 `fund_etf_hist_sina`，`qfq/hfq` 时东财 `fund_etf_hist_em` → efinance（仅 none，且接口实际返回净值帧，会显式拒绝） | **新浪 ETF 只有不复权**；请求 qfq/hfq 时新浪链路明确拒绝，不冒充；efinance 不支持 ETF 复权 |
| 指数 index | `baostock → xueqiu → akshare → efinance` | baostock（指数强制 none）→ 雪球（指数数值等同原始指数，标签统一为 none）→ akshare：新浪 `stock_zh_index_daily` → 腾讯 `stock_zh_index_daily_tx` → 东财 `index_zh_a_hist` → efinance（**不支持指数**，实测同码会取错标的，注册表跳过） | 新浪/腾讯返回全历史、本地裁剪、均不复权；带 `sh/sz/bj` 前缀的指数跳过东财区间接口；雪球仅覆盖 000/950/399 段，其余自动跳过 |
| 场外基金 fund | `akshare` | 仅 akshare 东财 `fund_open_fund_info_em`（单位净值 + 累计净值） | **无论怎么排都绕不开东财**。baostock / efinance / 雪球均无场外基金净值接口；这是本资产类型唯一可靠源 |

东财位置说明：
- 股票/指数：`akshare` 内已是「新浪/腾讯 → 东财」，且 `akshare` 排在 baostock、雪球之后；
- ETF：`akshare` 排在雪球、baostock 之后，qfq 时才走东财；
- 场外基金：东财是唯一可用源，报告中明确标注。

## 4. 实现改动（精确到文件与函数）

### 4.1 `app/config.py`

- 新增模块级常量：

```python
DEFAULT_PRIORITY_BY_ASSET: dict[str, list[str]] = {
    "stock": ["baostock", "xueqiu", "akshare", "efinance"],
    "etf":   ["xueqiu", "baostock", "akshare", "efinance"],
    "index": ["baostock", "xueqiu", "akshare", "efinance"],
    "fund":  ["akshare"],
}
```

- `DataSourceSettings` 新增字段：

```python
priority_by_asset: dict[str, list[str]] = Field(
    default_factory=lambda: {k: list(v) for k, v in DEFAULT_PRIORITY_BY_ASSET.items()}
)
```

- 新增 `@field_validator("priority_by_asset", mode="before")`：
  - `None` → 默认值；
  - key/value 统一转小写、去空白；
  - 空列表回落默认值；
  - 不认识的 key 保留（注册表按名排序时自然忽略），不抛异常。

- 环境变量 `AFC_DATA_SOURCES__PRIORITY_BY_ASSET`（JSON）继续可用。

### 4.2 `app/data/sources/base.py`

- `SourceRegistry.__init__(self, sources=None, *, priority_by_asset=None)`，保存
  `self._priority_by_asset: dict[str, list[str]]`。
- 新增私有方法：

```python
def _ordered(self, asset_type: str | None) -> list[BaseSource]:
    order = (self._priority_by_asset or {}).get(asset_type or "") or []
    rank = {name: i for i, name in enumerate(order)}
    base = {id(src): i for i, src in enumerate(self._sources)}
    return sorted(
        self._sources,
        key=lambda s: (rank.get(s.name, len(order)), base[id(s)]),
    )
```

- 重写 `available(*, asset_type=None)`：
  1. 先按 `_ordered(asset_type)` 排序，再按 `supports(asset_type)` 过滤；
  2. 熔断/依赖检查逻辑不变；
  3. 「全部熔断」的兜底分支返回**已排序且支持该资产**的列表（与旧行为等价，只多排序）。
- `_try_each` 中「熔断跳过留痕」循环改用 `self._ordered(asset_type)`，保证记录顺序与实际尝试一致。
- `build_registry(priority=None, *, priority_by_asset=None, adjust="qfq", timeout=15)`：
  - 把 `priority_by_asset` 传给 `SourceRegistry(...)`；
  - 其余注册/未知源告警逻辑不变。

### 4.3 `app/data/sources/akshare_source.py`

- 模块常量（写入 `DailyBar.source`，便于统计真实后端；`String(16)` 足够）：

```python
SRC_SINA = "akshare:sina"
SRC_TX = "akshare:tx"
SRC_EM = "akshare:em"
```

- `label = "AKShare（新浪/腾讯 → 东财）"`，`name` 保持 `"akshare"`。
- `_fetch_stock_bars`：**新浪在前，东财在后**。
  - 新浪 `stock_zh_a_daily` → `frame_to_bars(..., source=SRC_SINA)`；
  - 东财 `stock_zh_a_hist` → `lots_to_shares(...)` → `source=SRC_EM`；
  - `transport` / 空响应语义原样保留。
- `_fetch_etf_bars`：
  - `adjust == "none"`：**先新浪** `fund_etf_hist_sina`（`source=SRC_SINA`），失败再东财；
  - `adjust != "none"`：只走东财（`source=SRC_EM`）；东财失败时仍抛
    「新浪只提供不复权，不能冒充」的 `SourceError`，**不请求新浪**。
- `_fetch_index_bars`：顺序改为
  新浪 `stock_zh_index_daily` → 腾讯 `stock_zh_index_daily_tx` → 东财 `index_zh_a_hist`；
  - 新浪/腾讯 `source=SRC_SINA` / `SRC_TX`；
  - 东财 `lots_to_shares(...)` → `source=SRC_EM`；
  - 带前缀指数继续跳过东财（原逻辑保留）。
- `fetch_fund_nav`：不动，`source` 仍为 `"akshare"`（`fund_profile` 依赖该值判定数据源事实）。
- 所有 `frame_to_bars` 的 `adjust` 参数保持原值，不得把不复权标签改成请求口径。

### 4.4 `app/data/sources/xueqiu_source.py`

- `_bar_symbol`：个股改用沪深代码段映射（6/5/900 → SH，0/3 → SZ，
  北交所 4/8/920 → 不支持）。原实现复用 ETF 的 `exchange_of`，对
  000001/600000 这类个股永远返回 None，导致雪球个股链路被静默跳过。
- `fetch_daily_bars`：
  - `asset_type == "index"` 时不做 `adjust != "qfq"` 的拒绝；指数一律以
    `adjust="none"` 写入（数值等同原始指数，避免与 akshare/baostock 的 none 序列
    在 `daily_bars` 唯一键 `(code, trade_date, adjust)` 下产生重复行）。
  - 股票/ETF 维持「只提供 qfq」的保护。

### 4.5 `baostock` 保留策略

- 不改 `BaostockSource`，不写死跳过。
- 依赖现有熔断器：连续失败 3 次 → 冷却 300 秒 → 半开重试；成功即清零。
- 新增回归测试证明：黑名单期间会被临时跳过，冷却后仍在候选列表里。

### 4.6 本地资金/净值收益回填（基金快照兜底）

在 `app/data/universe.py` 新增：

```python
def sync_fund_universe_from_nav(settings, *, min_points: int = 5) -> int:
    """用本地 fund_nav 计算场外基金区间收益并写回 universe（不联网）。"""
```

行为：
- 读 `fund_nav` 的 `code, nav_date, unit_nav`（有 `fund_nav` 表才执行，否则返回 0）；
- 按 code 分组，`nav_date/unit_nav` 重命名为 `trade_date/close` 后复用
  `compute_interval_returns`；
- 只更新 `universe` 中已存在的 `asset_type='fund'` 行，保留原有
  `name/category/fund_type/is_index_fund`（先查现有行，再合并收益字段）；
- 写入 `remaining` 收益字段 + `returns_as_of=该基金最新净值日` + `source='fund_nav_local'`；
- 净值点少于 `min_points` 的代码跳过并计数，不猜、不补。

`refresh_all_job._step_universe_fund` 在 `build_universe(...)` 与
`backfill_etf_returns(...)` 之后调用 `sync_fund_universe_from_nav(settings)`，
返回值拼进步骤消息。

触发规则（决定论）：
1. 先跑 `build_universe`（东财排行，若可用则 `returns_as_of` 直接前进）；
2. 无论排行是否成功，都跑本地净值回填；
3. 若最终 `max(universe.returns_as_of) < expected_trade_date - fund 允许滞后`，
   报告为「未补齐」，不得声称完成。

### 4.7 `config.yaml`

- `data_sources` 下新增 `priority_by_asset`，值与 4.1 默认一致；
- 更新上方注释：说明东财系置底、各资产可用链路与代价（新浪 ETF 只有不复权、
  腾讯/新浪指数不复权、场外基金只能走东财）。

### 4.8 调用点

- `app/data/sync.py:364`：`build_registry(..., priority_by_asset=settings.data_sources.priority_by_asset)`。
- `app/cli.py:250`：同上。
- 其它直接 `build_registry(["..."])` 的测试保持旧行为（不传即不使用按资产顺序）。

## 5. 必须保留的不变量（逐条写回归测试）

1. **不复权不冒充前复权**：ETF 请求 qfq/hfq 且东财失败时，不得改调新浪、不得把
   `adjust` 写成 `none`；现有 `no_data_or_failure` 拒绝逻辑保留。
2. **空响应不算无记录**：`_fetch_*` 中空表仍置 `transport=True`；
   `SourceRegistry._try_each` 仍把空列表记为失败（`no_data=False`），不推进水位。
3. **逐只基准日校验**：`etf_backfill.drop_unconfirmed_bars` 与
   `_save_bars` 的既有校验不改；本次不绕过。
4. **熔断语义**：`NoDataError` 不计入源失败；冷却后自动恢复。
5. **`name="akshare"`**：注册表源名、`fund_nav.source` 不改；仅 `DailyBar.source`
   增加后端后缀。

## 6. 数据补齐步骤

执行前检查（只读）：
- 确认 `sync_jobs` / `universe_jobs` / `plan_jobs` / 补深任务均未运行；
- 停调度器（若开启），避免并发写同一批表；
- 记录基线：
  - `universe` 按 `asset_type` 的 `count(*)`、`count(ret_1y)`、`max(returns_as_of)`；
  - `daily_bars` 按 `asset_type, adjust` 的 `max(trade_date)`、行数；
  - `fund_nav` 行数与 `max(nav_date)`；
  - `daily_bars.source` 分布（调整前）。

补齐：
1. `backfill_etf_returns(settings, only_missing=False)`：用本地 qfq 日线重算 ETF 收益；
   `returns_as_of` 应到 `2026-11-20`。
2. `build_universe(settings, include_stocks=False)`：抓基金名录/排行/ETF 快照；
   若东财排行可用，基金 `returns_as_of` 前进。
3. `sync_fund_universe_from_nav(settings)`：用本地净值补基金收益（兜底且独立于东财）。
4. 复查 `max(returns_as_of)`、`ret_1y` 覆盖率、`check_freshness` 是否不再报
   「基金池未就绪」。

## 7. 验证与验收

### 7.1 单元/回归测试

新增 `tests/test_source_priority.py`：
- 默认 `priority_by_asset`：股票/ETF/指数最后一档是 `efinance`，`fund` 只有 `akshare`；
- `SourceRegistry.available(asset_type=...)` 按资产排序；
- 按资产顺序覆盖全局顺序；未知资产回落全局顺序；
- akshare 股票：新浪成功时**不调用**东财；
- akshare 股票：新浪空/失败时降级东财，且 `source` 记录为 `akshare:em`；
- akshare ETF qfq：东财失败后**不调用**新浪，抛 `SourceError`；
- akshare ETF none：新浪优先，`source=akshare:sina`；
- akshare 指数：新浪 → 腾讯 → 东财 的调用顺序；
- 雪球指数：返回 `adjust="none"`，且不会与既有 none 行冲突；
- baostock：失败 3 次进入冷却，冷却后在候选列表里重新出现。

更新既有测试中依赖旧链路顺序/`source="akshare"` 的断言（只改口径断言，不删保护用例）。

全量：`python -m pytest -q`，要求通过数不低于当前基线（1,936 通过 / 8 跳过），无新增失败。

### 7.2 网络探测（只读，不写库）

按资产各取小样本，记录成功源、耗时、失败原因：
- 股票：600000、000001、920000（北交所）、一只 B 股（900901）；
- ETF：510300、159915、一次 `adjust=qfq` 与一次 `adjust=none`；
- 指数：sh000300、000905、399001；
- 场外基金：000411、000960、009267（QDII）；
- baostock 登录探测；
- 东财排行 `fund_open_fund_rank_em` 探测。

探测结果用于报告「实际走到的源与占比」；明确标注是样本探测，不是全量回放。

### 7.3 换源口径差异

- ETF：对样本（至少 20 只，含分红 ETF）取新浪不复权序列与库内 qfq 序列，
  按交易日对齐，计算 `qfq/none` 比值与最大偏离，列出除息日；
- 股票：对样本（至少 20 只）取雪球 qfq 与库内东财 qfq，计算重叠区间最大相对偏差；
- 结论必须回答：
  - 不复权序列能否直接算区间收益（不能直接用于 qfq 快照，需明确「跳过」还是「不可用」）；
  - 换源后是否需要整段重取（qfq 锚点变化），本次是否只做增量/是否影响已有序列。

### 7.4 数据验收

- `universe` 中 `asset_type in ('fund','etf')` 的 `max(returns_as_of)` = `2026-11-20`
  （或明确报告仍落后的代码与原因）；
- 输出补后覆盖率：`count(ret_1y)/count(*)`（fund、etf 分开）；
- `check_freshness(settings)` 中「基金池未就绪」消失；
- 抽样核对：被跳过的代码（无 qfq 日线、无净值、QDII 停在 11-19）逐类计数。

## 8. 风险与处置

| 风险 | 处置 |
|---|---|
| 雪球需要首页 cookie，可能被反爬 | 失败抛 `SourceError`，熔断后自动降级；不当作无数据 |
| 新浪 ETF 只有不复权 | 仅 `adjust=none` 使用；qfq 请求明确拒绝 |
| 新浪/腾讯指数全历史请求较重 | 增量窗口本地裁剪；限流器统一 0.5s 间隔 |
| 东财排行接口不可用 | 本地 `fund_nav` 回填兜底；覆盖不足如实报告 |
| baostock 黑名单持续 | 熔断器临时跳过，冷却后半开；不写死 |
| 切换 qfq 源导致历史序列不连续 | 只追加新日期；抽样比对重叠日；必要时整段重取并记录 |

## 9. 交付物

1. 代码与测试改动；
2. 补齐后的数据库状态（基金/ETF 收益快照）；
3. 中文报告（对话内）：
   - 调整前后每种资产的源优先级；
   - 实际走到的源与占比（样本探测 + 历史 `daily_bars.source` 分布）；
   - 基金/ETF 快照补后最新日期与覆盖率；
   - 换源口径差异（ETF qfq vs 新浪 none、股票雪球 qfq vs 东财 qfq）；
   - 无可靠源的资产类型说明（场外基金只能走东财）。

## 10. 批准点

批准后按 `tasks.md` 顺序执行；执行中若发现某类资产无论怎么排都绕不开东财，
直接按第 3 节结论在报告中说明，不额外扩大改造范围。
