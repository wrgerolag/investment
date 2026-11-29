"""Four-week account acceptance workflow, pinned to a strategy version."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.ledger import closing_tickets
from app.ledger.service import _require_account, account_transaction

ZONE = ZoneInfo("Asia/Shanghai")
WINDOW_DAYS = 28


def strategy_version(settings, scope=None, campaign_params=None, *, budget=None) -> str:
    from app.analysis.etf_plan import DEFAULT_PARAMS, DEFAULT_POLICY
    from app.bt.engine import _implementation_version

    # This stays fixed when new market bars arrive.
    files = [settings.etf_plan.exchange_rules_path, settings.etf_plan.corporate_actions_path]
    code = Path(__file__).resolve().parents[1] / "analysis" / "etf_risk.py"
    payload = {"policy": DEFAULT_POLICY, "params": DEFAULT_PARAMS,
               "implementation": _implementation_version()["implementation_sha256"],
               "risk_implementation": hashlib.sha256(code.read_bytes()).hexdigest(),
               "trading": settings.trading.model_dump(mode="json"),
               "settings": settings.etf_plan.model_dump(mode="json", exclude={"quote_snapshots_path"}),
               "reference_files": [hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None for p in files]}
    if scope:
        paths = code.parent
        payload["scope"] = scope
        payload.pop("reference_files")
        payload["ticket_implementation"] = {name: hashlib.sha256((paths / name).read_bytes()).hexdigest()
                                             for name in ("closing_report.py", "closing_review.py", "closing_orders.py")}
        payload["campaign"] = {k: v for k, v in (campaign_params or {}).items()
                               if k in {"max_weight", "max_index_weight", "stock_codes", "stock_weights", "reserve_cash", "tranches"}}
        if budget is not None:
            payload["campaign"]["budget"] = str(budget)
        payload["execution"] = settings.closing_report.model_dump(mode="json", include={
            "sell_oco_supported", "etf_quote_guard", "stock_quote_guard", "quote_guard_overrides"})
        if scope == "stock":
            cfg = settings.closing_report
            payload["stock"] = {"codes": cfg.stock_codes or settings.watchlist.stocks,
                                "horizons": cfg.stock_live_horizons, "weights": cfg.stock_budgets,
                                "holding_horizons": cfg.stock_holding_horizons,
                                "risk": settings.risk_budget.model_dump(mode="json")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


@account_transaction
def start_window(conn, alias, start: date, settings):
    book = _require_account(conn, alias)
    now = datetime.now(ZONE).date()
    if not book["start_date"] <= start <= now + timedelta(days=7):
        raise ValueError("试运行开始日应在启用日和未来一周之间")
    scope = book["asset_scope"]
    campaign = None
    if scope:
        from app.ledger.investment import current_campaign

        campaign = current_campaign(conn, alias)
    parameters = campaign["parameters"] if campaign and campaign["state"] != "cancelled" else None
    budget = campaign["budget"] if parameters is not None else None
    params = {"a": alias, "start": start, "offset": WINDOW_DAYS,
              "version": strategy_version(settings, scope, parameters, budget=budget)}
    if not conn.execute(text("SELECT is_open FROM trade_calendar WHERE trade_date=:start"), params).scalar():
        raise ValueError("请选择交易日历已确认的开始日")
    old = conn.execute(text("""
        SELECT start_date,strategy_version FROM etf_forward_window WHERE account_alias=:a
          AND start_date>:start-:offset AND start_date<:start+:offset
    """), params).mappings().first()
    if old is not None:
        if old["start_date"] == start and old["strategy_version"] == params["version"]:
            return dict(old)
        raise ValueError("已有重叠的四周窗口，请选其他开始日")
    return dict(conn.execute(text("""
        INSERT INTO etf_forward_window (account_alias,start_date,strategy_version)
        VALUES (:a,:start,:version) RETURNING start_date,strategy_version
    """), params).mappings().one())


@account_transaction
def add_note(conn, alias, start: date, day: date, state: str, note: str):
    _require_account(conn, alias)
    now = datetime.now(ZONE).date()
    if not start <= day <= now or day >= start + timedelta(days=WINDOW_DAYS) or not note.strip():
        raise ValueError("请选择已到达的窗口内日期并填写处理依据")
    params = {"a": alias, "start": start, "d": day, "s": state, "n": note.strip()}
    if not conn.execute(text("""
        SELECT EXISTS(SELECT 1 FROM etf_forward_window WHERE account_alias=:a AND start_date=:start)
          AND EXISTS(SELECT 1 FROM trade_calendar WHERE trade_date=:d AND is_open)
    """), params).scalar():
        raise ValueError("试运行窗口或交易日不存在")
    latest = conn.execute(text("""
        SELECT state,note FROM etf_forward_note
        WHERE account_alias=:a AND window_start=:start AND trade_date=:d ORDER BY id DESC LIMIT 1
    """), params).first()
    if latest != (state, note.strip()):
        conn.execute(text("""
            INSERT INTO etf_forward_note (account_alias,window_start,trade_date,state,note)
            VALUES (:a,:start,:d,:s,:n)
        """), params)


def _verify_fills(plans: list, snapshot: dict | None) -> tuple[str, list[str]]:
    if snapshot is None:
        return ("missing", ["缺少券商收盘后委托快照"]) if plans else ("no_orders", [])
    by_plan: dict[int, list] = {}
    for order in snapshot["orders"]:
        by_plan.setdefault(order["plan_id"], []).append(order)
    issues = []
    for plan in plans:
        orders = by_plan.get(plan["id"], [])
        if not orders or any(order["state"] in {"submitted", "triggered", "partial"} for order in orders):
            issues.append(f"{plan['code']} 缺少券商最终委托状态")
            continue
        filled = sum(o["filled"] for o in orders)
        value = sum(o["filled"] * o["mean_price"] for o in orders if o["filled"])
        if filled != float(plan["filled"]) or (filled and abs(value - float(plan["value"])) > filled * .001 + .01):
            issues.append(f"{plan['code']} 券商成交数量或均价与账本不一致")
        if filled > plan["shares"]:
            issues.append(f"{plan['code']} 实际份额超过计划")
    expected_ids = {plan["id"] for plan in plans}
    extra = {o["code"] for o in snapshot["orders"] if o["plan_id"] not in expected_ids and o["filled"]}
    issues.extend(f"{code} 存在未关联计划的券商成交" for code in sorted(extra))
    return ("review" if issues else "verified" if plans else "no_orders"), issues


def workflow(conn, alias, start: date | None = None, settings=None):
    book = _require_account(conn, alias)
    window = conn.execute(text("""
        SELECT start_date,strategy_version FROM etf_forward_window WHERE account_alias=:a
          AND (CAST(:start AS date) IS NULL OR start_date=:start) ORDER BY start_date DESC LIMIT 1
    """), {"a": alias, "start": start}).mappings().first()
    if not window:
        return {"window": None, "days": []}
    start = window["start_date"]
    end = start + timedelta(days=WINDOW_DAYS - 1)
    now = datetime.now(ZONE)
    params = {"a": alias, "start": start, "end": end, "today": now.date()}
    days = conn.execute(text("""
        SELECT c.trade_date AS day,
          EXISTS(SELECT 1 FROM daily_bars b WHERE b.code='510300' AND b.asset_type='etf'
            AND b.adjust='none' AND b.trade_date=c.trade_date AND b.close>0 AND b.volume>0) AS benchmark_ready,
          l.status AS lock_status, s.status AS valuation_status, l.cash_diff, l.broker_available_cash,
          (SELECT max(h.id) FROM real_reconcile_history h WHERE h.account_alias=:a AND h.trade_date<=c.trade_date) AS reopen_id,
          (SELECT max(h.created_at) FROM real_reconcile_history h
            WHERE h.account_alias=:a AND h.trade_date<=c.trade_date) AS last_reopen,
          (SELECT count(*) FROM real_reconcile_history h WHERE h.account_alias=:a AND h.trade_date=c.trade_date) AS reopens,
          (SELECT count(DISTINCT e.id) FROM real_event e JOIN real_reconcile_history h ON h.account_alias=e.account_alias
            AND h.trade_date=e.event_date WHERE e.account_alias=:a AND e.event_date=c.trade_date
            AND e.created_at>h.created_at) AS late_records
        FROM trade_calendar c LEFT JOIN real_day_lock l ON l.account_alias=:a AND l.trade_date=c.trade_date
        LEFT JOIN real_snapshot s ON s.account_alias=:a AND s.trade_date=c.trade_date
        WHERE c.is_open AND c.trade_date BETWEEN :start AND :end ORDER BY c.trade_date
    """), params).mappings().all()
    if scope := book["asset_scope"]:
        if settings is None:
            raise ValueError("独立账本验收需要日报配置")
        return _scoped_workflow(conn, settings, scope, alias, window, days, params, now)
    batches = conn.execute(text("""
        SELECT DISTINCT ON (plan_date) id,plan_date,report->>'execution_day' AS execution_day,
            report->'parameters'->>'forward_version' AS version
        FROM etf_plan_batch b WHERE scope='real' AND report->'execution'->>'ledger_alias'=:a
          AND plan_date>=:start-10 AND plan_date<=:end
          AND NOT EXISTS (SELECT 1 FROM real_reconcile_history h WHERE h.account_alias=:a
            AND h.trade_date<=b.plan_date AND h.created_at>=b.created_at)
        ORDER BY plan_date, id DESC
    """), params).mappings().all()
    snapshots = dict(conn.execute(text("""
        SELECT DISTINCT ON (d) observed_at AT TIME ZONE 'Asia/Shanghai'::text AS d_local, payload
        FROM (SELECT *, (observed_at AT TIME ZONE 'Asia/Shanghai')::date AS d
          FROM broker_execution_snapshot WHERE account_alias=:a) s
        WHERE d BETWEEN :start AND :end AND (observed_at AT TIME ZONE 'Asia/Shanghai')::time >= TIME '15:00'
        ORDER BY d, observed_at DESC
    """), params).all())
    snapshots = {timestamp.date(): payload for timestamp, payload in snapshots.items()}
    notes = conn.execute(text("""
        SELECT trade_date,state,note,created_at FROM etf_forward_note
        WHERE account_alias=:a AND window_start=:start ORDER BY id
    """), params).mappings().all()
    plans = conn.execute(text("""
        SELECT p.id,p.etf_batch_id,p.code,p.shares,COALESCE(sum(e.shares),0) AS filled,
               COALESCE(sum(e.shares*e.price),0) AS value
        FROM trade_plan p LEFT JOIN real_event e ON e.account_alias=p.ledger_alias AND e.plan_id=p.id::text
        WHERE p.ledger_alias=:a AND p.kind='etf_real' AND p.expires_on BETWEEN :start AND :end
          AND p.action IN ('buy','add','reduce','exit') AND p.shares>0 AND p.blocked IS NULL GROUP BY p.id
    """), params).mappings().all()
    by_day = {b["plan_date"]: b for b in batches}
    for_day = {b["execution_day"]: b for b in batches}
    rows = []
    for raw in days:
        row = dict(raw)
        row.pop("broker_available_cash")
        row.pop("last_reopen")
        row.pop("reopen_id")
        day = row["day"]
        archive = by_day.get(day)
        execution = for_day.get(day.isoformat())
        past_close = day < now.date() or day == now.date() and now.time() >= time(15)
        relevant = [p for p in plans if execution and p["etf_batch_id"] == execution["id"]]
        fills, issues = _verify_fills(relevant, snapshots.get(day)) if execution else ("missing", [])
        history = [dict(n) for n in notes if n["trade_date"] == day]
        reconciled = row["lock_status"] == "reconciled" and row["valuation_status"] == "complete"
        frozen = archive and archive["version"] == window["strategy_version"]
        if execution and execution["version"] != window["strategy_version"]:
            issues.append("执行批次策略版本与冻结版本不一致")
        row.update({"archive": "frozen" if frozen else "version_changed" if archive else "missing",
                    "fills": fills if past_close else "pending", "issues": issues if past_close else [],
                    "reconciled": reconciled, "notes": history, "closed": past_close,
                    "after_close_evidence": day in snapshots,
                    "complete": bool(past_close and row["benchmark_ready"] and reconciled and frozen
                                     and fills in {"no_orders", "verified"} and not issues
                                     and (not history or history[-1]["state"] == "resolved"))})
        rows.append(row)
    return {"window": {**window, "end_date": end}, "days": rows}


def _scoped_workflow(conn, settings, scope, alias, window, days, params, now):
    from app.analysis.closing_report import EXECUTION_STATUSES, archived_reports, reports_for_day, scoped_settings
    from app.ledger.broker_review import ACTIVE, observed_order_evidence, working_orders

    settings = scoped_settings(settings, scope)
    report_version = window["strategy_version"]
    snapshots = {row["day"]: row for row in conn.execute(text("""
        SELECT DISTINCT ON (day) day,observed_at,payload
        FROM (SELECT (observed_at AT TIME ZONE 'Asia/Shanghai')::date AS day,observed_at,payload
              FROM broker_execution_snapshot WHERE account_alias=:a) s
        WHERE day BETWEEN :start AND :end AND (observed_at AT TIME ZONE 'Asia/Shanghai')::time >= TIME '15:00'
        ORDER BY day,observed_at DESC
    """), params).mappings()}
    notes = conn.execute(text("""
        SELECT trade_date,state,note,created_at FROM etf_forward_note
        WHERE account_alias=:a AND window_start=:start ORDER BY id
    """), params).mappings().all()
    reviews = {(row["trade_date"], row["evidence_fingerprint"]): dict(row) for row in conn.execute(text("""
        SELECT trade_date,evidence_fingerprint,reason,reviewed_at FROM closing_historical_review
        WHERE account_alias=:a AND trade_date BETWEEN :start AND :end
    """), params).mappings()}
    positions = {}
    for row in conn.execute(text("""
        SELECT trade_date,code,shares,sellable_shares FROM real_position_snapshot
        WHERE account_alias=:a AND trade_date BETWEEN :start AND :end AND shares>0
    """), params).mappings():
        positions.setdefault(row["trade_date"], {})[row["code"]] = row["shares"], row["sellable_shares"]
    evidence = observed_order_evidence(conn, alias, params["start"], params["end"], until=now, filled_only=False)
    by_day = {}
    for (day, _), order in evidence.items():
        by_day.setdefault(day, []).append(order)

    rows = []
    for raw in days:
        row = dict(raw)
        day = row["day"]
        closed = day < now.date() or day == now.date() and now.time() >= time(15)
        report, execution = reports_for_day(settings, day)
        if not report or report["account"] != alias or report["status"] not in EXECUTION_STATUSES:
            report = next((item for item in archived_reports(settings, day)
                           if item["account"] == alias and item["status"] in EXECUTION_STATUSES), None)
        frozen = report and report.get("forward_version") == report_version
        available = row.pop("broker_available_cash")
        last_reopen = row.pop("last_reopen")
        reopen_id = row.pop("reopen_id")
        reconciled = row["lock_status"] == "reconciled" and row["valuation_status"] == "complete" and available is not None
        if scope == "stock":
            row["benchmark_ready"] = bool(report and report.get("stock_readiness", {}).get("ready"))
        else:
            row["benchmark_ready"] = bool(row["benchmark_ready"] and report and not report.get("etf_waiting"))

        issues = []
        fills = "missing"
        broker = snapshots.get(day)
        if closed and execution and execution["account"] == alias and broker:
            if execution.get("forward_version") != report_version:
                issues.append("当日执行票据版本与冻结版本不同")
            orders_by_id = {(str(day), o["order_id"]): o for o in by_day.get(day, [])}
            carryovers, _ = working_orders(conn, alias, day, broker, broker["observed_at"])
            for order in carryovers:
                if order["state"] in ACTIVE:
                    orders_by_id.setdefault((order["order_session"], order["order_id"]), order)
            orders = list(orders_by_id.values())
            actual = closing_tickets.session_fills(conn, alias, day)
            used = {closing_tickets.link(o) for o in orders} | {row["plan_id"] for row in actual}
            known = {closing_tickets.link(t) for t in execution["tickets"]}
            prior = _previous_tickets(settings, execution, (used - known) - {None}, report_version)
            broker_payload = broker["payload"]
            issues.extend(_settlement_issues(broker_payload, available, positions.get(day, {})))
            checked, differences = _scoped_fills(execution, broker_payload, orders, actual, ACTIVE, prior)
            issues.extend(differences)
            fills = checked if not issues else "review"
        elif closed:
            issues.append("缺少本执行日对应的独立日报或收盘后券商快照")

        history = [dict(n) for n in notes if n["trade_date"] == day]
        needs_history = bool(closed and report and last_reopen and last_reopen >= datetime.fromisoformat(report["generated_at"]))
        if closed and last_reopen and execution and not needs_history:
            execution_reopen = conn.execute(text("""
                SELECT max(created_at) FROM real_reconcile_history WHERE account_alias=:a AND trade_date<=:decision
            """), {"a": alias, "decision": execution["day"]}).scalar()
            needs_history = bool(execution_reopen and execution_reopen >= datetime.fromisoformat(execution["generated_at"]))
        history_data = None
        accepted_review = None
        if (needs_history and frozen and reconciled and row["benchmark_ready"] and fills in {"no_orders", "verified"}
                and not issues and execution and broker):
            material = (report["revision"], execution["revision"], reopen_id, broker["observed_at"].isoformat(),
                        str(available), positions.get(day, {}), sorted(orders, key=lambda o: (o.get("valid_on") or "", o["order_id"])),
                        sorted((dict(trade) for trade in actual), key=lambda t: (t["code"], t["side"], t["plan_id"] or "")))
            key = hashlib.sha256(json.dumps(material, default=str, sort_keys=True).encode()).hexdigest()
            accepted_review = reviews.get((day, key))
            history_data = {"fingerprint": key, "report_revision": report["revision"],
                            "execution_revision": execution["revision"]}
        if needs_history and not accepted_review:
            issues.append("归档后账本已重开，待完成历史复核")
        archive = "frozen" if frozen else "version_changed" if report else "missing"
        if needs_history and frozen:
            archive = "rechecked" if accepted_review else "reopened"
        row.update({"archive": archive, "fills": fills if closed else "pending", "issues": issues,
                    "reconciled": reconciled, "notes": history, "closed": closed,
                    "historical_review": accepted_review, "historical_review_required": needs_history,
                    "historical_review_ready": bool(history_data and not accepted_review), "history_evidence": history_data,
                    "after_close_evidence": broker is not None,
                    "complete": bool(closed and row["benchmark_ready"] and reconciled and frozen
                                     and fills in {"no_orders", "verified"} and not issues
                                     and (not history or history[-1]["state"] == "resolved"))})
        rows.append(row)
    return {"window": {**window, "end_date": params["end"]}, "days": rows}


def _settlement_issues(snapshot, available, positions):
    issues = []
    if snapshot.get("snapshot_kind", "full") != "full":
        issues.append("日终验收需要最新的全量券商快照")
    if available is not None and abs(Decimal(str(available)) - Decimal(str(snapshot["available_cash"]))) >= Decimal("0.01"):
        issues.append("券商快照可用资金与日终对账不一致")
    actual = snapshot["sellable"]
    differs = {code for code, (shares, qty) in positions.items()
               if actual.get(code, 0) > shares or (qty is not None and qty != actual.get(code, 0))}
    differs.update(code for code, qty in actual.items() if qty and code not in positions)
    return [*issues, *(f"{code} 券商快照可卖数量与日终对账不一致" for code in sorted(differs))]


@account_transaction
def review_history(conn, alias, start, day, reason, settings):
    if not reason.strip() or len(reason.strip()) > 500:
        raise ValueError("请填写历史复核依据")
    rows = workflow(conn, alias, start=start, settings=settings)["days"]
    row = next((r for r in rows if r["day"] == day), None)
    if not row or not row.get("history_evidence"):
        raise ValueError("请先重新锁定对账，并补齐归档和券商终态证据")
    evidence = row["history_evidence"]
    inserted = conn.execute(text("""
        INSERT INTO closing_historical_review (account_alias,trade_date,evidence_fingerprint,report_revision,execution_revision,reason)
        VALUES (:alias,:day,:fingerprint,:report_revision,:execution_revision,:reason)
        ON CONFLICT DO NOTHING RETURNING reviewed_at
    """), {**evidence, "alias": alias, "day": day, "reason": reason.strip()}).scalar()
    return {"trade_date": day, "reviewed_at": inserted or row["historical_review"]["reviewed_at"]}


def _previous_tickets(settings, execution, wanted, version):
    if not wanted:
        return []
    archive = settings.closing_report.directory / execution["day"]
    found = {}
    for path in archive.glob("*.json"):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (report.get("account") == execution["account"] and report.get("execution_day") == execution["execution_day"]
                and report.get("forward_version") == version):
            for ticket in report["tickets"]:
                if (ref := closing_tickets.link(ticket)) in wanted:
                    found[ref] = ticket
            if found.keys() == wanted:
                break
    return list(found.values())


def _scoped_fills(report, snapshot, orders, actual, active_states, prior=()):
    tickets = [t for t in report["tickets"] if t["shares"] and not t.get("blocked") and not t.get("reference_only")]
    refs = {closing_tickets.link(t): t for t in tickets if closing_tickets.link(t)}
    issues = ["执行日报有未按新版归档的票据"] if len(refs) != len(tickets) else []
    refs.update((closing_tickets.link(t), t) for t in prior)
    ledger = {row["plan_id"]: row for row in actual if row["plan_id"] in refs}
    oco_fills = {}
    oco_orders = {}
    strict = report.get("strict_execution_contract", False)
    for ref, ticket in refs.items():
        matched = [o for o in orders if closing_tickets.link(o) == ref]
        if matched and ref in snapshot.get("skipped_tickets", {}):
            issues.append(f"{ticket['code']} {ref} 同时有券商委托和未提交登记")
            continue
        if not matched and ref in snapshot.get("skipped_tickets", {}) and ref not in ledger:
            continue
        if not matched or any(o["state"] in active_states for o in matched):
            issues.append(f"{ticket['code']} {ref} 待补最终委托或未提交原因")
            continue
        quantity = sum(o["filled"] for o in matched)
        value = sum(o["filled"] * o["mean_price"] for o in matched if o["filled"])
        booked = ledger.get(ref, {})
        tick = .001 if ticket["asset_type"] == "etf" else .01
        if (quantity > ticket["shares"] or quantity != float(booked.get("shares", 0))
                or abs(value - float(booked.get("turnover", 0))) > quantity * tick + .01):
            issues.append(f"{ticket['code']} {ref} 的成交数量或均价有差异")
        for order in matched:
            fields = ("role", "operator", "trigger", "limit", "shares")
            changed = [field for field in fields if ticket.get(field) is not None and
                       (strict or order.get(field) is not None) and order.get(field) != ticket[field]]
            if changed:
                issues.append(f"{ticket['code']} 委托 {order.get('order_id', ref)} 与原票据参数不一致（{'、'.join(changed)}）")
            if order.get("oco_group") and not ticket.get("oco_group"):
                issues.append(f"{ticket['code']} 委托 {order.get('order_id', ref)} 关联了票据之外的互斥组")
        if ticket.get("limit") is not None and any(
            o["filled"] and (o["mean_price"] - ticket["limit"]) * (1 if ticket["side"] == "buy" else -1) > tick / 2
            for o in matched
        ):
            issues.append(f"{ticket['code']} {ref} 有成交越过原委托限价")
        if group := ticket.get("oco_group"):
            amount, cap = oco_fills.get(group, (0, 0))
            oco_fills[group] = amount + quantity, max(cap, ticket["shares"])
            oco_orders.setdefault(group, []).append((ticket["role"], matched))
    for group, legs in oco_orders.items():
        if len(legs) > 1:
            labels = {order.get("oco_group") for _, matched in legs for order in matched}
            if len(labels) != 1 or None in labels:
                issues.append(f"互斥委托 {group} 的两腿缺少可核实的同一券商互斥组")
        elif legs[0][0] == "take_profit" or any(o.get("oco_group") for o in legs[0][1]):
            issues.append(f"互斥委托 {group} 缺另一腿的券商记录")
    issues.extend(f"互斥委托 {group} 的成交合计超过组内数量" for group, (qty, cap) in oco_fills.items() if qty > cap)
    unlinked = [o for o in orders if closing_tickets.link(o) not in refs]
    extra = {o["code"] for o in unlinked if o["filled"]}
    issues.extend(f"{o['code']} 委托 {o.get('order_id', '')} 无票据且尚未终结" for o in unlinked if o["state"] in active_states)
    issues.extend(f"{o['code']} 委托 {o.get('order_id', '')} 待登记独立手工委托原因"
                  for o in unlinked if o["state"] not in active_states and not o["filled"] and not o.get("independent_reason"))
    extra.update(row["code"] for row in actual if row["plan_id"] not in refs)
    issues.extend(f"{code} 有未关联本执行日报的成交" for code in sorted(extra))
    return ("review" if issues else "verified" if refs or orders else "no_orders"), issues
