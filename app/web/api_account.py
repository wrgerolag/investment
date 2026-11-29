"""真实账户、ETF 报告与成交归档的本地 API。"""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.analysis import real_account as account
from app.analysis.etf_quotes import QuoteBatch, save_quotes
from app.analysis.portfolio import delete_trade
from app.db import DatabaseUnavailable
from app.ledger import broker_review, forward_review, service, store
from app.web import ledger_account, operation_log
from app.web.api import fail, ok

router = APIRouter(prefix="/api")


class CSVImport(BaseModel):
    csv: str = Field(min_length=1, max_length=512_000)
    preview: bool = True


class CashEvent(BaseModel):
    day: date
    kind: str
    amount: Decimal
    note: str = Field(default="", max_length=500)


class Reversal(BaseModel):
    day: date
    note: str = Field(min_length=1, max_length=500)


class BrokerPosition(BaseModel):
    code: str
    asset_type: str
    shares: Decimal
    sellable: Decimal | None = None


class DailyReconciliation(BaseModel):
    confirm: bool = True
    day: date
    broker_cash: Decimal
    broker_available_cash: Decimal | None = None
    positions: list[BrokerPosition] = Field(max_length=3000)


class ReopenDay(BaseModel):
    day: date
    reason: str = Field(min_length=1, max_length=500)


class PlanEvent(BaseModel):
    event: str
    note: str = Field(min_length=1, max_length=500)


class ForwardWindow(BaseModel):
    start: date


class ForwardNote(BaseModel):
    start: date
    day: date
    state: Literal["open", "resolved"]
    note: str = Field(min_length=1, max_length=500)


class HistoricalReview(BaseModel):
    start: date
    day: date
    reason: str = Field(min_length=1, max_length=500)


def _respond(request, fn, *, operation=None, **kwargs):
    settings = request.app.state.settings
    job = operation_log.begin(settings, *operation) if operation is not None else None
    try:
        payload = account.run(settings, fn, **kwargs)
        operation_log.finish(settings, job, "done")
        return ok(jsonable_encoder(payload))
    except (ValueError, csv.Error, service.LedgerServiceError) as exc:
        operation_log.finish(settings, job, "failed", str(exc))
        return fail(400, "invalid_account_input", str(exc))
    except LookupError as exc:
        operation_log.finish(settings, job, "failed", str(exc))
        return fail(404, "not_found", str(exc))
    except (DatabaseUnavailable, SQLAlchemyError) as exc:
        operation_log.finish(settings, job, "failed", type(exc).__name__)
        logger.warning("真实账户请求失败：{}", type(exc).__name__)
        return fail(503, "account_unavailable", "真实账户数据库暂不可用")


def _read_account(conn):
    summary = account.account_status(conn)
    summary["performance"] = account.performance(conn)
    opening = summary["opened_on"]
    if opening:
        end = conn.execute(text("""
            SELECT max(trade_date) FROM trade_calendar
            WHERE is_open AND trade_date < :today
        """), {"today": account.today()}).scalar()
        if end and end >= opening:
            start = max(opening, end - timedelta(days=27))
            counts = conn.execute(text("""
                SELECT count(*) AS trading_days, count(*) FILTER(WHERE a.reconciled) AS reconciled_days
                FROM trade_calendar c LEFT JOIN account_day a ON a.trade_date=c.trade_date
                WHERE c.is_open AND c.trade_date BETWEEN :start AND :end
            """), {"start": start, "end": end}).mappings().one()
            summary["trial"] = {"start": start, "end": end, **counts}
    summary["events"] = list(conn.execute(text("""
        SELECT l.id,l.event_date,l.kind,l.cash_delta,l.note,l.external_id,l.trade_id,l.reverses,
               EXISTS(SELECT 1 FROM account_ledger r WHERE r.reverses=l.id) AS reversed
        FROM account_ledger l ORDER BY l.event_date DESC,l.id DESC LIMIT 100
    """)).mappings())
    return summary


def _account_catalog(conn):
    aliases = [a["account_alias"] for a in store.list_accounts(conn)]
    legacy = conn.execute(text("SELECT EXISTS(SELECT 1 FROM account_ledger) OR EXISTS(SELECT 1 FROM portfolio)")).scalar()
    default = "" if legacy else "main" if not aliases or "main" in aliases else aliases[0]
    return {"aliases": aliases, "default_alias": default}


@router.get("/account/aliases")
def list_aliases(request: Request):
    return _respond(request, _account_catalog)


@router.get("/account")
def get_account(request: Request, alias: str = ""):
    if alias:
        def read(conn):
            if alias == "main" and store.get_account(conn, alias) is None:
                return {"opened_on": None, "cash": None, "positions": [], "events": [], "last_day": None,
                        "performance": {"twr": None, "xirr": None, "benchmark_return": None, "points": []}}
            return ledger_account.summary(conn, alias)
        return _respond(request, read)
    return _respond(request, _read_account)


@router.post("/account/cash")
def post_cash(request: Request, payload: CashEvent, alias: str = ""):
    if alias:
        return _respond(request, ledger_account.cash_event, alias=alias, **payload.model_dump())
    return _respond(request, account.cash_event, **payload.model_dump())


@router.post("/account/import")
def post_import(request: Request, payload: CSVImport, alias: str = ""):
    if alias:
        from app.ledger.csvio import parse_text

        try:
            parsed = parse_text(payload.csv)
        except csv.Error:
            return _respond(request, ledger_account.import_statement, alias=alias, source=payload.csv,
                            preview=payload.preview, operation=None if payload.preview else ("ledger_import", alias))
        dates = [event.event_date for event in parsed.events]
        return _respond(request, ledger_account.import_statement, alias=alias, source=parsed, preview=payload.preview,
                        operation=None if payload.preview else ("ledger_import", alias, min(dates, default=None),
                                                                max(dates, default=None)))
    return _respond(request, lambda conn: account.import_csv(
        request.app.state.settings, conn, payload.csv, preview=payload.preview
    ), operation=None if payload.preview else ("ledger_import", None))


@router.post("/account/reconcile")
def post_reconcile(request: Request, payload: DailyReconciliation, alias: str = ""):
    if alias:
        return _respond(request, ledger_account.reconcile, alias=alias, payload=payload)
    return _respond(request, account.reconcile, day=payload.day, broker_cash=payload.broker_cash,
                    broker_available_cash=payload.broker_available_cash,
                    broker_positions=[row.model_dump() for row in payload.positions], confirm=payload.confirm)


@router.post("/account/broker-snapshot")
def post_broker_snapshot(request: Request, payload: broker_review.BrokerSnapshot, alias: str):
    from app.analysis.closing_report import refresh_protection

    response = _respond(request, broker_review.save_snapshot, alias=alias, snapshot=payload)
    if response.status_code == 200:
        refresh_protection(request.app.state.settings, alias, payload)
    return response


@router.post("/account/quote-snapshot")
def post_quote_snapshot(request: Request, payload: QuoteBatch, alias: str):
    return _respond(request, save_quotes, alias=alias, quotes=payload.quotes)


@router.get("/account/forward-review")
def get_forward_review(request: Request, alias: str, start: date | None = None):
    return _respond(request, forward_review.workflow, alias=alias, start=start, settings=request.app.state.settings)


@router.post("/account/forward-review")
def post_forward_review(request: Request, alias: str, payload: ForwardWindow):
    return _respond(request, forward_review.start_window, alias=alias, start=payload.start,
                    settings=request.app.state.settings)


@router.post("/account/forward-review/note")
def post_forward_note(request: Request, alias: str, payload: ForwardNote):
    return _respond(request, forward_review.add_note, alias=alias, **payload.model_dump())


@router.post("/account/forward-review/history")
def post_forward_history(request: Request, alias: str, payload: HistoricalReview):
    return _respond(request, forward_review.review_history, alias=alias, settings=request.app.state.settings,
                    **payload.model_dump())


@router.get("/ops/attempts")
def get_operation_attempts(request: Request):
    return _respond(request, operation_log.recent)


@router.post("/account/reopen")
def post_reopen_day(request: Request, payload: ReopenDay, alias: str = ""):
    if not alias:
        return fail(400, "invalid_account_input", "重开仅适用于命名券商账本")
    return _respond(request, service.reopen_day, alias=alias, day=payload.day, reason=payload.reason)


@router.post("/account/entries/{entry_id}/reverse")
def post_reversal(request: Request, entry_id: int, payload: Reversal, alias: str = ""):
    def reverse(conn):
        if alias:
            event_id = conn.execute(text("SELECT event_id FROM real_event WHERE id=:id AND account_alias=:a"),
                                    {"id": entry_id, "a": alias}).scalar_one_or_none()
            if event_id is None:
                raise LookupError("券商账户中没有该笔流水")
            return service.reverse_event(conn, alias, event_id)
        account.for_update(conn)
        entry = conn.execute(text("SELECT trade_id FROM account_ledger WHERE id=:id"),
                             {"id": entry_id}).scalar()
        if entry is not None:
            return delete_trade(request.app.state.settings, entry, connection=conn, reversal_reason=payload.note)
        return account.reverse_cash(conn, entry_id, payload.day, payload.note)
    return _respond(request, reverse)


def _plan_execution(conn, plan_id: int, settings=None):
    row = conn.execute(text("""
        SELECT p.id,p.plan_date,p.expires_on,p.code,p.action,p.shares,p.blocked,p.status,
          p.entry_trigger,p.entry_limit,p.stop_price,
          p.etf_batch_id,p.ledger_alias,b.parameter_version,b.report->>'execution_day' AS execution_day,
          b.report->'parameters'->>'market_data' AS market_data,
          b.report->'parameters'->'trading' AS archived_trading,
          (SELECT r FROM jsonb_array_elements(b.report->'execution'->'rows') AS r WHERE r->>'code'=p.code LIMIT 1) AS recommendation,
          CASE WHEN p.ledger_alias='' THEN (SELECT SUM(t.shares) FROM trades t WHERE t.plan_id=p.id)
               ELSE (SELECT SUM(e.shares) FROM real_event e WHERE e.account_alias=p.ledger_alias
                     AND e.plan_id=p.id::text AND e.code=p.code AND e.asset_type=p.asset_type
                     AND e.kind=CASE WHEN p.action IN ('buy','add') THEN 'buy' ELSE 'sell' END)
          END AS filled_shares,
          (SELECT e.event FROM plan_execution_event e WHERE e.plan_id=p.id ORDER BY e.id DESC LIMIT 1) AS event
        FROM trade_plan p LEFT JOIN etf_plan_batch b ON b.id=p.etf_batch_id WHERE p.id=:id
    """), {"id": plan_id}).mappings().first()
    if not row:
        raise LookupError("计划不存在")
    data = dict(row)
    actual = data["filled_shares"] or 0
    intended = data["shares"] or 0
    market_now = datetime.now(ZoneInfo("Asia/Shanghai"))
    session = data["execution_day"]
    session_done = bool(session and (market_now.date().isoformat() > session
                        or (market_now.date().isoformat() == session and market_now.time() >= time(15))))
    if actual and intended and actual > intended:
        state = "overfilled"
    elif actual and intended and actual == intended:
        state = "filled"
    elif data["event"]:
        state = data["event"]
    elif data["status"] in {"cancelled", "skipped", "rejected"} or data["blocked"]:
        state = data["status"] if data["status"] in {"cancelled", "skipped"} else "rejected"
    elif (session_done and intended) or (data["expires_on"] and data["expires_on"] < account.today()):
        state = "expired"
    elif actual:
        state = "partial"
    elif data["action"] in {"hold", "watch"}:
        state = data["action"]
    else:
        state = "pending"
    order_available = bool(session and not session_done and state in {"pending", "partial"})
    order_issue = None
    if order_available and data["market_data"]:
        from app.bt.panel import _data_version

        if data["market_data"] != _data_version(("etf",), conn.engine):
            order_available, order_issue = False, "行情已更新，请重新预览"
    quote = None
    broker = None
    remaining = int(max(0, intended - actual))
    on_session = bool(session and market_now.date().isoformat() == session and not session_done)
    if order_available and settings is not None and data["ledger_alias"] and not on_session:
        order_available, order_issue = False, "待执行日核对券商快照与盘中行情"
    if order_available and settings is not None and market_now.date().isoformat() == session:
        from app.analysis.etf_quotes import account_quotes, review_quote, ticket_quote_issues

        cfg = settings.etf_plan
        exit_trade = data["action"] == "exit"
        uploaded = (account_quotes(conn, data["ledger_alias"], [data["code"]], market_now).get(data["code"])
                    if data["ledger_alias"] else None)
        quote = review_quote(cfg.quote_snapshots_path, data["code"], market_now, cfg.quote_max_age_seconds,
                             require_iopv=not exit_trade, uploaded=uploaded)
        if quote["state"] == "fresh" and data["entry_limit"] is not None:
            side = "buy" if data["action"] in {"buy", "add"} else "sell"
            issues = ticket_quote_issues(quote, {"code": data["code"], "asset_type": "etf", "side": side,
                                                 "role": "exit" if exit_trade else "rebalance",
                                                 "limit": float(data["entry_limit"])}, settings)
            if issues:
                quote.update(state="blocked", issues=issues)
        if quote["state"] in {"blocked", "invalid_snapshot"} or (data["ledger_alias"] and quote["state"] != "fresh"):
            order_available, order_issue = False, "请先核对盘中行情"
    trading = data.pop("archived_trading")
    if settings is not None and session and data["ledger_alias"] and market_now.date().isoformat() >= session:
        from app.analysis.etf_plan import _plan_fee

        snapshot = broker_review.snapshot_for_day(conn, data["ledger_alias"], session, market_now)
        costs = (type(settings.trading).model_validate(trading) if trading else settings.trading).to_cost_settings()
        fees = (_plan_fee(costs, "buy", float(data["entry_limit"]), remaining)
                if remaining and data["entry_limit"] and data["action"] in {"buy", "add"} else 0.0)
        execution = date.fromisoformat(session)
        if on_session and snapshot:
            orders, _ = broker_review.working_orders(conn, data["ledger_alias"], execution, snapshot, market_now)
            snapshot = {**snapshot, "payload": {**snapshot["payload"], "orders": orders}}
        evidence = broker_review.observed_order_evidence(conn, data["ledger_alias"], execution, execution,
                                                         until=market_now)
        broker = broker_review.review_ticket({**data, "remaining_shares": remaining}, snapshot, market_now,
                                             settings.etf_plan.broker_snapshot_max_age_seconds, fees,
                                             filled_evidence=evidence.values())
        if on_session and broker["state"] != "fresh":
            order_available, order_issue = False, order_issue or "请先完成券商资金与委托核验"
    return {**data, "state": state, "remaining_shares": remaining, "overfilled_shares": max(0, actual - intended),
            "order_issue": order_issue, "quote_review": quote, "broker_review": broker,
            "order_available": order_available}


@router.get("/plans/{plan_id}/execution")
def get_plan_execution(request: Request, plan_id: int):
    return _respond(request, _plan_execution, plan_id=plan_id, settings=request.app.state.settings)


@router.get("/plans/{plan_id}/paper-replay")
def get_paper_replay(request: Request, plan_id: int):
    from app.bt.paper_etf import replay_batch

    def replay(conn):
        plan = _plan_execution(conn, plan_id)
        if not plan["etf_batch_id"]:
            raise ValueError("该计划缺少可回放的批次")
        return replay_batch(request.app.state.settings, plan["etf_batch_id"])

    return _respond(request, replay)


@router.post("/plans/{plan_id}/execution")
def post_plan_execution(request: Request, plan_id: int, payload: PlanEvent):
    def update(conn):
        account.lock_account(conn)
        conn.execute(text("SELECT id FROM trade_plan WHERE id=:id FOR UPDATE"), {"id": plan_id})
        current = _plan_execution(conn, plan_id)
        if (payload.event not in account.PLAN_EVENTS or not payload.note.strip()
                or current["state"] not in {"pending", "partial"}):
            raise ValueError("仅待执行或部分成交的计划可取消或跳过，必须填写原因")
        conn.execute(text("""
            INSERT INTO plan_execution_event (plan_id,event,note) VALUES (:id,:event,:note)
        """), {"id": plan_id, "event": payload.event, "note": payload.note})
        return _plan_execution(conn, plan_id)
    return _respond(request, update)


@router.get("/daily-readiness")
def get_daily_readiness(request: Request, alias: str | None = None):
    def status(conn):
        from app.data.calendar import TradingCalendar
        from app.data.freshness import check_execution_freshness
        from app.web import scheduler_ctl

        current = account.today()
        catalog = _account_catalog(conn)
        selected = catalog["default_alias"] if alias is None else alias
        if selected and selected not in catalog["aliases"] and selected != "main":
            raise LookupError("券商账本不存在")
        ledger = store.get_account(conn, selected) if selected else None
        scope = (ledger or {}).get("asset_scope")
        batch = None if scope else conn.execute(text("""
            SELECT plan_date,parameter_version,report FROM etf_plan_batch
            WHERE scope='real' AND COALESCE(report->'execution'->>'ledger_alias','')=:alias
              AND NOT EXISTS (SELECT 1 FROM real_reconcile_history h WHERE h.account_alias=:alias
                  AND h.trade_date<=etf_plan_batch.plan_date AND h.created_at>=etf_plan_batch.created_at)
            ORDER BY plan_date DESC,id DESC LIMIT 1
        """), {"alias": selected}).mappings().first()
        last_sync = conn.execute(text("SELECT max(last_success_at) FROM sync_state")).scalar()
        backup = Path("logs/account_restore_verified.json")
        try:
            recovery = json.loads(backup.read_text(encoding="utf-8"))
            if not isinstance(recovery, dict) or recovery.get("database") != conn.engine.url.database:
                recovery = None
        except (OSError, ValueError):
            recovery = None
        calendar = TradingCalendar.from_database(conn.engine, today=current)
        settings = request.app.state.settings
        freshness = check_execution_freshness(settings, calendar=calendar)
        market_moment = datetime.now(ZoneInfo("Asia/Shanghai"))
        session = (current if calendar.is_trading_day(current) and market_moment.time() < time(15)
                   else calendar.next_trading_day(current))
        expected = calendar.prev_trading_day(session) if scope and session else freshness.expected_trade_date
        if selected:
            lock = next(iter(store.load_day_locks(conn, selected, expected, expected)), {}) if expected else {}
            snapshots = store.load_snapshots(conn, selected, expected, expected, reconciled_only=True) if expected else []
            reconciled = bool(lock.get("status") == "reconciled" and lock.get("broker_available_cash") is not None
                              and snapshots and snapshots[0]["status"] == "complete")
            pending_trades = conn.execute(text("""
                SELECT count(*) FROM real_event e WHERE account_alias=:a AND kind IN ('buy','sell')
                 AND e.event_date > COALESCE((SELECT max(trade_date) FROM real_day_lock
                    WHERE account_alias=:a AND status='reconciled'),'0001-01-01')
            """), {"a": selected}).scalar_one()
        else:
            reconciled = bool(conn.execute(text("""SELECT reconciled AND equity IS NOT NULL
                   AND differences->>'broker_available_cash' IS NOT NULL
                   FROM account_day WHERE trade_date=:d"""), {"d": expected}).scalar())
            pending_trades = conn.execute(text("""
                SELECT count(*) FROM account_ledger
                WHERE kind IN ('buy','sell') AND trade_id IS NOT NULL AND event_date > COALESCE(
                    (SELECT max(trade_date) FROM account_day WHERE reconciled),'0001-01-01')
            """)).scalar_one()
        reason = next((row.get("skip_reason") or row.get("error")
                       for row in scheduler_ctl.status(settings)["recent"]
                       if row.get("job_id") == "etf_daily_report" and expected is not None
                       and str(row.get("scheduled_at") or "")[:10] == expected.isoformat()), None)
        ticket_day = batch["report"].get("execution_day") if batch else None
        ticket_valid = bool(ticket_day and batch["plan_date"] == expected and reconciled and not pending_trades
                            and (str(current) < ticket_day
                                 or str(current) == ticket_day and market_moment.time() < time(15)))
        if ticket_valid:
            from app.bt.panel import _data_version

            archived_version = batch["report"].get("parameters", {}).get("market_data")
            if archived_version and archived_version != _data_version(("etf",), conn.engine):
                ticket_valid, reason = False, "行情已更新，请重新预览"
        closing = None
        if scope:
            from app.analysis.closing_report import load_report, scoped_settings
            from app.analysis.closing_review import decision_issue

            scoped = scoped_settings(settings, scope)
            report = load_report(scoped, expected) if expected else None
            status_report = load_report(scoped, current) or report
            reason = next(iter((report or status_report or {}).get("messages", [])), None)
            if report and report.get("execution_day") == str(session) and report["account"] == selected and reconciled:
                if report["status"] in {"actions", "none"}:
                    issue = decision_issue(scoped, conn, report)
                    ticket_valid = report["status"] == "actions" and issue is None
                    reason = issue or reason
            closing = {"asset": scope, "day": (status_report or {}).get("day"),
                       "status": (status_report or {}).get("status"),
                       "execution_status": (report or {}).get("status"),
                       "execution_day": (report or {}).get("execution_day")}
        return {"today": current, "alias": selected, **catalog, "freshness": freshness.to_dict(),
                "plan_issue": reason if not ticket_valid else None,
                "reconciled": reconciled, "ticket_valid": ticket_valid, "last_sync": last_sync,
                "plan": dict(batch) if batch and ticket_valid else None, "closing": closing, "recovery": recovery,
                "unreconciled_trades": pending_trades}
    return _respond(request, status)


class RealEtfPlan(BaseModel):
    day: date
    publish: bool = False
    revision: str | None = None


@router.post("/account/etf-plan")
def post_real_etf_plan(request: Request, payload: RealEtfPlan, alias: str = ""):
    from app.analysis.etf_plan import ModelHolding, ModelState, build_etf_plan, report_revision, save_etf_plan

    def workspace_state(conn):
        account.for_update(conn)
        day = conn.execute(text("""
            SELECT trade_date,equity,cash,reconciled,differences FROM account_day ORDER BY trade_date DESC LIMIT 1
        """)).mappings().first()
        if day is None or day["trade_date"] != payload.day or not day["reconciled"]:
            raise ValueError("请先完成同一决策日的真实账户对账")
        subsequent = conn.execute(text("""
            SELECT EXISTS (SELECT 1 FROM account_ledger WHERE event_date>:day)
            OR EXISTS (SELECT 1 FROM position_adjustment WHERE adjusted_at::date>:day)
        """), {"day": payload.day}).scalar()
        if subsequent:
            raise ValueError("已有后续成交或校准，请先完成最新决策日的对账")
        limits = day["differences"]
        broker_available = limits.get("broker_available_cash")
        if day["equity"] <= 0 or day["cash"] < 0 or broker_available is None:
            raise ValueError("真实 ETF 计划需要正权益和已核对的券商可用资金")
        available_cash = min(float(broker_available), float(day["cash"]))
        positions = conn.execute(text("""
            SELECT code,asset_type,shares,buy_date,cost_price FROM portfolio WHERE shares>0
        """)).mappings()
        holdings = {}
        for position in positions:
            if position["asset_type"] != "etf" or position["shares"] != int(position["shares"]):
                raise ValueError("真实 ETF 计划仅适用于现金与场内 ETF 构成的账户")
            code = position["code"]
            holdings[code] = ModelHolding(code=code, shares=int(position["shares"]),
                                          entry_date=position["buy_date"] or payload.day,
                                          entry_price=float(position["cost_price"]), score=0)
        state = ModelState(equity=float(day["equity"]), cash=available_cash, holdings=holdings)
        sellable = {code: int(Decimal(limits.get("broker_sellable", {}).get(f"{code}/etf", "0")))
                    for code in holdings}
        return state, sellable

    def build(conn):
        ledger = store.get_account(conn, alias) if alias else None
        if ledger and ledger.get("asset_scope"):
            raise ValueError("资产独立账本的可执行票据请从对应收盘日报查看")
        state, sellable = ledger_account.plan_state(conn, alias, payload.day) if alias else workspace_state(conn)
        settings = request.app.state.settings
        report = build_etf_plan(settings, as_of=payload.day, daily=True, equity=state.equity,
                                cash=state.cash, real_state=state, sellable_shares=sellable)
        if alias:
            report.execution["ledger_alias"] = alias
            report.parameters["forward_version"] = forward_review.strategy_version(settings)
            frozen = conn.execute(text("""
                SELECT strategy_version FROM etf_forward_window
                WHERE account_alias=:a AND start_date<=:day AND start_date+:length>:day
            """), {"a": alias, "day": payload.day, "length": forward_review.WINDOW_DAYS}).scalar_one_or_none()
            if frozen and frozen != report.parameters["forward_version"]:
                if payload.publish:
                    raise ValueError("当前策略、费率或参考规则与四周窗口冻结版本不一致")
                report.notes.append("当前策略、费率或参考规则与四周窗口冻结版本不一致，归档将暂停")
            locked_at = conn.execute(text("SELECT locked_at FROM real_day_lock WHERE account_alias=:a AND trade_date=:d"),
                                     {"a": alias, "d": payload.day}).scalar_one()
            report.execution["reconciled_at"] = locked_at.isoformat()
        revision, _ = report_revision(report)
        if payload.publish and payload.revision != revision:
            raise ValueError("行情、账户或参数自预览后已变化，请重新预览")
        saved = save_etf_plan(settings, report, connection=conn) if payload.publish else 0
        return {"report": report.to_dict(), "revision": revision, "saved": saved, "published": payload.publish}
    return _respond(request, build, operation=("etf_plan_publish" if payload.publish else "etf_plan_preview",
                                              alias or None, payload.day, payload.day))
