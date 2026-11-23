# 规格：全量股票池 / 基金池「全集且最新」前置条件

日期：2026-11-18
状态：已实现（2026-11-18）
范围：`ashare-fund-copilot`（Python + PostgreSQL + React）

## 1. 问题与目标

现状：

- `universe` 是全市场股票 / ETF / 基金快照，但排名层快照可能停在旧日期。
- P0-E 只保证执行层（持仓 / 在途条件单 / 模拟仓 / 候选）新鲜。
- 选股 / 选基的排序直接读 `universe`，不校验快照日期，旧池会静默产出结果。
- `trade_plan._screen_fund_candidates()` 目前调用 `screen_funds(settings)`，默认只筛
  `settings.watchlist.funds`，这是**固定小子集**。
- 第 6 步全市场同步仍在后台运行，本次改动不得依赖、不得打断它。

目标：

1. 选股、选基、交易计划等所有依赖股票池 / 基金池的入口，**取池前**必须校验
   全市场行情与收益快照的新鲜度。
2. 不达标时：
   - Web：自动启动一次按需增量补齐，进度可见，同一时刻只允许一个补齐任务；
   - 自动补完仍有缺口：提供明确的手动补齐入口，写清缺口、日期 / 标的、预计耗时；
   - 补不齐：明确告知缺口，**不得缩小池子、不得退回自选池 / 旧快照出结果**。
3. CLI：同步补齐后再筛；补不齐打印缺口并以非零码退出。
4. 可视化：进度、缺口清单、补齐前后对比必须可见；不能只有模糊 loading。
5. 限流、可中断、防重复点击并发。
6. 回归测试覆盖：
   - 快照陈旧时不会拿旧池出结果；
   - 补齐后确实使用全集。

非目标：

- 不改造 `screen_funds()` 的基金指标算法。
- 不把「自选基金一览」`/api/funds` 改成全市场视图（它明确是自选池页面）。
- 不修改第 6 步正在运行的 CLI 全量同步进程。
- 不新增数据库迁移。

## 2. 口径定义

### 2.1 目标交易日

复用 `app.data.freshness.check_freshness(settings, multi_source=True)` 的
`expected_trade_date`。取不到 = 交易日历缺口 = 未就绪（fail-closed）。

### 2.2 收益快照允许滞后

| asset_type | 允许滞后交易日 | 原因 |
|---|---|---|
| stock | 0 | 有本地日线，应为 T |
| etf | 0 | 价格序列，应为 T |
| fund | 1 | 场外基金净值 T-1 披露 |

### 2.3 股票行情新鲜度

按 `universe` 中全部 `asset_type='stock'` 的 `max(daily_bars.trade_date)` 取**众数**
（与 `/api/freshness` 行情口径一致）。众数落后目标日 > 0 → 缺口 `kind='bars'`，
需要 `market` 步骤。

### 2.4 缺口模型

```json
{
  "asset_type": "stock | etf | fund | all",
  "kind": "bars | returns | empty | calendar | database",
  "count": 5000,
  "as_of": "2026-11-14",
  "lag": 3,
  "allowed_lag": 0,
  "message": "股票池 5,000 只，收益快照截至 2026-11-14（落后 3 个交易日）"
}
```

### 2.5 全集语义：逐标的状态（替代覆盖率百分比）

~~仅校验 `returns_as_of` 最大值会把「只有少数标的有收益」伪装成新鲜。~~
**已废弃覆盖率阈值方案**（原为股票 90% / ETF 50% / 基金 50%）：83% 也放行，
等于让「全集」名不副实。

现行口径：池内**每个标的**必须有且只有一种确定状态，状态分布写入
`readiness.status`：

| 状态 | 含义 | 是否已确认 | 是否卡闸门 |
|---|---|---|---|
| `ok` | 有可用数据（近 1 年收益 + 快照不落后） | 是 | 否 |
| `insufficient` | 有行情但历史不足一年（370 天内上市） | 是 | 否 |
| `suspended` | 最后行情落后超过 20 个交易日（停牌/疑似退市） | 是 | 否 |
| `unlisted` | 源有代码无行情（未上市/已退市） | 是（源侧事实，落库） | 否 |
| `no_source` | 名录存在但净值/排行源不提供该份额 | 是 | 否 |
| `unknown` | 既无行情、也无源侧确认 | **否** | **是** |

- `unknown > 0` 记 `kind="unconfirmed"` 缺口，带 `count`、`status` 分布、
  `samples`（代码 + 名称样本）与 `total`；`readiness.unconfirmed` 同步暴露清单；
- 只有 `unknown` 会阻断；`insufficient/suspended/unlisted/no_source` 都是
  「已确认无数据」，不卡闸门；
- `unlisted` / `no_source` 由探测流程通过 `mark_data_status()` 落库
  （带依据与探测时间）；`ok/insufficient/suspended` 现场由日线与
  `returns_as_of` 推导，不落库，避免状态过期；
- ETF 的 `unknown` 缺口仍走 `manual_steps=["etf_history"]`（联网重活，手动触发）。

### 2.6 就绪结果

```json
{
  "ready": false,
  "level": "stale",
  "message": "全量池未就绪，已停止筛选……",
  "expected_trade_date": "2026-11-17",
  "counts": {"stock": 5432, "etf": 1021, "fund": 18234},
  "returns_as_of": {"stock": "2026-11-14", "etf": "2026-11-14", "fund": "2026-11-17"},
  "gaps": [],
  "refresh_steps": ["market", "universe_stock", "universe_fund"],
  "manual_steps": ["etf_history"],
  "coverage": {"stock": {"total": 5432, "with_returns": 5432, "ratio": 1.0}},
  "estimates": {
    "market": "约 30–120 分钟（5,400+ 标的逐只增量，受数据源限流影响）",
    "universe_stock": "约 10–30 秒（只读本地日线，不联网）",
    "universe_fund": "约 2–5 分钟（重建基金/ETF 全市场池）"
  },
  "checked_at": "2026-11-18T10:00:00+08:00"
}
```

## 3. 后端改动（精确到文件与函数）

### 3.1 `app/data/universe_gate.py`（已有，收尾）

保留并补齐：

- `UniverseReadiness`：增加 `checked_at: str`。
- `UniverseNotReady`：保留 `details()`，包含 `readiness` + `refresh`。
- `check_universe_ready(settings, asset_types)`：
  - 现有逻辑不变；
  - 增加 `checked_at = datetime.now(UTC).isoformat(timespec="seconds")`；
  - `gaps` 为空且 `refresh_steps` 为空才 `ready=True`。
- 新增 `sync_activity(settings, seconds=120) -> dict`：
  ```python
  {"active": bool, "last_activity_at": str | None, "age_seconds": int | None}
  ```
  查询 `SELECT max(updated_at) FROM sync_state`；异常时返回 `active=False` 并记日志。
- `_recent_sync_activity()` 改为调用 `sync_activity(...)["active"]`。
- `start_background_refresh(settings, readiness, *, trigger="auto")`：
  - 若 `refresh_all_jobs.is_running()` → `(False, "已有一个补齐任务在跑……")`；
  - 若外部 `sync_activity.active` → `(False, "已有全量同步在写入……")`；
  - 否则 `refresh_all_jobs.start(settings, steps=readiness.refresh_steps, trigger=trigger)`。
- `ensure_universe_ready(..., wait=False, trigger="auto")`：
  - 未就绪且外部同步中 → 抛 `UniverseNotReady(refresh_started=False, refresh_message=...)`；
  - `wait=False` → 启动后台后抛 `UniverseNotReady`；
  - `wait=True` → `refresh_now` 后复检，仍不达标抛错，带新的 gaps。

### 3.2 `app/web/refresh_all_job.py`

- `RefreshAllStatus` 增加字段：
  - `cancelled: bool`
  - `cancelling: bool`
  - `trigger: str`（`auto` / `manual` / `banner`）
  - `progress: float`（0..1）
  - `elapsed_seconds: float | None`
  - `current_step_index: int`
  - `total_steps: int`
- `RefreshAllManager`：
  - `__init__` 增加 `self._cancel = threading.Event()`。
  - `start(settings, *, steps=None, trigger="manual")`：
    - 若有任务在跑 → 返回 `(False, 当前步骤 + 已运行秒数)`，不重置状态；
    - 启动前 `self._cancel.clear()`；
    - 每个 step 增加 `processed` / `total` 字段。
  - 新增 `cancel() -> tuple[bool, str]`：
    - 未运行 → `(False, "当前没有可停止的补齐任务")`；
    - 运行中 → `self._cancel.set()`，`cancelling=True`，返回
      `(True, "已请求停止：行情会在当前标的下完成后停止；基金/ETF 快照步骤无法中途停止，会在该步骤结束后停止。")`。
  - `_run`：
    - 每个 step 开始前检查 `self._cancel.is_set()`；已取消则把剩余 step 标
      `cancelled`，`message="已停止（完成 N/M 步）"`，`cancelled=True`，结束。
    - `_step_market(settings, should_stop, on_progress)`：传给
      `sync_watchlist(..., should_stop=should_stop, on_progress=on_progress)`；
      `on_progress(i, total, code)` 更新当前 step 的 `processed/total/message` 与整体
      `progress = (completed + i/total) / total_steps`。
    - `universe_stock` / `universe_fund` 不可中途停止，在该步骤结束后响应取消。
    - 任一步失败仍继续后续步骤（现有行为）。
    - 结束后 `running=False`、`finished_at`、`elapsed_seconds`、`progress` 按完成步数。
- `to_dict()` 输出新增字段。

### 3.3 `app/web/api.py`

新增三个端点（不改现有 `/api/universe/refresh`）：

1. `GET /api/universe/readiness?asset_types=stock,fund,etf`

```json
{
  "data": {
    "readiness": { ... },
    "refresh": { ...RefreshAllStatus... },
    "external_sync": {"active": false, "last_activity_at": "...", "age_seconds": 12},
    "checked_at": "..."
  }
}
```

2. `POST /api/universe/ensure`

请求：

```json
{"asset_types": ["stock"], "mode": "auto"}
```

行为：

- `readiness = check_universe_ready(...)`；若 ready → `200 {"status": "ready", ...}`。
- 若 `refresh_all_jobs.is_running()` → `409 universe_busy`，details 带 readiness +
  refresh 状态。
- 若 `external_sync.active` → `409 universe_syncing`，details 带 external_sync。
- 否则 `refresh_all_jobs.start(..., steps=readiness.refresh_steps, trigger=mode)`；
  返回 `200 {"status": "started", "message": ..., "readiness": ..., "refresh": ...}`。
- 无 `refresh_steps` → `409 universe_no_steps`。

3. `POST /api/refresh-all/cancel`

- 未运行 → `409 refresh_not_running`；
- 运行中 → `200 {"cancelling": true, "message": "..."}`。

### 3.4 `app/analysis/screener.py`

- `InstrumentScreener.run(..., require_universe=True)` 已加，保留。
- 在 `shortlist()` 也加同样参数与检查（`run` 内部调用 `shortlist`，双重检查无害；
  直接调用 `shortlist` 的路径也必须被拦住）。
- 默认 `True`。仅为测试目的允许显式 `require_universe=False`，生产调用不得传 False。

### 3.5 `app/web/plan_job.py`

在 `_run()` 开头、`_freshness_gate` 之前加：

```python
from app.data.universe_gate import UniverseNotReady, ensure_universe_ready
try:
    ensure_universe_ready(settings, asset_types=None, wait=False, trigger="auto")
except UniverseNotReady as exc:
    self._state.error = str(exc)
    self._state.action_message = str(exc)
    self._state.action_ok = False
    self._state.summary = {
        "blocked_by": "universe_not_ready",
        "gate": "universe",
        "universe": exc.details(),
        "next_action": "等待自动补齐完成；仍有缺口时到选股 / 选基页手动补齐",
    }
    self._state.message = "已停止生成（全量池未就绪，不用旧池出计划）。"
    return
```

- 若 `exc.refresh_started` 为 True，`message` 加「已自动启动补齐」。
- 执行层闸门保留在其后；两个闸门都过才生成。
- `summary` 成功时增加 `universe_checked_at`。

### 3.6 `app/scheduler/jobs.py`

- 自动计划生成前调用 `ensure_universe_ready(settings, wait=False, trigger="auto")`。
- 捕获 `UniverseNotReady`：
  - 记录 `skipped="universe_not_ready"`；
  - `next_action` 指向「等自动补齐 / 手动补齐 / 选股页查看缺口」；
  - **不启动第二个同步**（`ensure_universe_ready` 已保证单并发）。
- 不得影响现有执行层闸门逻辑。

### 3.7 `app/cli.py`

- `pick_screen`（约 3954 行）、`pick_plan`（约 4001 行）、`plan_cmd`（约 1979 行）：
  - 筛选 / 生成前调用
    `ensure_universe_ready(settings, asset_types=..., wait=True, progress=typer.echo)`；
  - 捕获 `UniverseNotReady`：打印 `exc.readiness.message`、逐条 gaps、预计耗时，
    `raise typer.Exit(code=2)`；
  - 不捕获成「继续用旧池」。
- `pick refresh` 保持现状（它就是全量刷新入口）。
- `pick actions` 不新增闸门（只读已存 action_plan）。

### 3.8 `app/analysis/trade_plan.py`（去掉自选基金子集）

- 新增 `_full_fund_pool_codes(settings, *, prefilter_limit: int) -> tuple[list[str], dict]`：
  - 查询：
    ```sql
    SELECT code FROM universe
    WHERE asset_type = 'fund' AND ret_1y IS NOT NULL
    ORDER BY ret_1y DESC, code
    LIMIT :prefilter_limit
    ```
  - 返回 `(codes, meta)`，`meta` 含 `pool_total`、`with_ret_1y`、`prefiltered`。
  - **这是在全量池上按近 1 年收益排序后的预筛，不是固定自选子集**。
- `_screen_fund_candidates(settings, *, limit)` 改为返回
  `tuple[list[dict[str, Any]], list[str]]`（候选 + 说明）：
  - `prefilter_limit = max(limit * 40, 400)`；
  - 全量池为空 → `([], ["全量基金池为空，未使用自选池兜底"])`；
  - `screen_funds(settings, codes=codes, persist=False)`；
  - 说明写入：`基金候选来自全量基金池 {pool_total:,} 只，按近1年收益预筛 {prefiltered:,} 只后做质量门槛`；
  - 不得在生产路径调用 `screen_funds(settings)`（默认自选池）。
- `build_trade_plan()` 调用处改为：

  ```python
  fund_candidates, fund_pool_notes = _screen_fund_candidates(...)
  report.notes.extend(fund_pool_notes)
  ```

- 保留现有质量门槛、去重、可执行性判定。

### 3.9 `app/web/api_pages.py`

- `api_pick` 已加 gate，保留。
- 在 `universe_stats` 结果中加入：
  ```python
  universe["收益快照截至"] = readiness.as_of
  universe["目标交易日"] = readiness.expected.isoformat() if readiness.expected else None
  ```
  便于前端在 KPI 上显示「截至」而不是只给一个总数。
- `api_stocks` 中 `InstrumentScreener.run(...)` 的异常当前被吞掉。改为：
  - 捕获 `UniverseNotReady` → 直接返回
    `fail(409, "universe_not_ready", str(exc), details=exc.details())`；
  - 其它异常仍按「评分概览失败不影响股票池」处理。
- `api_funds`（自选基金一览）不加全量池闸门；页面文案已表明是自选池。

## 4. 前端改动

### 4.1 `web/src/lib/api.ts`

新增类型：

```ts
export interface UniverseGap {
  asset_type: string;
  kind: "bars" | "returns" | "empty" | "calendar" | "database";
  count?: number;
  as_of?: string;
  lag?: number;
  allowed_lag?: number;
  message: string;
}

export interface UniverseReadiness {
  ready: boolean;
  level: string;
  message: string;
  expected_trade_date?: string | null;
  counts: Record<string, number>;
  returns_as_of: Record<string, string | null>;
  gaps: UniverseGap[];
  refresh_steps: string[];
  estimates: Record<string, string>;
  checked_at?: string;
}

export interface ExternalSyncActivity {
  active: boolean;
  last_activity_at?: string | null;
  age_seconds?: number | null;
}

export interface UniverseReadinessPayload {
  readiness: UniverseReadiness;
  refresh?: RefreshAllJobStatus | null;
  external_sync: ExternalSyncActivity;
  checked_at: string;
}

export interface UniverseEnsureResult {
  status: "ready" | "started" | "blocked";
  message: string;
  readiness: UniverseReadiness;
  refresh?: RefreshAllJobStatus | null;
}
```

`RefreshAllStep.status` 增加 `"cancelled"`；`RefreshAllJobStatus` 增加
`cancelled?/cancelling?/trigger?/progress?/elapsed_seconds?/current_step_index?/total_steps?`。

`api` 新增：

```ts
universeReadiness: async (assetTypes?: string[]): Promise<UniverseReadinessPayload>
ensureUniverse: async (params: { assetTypes?: string[]; mode?: "auto" | "manual" }): Promise<UniverseEnsureResult>
cancelRefreshAll: async (): Promise<{ cancelling: boolean; message: string }>
```

### 4.2 新组件 `web/src/components/UniverseGate.tsx`

Props：

```ts
interface UniverseGateProps {
  assetTypes: string[];
  initialError?: ApiError | null;
  onReady: () => void;
}
```

状态与行为：

1. 挂载后调用 `api.universeReadiness(assetTypes)`。
2. **自动触发**（仅一次，`useRef` 防重复）：
   - 条件：`!ready && !refresh.running && !external_sync.active && gaps.length > 0`；
   - 调用 `api.ensureUniverse({assetTypes, mode:"auto"})`；
   - 409 `universe_syncing` / `universe_busy` 不视为失败，转为展示对应状态。
3. 轮询：`refresh.running || external_sync.active` 时每 2 秒刷新 readiness；否则停止。
4. 展示：
   - 醒目标题：`全量池未就绪，已停止筛选（不会用旧池或子集出结果）`。
   - 缺口表：资产类型 / 缺口 / 数量 / 截至 / 落后交易日 / 说明。
   - 进度：
     - 若是本页任务：总体进度条（`progress * 100`）+ 步骤列表
       （pending / running / ok / failed / cancelled）+ 当前 step message +
       已处理 `processed/total` + 已运行秒数。
     - 若是外部同步：显示「检测到外部全量同步正在写入；最近一次写入 X 秒前」，
       不显示伪造进度，不启动第二个任务。
   - 预计耗时：按 `refresh_steps` 展示 `estimates[step]`。
   - 操作按钮：
     - `停止补齐`：仅本页任务运行中可用，调用 `cancelRefreshAll`；
     - `手动补齐缺口`：任务未运行且仍有缺口时可用，调用
       `ensureUniverse({mode:"manual"})`；成功后继续轮询；
     - `重新检查`：立即刷新 readiness。
   - 补齐前后对比：
     - 首次拿到的未就绪结果存为 `baseline`；
     - 当 readiness 变为 ready（或缺口数量变化）时展示两列表：
       `指标 | 补齐前 | 现在`，包含：是否就绪、股票数、ETF 数、基金数、
       各资产 `returns_as_of`、缺口数量。
   - 就绪后：显示「已补齐，正在重新筛选……」，调用一次 `onReady()`。
5. 可访问性：进度容器 `role="status" aria-live="polite"`；按钮有明确 disabled 原因 title。

### 4.3 `web/src/pages/Pick.tsx`

- 识别 `query.error`：

  ```ts
  const gateError =
    query.error instanceof ApiError && query.error.code === "universe_not_ready"
      ? query.error
      : null;
  ```

- 在页面头部下方渲染：

  ```tsx
  {gateError ? (
    <UniverseGate
      assetTypes={copy.assetTypes}
      initialError={gateError}
      onReady={() => void query.refetch()}
    />
  ) : null}
  ```

- 闸门激活时：
  - 所有 `AsyncBlock` 的 `isError` 改为 `query.isError && !gateError`；
  - 空态文案改为「等待全量池补齐后再筛选……」；
  - KPI 保持「—」，不展示 0 冒充结果；
  - 「生成计划」按钮禁用，title 写明「全量池未就绪」。
- 正常时 KPI「候选池规模」的 sub 增加「收益快照截至 `universe["收益快照截至"]`」。
- 补齐完成后 `onReady` 触发 `query.refetch()`，页面恢复正常。

### 4.4 `web/src/pages/Plan.tsx`

- 当 `genStatus.data.summary.blocked_by === "universe_not_ready"`：
  - 展示后端 `summary.universe.readiness.message`；
  - 逐条列出 `gaps`（资产类型 + 说明 + 截至 / 落后）；
  - 提供「去选股 / 选基页查看补齐进度」链接（`/pick/stocks` 或现有路由）。
- 不新增独立补齐逻辑，复用 Pick 页的 `UniverseGate`。

## 5. 并发、限流、可中断

- 单并发：
  - `RefreshAllManager` 单例 + `start()` 内 `is_running()` 检查；
  - `ensure_universe_ready` 再检查 `refresh_all_jobs.is_running()` 与外部 `sync_activity`；
  - 前端自动触发用 `useRef` 防 StrictMode / 重复渲染触发第二次。
- 限流：
  - `sync_watchlist` 现有节流 / backoff 不变；
  - `_recent_sync_activity` 120 秒窗口避免与外部 CLI 同步并发；
  - 手动补齐不绕过限流，同样走单并发检查。
- 可中断：
  - 行情步骤逐只检查 `should_stop`，当前标的下完成后停止；
  - 基金 / ETF 快照步骤无法中途停止，**如实提示**，在步骤结束后停止；
  - 取消只作用于 Web 任务，不影响外部 CLI 同步。

## 6. 与第 6 步后台全量同步的关系

- 第 6 步是外部 CLI 进程，持续写 `sync_state`。
- 新闸门通过 `sync_activity` 检测到 120 秒内有写入时：
  - 不会启动第二个同步；
  - API 返回 `universe_syncing`，前端展示「外部同步正在写入」；
  - 不发送 `cancel`，不打断第 6 步。
- 第 6 步结束后：
  - 若水位与快照已达标，readiness 自动转 ready，页面恢复；
  - 若仍有缺口（例如个别标的停更 / 基金未披露），前端给出缺口与手动补齐入口。
- 本改动不依赖第 6 步完成即可上线；两者先后互不阻塞。

## 7. 回归测试

新增 `tests/test_universe_gate.py`：

1. `test_stale_universe_blocks_screener`
   - monkeypatch `check_universe_ready` 返回 `ready=False`（gaps 含 `returns`）；
   - monkeypatch `InstrumentScreener.shortlist` 为「一旦调用就失败」；
   - 断言 `InstrumentScreener.run(asset_types=["stock"])` 抛 `UniverseNotReady`，
     且 `shortlist` 未被调用（证明没有拿旧池）。
2. `test_ready_universe_uses_full_pool`
   - monkeypatch `check_universe_ready` 返回 ready，`counts={"stock": 5432}`；
   - monkeypatch `load_universe` 返回 5432 行最小 DataFrame；
   - 跑 `InstrumentScreener.run(asset_types=["stock"], with_nav=False)`；
   - 断言 `report.层级计数["池子行数"] == 5432`（或等价的全量计数），
     且没有抛错、没有退回子集。
3. `test_ensure_wait_refreshes_then_ready`
   - monkeypatch `check_universe_ready` 依次返回未就绪、就绪（counts 全量）；
   - monkeypatch `refresh_now` 记录 steps；
   - `ensure_universe_ready(wait=True)` 返回 ready，steps 顺序为
     `market → universe_stock → universe_fund`。
4. `test_ensure_wait_reports_remaining_gaps`
   - `refresh_now` 为 no-op，复检仍未就绪；
   - 断言抛 `UniverseNotReady`，`details()["gaps"]` 仍包含缺口，
     message 含「不会用旧池出结果」。
5. `test_external_sync_prevents_duplicate_refresh`
   - monkeypatch `sync_activity` 返回 `active=True`；
   - `ensure_universe_ready(wait=False)` 抛错，`refresh.started=False`，
     message 含「已有全量同步」。
6. `test_api_pick_returns_409_when_stale`
   - TestClient + monkeypatch gate；
   - 断言 HTTP 409、`error.code == "universe_not_ready"`、
     `details.gaps` 非空、`details.refresh.started` 为 bool。
7. `test_refresh_all_single_concurrency`
   - 启动一个阻塞的 market step；
   - 第二次 `start()` 返回 False，message 含「正在进行」。
8. `test_refresh_all_cancel_marks_cancelled`
   - 启动 → `cancel()` → 等待结束；
   - 断言 `status.cancelled=True`，当前 step 为 `cancelled`，剩余 step 为 `cancelled`，
     `message` 含已完成步数。
9. `test_fund_candidates_use_full_pool`
   - monkeypatch `_full_fund_pool_codes` 返回 500 个代码 + meta；
   - monkeypatch `screen_funds` 记录收到的 codes；
   - 调用 `_screen_fund_candidates(settings, limit=3)`；
   - 断言 `screen_funds` 收到的 codes 是那 500 个，而不是 `watchlist.funds`。

测试基础设施：

- 现有大量单元测试直接调用 `InstrumentScreener.run()` 且没有数据库。
  逐个检查，明确传 `require_universe=False` 并注释「本测试只验证筛选逻辑」。
  生产代码调用一律使用默认 `True`。
- 不新增数据库迁移；DB 测试沿用 `RUN_DB_TESTS=1`。

验证命令：

```powershell
python -m pytest tests/test_universe_gate.py -q
python -m pytest tests/test_sync.py tests/test_execution_gates.py tests/test_pick_review_fixes.py -q
$env:RUN_DB_TESTS="1"; python -m pytest -q
```

前端验证：

```powershell
cd web
npm run build
```

手工验收：

1. 把 `universe.returns_as_of` 临时设为旧日期（只读模拟 / 测试库），打开选股页：
   - 不返回候选，出现闸门面板；
   - 自动启动补齐，进度条与步骤可见；
   - 缺口表列出「股票收益快照落后 N 个交易日」；
   - 「停止补齐」可用。
2. 自动补齐完成后：
   - 若 ready，展示补齐前后对比并自动重新筛选；
   - 若仍有缺口，显示「手动补齐缺口」按钮与预计耗时；
   - 点击手动补齐后进度继续，完成后再次对比。
3. 第 6 步后台同步运行时打开页面：
   - 显示「外部全量同步正在写入」，不启动第二个任务；
   - 不发送停止请求。

## 8. 回滚

- 无数据库迁移。
- 回滚只需还原以下文件：
  `universe_gate.py`、`refresh_all_job.py`、`api.py`、`screener.py`、
  `plan_job.py`、`scheduler/jobs.py`、`cli.py`、`trade_plan.py`、
  `api_pages.py`、`Pick.tsx`、`Plan.tsx`、`api.ts`、`UniverseGate.tsx`、
  `tests/test_universe_gate.py`。

## 9. 验收标准

- [ ] 快照陈旧时，选股 / 选基 / 计划生成均不返回旧池结果。
- [ ] Web 自动触发一次补齐，进度、步骤、消息可见。
- [ ] 同一时刻只有一个补齐任务；重复点击 / 重复渲染不会并发。
- [ ] 外部同步进行中不重复启动、不打断。
- [ ] 自动补完仍有缺口时，手动补齐入口写清缺口、日期 / 标的、预计耗时。
- [ ] 补齐前后对比可见（计数、截至日、缺口数、ready）。
- [ ] 停止补齐可用，并如实说明哪些步骤不能中途停止。
- [ ] 基金候选来自全量基金池，不再使用自选基金子集。
- [ ] 回归测试全部通过；全量测试（含 `RUN_DB_TESTS=1`）不新增失败。
- [ ] 第 6 步后台同步未被中断。
