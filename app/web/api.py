"""新前端（React SPA）用的 JSON API —— 只做 **P0 跑通壳** 需要的那一小撮。

与 `app/web/routes.py` 的分工
=============================
* `routes.py`：现有 Jinja2 看板的页面路由（表单 POST + 303 重定向），保持不变；
* 本模块：JSON 进、JSON 出，统一信封，**不渲染任何 HTML**。
  两者并行存在，属于设计规范里的「双轨过渡」。

本次范围（设计与后端对齐的 P0 清单）
====================================
::

    GET    /api/freshness          每页常驻的数据新鲜度横幅
    GET    /api/trades             成交流水（分页 + 按代码/方向过滤）
    POST   /api/positions/trade    录成交（JSON 版，替代表单版）
    POST   /api/positions/adjust   人工校准持仓金额（不写成交流水）
    DELETE /api/trades/{id}        撤销成交（toast 的"撤销"按钮）
    GET    /api/plans              交易计划列表（含兑现追踪字段）
    POST   /api/plans/{id}/track   标记已执行 + 回填成交价
    GET    /api/events             SSE：长任务进度 + 数据更新广播
    POST   /api/shutdown           页面「退出服务」：停止本地进程（仅回环）

行情 K 线、信号、基金筛选、回测、模拟仓、选股选基属于 Phase 2/3 页面，
**本次不实现**（现有 Jinja2 页面继续可用）。

信封（与设计规范 9.3 一致）
===========================
成功::

    {"data": ..., "meta": {"server_time": "...", "version": "...", ...}}

失败::

    {"error": {"code": "not_found", "message": "...", "details": {...}}}

**故意不使用 `HTTPException`**：FastAPI 会把它渲染成 `{"detail": ...}`，
前端就得为两类错误写两套解析。所有错误统一走 `fail()`。
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from loguru import logger
from pydantic import BaseModel
from sqlalchemy import bindparam, text

from app import __version__
from app.config import AppSettings, normalize_code
from app.db import fetch_scalar, get_engine, read_df
from app.utils.numbers import finite

router = APIRouter(prefix="/api", tags=["api"])

#: 分页上限。前端 DataTable 一页最多 200 行，再大就是前端该自己分页了。
MAX_PAGE_SIZE = 500

#: 交易计划一次性最多返回多少行（防止 days 参数开太大把页面拖死）
MAX_PLAN_ROWS = 500


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _meta(**extra: Any) -> dict[str, Any]:
    return {"server_time": _now_iso(), "version": __version__, **extra}


def ok(data: Any, *, meta: dict[str, Any] | None = None, status_code: int = 200) -> JSONResponse:
    """成功响应（统一信封）。"""
    return JSONResponse(
        {"data": data, "meta": _meta(**(meta or {}))},
        status_code=status_code,
        media_type="application/json; charset=utf-8",
    )


def fail(
    status_code: int,
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    """失败响应（统一信封）。"""
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = details
    return JSONResponse(
        {"error": error},
        status_code=status_code,
        media_type="application/json; charset=utf-8",
    )


def _settings(request: Request) -> AppSettings:
    return request.app.state.settings


# ---------------------------------------------------------------------------
# 数据新鲜度（每页常驻横幅）
# ---------------------------------------------------------------------------


@router.get("/freshness")
def api_freshness(request: Request) -> JSONResponse:
    """本地行情到哪一天、落后几个交易日、横幅该是什么颜色。

    返回 `level`（ok/warn/stale/unknown）与 `lag_trading_days`，
    前端据此渲染横幅三态；`message` 是给用户看的整句中文。
    本接口是**排名层**（全市场快照）软闸，stale 态固定包含
    `RANKING_STALE_DISCLAIMER`（排名与区间收益结论建立在旧快照上），
    并说明交易计划另有执行层硬闸、不随本告警冻结。

    `execution` 是同一形状的**执行层**快照（持仓 / 在途条件单 / 模拟仓 / 候选）。
    P0-G：页面「生成计划」按钮的禁用判据必须用它，不能用排名层 level——
    否则横幅说"不冻结"、按钮却灰着，用户无从下手。
    """
    from app.data.freshness import check_freshness, execution_payload

    settings = _settings(request)
    try:
        snap = check_freshness(settings).to_dict()
    except Exception as exc:  # noqa: BLE001 - 查不出来要能解释，而不是 500 白屏
        logger.warning(f"[API] 读取数据新鲜度失败：{exc}")
        return fail(503, "db_unavailable", f"无法读取数据新鲜度：{exc}")

    snap["execution"] = execution_payload(settings)
    snap["as_of"] = str(date.today())
    return ok(snap)


# ---------------------------------------------------------------------------
# 成交流水
# ---------------------------------------------------------------------------


def _trade_filters(code: str, side: str) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if code:
        clauses.append("code = :code")
        params["code"] = code
    if side:
        clauses.append("side = :side")
        params["side"] = side
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _trade_item(row: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    """把一行成交流水转成前端可直接用的形状（数值过 `finite`，日期转字符串）。"""
    code = str(row.get("code") or "")
    return {
        "id": int(row["id"]),
        "code": code,
        "name": names.get(code) or None,
        "trade_date": str(row.get("trade_date") or ""),
        "side": str(row.get("side") or ""),
        "price": finite(row.get("price")),
        "shares": finite(row.get("shares")),
        "fee": finite(row.get("fee")),
        "amount": finite(row.get("amount")),
        "notes": row.get("notes") or None,
        # 019：SQL 取了这 4 列却没映射到响应，F03 归因/滑点信息双向丢失。
        "plan_id": row.get("plan_id"),
        "suggested_price": finite(row.get("suggested_price")),
        "slippage_pct": finite(row.get("slippage_pct")),
        "exec_source": row.get("exec_source"),
    }


def _names_of(settings: AppSettings, codes: list[str]) -> dict[str, str]:
    """批量取中文名。同一代码可能有多条（股票+基金），取第一个非空名即可。"""
    if not codes:
        return {}
    try:
        frame = read_df(
            text("SELECT code, name FROM instruments WHERE code IN :codes").bindparams(
                bindparam("codes", expanding=True)
            ),
            {"codes": codes},
            engine=get_engine(settings),
        )
    except Exception as exc:  # noqa: BLE001 - 名称只是锦上添花，取不到不能影响流水
        logger.debug(f"[API] 读取标的名失败（忽略）：{exc}")
        return {}
    names: dict[str, str] = {}
    for record in frame.to_dict("records"):
        code = str(record.get("code") or "")
        name = record.get("name")
        if code and name and code not in names:
            names[code] = str(name)
    return names


@router.get("/trades")
def api_trades(
    request: Request,
    limit: int = 50,
    offset: int = 0,
    code: str = "",
    side: str = "",
) -> JSONResponse:
    """成交流水（按成交日倒序，分页）。

    `meta` 里带 `total`，前端据此算总页数；`limit` 上限 500 行。
    """
    if not 1 <= limit <= MAX_PAGE_SIZE:
        return fail(400, "bad_request", f"limit 必须在 1..{MAX_PAGE_SIZE} 之间", details={"limit": limit})
    if offset < 0:
        return fail(400, "bad_request", "offset 不能为负", details={"offset": offset})
    side = (side or "").strip().lower()
    if side and side not in ("buy", "sell"):
        return fail(400, "bad_request", "side 只能是 buy / sell", details={"side": side})

    settings = _settings(request)
    where, params = _trade_filters(normalize_code(code) if code else "", side)
    engine = get_engine(settings)
    try:
        total = int(
            fetch_scalar(
                text(f"SELECT count(*) FROM trades{where}"),  # noqa: S608 - where 由本模块构造
                params,
                engine=engine,
            )
            or 0
        )
        frame = read_df(
            text(
                f"""
                SELECT id, code, trade_date, side, price, shares, fee, amount, notes,
                       plan_id, suggested_price, slippage_pct, exec_source
                FROM trades{where}
                ORDER BY trade_date DESC, id DESC
                LIMIT :limit OFFSET :offset
                """  # noqa: S608 - 同上
            ),
            {**params, "limit": limit, "offset": offset},
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[API] 读取成交流水失败：{exc}")
        return fail(503, "db_unavailable", f"读取成交流水失败：{exc}")

    rows = frame.to_dict("records") if not frame.empty else []
    names = _names_of(settings, [str(r["code"]) for r in rows])
    return ok(
        [_trade_item(row, names) for row in rows],
        meta={"total": total, "limit": limit, "offset": offset, "has_more": offset + len(rows) < total},
    )


@router.post("/positions/trade", status_code=201)
def api_record_trade(request: Request, payload: dict[str, Any]) -> JSONResponse:
    """录入一笔成交（**只记录，程序不下单**）。

    成功后返回 `trade_id`：前端 toast 的「撤销」就是
    `DELETE /api/trades/{trade_id}`，所以这个 id 必须有。
    """
    from app.analysis import record_trade

    settings = _settings(request)

    raw_code = str(payload.get("code") or "").strip()
    if not raw_code:
        return fail(400, "bad_request", "code 不能为空")
    side = str(payload.get("side") or "").strip().lower()
    if side not in ("buy", "sell"):
        return fail(400, "bad_request", "side 只能是 buy / sell", details={"side": side})

    try:
        shares = float(payload.get("shares"))
        price = float(payload.get("price"))
        fee = float(payload.get("fee") or 0.0)
    except (TypeError, ValueError):
        return fail(400, "bad_request", "shares / price / fee 必须是数字")
    if shares <= 0:
        return fail(400, "bad_request", "shares 必须为正数", details={"shares": shares})
    if price < 0:
        return fail(400, "bad_request", "price 不能为负", details={"price": price})
    if fee < 0:
        return fail(400, "bad_request", "fee 不能为负", details={"fee": fee})

    when: date | None = None
    raw_date = str(payload.get("trade_date") or "").strip()
    if raw_date:
        try:
            when = date.fromisoformat(raw_date)
        except ValueError:
            return fail(
                400, "bad_request", "trade_date 格式应为 YYYY-MM-DD", details={"trade_date": raw_date}
            )

    asset_type = payload.get("asset_type")
    if asset_type is not None and str(asset_type) == "fund":
        return fail(400, "fund_disabled", "场外基金已停用（ETF-only），不再支持买卖 / 调仓")
    if asset_type is not None and str(asset_type) not in ("stock", "etf", "index"):
        return fail(400, "bad_request", "asset_type 只能是 stock/etf/index")

    notes = payload.get("notes")
    notes = str(notes).strip()[:500] if notes else None

    # F03：可选关联计划。前端选中计划后会自动带出建议价（entry_limit）。
    plan_id: int | None = None
    raw_plan_id = payload.get("plan_id")
    if raw_plan_id not in (None, "", 0, "0"):
        try:
            plan_id = int(raw_plan_id)
        except (TypeError, ValueError):
            return fail(400, "bad_request", "plan_id 必须是整数", details={"plan_id": raw_plan_id})
    suggested_price: float | None = None
    if payload.get("suggested_price") not in (None, ""):
        try:
            suggested_price = float(payload["suggested_price"])
        except (TypeError, ValueError):
            return fail(400, "bad_request", "suggested_price 必须是数字")

    from app.analysis.portfolio import PlanMismatchError

    try:
        result = record_trade(
            settings,
            code=normalize_code(raw_code),
            side=side,
            shares=shares,
            price=price,
            fee=fee,
            trade_date=when,
            asset_type=str(asset_type) if asset_type else None,
            notes=notes,
            plan_id=plan_id,
            suggested_price=suggested_price,
        )
    except PlanMismatchError as exc:
        return fail(409, "plan_mismatch", str(exc), details={"plan_id": plan_id})
    except LookupError as exc:
        return fail(404, "not_found", str(exc), details={"plan_id": plan_id})
    except ValueError as exc:
        return fail(400, "bad_request", str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[API] 录入成交失败：{exc}")
        return fail(503, "db_unavailable", f"录入成交失败：{exc}")

    return ok(result, status_code=201)


@router.post("/positions/adjust")
def api_adjust_position(request: Request, payload: dict[str, Any]) -> JSONResponse:
    """人工校准单只持仓的金额/份额（**不写成交流水**，程序不下单）。

    `market_value` 与 `shares` 二选一；`price` 省略时用最新行情折算，
    取不到会退回原成本价并在响应里给出 `warnings`。返回 `before` 状态，
    前端「撤销」用原值再做一次反向校准（不能走删流水回滚）。
    """
    from app.analysis import adjust_position

    settings = _settings(request)

    raw_code = str(payload.get("code") or "").strip()
    if not raw_code:
        return fail(400, "bad_request", "code 不能为空")
    if ("market_value" in payload) == ("shares" in payload):
        return fail(400, "bad_request", "market_value 与 shares 必须且只能提供一个")

    numbers: dict[str, float | None] = {}
    for key in ("market_value", "shares", "cost_amount", "price"):
        if key not in payload or payload[key] is None or payload[key] == "":
            numbers[key] = None
            continue
        try:
            numbers[key] = float(payload[key])
        except (TypeError, ValueError):
            return fail(400, "bad_request", f"{key} 必须是数字")
        value = numbers[key]
        assert value is not None
        if not math.isfinite(value):
            return fail(400, "bad_request", f"{key} 必须是有限数字")
        if key == "price" and value <= 0:
            return fail(400, "bad_request", "price 必须为正数", details={"price": value})
        if key != "price" and value < 0:
            return fail(400, "bad_request", f"{key} 不能为负", details={key: value})

    asset_type = payload.get("asset_type")
    if asset_type is not None and str(asset_type) == "fund":
        return fail(400, "fund_disabled", "场外基金已停用（ETF-only），不再支持买卖 / 调仓")
    if asset_type is not None and str(asset_type) not in ("stock", "etf", "index"):
        return fail(400, "bad_request", "asset_type 只能是 stock/etf/index")

    note = str(payload.get("note") or "").strip()[:200] or None

    try:
        result = adjust_position(
            settings,
            code=normalize_code(raw_code),
            market_value=numbers["market_value"],
            shares=numbers["shares"],
            cost_amount=numbers["cost_amount"],
            price=numbers["price"],
            asset_type=str(asset_type) if asset_type else None,
            note=note,
        )
    except ValueError as exc:
        return fail(400, "bad_request", str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[API] 校准持仓失败：{exc}")
        return fail(503, "db_unavailable", f"校准持仓失败：{exc}")

    return ok(result)


@router.delete("/trades/{trade_id}")
def api_delete_trade(request: Request, trade_id: int) -> JSONResponse:
    """撤销一笔成交：**删流水 + 把持仓回滚到成交之前**。

    这是前端 toast「撤销」的落地接口，所以必须真的把账算回去，
    不能只删一行流水（否则持仓会留下无法解释的偏差）。
    """
    from app.analysis import delete_trade

    settings = _settings(request)
    try:
        result = delete_trade(settings, trade_id)
    except LookupError as exc:
        return fail(404, "not_found", str(exc))
    except ValueError as exc:
        # 反推成本会失真的情况，宁可拒绝也不给出一个错误的成本
        return fail(409, "conflict", str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[API] 撤销成交 #{trade_id} 失败：{exc}")
        return fail(503, "db_unavailable", f"撤销成交失败：{exc}")

    return ok(result)


# ---------------------------------------------------------------------------
# 交易计划
# ---------------------------------------------------------------------------

_PLAN_COLUMNS = """
    id, plan_date, kind, ledger_alias, code, name, asset_type, action,
    last_price, entry_trigger, entry_limit, stop_price, stop_basis,
    trailing_note, entry_style, holding_mode, take_profit_json,
    shares, amount, weight, risk_amount, atr, atr_pct, risk_reward,
    score, market_score, market_advice, reasons_json, risks_json,
    blocked, expires_on, status, filled, fill_date, fill_price,
    outcome, realized_pct, checked_at,
    exit_rules_json, trailing_json, outcome_source, actual_fill_price, slippage_pct
"""

_PLAN_NUMERIC = {
    "last_price",
    "entry_trigger",
    "entry_limit",
    "stop_price",
    "shares",
    "amount",
    "weight",
    "risk_amount",
    "atr",
    "atr_pct",
    "risk_reward",
    "score",
    "market_score",
    "fill_price",
    "realized_pct",
    "actual_fill_price",
    "slippage_pct",
}

_PLAN_TEXT = {
    "kind",
    "code",
    "name",
    "asset_type",
    "action",
    "stop_basis",
    "trailing_note",
    "entry_style",
    "holding_mode",
    "market_advice",
    "blocked",
    "status",
    "outcome",
}


def _is_missing(value: Any) -> bool:
    """NULL / NaN / NaT 的统一判断（`nan != nan` 为真，NaT 同理）。"""
    return value is None or value != value


def _jsonable(key: str, value: Any) -> Any:
    """把单个列值转成 JSON 能编码的形状。

    **不要指望 `JSONResponse(default=str)` 兜底**：它只在最外层兜，
    而这里是嵌套结构；`created_at` 这类 datetime 一旦漏进去就是 500。
    """
    if key == "id":
        return int(value)
    if _is_missing(value):
        return None
    if key in _PLAN_NUMERIC:
        return finite(value)
    if key in _PLAN_TEXT:
        return str(value)
    if key == "filled":
        return bool(value)
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if hasattr(value, "isoformat"):  # pandas.Timestamp
        return value.isoformat()[:10]
    return value


def plan_item(row: dict[str, Any]) -> dict[str, Any]:
    """把一行 `trade_plan` 转成前端可用形状。

    注意：文本字段**绝不能过 `finite()`** —— 它会把 "600011" 变成 600011.0，
    把 "pullback" 变成 None（这个 bug 在 Jinja2 页面里已经踩过一次）。
    """
    item = {
        key: _jsonable(key, value) for key, value in row.items() if key not in ("created_at", "outcome_json")
    }
    for key in ("take_profit_json", "reasons_json", "risks_json", "exit_rules_json"):
        raw = row.get(key)
        try:
            parsed = json.loads(raw) if raw else []
        except (TypeError, ValueError):
            parsed = []
        item[key.replace("_json", "")] = parsed
        item.pop(key, None)
    # F01：吊灯规则是对象不是数组，单独解析（前端要显示 distance / atr_multiple）
    raw_trailing = row.get("trailing_json")
    try:
        item["trailing"] = json.loads(raw_trailing) if raw_trailing else None
    except (TypeError, ValueError):
        item["trailing"] = None
    item.pop("trailing_json", None)
    # D1：口径必须随行返回，前端才能把「实盘成绩」与「回放」分开显示
    item.setdefault("outcome_source", "replay")
    return item


@router.get("/plans")
def api_plans(request: Request, kind: str = "", days: int = 0, alias: str | None = None) -> JSONResponse:
    """交易计划列表。

    Args:
        kind: `stock` / `fund` / `etf`；留空返回全部。
        days: 相对**最新计划日**回溯的自然日数。0（默认）= 只看最新一版计划。
    """
    kind = (kind or "").strip().lower()
    if kind and kind not in ("stock", "fund", "etf", "etf_real"):
        return fail(400, "bad_request", "kind 只能是 stock / fund / etf / etf_real", details={"kind": kind})
    if days < 0 or days > 365:
        return fail(400, "bad_request", "days 必须在 0..365 之间", details={"days": days})

    settings = _settings(request)
    clause = " AND kind = :kind" if kind else ""
    params: dict[str, Any] = {"days": days, "limit": MAX_PLAN_ROWS}
    if kind:
        params["kind"] = kind
    if alias is not None:
        params["alias"] = alias
        clause += " AND ledger_alias = :alias"

    try:
        frame = read_df(
            text(
                f"""
                SELECT {_PLAN_COLUMNS}
                FROM trade_plan
                WHERE plan_date >= (SELECT max(plan_date) FROM trade_plan WHERE 1=1 {clause}) - :days
                  {clause}
                ORDER BY plan_date DESC, kind, code
                LIMIT :limit
                """  # noqa: S608 - 仅拼接固定字面量
            ),
            params,
            engine=get_engine(settings),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[API] 读取交易计划失败：{exc}")
        return fail(503, "db_unavailable", f"读取交易计划失败：{exc}")

    rows = [plan_item(row) for row in frame.to_dict("records")] if not frame.empty else []
    return ok(
        rows,
        meta={
            "count": len(rows),
            "plan_date": rows[0]["plan_date"] if rows else None,
            "kind": kind or "all",
            "days": days,
        },
    )


@router.post("/plans/{plan_id}/track")
def api_track_plan(
    request: Request,
    plan_id: int,
    payload: dict[str, Any] | None = None,
) -> JSONResponse:
    """把一条计划标记为「已执行」，并可回填成交价/成交日。

    请求体（可省略）::

        {"fill_price": 7.42, "fill_date": "2026-10-19"}

    * 不传 `fill_price` → 依次退到 委托价 / 触发价 / 决策日现价；
    * 不传 `fill_date` → 用今天；
    * **不写 `trades` / `portfolio`**：真实持仓仍由「录成交」维护，
      否则同一笔买入会被记两遍。
    """
    from app.analysis.plan_tracking import mark_plan_executed

    payload = payload or {}
    fill_price: float | None = None
    if payload.get("fill_price") not in (None, ""):
        try:
            fill_price = float(payload["fill_price"])
        except (TypeError, ValueError):
            return fail(400, "bad_request", "fill_price 必须是数字")
        if fill_price <= 0:
            return fail(400, "bad_request", "fill_price 必须为正数", details={"fill_price": fill_price})

    fill_date: date | None = None
    raw_date = str(payload.get("fill_date") or "").strip()
    if raw_date:
        try:
            fill_date = date.fromisoformat(raw_date)
        except ValueError:
            return fail(400, "bad_request", "fill_date 格式应为 YYYY-MM-DD", details={"fill_date": raw_date})

    settings = _settings(request)
    try:
        row = mark_plan_executed(settings, plan_id, fill_price=fill_price, fill_date=fill_date)
    except LookupError as exc:
        return fail(404, "not_found", str(exc))
    except ValueError as exc:
        return fail(409, "conflict", str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[API] 标记计划 #{plan_id} 已执行失败：{exc}")
        return fail(503, "db_unavailable", f"标记已执行失败：{exc}")

    return ok({"plan": plan_item(row), "tracked_at": _now_iso()})


class _PlanGenerateBody(BaseModel):
    """只重算指定业务线；None = 两条线都算。"""

    mode: str | None = None


@router.post("/plans/generate", summary="一键生成计划", response_description="启动结果")
def api_plans_generate(
    request: Request, body: _PlanGenerateBody | None = None
) -> JSONResponse:
    """后台生成「条件单 + 可执行方案」（`afc plan` 的按钮版）。

    019：正文可带 ``{"mode": "stock" | "fund"}``，只重算当前标签页对应的
    业务线。旧实现不接受任何参数，在选股页点按钮会全市场重算，而全市场
    精算会把股票全部剔除——按钮永远修不好选股页的空方案卡。
    """
    from app.web.plan_job import plan_jobs

    mode = body.mode if body is not None else None
    if mode not in (None, "stock", "fund"):
        return fail(400, "bad_request", "mode 只能是 stock 或 fund")
    started, message = plan_jobs.start(_settings(request), mode=mode)
    if not started:
        return fail(409, "plan_busy", message)
    return ok({"running": True, "message": message, "mode": mode or "all"})


@router.get(
    "/plans/generate/status",
    summary="计划生成状态",
    response_description="空闲/生成中 + 摘要",
)
def api_plans_generate_status() -> JSONResponse:
    """计划生成任务的当前状态（空闲时返回上一次任务的快照）。"""
    from app.web.plan_job import plan_jobs

    return ok(plan_jobs.status().to_dict())


@router.get("/tracking", summary="持仓持续跟踪建议", response_description="卖出/加仓/减仓建议")
def api_tracking(request: Request) -> JSONResponse:
    """对「标记已执行的条件单」与「实际持仓」给出卖出 / 加仓 / 减仓建议。

    程序只给建议，绝不自动下单。建议口径见 ``app/analysis/holding_advisor``。
    """
    from app.analysis.holding_advisor import list_tracking_advice

    settings = _settings(request)
    try:
        payload = list_tracking_advice(settings)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[API] 持仓跟踪失败：{exc}")
        return fail(503, "db_unavailable", f"持仓跟踪失败：{exc}")
    return ok(payload)


# ---------------------------------------------------------------------------
# 日报叙述（L3）
# ---------------------------------------------------------------------------


@router.post("/reports/{trade_date}/narrate")
def api_narrate_report(
    request: Request,
    trade_date: str,
    payload: dict[str, Any] | None = None,
) -> JSONResponse:
    """给指定日报生成「今日要点」并写回该日报。

    请求体（可省略）::

        {"force": true}

    * `force=false`（默认）：已有一条通过数字守卫的叙述、且事实指纹一致时
      **直接复用，不调用模型**——重算同一批事实只是重复花钱。
    * 叙述失败（`rejected` / `unavailable`）**不会**破坏日报本身：
      已有叙述保留，正文照旧。

    返回 `{"status", "record", "narrative_md"}`；status 见
    `app.llm.narrative.narrate_and_save` 的文档。
    """
    try:
        target = date.fromisoformat(str(trade_date).strip())
    except ValueError:
        return fail(400, "bad_request", "日期格式应为 YYYY-MM-DD", details={"trade_date": trade_date})

    settings = _settings(request)
    if not bool(getattr(settings.llm, "enabled", False)):
        return fail(
            409,
            "llm_disabled",
            "大模型未启用（llm.enabled=false）：叙述需要联网调用模型。"
            "在配置里打开 llm.enabled 并配好 base_url / 密钥后重试。",
        )

    payload = payload or {}
    force = str(payload.get("force", False)).lower() in {"1", "true", "yes", "on"}
    try:
        from app.llm.narrative import narrate_and_save

        outcome = narrate_and_save(settings, target, force=force)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[API] 生成 {target} 日报叙述失败：{exc}")
        return fail(503, "db_unavailable", f"生成叙述失败：{exc}")

    status = str(outcome.get("status") or "")
    if status == "no_report":
        return fail(404, "not_found", f"{target} 没有结构化日报，先运行 afc report")
    if status in {"rejected", "unavailable", "error"}:
        record = outcome.get("record") or {}
        return fail(
            422,
            "narrative_rejected" if status == "rejected" else "narrative_unavailable",
            str(record.get("reason") or outcome.get("reason") or "叙述未通过校验，不会写入日报"),
            details={
                "violations": record.get("violations") or [],
                "fallback": bool(record.get("fallback")),
                "status": status,
            },
        )

    return ok(
        {
            "status": status,
            "trade_date": target.isoformat(),
            "narrative_md": outcome.get("narrative_md") or "",
            "record": outcome.get("record") or {},
            "generated_at": _now_iso(),
        }
    )


# ---------------------------------------------------------------------------
# 退出本地服务（页面「退出服务」按钮）
# ---------------------------------------------------------------------------


def _is_loopback(request: Request) -> bool:
    """只允许本机回环地址调用退出接口。"""
    host = (request.client.host if request.client else "") or ""
    return host in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


@router.post("/shutdown")
def api_shutdown(request: Request) -> JSONResponse:
    """停止本地服务。

    三重保护：

    * 只接受本机回环地址；
    * 必须带自定义头 ``X-AFC-Exit: 1``：跨站表单带不了自定义头，跨域 fetch
      会先发预检，而本服务不返回 CORS 头，请求到不了这里；
    * 只有 `afc web` 启动的进程才挂载了 ``uvicorn_server``（`--reload` 模式没有），
      否则提示改用桌面退出快捷方式。

    设置 ``should_exit`` 后由 uvicorn 完成优雅停机；CLI 里的
    ``timeout_graceful_shutdown`` 保证 SSE 等长连接不会无限拖住进程。
    """
    if not _is_loopback(request):
        return fail(403, "forbidden", "只允许在本机退出服务")

    if request.headers.get("x-afc-exit") != "1":
        return fail(403, "forbidden", "缺少退出确认头 X-AFC-Exit")

    server = getattr(request.app.state, "uvicorn_server", None)
    if server is None:
        return fail(
            503,
            "shutdown_unavailable",
            "当前服务没有开放页面退出通道（可能是 --reload 模式或由其它方式启动）；"
            "请使用桌面「退出投资助手」快捷方式或 afc stop。",
        )

    logger.info("[API] 收到页面退出请求，本地服务即将停止")
    server.should_exit = True
    return ok({"stopping": True})


# ---------------------------------------------------------------------------
# 一键同步（横幅「立即刷新数据」按钮，等价于 afc sync）
# ---------------------------------------------------------------------------


class _SyncBody(BaseModel):
    """同步范围：market=全市场个股 / watchlist=旧行为。场外基金已停用。"""

    scope: str | None = None


@router.post("/sync", summary="启动行情同步", response_description="启动结果")
def api_sync_start(
    request: Request, body: _SyncBody | None = None
) -> JSONResponse:
    """后台启动一次增量同步（`afc sync` 的按钮版）。

    长任务：立刻返回，进度用 `GET /api/sync/status` 轮询（2s）。
    已有同步在跑、或补深在跑 → 409（带原因，前端直接展示）。

    ``scope``：``market``（默认，覆盖 instruments 全市场约 5,500 只个股，
    约 1~1.5 小时）/ ``watchlist``。场外基金已停用（ETF-only），``fund`` 会被拒。
    """
    from app.web.sync_job import sync_jobs

    scope = (body.scope if body is not None else None) or "market"
    if scope == "fund":
        return fail(400, "fund_disabled", "场外基金已停用（ETF-only），不再同步基金净值")
    if scope not in ("market", "watchlist"):
        return fail(400, "bad_request", "scope 只能是 market / watchlist")
    started, message = sync_jobs.start(_settings(request), scope=scope)
    if not started:
        return fail(409, "sync_busy", message)
    return ok({"running": True, "message": message})


@router.get(
    "/sync/status", summary="同步任务状态", response_description="运行中/空闲 + 心跳进度 + 上次结果摘要"
)
def api_sync_status() -> JSONResponse:
    """同步任务的当前状态（空闲时返回上一次任务的快照）。"""
    from app.web.sync_job import sync_jobs

    return ok(sync_jobs.status().to_dict())


@router.post("/sync/stop", summary="停止同步", response_description="停止请求已发送")
def api_sync_stop() -> JSONResponse:
    """请求停止同步。**不强杀线程**：当前这只抓完后退出。"""
    from app.web.sync_job import sync_jobs

    stopped, message = sync_jobs.stop()
    if not stopped:
        return fail(409, "sync_not_running", message)
    return ok({"stopping": True, "message": message})


# ---------------------------------------------------------------------------
# 一键刷新全市场标的池（`afc pick refresh` 的按钮版）
# ---------------------------------------------------------------------------


@router.post("/universe/refresh", summary="刷新全市场标的池", response_description="启动结果")
def api_universe_refresh(request: Request) -> JSONResponse:
    """后台刷新基金/ETF/指数成分股的名录与收益（选股粗筛层的数据源）。

    长任务（分钟级，网络抓取），立刻返回；状态轮询 `GET /api/universe/refresh/status`。
    同步或补深在跑 → 409（都在抓网络，不互相拖慢）。
    **不提供停止**：底层抓取没有逐批回调，停止按钮会是假的——详见
    `app/web/universe_job.py` 模块文档。
    """
    from app.web.universe_job import universe_jobs

    started, message = universe_jobs.start(_settings(request))
    if not started:
        return fail(409, "universe_busy", message)
    return ok({"running": True, "message": message})


@router.get(
    "/universe/refresh/status", summary="标的池刷新状态", response_description="空闲/刷新中 + 抓取统计"
)
def api_universe_refresh_status() -> JSONResponse:
    """标的池刷新任务的当前状态（空闲时返回上一次的快照）。"""
    from app.web.universe_job import universe_jobs

    return ok(universe_jobs.status().to_dict())


# ---------------------------------------------------------------------------
# 全量池「全集且最新」闸门（选股 / 选基 / 计划生成的前置条件）
# ---------------------------------------------------------------------------

#: `/api/universe/readiness` 与 `/api/universe/ensure` 接受的资产类型
_UNIVERSE_ASSET_TYPES = frozenset({"stock", "etf"})


class UniverseEnsureRequest(BaseModel):
    """手动 / 自动补齐请求。``mode`` 仅用于状态区分，不改变单并发与限流。"""

    asset_types: list[str] | None = None
    mode: str = "auto"


def _universe_types(raw: list[str] | None, csv: str = "") -> tuple[list[str] | None, str]:
    """解析资产类型；返回 (合法类型或 None, 非法类型说明)。"""
    items = [str(t).strip().lower() for t in (raw or []) if str(t).strip()]
    if not items and csv:
        items = [t.strip().lower() for t in csv.split(",") if t.strip()]
    invalid = sorted(set(items) - _UNIVERSE_ASSET_TYPES)
    if invalid:
        return None, f"不支持的 asset_types：{', '.join(invalid)}"
    return (items or None), ""


@router.get(
    "/universe/readiness",
    summary="全量池新鲜度体检",
    response_description="缺口、需要补齐的步骤、预计耗时、当前刷新/外部同步状态",
)
def api_universe_readiness(request: Request, asset_types: str = "") -> JSONResponse:
    """只体检不刷新。前端进入选股 / 选基页时先用它判断是否需要补齐。"""
    try:
        from app.data.universe_gate import check_universe_ready, sync_activity
        from app.web.refresh_all_job import refresh_all_jobs

        types, invalid = _universe_types(None, asset_types)
        if invalid:
            return fail(400, "bad_request", invalid, details={"allowed": sorted(_UNIVERSE_ASSET_TYPES)})
        settings = _settings(request)
        readiness = check_universe_ready(settings, types)
        payload = {
            "readiness": readiness.details(),
            "refresh": refresh_all_jobs.status().to_dict(),
            "external_sync": sync_activity(settings),
            "checked_at": readiness.checked_at,
        }
        return ok(payload)
    except Exception as exc:  # noqa: BLE001
        logger.exception("全量池体检失败")
        return fail(500, "internal_error", f"{type(exc).__name__}: {exc}", details={"where": "universe_readiness"})


@router.post(
    "/universe/ensure",
    summary="按需补齐全量池",
    response_description="已就绪 / 已启动补齐 / 被并发或外部同步阻断",
)
def api_universe_ensure(request: Request, payload: UniverseEnsureRequest) -> JSONResponse:
    """自动或手动触发补齐。

    - 已就绪：直接返回 ready；
    - 本进程已有补齐任务：409 ``universe_busy``；
    - 外部 CLI 全量同步正在写入：409 ``universe_syncing``（不打断、不并发）；
    - 否则启动补齐并立即返回，进度走 ``/api/universe/readiness`` 轮询。
    """
    try:
        from app.data.universe_gate import (
            check_universe_ready,
            sync_activity,
        )
        from app.web.refresh_all_job import refresh_all_jobs

        types, invalid = _universe_types(payload.asset_types)
        if invalid:
            return fail(400, "bad_request", invalid, details={"allowed": sorted(_UNIVERSE_ASSET_TYPES)})
        settings = _settings(request)
        readiness = check_universe_ready(settings, types)
        refresh_status = refresh_all_jobs.status().to_dict()
        external = sync_activity(settings)
        base = {
            "readiness": readiness.details(),
            "refresh": refresh_status,
            "external_sync": external,
        }
        if readiness.ready:
            return ok({"status": "ready", "message": readiness.message, **base})
        if refresh_status.get("running"):
            return fail(
                409,
                "universe_busy",
                f"补齐任务正在运行（当前步骤：{refresh_status.get('current_step') or '准备中'}），等它完成。",
                details=base,
            )
        if external.get("active"):
            return fail(
                409,
                "universe_syncing",
                (
                    "检测到外部全量同步正在写入 sync_state（最近 "
                    f"{external.get('age_seconds')} 秒内有更新）；不会重复启动，也不打断它。"
                ),
                details=base,
            )
        if not readiness.refresh_steps and not (
            payload.mode == "manual" and readiness.manual_steps
        ):
            return fail(
                409,
                "universe_no_steps",
                (
                    "全量池未就绪，但没有可自动执行的补齐步骤；"
                    + (
                        f"需要手动补齐：{' → '.join(readiness.manual_steps)}。"
                        if readiness.manual_steps
                        else "请检查数据源与交易日历。"
                    )
                ),
                details=base,
            )
        steps = [*readiness.refresh_steps]
        if payload.mode == "manual":
            steps.extend(readiness.manual_steps)
        started, message = refresh_all_jobs.start(
            settings, steps=steps, trigger=payload.mode or "auto"
        )
        if not started:
            return fail(409, "universe_busy", message, details=base)
        return ok(
            {
                "status": "started",
                "message": message,
                **base,
                "refresh": refresh_all_jobs.status().to_dict(),
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("全量池补齐启动失败")
        return fail(500, "internal_error", f"{type(exc).__name__}: {exc}", details={"where": "universe_ensure"})


@router.post(
    "/refresh-all/cancel",
    summary="停止全源刷新",
    response_description="停止请求已发送（行情逐只检查，快照步骤在本步骤结束后停止）",
)
def api_refresh_all_cancel() -> JSONResponse:
    from app.web.refresh_all_job import refresh_all_jobs

    stopped, message = refresh_all_jobs.cancel()
    if not stopped:
        return fail(409, "refresh_not_running", message)
    return ok({"cancelling": True, "message": message})


# ---------------------------------------------------------------------------
# 全源刷新（新鲜度横幅的「一键全部刷新」/「只更新同类排名」）
# ---------------------------------------------------------------------------


@router.post("/refresh-all", summary="刷新全部四类数据源", response_description="启动结果")
def api_refresh_all(request: Request) -> JSONResponse:
    """按顺序刷新：行情 → 股票收益快照 → 基金/ETF 收益快照 → 同类排名。

    019 之后的横幅会分别检查这四个源；旧版只有一个「立即刷新数据」按钮
    且只同步行情，另外三个源永远不动。状态轮询 `GET /api/refresh-all/status`。
    """
    from app.web.refresh_all_job import refresh_all_jobs

    started, message = refresh_all_jobs.start(_settings(request))
    if not started:
        return fail(409, "refresh_busy", message)
    return ok({"running": True, "message": message})


@router.get("/refresh-all/status", summary="全源刷新状态", response_description="分步状态")
def api_refresh_all_status() -> JSONResponse:
    from app.web.refresh_all_job import refresh_all_jobs

    return ok(refresh_all_jobs.status().to_dict())

# 2026-11-23 ETF-only：同类排名（4433）只服务场外基金，接口已移除。
# ---------------------------------------------------------------------------
# 一键更新消息面（`afc news fetch` 的按钮版）
# ---------------------------------------------------------------------------


@router.post("/news/refresh", summary="抓取当日新闻", response_description="启动结果")
def api_news_refresh_start(request: Request) -> JSONResponse:
    """后台抓取当日新闻入库（只动消息面，不动行情）。

    与横幅「立即刷新数据」的分工：那个跑 `afc sync`（行情 + 新闻 + 股票池，分钟级），
    这个只跑 `afc news fetch`（几十秒），给消息面页一个便宜的刷新入口。
    同步 / 标的池 / 补深在跑 → 409（都占网络与数据源）。
    **不提供停止**：`NewsFetcher.fetch` 是逐源降级的一次性抓取，没有逐源回调。
    """
    from app.web.news_job import news_jobs

    started, message = news_jobs.start(_settings(request))
    if not started:
        return fail(409, "news_busy", message)
    return ok({"running": True, "message": message})


@router.get(
    "/news/refresh/status", summary="消息面抓取状态", response_description="空闲/抓取中 + 抓取统计"
)
def api_news_refresh_status() -> JSONResponse:
    """消息面抓取任务的当前状态（空闲时返回上一次的快照）。"""
    from app.web.news_job import news_jobs

    return ok(news_jobs.status().to_dict())


# ---------------------------------------------------------------------------
# 服务端事件流
# ---------------------------------------------------------------------------


@router.get(
    "/events",
    summary="SSE：长任务进度 + 数据更新广播",
    response_description="text/event-stream（事件契约见 app/web/events.py 模块文档）",
)
async def api_events(request: Request) -> StreamingResponse:
    """SSE 事件流。**契约以后端实现为准**（`app/web/events.py` 顶部即契约）:

    * `hello`：连接时的全量快照（新鲜度 + 补深任务）
    * `task`：补深任务状态变化
    * `data_updated`：本地行情水位变化（同步/补深跑完自然触发）
    * `tracking_updated`：持仓跟踪建议重算完成
    * `news_updated`：消息面抓取完成
    * `ping`：15s 心跳
    * `close`：服务端到达单连接时长上限后结束（`EventSource` 会自动重连）

    路由与事件流都必须是 `async`：同步生成器会被 Starlette 放进线程池逐帧迭代，
    每条长连接几乎全程占住一个 worker（池上限 40），并发一多 REST 就排队（#22）。
    """
    from app.web.events import event_stream

    settings = _settings(request)
    return StreamingResponse(
        event_stream(settings),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            # 本地也可能挂着反向代理；不禁用缓冲会让事件攒着才下发
            "X-Accel-Buffering": "no",
        },
    )


__all__ = ["router", "plan_item"]
