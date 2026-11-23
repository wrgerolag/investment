# 任务清单：全量池「全集且最新」前置条件

对应规格：`docs/spec.md`

## T1 后端闸门收尾

- [x] `app/data/universe_gate.py`
  - `UniverseReadiness.checked_at` / `coverage` / `manual_steps`
  - `sync_activity()` + `_recent_sync_activity()` 复用
  - `start_background_refresh(trigger=..., steps=...)` 单并发检查
  - `ensure_universe_ready(trigger=...)`
- [x] `app/analysis/screener.py`
  - `shortlist(require_universe=True)` 增加检查
  - `run(require_universe=True)` 缓存前检查；测试可显式 False

## T2 刷新任务：进度与取消

- [x] `app/web/refresh_all_job.py`
  - `RefreshAllStatus` 新字段：cancelled / cancelling / trigger / progress /
    elapsed_seconds / current_step_index / total_steps
  - `start(..., trigger=...)`
  - `cancel()`
  - `_run` 步骤间检查取消；`_step_market` / `_step_etf_history` 传进度回调
  - `to_dict()` 输出新字段
- [x] `app/web/api.py`
  - `GET /api/universe/readiness`
  - `POST /api/universe/ensure`
  - `POST /api/refresh-all/cancel`

## T3 接入所有入口

- [x] `app/web/plan_job.py`：生成前 universe gate，`blocked_by=universe_not_ready`
- [x] `app/scheduler/jobs.py`：自动计划前 gate，跳过并写 next_action
- [x] `app/cli.py`：`pick_screen` / `pick_plan` / `plan_cmd` 同步补齐，
      失败 exit 2
- [x] `app/web/api_pages.py`：
  - `api_pick` 增加 `收益快照截至` / `目标交易日`
  - `api_stocks` 捕获 `UniverseNotReady` → 409，不再吞掉

## T4 基金全量池

- [x] `app/analysis/trade_plan.py`
  - `_full_fund_pool_codes()`
  - `_screen_fund_candidates()` 改返回 `(candidates, notes)`，使用全量池预筛
  - `build_trade_plan()` 调用处适配 + notes
  - 生产路径不再使用默认自选池 `screen_funds(settings)`
- [x] `app/data/universe.py`
  - 基金排行 `nav_date` 写回 `returns_as_of`
  - 重建时保留旧收益同时保留旧的 `returns_as_of`（不伪装新鲜）
  - `build_universe` 后追加 ETF 本地收益重算

## T5 前端

- [x] `web/src/lib/api.ts`
  - UniverseGap / UniverseReadiness / UniverseCoverage /
    ExternalSyncActivity / UniverseReadinessPayload / UniverseEnsureResult
  - `universeReadiness` / `ensureUniverse` / `cancelRefreshAll`
  - `RefreshAllStep.status` 增加 `cancelled`
- [x] `web/src/components/UniverseGate.tsx`
  - 自动触发一次、轮询、进度、缺口表、预计耗时
  - 手动补齐、停止补齐、重新检查
  - 补齐前后对比、ready 后 `onReady`
- [x] `web/src/pages/Pick.tsx`
  - 识别 `ApiError.code === "universe_not_ready"`
  - 渲染 `UniverseGate`；闸门期间隐藏普通错误、禁用生成按钮
  - KPI sub 显示快照截至日
- [x] `web/src/pages/Plan.tsx`
  - 展示 `universe_not_ready` 的 gaps 与入口链接

## T6 测试

- [x] 新增 `tests/test_universe_gate.py`（9 个用例，见 spec §7）
- [x] 更新现有无数据库的 screener 单测：显式 `require_universe=False`
- [x] 更新 `tests/test_startup_catch_up.py`：固定全量池闸门为已就绪
- [x] `python -m pytest tests/test_universe_gate.py -q` → 9 passed
- [x] `python -m pytest tests/test_startup_catch_up.py -q` → 17 passed
- [x] `$env:RUN_DB_TESTS="1"; python -m pytest -q` → 退出码 0，0 失败
- [x] `cd web && npm run build` → 通过

## T7 收尾

- [x] 第 6 步后台同步已自然结束（退出码 1：20 只失败，非中断），未被本次改动打断
- [x] 真实库体检：股票/ETF/基金快照均到 2026-11-18；基金覆盖 73.9%；
      ETF 覆盖仅 1.0%（17/1,715），已作为缺口如实阻断并给出手动 `etf_history` 入口
- [x] 汇报改动文件、测试结果、剩余缺口
