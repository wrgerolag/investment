"""运维中心 API：操作目录、启停、进度、数据新鲜度、调度器开关。

路径统一 `/api/ops`。所有长任务都是「启动即返回」，前端轮询 `/status`；
冲突返回 409 而不是静默失败；失败原因在 `current`/`history` 里是中文可读文本。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from loguru import logger
from pydantic import BaseModel

from app.config import AppSettings
from app.web import ops, scheduler_ctl
from app.web.api import fail, ok

router = APIRouter(prefix="/api/ops", tags=["ops"])


def _settings(request: Request) -> AppSettings:
    return request.app.state.settings


class RunBody(BaseModel):
    """`confirm=true` 是危险操作的二次确认（服务端再挡一道，不只靠前端弹窗）。"""

    confirm: bool = False


# ---------------------------------------------------------------------------
# 操作目录与状态
# ---------------------------------------------------------------------------


@router.get("/catalog", summary="运维操作清单", response_description="每个按钮的说明、影响面、耗时与上次结果")
def api_ops_catalog(request: Request) -> JSONResponse:
    return ok(
        {
            "operations": ops.catalog(),
            "scheduler": scheduler_ctl.status(_settings(request)),
        }
    )


@router.get("/status", summary="运维任务状态", response_description="正在执行什么、进度、最近 30 次结果")
def api_ops_status(request: Request) -> JSONResponse:
    payload = ops.status()
    payload["scheduler"] = scheduler_ctl.status(_settings(request))
    return ok(payload)


@router.post("/{op_id}/run", summary="执行运维操作", response_description="已启动 / 拒绝原因")
def api_ops_run(request: Request, op_id: str, body: RunBody | None = None) -> JSONResponse:
    settings = _settings(request)
    spec = ops.SPECS.get(op_id)
    if spec is None:
        return fail(404, "unknown_op", f"未知操作：{op_id}")
    confirmed = bool(body.confirm) if body is not None else False
    if spec.danger and not confirmed:
        return fail(400, "confirm_required", f"「{spec.title}」影响面较大，需要确认后再执行")
    started, message = ops.start(op_id, settings, confirmed=confirmed)
    if not started:
        return fail(409, "task_busy", message)
    return ok({"running": True, "message": message, "state": ops.status()})


@router.post("/stop", summary="停止当前长任务", response_description="停止请求已发送 / 不支持停止")
def api_ops_stop() -> JSONResponse:
    stopped, message = ops.stop()
    if not stopped:
        return fail(409, "ops_not_stoppable", message)
    return ok({"stopping": True, "message": message})


# ---------------------------------------------------------------------------
# 各表最新日期与落后天数
# ---------------------------------------------------------------------------


def _lag_days(latest: date | None, expected: date | None) -> int:
    if latest is None or expected is None:
        return 0
    if latest >= expected:
        return 0
    from app.data.calendar import get_calendar

    return len([d for d in get_calendar().trading_days(latest, expected) if d > latest])


def _level(lag: int) -> str:
    if lag <= 0:
        return "ok"
    if lag == 1:
        return "warn"
    return "stale"


@router.get("/data-status", summary="各表最新日期与落后天数", response_description="一眼判断数据是否最新")
def api_ops_data_status(request: Request) -> JSONResponse:
    """按表列出最新日期、落后交易日、覆盖数量。只读。"""
    settings = _settings(request)
    try:
        from sqlalchemy import text

        from app.data.freshness import expected_trade_date
        from app.db import get_engine

        engine = get_engine(settings)
        expected = expected_trade_date(settings)
        rows: list[dict[str, Any]] = []

        with engine.connect() as conn:
            def scalar(sql: str, **params: Any) -> Any:
                return conn.execute(text(sql), params).scalar()

            stock_latest = scalar("select max(trade_date) from daily_bars where asset_type='stock' and adjust='qfq'")
            stock_codes = scalar(
                "select count(distinct code) from daily_bars where asset_type='stock' and adjust='qfq' and trade_date=:d",
                d=stock_latest,
            ) or 0
            stock_active = scalar("select count(*) from instruments where asset_type='stock' and status='active'") or 0
            rows.append(
                {
                    "key": "daily_bars.stock",
                    "label": "股票日线",
                    "table": "daily_bars",
                    "latest": str(stock_latest) if stock_latest else None,
                    "lag": _lag_days(stock_latest, expected),
                    "level": _level(_lag_days(stock_latest, expected)),
                    "detail": f"{stock_codes:,} / {stock_active:,} 只有当日行情",
                }
            )

            etf_latest = scalar("select max(trade_date) from daily_bars where asset_type='etf' and adjust='qfq'")
            etf_codes = scalar(
                "select count(distinct code) from daily_bars where asset_type='etf' and adjust='qfq' and trade_date=:d",
                d=etf_latest,
            ) or 0
            etf_active = scalar("select count(*) from instruments where asset_type='etf' and status='active'") or 0
            rows.append(
                {
                    "key": "daily_bars.etf",
                    "label": "ETF 日线",
                    "table": "daily_bars",
                    "latest": str(etf_latest) if etf_latest else None,
                    "lag": _lag_days(etf_latest, expected),
                    "level": _level(_lag_days(etf_latest, expected)),
                    "detail": f"{etf_codes:,} / {etf_active:,} 只有当日行情",
                }
            )

            nav_latest = scalar("select max(nav_date) from fund_nav")
            nav_codes = scalar("select count(distinct code) from fund_nav where nav_date=:d", d=nav_latest) or 0
            fund_active = scalar("select count(*) from instruments where asset_type='fund' and status='active'") or 0
            rows.append(
                {
                    "key": "fund_nav",
                    "label": "基金净值",
                    "table": "fund_nav",
                    "latest": str(nav_latest) if nav_latest else None,
                    "lag": _lag_days(nav_latest, expected),
                    "level": _level(_lag_days(nav_latest, expected)),
                    "detail": f"{nav_codes} / {fund_active} 只有净值（QDII 当晚未披露属正常）",
                }
            )

            uni_latest = scalar(
                "select max(returns_as_of) from universe where asset_type='stock' and status='active'"
            )
            uni_cov = scalar(
                "select count(*) from universe where asset_type='stock' and status='active' and returns_as_of=:d",
                d=uni_latest,
            ) or 0
            uni_total = scalar("select count(*) from universe where asset_type='stock' and status='active'") or 0
            rows.append(
                {
                    "key": "universe",
                    "label": "股票收益快照",
                    "table": "universe",
                    "latest": str(uni_latest) if uni_latest else None,
                    "lag": _lag_days(uni_latest, expected),
                    "level": _level(_lag_days(uni_latest, expected)),
                    "detail": f"{uni_cov:,} / {uni_total:,} 只有快照",
                }
            )

            fund_snap = scalar("select max(returns_as_of) from universe where asset_type='fund'")
            fund_snap_cov = (
                scalar(
                    "select count(*) from universe where asset_type='fund' and returns_as_of=:d",
                    d=fund_snap,
                )
                or 0
            )
            fund_snap_total = scalar("select count(*) from universe where asset_type='fund'") or 0
            etf_snap = scalar("select max(returns_as_of) from universe where asset_type='etf'")
            etf_snap_cov = (
                scalar(
                    "select count(*) from universe where asset_type='etf' and returns_as_of=:d",
                    d=etf_snap,
                )
                or 0
            )
            etf_snap_total = scalar("select count(*) from universe where asset_type='etf'") or 0
            worst = min([d for d in (fund_snap, etf_snap) if d is not None], default=None)
            rows.append(
                {
                    "key": "universe.fund_etf",
                    "label": "基金 / ETF 收益快照",
                    "table": "universe",
                    "latest": str(worst) if worst else None,
                    "lag": _lag_days(worst, expected),
                    "level": _level(_lag_days(worst, expected)),
                    "detail": (
                        f"基金 {fund_snap_cov:,}/{fund_snap_total:,}、"
                        f"ETF {etf_snap_cov:,}/{etf_snap_total:,} 有快照"
                    ),
                }
            )

            sim_latest = scalar("select max(trade_date) from sim_equity")
            sim_accounts = scalar("select count(distinct account_id) from sim_equity") or 0
            rows.append(
                {
                    "key": "sim_equity",
                    "label": "模拟仓权益",
                    "table": "sim_equity",
                    "latest": str(sim_latest) if sim_latest else None,
                    "lag": _lag_days(sim_latest, expected),
                    "level": _level(_lag_days(sim_latest, expected)),
                    "detail": f"{sim_accounts} 个账户",
                }
            )

        from app.analysis import paper_tracking

        paper = paper_tracking.status(settings)
        paper_latest = paper.get("last_snapshot")
        rows.append(
            {
                "key": "paper",
                "label": "纸面台账",
                "table": "data/paper",
                "latest": paper_latest,
                "lag": int(paper.get("lag_trading_days") or 0),
                "level": _level(int(paper.get("lag_trading_days") or 0)),
                "detail": (
                    f"可补 {len(paper.get('fillable_days') or [])} 天"
                    + (f"，缺口 {len(paper.get('gaps') or [])} 天" if paper.get("gaps") else "，无缺口")
                ),
            }
        )
        return ok(
            {
                "expected_trade_date": str(expected) if expected else None,
                "rows": rows,
                "as_of": date.today().isoformat(),
            }
        )
    except Exception as exc:  # noqa: BLE001 - 读不到要解释，不要白屏
        logger.warning(f"[API] 读取运维数据状态失败：{exc}")
        return fail(503, "db_unavailable", f"无法读取数据状态：{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# 调度器
# ---------------------------------------------------------------------------


@router.get("/scheduler", summary="调度器状态", response_description="是否在跑、下次执行、最近记录")
def api_scheduler_status(request: Request) -> JSONResponse:
    return ok(scheduler_ctl.status(_settings(request)))


@router.post("/scheduler/start", summary="启动调度器", response_description="启动结果")
def api_scheduler_start(request: Request) -> JSONResponse:
    started, message = scheduler_ctl.start(_settings(request), source="page")
    if not started:
        return fail(409, "scheduler_busy", message)
    return ok({"running": True, "message": message, "state": scheduler_ctl.status(_settings(request))})


@router.post("/scheduler/stop", summary="停止调度器", response_description="停止结果")
def api_scheduler_stop(request: Request) -> JSONResponse:
    stopped, message = scheduler_ctl.stop()
    if not stopped:
        return fail(409, "scheduler_not_running", message)
    return ok({"running": False, "message": message, "state": scheduler_ctl.status(_settings(request))})
