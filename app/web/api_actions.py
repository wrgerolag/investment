"""手动操作台的 REST 出口：把原来只能敲命令的动作变成按钮。

设计取舍
--------
1. 所有动作走同一个单线程执行器（`action_job`）：补数在写 daily_bars，模拟仓
   同时在读——并发就是脏数据。宁可让用户排队。
2. 目录（GET /api/actions）由后端给出，字段与参数都在这里定义，前端只负责渲染；
   新增动作不需要改前端。
3. 长动作一律 202 + 轮询，不在请求里等：浏览器 30 秒超时会让人以为失败了。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.web.action_job import ActionBusy, action_job
from app.web.api import fail, ok
from app.web.api_bt import _clean, _deep
from app.web.api_pages import _internal_error

router = APIRouter(prefix="/api", tags=["actions"])

# ---------------------------------------------------------------------------
# 参数定义（前端据此渲染表单）
# ---------------------------------------------------------------------------

P_DATE = {"name": "start", "label": "起点", "kind": "date", "required": True, "help": "YYYY-MM-DD"}
P_END = {"name": "end", "label": "终点", "kind": "date", "required": True, "help": "YYYY-MM-DD"}
P_RUN_ID = {"name": "run_id", "label": "运行 ID", "kind": "text", "required": True, "help": "bt_run 主键"}
P_SAVE = {
    "name": "save",
    "label": "写入交易计划表",
    "kind": "bool",
    "default": True,
    "help": "写入后 Web 计划页与模拟仓跟单都能看到",
}


def _to_date(value: Any, name: str) -> date:
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{name} 不能为空（YYYY-MM-DD）")
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{name} 不是合法日期：{text}") from exc


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------


def _data_fill(params: dict[str, Any]) -> dict[str, Any]:
    from app.config import load_settings
    from app.data.daily_fill import fill_day

    settings = load_settings()
    summary = fill_day(
        settings,
        None,
        force=bool(params.get("force")),
        etf=True,
        index=True,
        factors=True,
        lifecycle=True,
    )
    return _clean(summary)


def _data_health(params: dict[str, Any]) -> dict[str, Any]:
    from app.config import load_settings
    from app.data.health import collect, write_report

    settings = load_settings()
    summary = collect(settings, since_days=int(params.get("since_days") or 60))
    md_path, json_path = write_report(summary)
    return {
        "verdict": summary.get("verdict"),
        "issues": summary.get("issues") or [],
        "elapsed_seconds": summary.get("elapsed_seconds"),
        "report_md": str(md_path),
        "report_json": str(json_path),
    }


def _data_update(_params: dict[str, Any]) -> dict[str, Any]:
    from app.config import load_settings
    from app.scheduler.jobs import job_update_market_data

    settings = load_settings()
    result = job_update_market_data(settings)
    return _clean(result or {"status": "skipped"})


def _data_universe(_params: dict[str, Any]) -> dict[str, Any]:
    from app.config import load_settings
    from app.data.universe import sync_stock_universe_from_bars

    settings = load_settings()
    saved = sync_stock_universe_from_bars(settings)
    return {"saved": saved}


# ---------------------------------------------------------------------------
# ETF 条件单
# ---------------------------------------------------------------------------


def _etf_plan(params: dict[str, Any]) -> dict[str, Any]:
    from app.analysis.etf_plan import (
        build_etf_plan,
        effective_equity,
        render_report,
        save_etf_plan,
        write_daily_report,
    )
    from app.config import load_settings

    settings = load_settings()
    equity = float(params.get("equity") or 0.0) or effective_equity(settings)
    report = build_etf_plan(settings, equity=equity)
    saved = 0
    if bool(params.get("save", True)) and (report.buys or report.sells):
        saved = save_etf_plan(settings, report)
    text = "\n".join(render_report(report))
    path = write_daily_report(report) if report.daily else None
    return {
        "as_of": report.as_of.isoformat(),
        "headline": report.headline,
        "rebalance_day": report.rebalance_day,
        "gate": report.gate,
        "regime": report.regime,
        "equity": report.equity,
        "cash": report.cash,
        "cash_parking": report.cash_parking,
        "fallbacks": [_clean(a.fallback) for a in report.fallbacks],
        "fallback_amount": round(report.fallback_amount, 2),
        "gross": report.gross,
        "k_target": report.k_target,
        "actions": [_clean(a.to_dict()) for a in report.actions],
        "saved": saved,
        "daily_report": str(path) if path else None,
        "text": text,
    }


def _etf_daily(_params: dict[str, Any]) -> dict[str, Any]:
    from app.analysis.etf_plan import (
        build_etf_plan,
        effective_equity,
        save_etf_plan,
        write_daily_report,
    )
    from app.config import load_settings

    settings = load_settings()
    report = build_etf_plan(settings, daily=True, equity=effective_equity(settings))
    path = write_daily_report(report)
    saved = 0
    if report.buys or report.sells:
        saved = save_etf_plan(settings, report)
    return {
        "as_of": report.as_of.isoformat(),
        "headline": report.headline,
        "rebalance_day": report.rebalance_day,
        "cash_parking": report.cash_parking,
        "fallbacks": [_clean(a.fallback) for a in report.fallbacks],
        "fallback_amount": round(report.fallback_amount, 2),
        "actions": len(report.buys) + len(report.sells),
        "saved": saved,
        "path": str(path),
    }


# ---------------------------------------------------------------------------
# 模拟仓 / 计划 / 纸面台账
# ---------------------------------------------------------------------------


def _sim_update(_params: dict[str, Any]) -> dict[str, Any]:
    from app.config import load_settings
    from app.scheduler.jobs import job_sim_update

    settings = load_settings()
    result = job_sim_update(settings)
    return _clean(result or {"status": "skipped"})


def _plan_generate(_params: dict[str, Any]) -> dict[str, Any]:
    from app.config import load_settings
    from app.scheduler.jobs import job_trade_plan

    settings = load_settings()
    result = job_trade_plan(settings)
    return _clean(result or {"status": "skipped"})


def _paper_reconcile(_params: dict[str, Any]) -> dict[str, Any]:
    from app.analysis import paper_tracking
    from app.config import load_settings

    settings = load_settings()
    catchup = paper_tracking.catch_up(settings, replay_sim=True, force=True)
    reconciliation = paper_tracking.reconcile(settings)
    return {"catch_up": _clean(catchup), "reconcile": _clean(reconciliation)}


# ---------------------------------------------------------------------------
# 回测
# ---------------------------------------------------------------------------


def _engine():
    from app.config import load_settings
    from app.db import get_engine

    return get_engine(load_settings())


def _bt_run(params: dict[str, Any]) -> dict[str, Any]:
    import json

    from app.bt.engine import run_backtest
    from app.config import load_settings
    from app.db import get_engine

    settings = load_settings()
    raw_params = params.get("params") or {}
    if isinstance(raw_params, str):
        raw_params = json.loads(raw_params) if raw_params.strip() else {}
    result = run_backtest(
        settings,
        cash=float(params.get("cash") or 1_000_000.0),
        start=_to_date(params.get("start"), "start"),
        end=_to_date(params.get("end"), "end"),
        policy=str(params.get("policy") or "etf_rotation_dynamic"),
        params=dict(raw_params),
        benchmark=str(params.get("benchmark") or "510300"),
        name=str(params.get("name") or "Web 组合回测"),
    )
    _ = get_engine
    return {
        "run_id": result.run_id,
        "status": result.status,
        "start": str(result.start),
        "end": str(result.end),
        "days": result.days,
        "equity_final": result.equity_final,
        "total_return": result.total_return,
        "summary": _clean(result.summary),
    }


def _bt_report(params: dict[str, Any]) -> dict[str, Any]:
    from app.bt.report import write_report

    paths = write_report(_engine(), str(params.get("run_id")))
    if isinstance(paths, (tuple, list)):
        return {"paths": [str(p) for p in paths]}
    return {"path": str(paths)}


def _bt_admit(params: dict[str, Any]) -> dict[str, Any]:
    from app.analysis.bt_admission import evaluate_run
    from app.config import load_settings

    settings = load_settings()
    result = evaluate_run(
        str(params.get("run_id")),
        settings,
        family=str(params.get("family")) or None,
        family_scope=str(params.get("scope") or "auto"),
        record=bool(params.get("record")),
    )
    return _deep(result)


def _bt_pbo(params: dict[str, Any]) -> dict[str, Any]:
    import pandas as pd

    from app.analysis.overfit import cscv_pbo
    from app.bt.report import list_runs, load_run

    engine = _engine()
    frame = list_runs(engine, limit=int(params.get("limit") or 200))
    if frame.empty:
        raise ValueError("还没有任何回测运行")
    frame = frame[frame["status"] == "done"].copy()
    frame["start_day"] = pd.to_datetime(frame["start_date"]).dt.strftime("%Y-%m-%d")
    frame["end_day"] = pd.to_datetime(frame["end_date"]).dt.strftime("%Y-%m-%d")
    policy = str(params.get("policy") or "").strip()
    if policy:
        frame = frame[frame["policy"] == policy]
    start = str(params.get("start") or "").strip()
    end = str(params.get("end") or "").strip()
    if start:
        frame = frame[frame["start_day"] == start]
    if end:
        frame = frame[frame["end_day"] == end]
    if frame.empty:
        raise ValueError("没有匹配的回测运行")
    key, group = max(frame.groupby(["policy", "start_day", "end_day"]), key=lambda item: len(item[1]))
    if len(group) < 2:
        raise ValueError("同窗口只有 1 次运行，无法做 CSCV（至少需要 2 个候选）")
    series: dict[str, Any] = {}
    for _, row in group.iterrows():
        try:
            _, equity, _, _ = load_run(engine, str(row["run_id"]))
        except KeyError:
            continue
        if equity.empty:
            continue
        curve = equity.set_index(pd.to_datetime(equity["trade_date"]))["equity"].astype(float)
        series[str(row["run_id"])[:8]] = curve.pct_change()
    if len(series) < 2:
        raise ValueError("可用净值曲线不足 2 条")
    returns = pd.DataFrame(series).sort_index()
    result = cscv_pbo(returns, n_blocks=int(params.get("blocks") or 10))
    result["policy"] = key[0]
    result["window"] = [key[1], key[2]]
    return _deep(result)


def _bt_reconcile(params: dict[str, Any]) -> dict[str, Any]:
    from dataclasses import asdict, is_dataclass

    from app.bt.reconcile import reconcile_run
    from app.config import load_settings

    settings = load_settings()
    result = reconcile_run(settings, run_id=str(params.get("run_id")))
    payload = asdict(result) if is_dataclass(result) else dict(result)
    return _deep(payload)


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------

ACTIONS: list[dict[str, Any]] = [
    {
        "key": "data.fill",
        "group": "数据",
        "label": "补当日行情",
        "description": "全市场快照 + ETF/指数缺口 + 复权因子 + 生命周期（收盘后跑，约 20 分钟）",
        "long": True,
        "params": [
            {
                "name": "force",
                "label": "收盘前也落库",
                "kind": "bool",
                "default": False,
                "help": "会写入未收盘价，仅调试用",
            }
        ],
        "handler": _data_fill,
    },
    {
        "key": "data.health",
        "group": "数据",
        "label": "数据体检",
        "description": "覆盖率、缺口、价格异常、因子与快照台账，出报告",
        "long": True,
        "params": [
            {"name": "since_days", "label": "异常回看天数", "kind": "int", "default": 60}
        ],
        "handler": _data_health,
    },
    {
        "key": "data.update",
        "group": "数据",
        "label": "自选池增量同步",
        "description": "按自选池逐只补历史缺口（15:30 定时任务同款）",
        "long": True,
        "params": [],
        "handler": _data_update,
    },
    {
        "key": "data.universe",
        "group": "数据",
        "label": "刷新收益快照",
        "description": "用本地不复权日线 + 阶梯因子重算标的池收益（交易计划依赖它）",
        "long": True,
        "params": [],
        "handler": _data_universe,
    },
    {
        "key": "etf.plan",
        "group": "ETF 条件单",
        "label": "生成条件单",
        "description": "按最新收盘算目标组合与买卖价，可选写入交易计划表",
        "long": False,
        "params": [
            {
                "name": "equity",
                "label": "组合权益（0 = 用设置里的预算）",
                "kind": "money",
                "default": 0,
            },
            P_SAVE,
        ],
        "handler": _etf_plan,
    },
    {
        "key": "etf.daily",
        "group": "ETF 条件单",
        "label": "生成当日报告",
        "description": "每日报告：调仓日给买卖，非调仓日只维护保护止损（明确写今日无操作）",
        "long": False,
        "params": [],
        "handler": _etf_daily,
    },
    {
        "key": "sim.update",
        "group": "模拟仓",
        "label": "推进模拟仓",
        "description": "按水位补跑各策略账户的决策与结算",
        "long": True,
        "params": [],
        "handler": _sim_update,
    },
    {
        "key": "plan.generate",
        "group": "模拟仓",
        "label": "生成股票交易计划",
        "description": "全量池就绪时生成条件单计划（不足会拒绝出结果）",
        "long": True,
        "params": [],
        "handler": _plan_generate,
    },
    {
        "key": "paper.reconcile",
        "group": "模拟仓",
        "label": "纸面台账重放",
        "description": "补齐模拟仓净值快照并回填判断结果",
        "long": True,
        "params": [],
        "handler": _paper_reconcile,
    },
    {
        "key": "bt.run",
        "group": "回测",
        "label": "运行组合回测",
        "description": "全市场资本驱动回测（长任务，结果写 bt_* 五表）",
        "long": True,
        "params": [P_DATE, P_END],
        "handler": _bt_run,
    },
    {
        "key": "bt.report",
        "group": "回测",
        "label": "导出回测报告",
        "description": "写 markdown/json/净值与成交 CSV",
        "long": False,
        "params": [P_RUN_ID],
        "handler": _bt_report,
    },
    {
        "key": "bt.admit",
        "group": "回测",
        "label": "DSR 准入判定",
        "description": "按同族/同窗口/累计三种口径算 DSR、PSR 与结论",
        "long": False,
        "params": [
            P_RUN_ID,
            {
                "name": "scope",
                "label": "族口径",
                "kind": "select",
                "default": "auto",
                "options": ["auto", "window", "family", "cumulative"],
            },
            {"name": "record", "label": "记入试验台账", "kind": "bool", "default": False},
        ],
        "handler": _bt_admit,
    },
    {
        "key": "bt.pbo",
        "group": "回测",
        "label": "过拟合概率（PBO）",
        "description": "同窗口多次运行做 CSCV，算样本内外排名退化",
        "long": False,
        "params": [
            {"name": "policy", "label": "策略（空 = 运行数最多的）", "kind": "text", "default": ""},
            {"name": "start", "label": "起点（可空）", "kind": "date", "required": False},
            {"name": "end", "label": "终点（可空）", "kind": "date", "required": False},
            {"name": "blocks", "label": "CSCV 段数", "kind": "int", "default": 10},
            {"name": "limit", "label": "最多取多少次运行", "kind": "int", "default": 200},
        ],
        "handler": _bt_pbo,
    },
    {
        "key": "bt.reconcile",
        "group": "回测",
        "label": "与模拟引擎对账",
        "description": "按成交序列重放到 SimEngine，逐日比净值与现金",
        "long": False,
        "params": [P_RUN_ID],
        "handler": _bt_reconcile,
    },
]

_BY_KEY: dict[str, dict[str, Any]] = {item["key"]: item for item in ACTIONS}


def _catalog() -> list[dict[str, Any]]:
    return [{k: v for k, v in item.items() if k != "handler"} for item in ACTIONS]


@router.get("/actions")
def list_actions(request: Request) -> JSONResponse:
    return ok({"actions": _catalog(), "groups": ["数据", "ETF 条件单", "模拟仓", "回测"]})


@router.get("/actions/status")
def action_status(request: Request) -> JSONResponse:
    return ok(action_job.status())


@router.post("/actions/{key}")
async def run_action(request: Request, key: str) -> JSONResponse:
    item = _BY_KEY.get(key)
    if item is None:
        return fail(404, "action_not_found", f"未知动作：{key}")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    raw = (body or {}).get("params") or {}
    if not isinstance(raw, dict):
        return fail(400, "invalid_params", "params 必须是对象")
    params = dict(raw)
    handler: Callable[[dict[str, Any]], dict[str, Any]] = item["handler"]
    label = str(item["label"])
    try:
        state = action_job.start(key, label, handler, params=params)
    except ActionBusy as exc:
        return fail(409, "action_busy", str(exc))
    except Exception as error:  # noqa: BLE001
        return _internal_error(f"actions.{key}", error)
    return JSONResponse(status_code=202, content={"data": state, "meta": {"started": True}})


__all__ = ["router", "ACTIONS"]

