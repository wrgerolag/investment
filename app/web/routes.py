"""旧 Jinja2 看板已退役（页面 GET 处理器全部重定向到 /app/，见 app/web/app.py 的 legacy_router）。

本模块现在只保留：

* ``build_templates``：模板环境（必须按 UTF-8 读取，否则 Windows 中文环境会乱码），
  仍被 ``app.py`` 与测试使用。
* 少量只读 JSON 接口，部分被新前端 SPA 复用：
  ``/api/health``、``/api/score``、``/api/positions``、``/api/reports``、
  ``/api/quality``、``/api/calendar/today``、``/api/deepen/status``。
* 被 ``api_pages`` / ``api_evidence`` 复用的辅助函数：
  ``_f``、``_rolling_mean``、``_load_action_plans``、``_load_sync_states``。

旧看板的页面处理器、表单 POST、``render`` 与页面专属辅助函数已整体删除。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape
from loguru import logger
from sqlalchemy import bindparam, text

from app import __version__
from app.config import AppSettings
from app.db import read_df

#: 模板与静态资源目录
WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

router = APIRouter()


def build_templates() -> Jinja2Templates:
    """构建 Jinja2 模板环境。

    **必须显式指定 UTF-8**：Windows 上 Jinja2 默认用 `locale.getpreferredencoding()`
    （中文系统是 GBK）读取模板文件，而模板是 UTF-8 保存的，
    结果导航栏品牌名之类的文字会变成乱码。
    """
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    loader = FileSystemLoader(str(TEMPLATES_DIR), encoding="utf-8")
    env = Environment(
        loader=loader,
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    return Jinja2Templates(env=env)


def settings_of(request: Request) -> AppSettings:
    return request.app.state.settings


def safe(fn: Any, default: Any = None) -> Any:
    """执行数据准备函数，异常时返回默认值并记录（调用方不因此 500）。"""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"数据准备失败：{type(exc).__name__}: {exc}")
        return default


def _f(value: Any, digits: int = 4) -> float | None:
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _rolling_mean(values: list[float | None], window: int) -> list[float | None]:
    out: list[float | None] = []
    for i in range(len(values)):
        if i + 1 < window:
            continue
        chunk = [v for v in values[i + 1 - window : i + 1] if v is not None]
        out.append(round(sum(chunk) / len(chunk), 4) if len(chunk) == window else None)
    return out


# ---------------------------------------------------------------------------
# 只读 JSON API（部分被新前端 SPA 复用）
# ---------------------------------------------------------------------------


@router.get("/api/health")
def api_health(request: Request) -> JSONResponse:
    """健康检查：进程存活 + 数据库连通性。"""
    from app.db import test_connection

    settings = settings_of(request)
    info = safe(lambda: test_connection(settings=settings), {"error": "数据库不可用"})
    return JSONResponse({"ok": "error" not in info, "version": __version__, "database": info})


@router.get("/api/score")
def api_score(request: Request, days: int = 250) -> JSONResponse:
    """市场温度历史。"""
    from app.analysis import market_score_history

    return JSONResponse(safe(lambda: market_score_history(settings_of(request), days=days), []))


@router.get("/api/positions")
def api_positions(request: Request) -> JSONResponse:
    """持仓 JSON。"""
    from app.analysis import position_views

    result = safe(lambda: position_views(settings_of(request)))
    if result is None:
        return JSONResponse({"error": {"code": "positions_unavailable", "message": "持仓读取失败"}}, status_code=503)
    views, total = result
    return JSONResponse(
        {
            "total_value": total,
            "positions": [json.loads(v.model_dump_json()) for v in views],
        }
    )


def _json(payload: Any) -> Response:
    """把含 date / datetime / Decimal 的结构安全地序列化成 JSON 响应。

    为什么不能写 ``JSONResponse(payload, default=str)``：
    Starlette 的 ``JSONResponse`` **没有** ``default`` 参数（它内部固定用
    ``json.dumps(..., default=None)``）。这样写会在序列化前就抛
    ``TypeError: unexpected keyword argument 'default'``，接口**永远 500**：

        实测 2026-11-16 GET /api/reports/2026-11-16 -> 500
        TypeError: JSONResponse.__init__() got an unexpected keyword argument 'default'

    正确做法是自己 dump 再包一层 Response；``ensure_ascii=False`` 让中文
    在 curl / 日志里可读。
    """
    return Response(
        content=json.dumps(payload, ensure_ascii=False, default=str),
        media_type="application/json",
    )


@router.get("/api/reports/{trade_date}")
def api_report(request: Request, trade_date: str) -> Response:
    """指定日期日报（结构化）。"""
    from app.analysis import load_report

    try:
        target = date.fromisoformat(trade_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD") from exc
    payload = safe(lambda: load_report(settings_of(request), target))
    if payload is None:
        raise HTTPException(status_code=404, detail=f"没有 {trade_date} 的日报")
    return _json(payload)


@router.get("/api/quality")
def api_quality(request: Request, days: int = 90) -> Response:
    """数据质量报告（默认只看最近 90 天）。

    **不能全量扫**：870 万行上 `check_data_quality()` 要 39 秒以上，
    「缺失交易日」那条 `lag()` 窗口还带相关子查询，实测接口 60 秒都返回不了
    ——调用方只能看到"一直转圈"。设置页真正需要的只是"最近这批数据健康吗"，
    90 天窗口约 2 秒。要全量体检请用 CLI `afc quality`（那里没有 HTTP 超时）。
    """
    from app.db import check_data_quality

    recent = max(7, min(int(days), 3650))
    return _json(safe(lambda: check_data_quality(recent_days=recent), {}))


@router.get("/api/calendar/today")
def api_calendar_today(request: Request) -> JSONResponse:
    """今天是否交易日 + 最近交易日。"""
    from app.data.calendar import get_calendar

    def load() -> dict[str, Any]:
        calendar = get_calendar()
        today = date.today()
        return {
            "today": today.isoformat(),
            "is_trading_day": calendar.is_trading_day(today),
            "latest_trading_day": str(calendar.latest_open_on_or_before(today)),
            "source": calendar.source,
        }

    return JSONResponse(safe(load, {"error": "日历不可用"}))


@router.get("/api/deepen/status", response_class=JSONResponse)
def api_deepen_status(request: Request) -> JSONResponse:
    """补深进度（JSON）。

    **必须声明 charset=utf-8**：不声明时有些客户端按 latin-1 解码中文，
    页面上会出现乱码（实测踩到）。
    """
    from app.web.jobs import deepen_jobs

    settings = settings_of(request)
    return JSONResponse(
        deepen_jobs.status(settings).to_dict(),
        media_type="application/json; charset=utf-8",
    )


# ---------------------------------------------------------------------------
# 辅助函数（被 api_pages / api_evidence 复用）
# ---------------------------------------------------------------------------


def _load_action_plans(
    settings: AppSettings,
    days: int = 7,
    limit: int = 80,
    asset_types: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """读已落库的方案，供页面展示与逐条跟踪。

    Args:
        asset_types: 只保留这些资产类型（`stock` / `etf` / `fund`）的方案；
            None = 全部。直接读 `action_plan.asset_type`——**不能靠 code
            反查 universe**：六位代码在基金与股票之间会重码（如 000411
            既是景顺长城优质成长股票A，也是 A 股英特集团），按 code join
            会把基金方案漏到选股页。

    注意：库里的 NULL 经 pandas 会变成 NaN，模板里做算术会打印 nan，
    所以这里先统一过 `finite()` 转成 None。
    """
    from app.utils.numbers import finite

    where = ["plan_date >= current_date - :days"]
    params: dict[str, Any] = {"days": days, "limit": limit}
    binds = []
    if asset_types:
        where.append("asset_type IN :asset_types")
        params["asset_types"] = [str(t) for t in asset_types]
        binds.append(bindparam("asset_types", expanding=True))

    sql = text(
        """
        SELECT plan_date, action, code, name, category, amount, suggested_weight,
               current_weight, dca_period, dca_amount, dca_times, trigger_value,
               stop_loss, take_profit, score, reason, risk, status
        FROM action_plan
        WHERE """
        + " AND ".join(where)
        + """
        ORDER BY plan_date DESC, priority DESC, code
        LIMIT :limit
        """
    )
    if binds:
        sql = sql.bindparams(*binds)

    frame = read_df(sql, params)
    rows = frame.to_dict("records") if not frame.empty else []
    # 019：卡片标题是「当前可执行方案」，已取消/过期/跳过的方案不能再
    # 与 pending 同列且视觉无区分。用 Python 侧过滤，SQLite 镜像缺列也安全。
    _terminal = {"cancelled", "expired", "skipped"}
    rows = [
        row for row in rows
        if str(row.get("status") or "pending").lower() not in _terminal
    ]
    for row in rows:
        for key in (
            "amount", "suggested_weight", "current_weight", "dca_amount",
            "dca_times", "trigger_value", "stop_loss", "take_profit", "score",
        ):
            row[key] = finite(row.get(key))
    return rows


def _load_sync_states(settings: AppSettings, limit: int = 60) -> list[dict[str, Any]]:
    frame = read_df(
        text(
            """
            SELECT code, data_type, adjust, last_date, last_success_at, retry_count, last_error
            FROM sync_state ORDER BY data_type, code LIMIT :limit
            """
        ),
        {"limit": limit},
    )
    return frame.to_dict("records") if not frame.empty else []


__all__ = ["router", "build_templates", "TEMPLATES_DIR", "STATIC_DIR"]
