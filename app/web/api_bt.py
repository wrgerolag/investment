"""全市场回测的 REST 出口。

四个取舍：
1. 列表只回 summary（引擎已算好的指标），不碰 bt_equity 全表——页面首屏要快。
2. 明细单独一条接口，按需返回净值曲线与成交；曲线是前端画图必需的，成交默认限 500 行。
3. 跑回测走后台线程 + 轮询（bt_job 单例），与 lab_job 同一套模式：
   分钟级任务同步等会被浏览器超时误判成失败。
4. 准入判定（DSR）只读已写入的指标，毫秒级，同步返回；record=true 才登记 trial。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.web.api import fail, ok
from app.web.api_pages import _internal_error, _settings
from app.web.bt_job import bt_job

router = APIRouter(prefix="/api", tags=["bt"])

_TRADE_LIMIT = 500


def _clean(value: Any) -> Any:
    """把 numpy / pandas 标量转成 JSON 友好的值。"""
    if value is None:
        return None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return None if np.isnan(value) else float(value)
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return pd.Timestamp(value).date().isoformat()
    if isinstance(value, float) and np.isnan(value):
        return None
    return value


def _deep(value: Any) -> Any:
    """递归清理 dict/list 里的日期、numpy 与 NaN。"""
    if isinstance(value, dict):
        return {key: _deep(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_deep(item) for item in value]
    return _clean(value)


def _records(frame: pd.DataFrame | None, *, limit: int | None = None) -> list[dict[str, Any]]:
    if frame is None or frame.empty:
        return []
    data = frame.head(limit) if limit else frame
    out: list[dict[str, Any]] = []
    for row in data.to_dict("records"):
        out.append({key: _clean(value) for key, value in row.items()})
    return out


@router.get("/bt/policies")
def bt_policies() -> JSONResponse:
    """可用策略族与其默认资产类型。"""
    from app.bt.policy import POLICIES

    rows = []
    for name, cls in POLICIES.items():
        instance = cls() if isinstance(cls, type) else cls
        rows.append(
            {
                "name": name,
                "asset_types": sorted(getattr(instance, "default_asset_types", []) or []),
                "params": dict(getattr(instance, "params", {}) or {}),
            }
        )
    return ok(rows)


@router.get("/bt/runs")
def bt_runs(request: Request, limit: int = 20) -> JSONResponse:
    """最近的回测运行（摘要指标，不含曲线与成交）。"""
    settings = _settings(request)
    try:
        from app.bt import report as bt_report
        from app.db import get_engine

        frame = bt_report.list_runs(get_engine(settings), limit=max(1, min(limit, 200)))
        return ok(_records(frame))
    except Exception as error:  # noqa: BLE001
        return _internal_error("bt.runs", error)


def _detail(settings: Any, run_id: str, *, trade_limit: int = _TRADE_LIMIT) -> dict[str, Any]:
    from app.bt import report as bt_report
    from app.db import get_engine

    engine = get_engine(settings)
    meta, equity, trades, holdings = bt_report.load_run(engine, run_id)
    metrics = bt_report.compute_metrics(meta, equity, trades, holdings)
    curve = _records(
        equity.assign(
            trade_date=[pd.Timestamp(day).date().isoformat() for day in equity["trade_date"]]
        )
    )
    return {
        "meta": _deep(meta),
        "metrics": _deep(metrics),
        "equity": curve,
        "trades": _records(trades, limit=trade_limit),
        "trade_count": 0 if trades is None else int(len(trades)),
        "holdings": _records(holdings, limit=trade_limit),
    }


@router.get("/bt/runs/{run_id}")
def bt_run_detail(request: Request, run_id: str, trade_limit: int = _TRADE_LIMIT) -> JSONResponse:
    """一次回测的完整明细：元数据 + 指标 + 净值曲线 + 成交。"""
    settings = _settings(request)
    try:
        return ok(_detail(settings, run_id, trade_limit=max(1, min(trade_limit, 5000))))
    except KeyError as error:
        return fail(404, "run_not_found", str(error))
    except Exception as error:  # noqa: BLE001
        return _internal_error("bt.run_detail", error)


@router.post("/bt/runs/{run_id}/report")
def bt_run_report(request: Request, run_id: str) -> JSONResponse:
    """导出 Markdown / JSON / CSV 三件套。"""
    settings = _settings(request)
    try:
        from app.bt.report import write_report
        from app.db import get_engine

        files = write_report(get_engine(settings), run_id)
        return ok({"files": [str(path) for path in files]})
    except KeyError as error:
        return fail(404, "run_not_found", str(error))
    except Exception as error:  # noqa: BLE001
        return _internal_error("bt.run_report", error)


@router.get("/bt/compare")
def bt_compare(request: Request, ids: str = "", limit: int = 8) -> JSONResponse:
    """多次运行的关键指标对比（ids 用逗号分隔；空 = 最近几次）。"""
    settings = _settings(request)
    try:
        from app.bt.report import compare_runs
        from app.db import get_engine

        run_ids = [item.strip() for item in ids.split(",") if item.strip()] or None
        frame = compare_runs(get_engine(settings), run_ids, limit=max(1, min(limit, 50)))
        return ok(_records(frame) if isinstance(frame, pd.DataFrame) else _deep(frame))
    except Exception as error:  # noqa: BLE001
        return _internal_error("bt.compare", error)


@router.post("/bt/runs/{run_id}/admit")
def bt_run_admit(request: Request, run_id: str, family: str = "", n_trials: int = 0, record: bool = False) -> JSONResponse:
    """DSR / 三态准入判定（只读已有指标）。"""
    settings = _settings(request)
    try:
        from app.analysis.bt_admission import evaluate_run

        result = evaluate_run(
            run_id,
            settings,
            family=family or None,
            n_trials=n_trials or None,
            record=record,
        )
        return ok(result)
    except KeyError as error:
        return fail(404, "run_not_found", str(error))
    except Exception as error:  # noqa: BLE001
        return _internal_error("bt.run_admit", error)


@router.get("/bt/run/status")
def bt_run_status() -> JSONResponse:
    """后台回测状态（前端轮询这个）。"""
    return ok(bt_job.status())


@router.post("/bt/run")
def bt_run_start(
    request: Request,
    start: date,
    end: date,
    policy: str = "etf_rotation_dynamic",
    params: str = "",
    cash: float = 1_000_000.0,
    benchmark: str = "510300",
    name: str = "",
    participation: float = 0.05,
    allow_holdout: bool = False,
    purpose: str = "",
    etf_plan_defaults: bool = False,
) -> JSONResponse:
    """启动一次后台回测。params 传 JSON 字符串。"""
    import json as _json

    settings = _settings(request)
    try:
        parsed = _json.loads(params) if params.strip() else {}
    except ValueError as error:
        return fail(400, "invalid_params", f"params 不是合法 JSON：{error}")
    try:
        snapshot = bt_job.start(
            settings,
            start=start,
            end=end,
            policy=policy,
            params=parsed,
            cash=cash,
            benchmark=benchmark,
            name=name,
            participation=participation,
            etf_plan_defaults=etf_plan_defaults, allow_holdout=allow_holdout, purpose=purpose,
        )
        return ok(snapshot)
    except ValueError as error:
        return fail(400, "invalid_backtest_request", str(error))
    except RuntimeError as error:
        return fail(409, "bt_busy", str(error))
    except Exception as error:  # noqa: BLE001
        return _internal_error("bt.run_start", error)
