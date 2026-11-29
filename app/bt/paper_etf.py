"""按已归档 ETF 票据进行逐日纸面核验，保留当时的份数、资金与限价。"""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, timedelta

import pandas as pd
from sqlalchemy import text

from app.bt.actions import load_actions
from app.bt.execute import Order, Position, execute_orders, mark_equity
from app.bt.panel import load_panel
from app.bt.rules import etf_rule_for, limit_prices, load_etf_rules
from app.data.calendar import get_calendar
from app.db import get_engine


def _protection_review(actions, tickets, panel, idx, day, rules):
    """Report stop stress for shares held before the session, without assuming an exit."""
    by_code = {action["code"]: action for action in actions}
    reviews = []
    for ticket in tickets:
        code = ticket["code"]
        action = by_code[code]
        shares = action["current_shares"]
        stop = ticket.get("reference_stop")
        if not shares or not stop:
            continue
        opening = panel.raw_open.iloc[idx].get(code)
        low = panel.raw_low.iloc[idx].get(code) if panel.raw_low is not None else None
        close = panel.raw_close.iloc[idx].get(code)
        ref = action["ref_price"]
        prior = panel.raw_pre_close.iloc[idx].get(code) if panel.raw_pre_close is not None else None
        exchange_pct, _ = etf_rule_for(rules, code, day)
        _, down = limit_prices(prior if pd.notna(prior) and prior > 0 else ref, code, "etf", day,
                               exchange_pct=exchange_pct)
        issues = []
        if pd.isna(opening) or pd.isna(low):
            issues.append("missing_session")
        elif min(opening, low) <= stop:
            if opening <= down:
                issues.append("limit_down")
            elif opening < stop:
                issues.append("gap_below_stop")
            if ticket.get("sellable") is None or ticket["sellable"] < shares:
                issues.append("sellable_short")
            issues.append("fill_unverified")
        if issues:
            reviews.append({"code": code, "stop": stop, "shares": shares, "issues": issues,
                            "close_change": round(shares * (close - ref), 2) if pd.notna(close) else None})
    return reviews


def archived_orders(report: dict) -> list[dict]:
    return [{key: row[key] for key in ("code", "side", "shares", "trigger", "limit", "target_weight", "action")}
            for row in report["execution"]["rows"] if row.get("side")]


def replay_batch(settings, batch_id: int, *, engine=None) -> dict:
    engine = engine or get_engine(settings)
    with engine.connect() as conn:
        row = conn.execute(text("SELECT plan_date,report,digest FROM etf_plan_batch WHERE id=:i"),
                           {"i": batch_id}).mappings().one_or_none()
    if row is None:
        raise ValueError("找不到归档计划")
    report = row["report"]
    execution_day = report.get("execution_day")
    if report.get("scope") != "real" or not execution_day:
        raise ValueError("请使用包含精确份数与单日时效的真实 ETF 批次")
    day = date.fromisoformat(execution_day)
    plan_day = row["plan_date"]
    actions = report["actions"]
    positions = {
        a["code"]: Position(a["code"], "etf", int(a["current_shares"]), plan_day, float(a["ref_price"]))
        for a in actions if a["current_shares"]
    }
    orders = [
        Order(code=r["code"], asset_type="etf", side=r["side"], weight=r["target_weight"],
              reason="archived_ticket", shares=r["shares"], trigger=r["trigger"], limit=r["limit"],
              exit_all=r["action"] == "exit", valid_on=day)
        for r in archived_orders(report)
    ]
    if not actions:
        return {"batch_id": batch_id, "digest": row["digest"], "execution_day": day,
                "orders": [], "status": "no_orders"}
    codes = sorted({a["code"] for a in actions})
    calendar = get_calendar(engine=engine, start=day - timedelta(days=50), end=day)
    panel = load_panel(calendar.trading_days(day - timedelta(days=50), day), asset_types=("etf",),
                       codes=codes, cache=False, engine=engine)
    idx = panel.day_index.get(day)
    if idx is None or panel.raw_close.iloc[idx].notna().sum() == 0:
        return {"batch_id": batch_id, "digest": row["digest"], "execution_day": day,
                "orders": [], "status": "awaiting_close"}
    reference = load_etf_rules(settings.etf_plan.exchange_rules_path)
    frozen = report.get("execution", {}).get("rows", [])
    if frozen and all("exchange_rule" in item for item in frozen):
        reference = {item["code"]: [(day, None, item["exchange_rule"]["limit_pct"], item["exchange_rule"]["t0"])]
                     for item in frozen}
    verified = load_actions(settings.etf_plan.corporate_actions_path)
    actions_on_day = (panel.adjustment_changes or set()) | {(a.code, a.ex_date) for a in verified if a.asset_type == "etf"}
    if any((code, day) in actions_on_day for code in codes):
        return {"batch_id": batch_id, "digest": row["digest"], "execution_day": day,
                "orders": [], "status": "corporate_action_review"}
    cost = settings.trading.model_validate(report["parameters"]["trading"]).to_cost_settings()
    result = execute_orders(
        orders, day=day, i=idx, panel=panel, cash=float(report["cash"]), positions=positions,
        costs=cost, participation=report["parameters"]["participation"], equity=float(report["equity"]),
        etf_rules=reference,
    )
    mark = panel.raw_close.iloc[idx]
    valuation_complete = all(code in mark and mark[code] > 0 for code in result.positions)
    protection = _protection_review(actions, frozen, panel, idx, day, reference)
    return {"batch_id": batch_id, "digest": row["digest"], "execution_day": day,
            "status": "conservative_daily_replay", "cash": result.cash,
            "equity": mark_equity(result.cash, result.positions, mark) if valuation_complete else None,
            "protection_review": protection,
            "protection_close_change": (
                round(sum(item["close_change"] for item in protection), 2)
                if protection and all(item["close_change"] is not None for item in protection) else None
            ),
            "orders": [asdict(fill) for fill in result.fills]}
