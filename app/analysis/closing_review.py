"""Compare planned tickets with observed broker orders. Broker actions remain manual."""

import hashlib
import json
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import text

from app.analysis.etf_quotes import account_quotes, review_quote, ticket_quote_issues
from app.analysis.closing_orders import stock_gap_loss, stock_pending
from app.analysis.etf_risk import live_purchase_issues
from app.bt.rules import load_etf_rules
from app.ledger import closing_tickets
from app.ledger.broker_review import ACTIVE, MARKET_ZONE, observed_order_evidence, snapshot_for_day, working_orders


def decision_versions(settings, conn, alias, day, session, asset, stock_codes=()):
    """Version the durable inputs used to create scoped executable tickets."""
    day, session = date.fromisoformat(str(day)), date.fromisoformat(str(session))
    params = {"alias": alias, "day": day, "session": session, "asset": asset,
              "start": day - timedelta(days=800 if asset == "etf" else 430), "codes": sorted(set(stock_codes))}
    account = conn.execute(text("""
        SELECT to_jsonb(d)::text, to_jsonb(s)::text,
               (SELECT jsonb_agg(to_jsonb(p) ORDER BY p.asset_type,p.code)::text
                FROM real_position_snapshot p WHERE p.account_alias=:alias AND p.trade_date=:day),
               COALESCE((SELECT max(id) FROM real_reconcile_history
                         WHERE account_alias=:alias AND trade_date<=:day),0)
        FROM real_day_lock d JOIN real_snapshot s USING (account_alias,trade_date)
        WHERE d.account_alias=:alias AND d.trade_date=:day AND d.status='reconciled'
          AND d.broker_available_cash IS NOT NULL AND s.source='statement' AND s.status='complete'
    """), params).first()
    account_version = hashlib.sha256(repr(tuple(account)).encode()).hexdigest() if account else None
    market = conn.execute(text("""
        SELECT
            (SELECT sum(hashtextextended(ROW(code,trade_date,adjust,open,high,low,close,pre_close,volume,amount)::text,0)::numeric)
             FROM daily_bars WHERE asset_type=:asset AND adjust IN ('none','qfq') AND trade_date BETWEEN :start AND :day
               AND (:asset='etf' OR code=ANY(:codes))),
            (SELECT sum(hashtextextended(ROW(code,trade_date,hfq_factor)::text,0)::numeric)
             FROM adj_factor_step WHERE asset_type=:asset AND (trade_date<=:day OR :asset='stock')
               AND (:asset='etf' OR code=ANY(:codes))),
            (SELECT sum(hashtextextended(ROW(code,status)::text,0)::numeric)
             FROM adj_factor_build WHERE asset_type=:asset
               AND (:asset='etf' OR code=ANY(:codes))),
            (SELECT sum(hashtextextended(ROW(code,name,list_date,delist_date,tradable,status)::text,0)::numeric)
             FROM instruments WHERE asset_type=:asset AND (:asset='etf' OR code=ANY(:codes))),
            (SELECT sum(hashtextextended(ROW(trade_date,is_open)::text,0)::numeric)
             FROM trade_calendar WHERE trade_date BETWEEN :start AND :session)
    """), params).one()
    files = {"corporate_actions": settings.etf_plan.corporate_actions_path}
    if asset == "etf":
        files["exchange_rules"] = settings.etf_plan.exchange_rules_path
    else:
        files["fundamentals"] = settings.closing_report.stock_fundamentals_path
    rules = {}
    for name, path in files.items():
        try:
            rules[name] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except FileNotFoundError:
            rules[name] = None
    config = {"trading": settings.trading.model_dump(mode="json"),
              "oco": settings.closing_report.sell_oco_supported,
              "quote_guard": settings.closing_report.model_dump(mode="json", include={
                  "etf_quote_guard", "stock_quote_guard", "quote_guard_overrides"}),
              "risk": (settings.etf_plan.risk if asset == "etf" else settings.risk_budget).model_dump(mode="json")}
    if asset == "stock":
        config["stock"] = settings.closing_report.model_dump(mode="json", include={
            "stock_codes", "stock_live_horizons", "stock_holding_horizons", "stock_budgets"})
        config["stock"]["watchlist"] = settings.watchlist.stocks
    else:
        config["etf"] = settings.etf_plan.model_dump(mode="json", exclude={
            "quote_snapshots_path", "corporate_actions_path", "exchange_rules_path"})
    return {"reconciliation": account_version, "market": hashlib.sha256(repr(tuple(market)).encode()).hexdigest(),
            "rules": rules, "settings": hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest(),
            "stock_codes": params["codes"]}


def decision_issue(settings, conn, report):
    asset = report.get("asset_scope")
    if not asset:
        return None
    previous = report.get("decision_versions")
    if not previous or not previous["reconciliation"]:
        return "日报缺少决策版本，请重新生成"
    current = decision_versions(settings, conn, report["account"], report["day"], report["execution_day"],
                                asset, previous.get("stock_codes", ()))
    if current["reconciliation"] != previous["reconciliation"]:
        return "决策日券商对账已改变，请重新生成日报"
    if current["market"] != previous["market"]:
        return "决策日行情、复权、标的资料或日历已更新，请重新生成日报"
    if current["rules"] != previous["rules"] or current["settings"] != previous["settings"]:
        return "策略参数或交易资料已改变，请重新生成日报"
    return None


def order_changes(ticket, orders, prior=None):
    active = [order for order in orders if order["state"] in ACTIVE and order["code"] == ticket["code"]
              and order.get("asset_type", "etf") == ticket["asset_type"]]
    same_side = [o for o in active if o["side"] == ticket["side"]]
    conflict = [o for o in active if o["side"] != ticket["side"]]
    role = ticket["role"]
    matched = [o for o in same_side if o.get("role") == role and o.get("trigger") == ticket["trigger"]
               and o.get("limit") == ticket["limit"] and o["shares"] - o["filled"] == ticket["shares"]
               and o.get("operator") in (None, ticket.get("operator"))
               and o.get("valid_on") == ticket.get("valid_on")]
    paired = {"protection_stop", "take_profit"}
    other = [o for o in same_side if o not in matched
             and not (ticket.get("oco_group") and o.get("oco_group") == ticket["oco_group"]
                      and role in paired and o.get("role") in paired - {role})]
    if ticket.get("reference_only") or ticket.get("blocked"):
        operation = "reference"
        cancel = [o for o in same_side if o.get("role") == "take_profit"] if role == "take_profit" else []
    elif role == "cancel_only":
        targets = ticket.get("cancel_targets")
        cancel = [o for o in same_side if o.get("valid_on") and o["valid_on"] < ticket["valid_on"]
                  and (targets is None or o["order_id"] in targets)]
        operation = "cancel" if cancel else "reference"
    elif (ticket["side"] == "buy" and conflict) or (
            role in {"rebalance", "take_profit", "exit"} and ticket["side"] == "sell"
            and any(o.get("role") in {None, "protection_stop", "exit"} for o in other)):
        operation, cancel = "review_protection", []
    elif other or conflict:
        operation, cancel = "replace", other + conflict
    elif matched:
        operation, cancel = "keep", matched[1:]
        if cancel:
            operation = "cancel_duplicate"
    else:
        changed = prior and (prior.get("trigger") != ticket["trigger"] or prior.get("limit") != ticket["limit"])
        operation, cancel = ("review_previous" if changed else "new"), []
    return {"operation": operation, "cancel_ids": [o["order_id"] for o in cancel],
            "active_ids": [o["order_id"] for o in active],
            "old_trigger": (matched or other)[0].get("trigger") if (matched or other) else (prior or {}).get("trigger"),
            "old_limit": (matched or other)[0].get("limit") if (matched or other) else (prior or {}).get("limit")}


def _bought_marks(asset, evidence, ledger_fills):
    confirmed, booked = {}, {}
    for order in evidence:
        if order.get("asset_type", "etf") == asset and order["side"] == "buy":
            key = order["code"], closing_tickets.link(order) or "unlinked-broker"
            confirmed[key] = confirmed.get(key, 0) + order["filled"] * order["mean_price"]
    for row in ledger_fills:
        if row["asset_type"] == asset and row["side"] == "buy":
            key = row["code"], row["plan_id"] or "unlinked-ledger"
            booked[key] = booked.get(key, 0) + float(row["turnover"])
    new_marks = {}
    for code, reference in confirmed.keys() | booked.keys():
        key = code, reference
        new_marks[code] = new_marks.get(code, 0) + max(confirmed.get(key, 0), booked.get(key, 0))
    return new_marks


def _stock_live_risk(control, orders, evidence, ledger_fills, candidates, day, *, withdrawals=0):
    if not candidates:
        return {}
    if not control:
        return {row["key"]: ["日报缺少组合风险底稿，请按决策日重新核对"] for row in candidates}
    equity = control.get("equity", 0)
    capacity = max(0, 1 - withdrawals / equity) if withdrawals and equity > 0 else float(not withdrawals)
    pending, reserved_loss, unknown = stock_pending(orders, day)
    new_marks = _bought_marks("stock", evidence, ledger_fills)
    confirmed_loss = sum(stock_gap_loss(code, value, 1, day) for code, value in new_marks.items())
    combined = control["held_loss"] + reserved_loss + confirmed_loss + sum(row["stress_risk"] for row in candidates)
    positions = control["holdings"]
    count = len(positions.keys() | pending.keys() | new_marks.keys() | {row["code"] for row in candidates})
    common = []
    if unknown:
        common.append("在途股票买单缺委托限价，无法核实组合风险")
    if combined > capacity * control["portfolio_cap"] + .01:
        common.append("已持有、在途与拟成交的组合压力损失超过风险上限")
    if count > control["max_positions"]:
        common.append("拟成交后超过持仓数量上限")
    issues = {}
    for row in candidates:
        code = row["code"]
        held = positions.get(code, {})
        marked = held.get("shares", 0) * max(held.get("price", 0), row["limit"])
        projected = marked + new_marks.get(code, 0) + pending.get(code, 0) + row["shares"] * row["limit"]
        issues[row["key"]] = list(common)
        if projected > capacity * control["name_cap"] + .01:
            issues[row["key"]].append("拟成交后单只股票权重超过上限")
    return issues


def live_review(settings, conn, report):
    now = datetime.now(MARKET_ZONE)
    day = report.get("execution_day")
    alias = report.get("account")
    if not day or not alias or day != now.date().isoformat() or now.hour >= 15:
        return {}
    snapshot = snapshot_for_day(conn, alias, day, now)
    cfg = settings.etf_plan
    valid = bool(snapshot and 0 <= (now - snapshot["observed_at"]).total_seconds() <= cfg.broker_snapshot_max_age_seconds)
    payload = snapshot["payload"] if valid else {}
    orders, missing = working_orders(conn, alias, now.date(), snapshot, now)
    fills = observed_order_evidence(conn, alias, now.date(), now.date(), until=now, by_fill_date=True)
    executed = {(order.get("asset_type", "etf"), order["code"], order["side"]) for order in fills.values()}
    ledger_fills = closing_tickets.session_fills(conn, alias, now.date())
    executed.update((row["asset_type"], row["code"], row["side"]) for row in ledger_fills)
    build = report.get("campaign")
    progress = None
    campaign = None
    if build and report["tickets"]:
        from app.ledger import investment

        campaign = investment.current_campaign(conn, alias)
        if campaign and campaign["id"] == build["id"] and campaign["state"] == "open":
            progress = investment.campaign_progress(conn, campaign, now.date(), orders,
                                                     settings.trading, until=now)
    version_issue = decision_issue(settings, conn, report) if report["tickets"] else None
    unchanged = report.get("asset_scope") or conn.execute(text("""
        SELECT EXISTS (SELECT 1 FROM real_day_lock
          WHERE account_alias=:a AND trade_date=:d AND status='reconciled')
          AND NOT EXISTS (SELECT 1 FROM real_reconcile_history
          WHERE account_alias=:a AND trade_date<=:d AND created_at>=:published)
    """), {"a": alias, "d": report["day"], "published": report["generated_at"]}).scalar()
    results = {}
    quotes = account_quotes(conn, alias, [t["code"] for t in report["tickets"]], now)
    active_buys = {(o.get("asset_type", "etf"), o["code"]) for o in orders
                   if o["side"] == "buy" and o["state"] in ACTIVE}
    unavailable = active_buys | {(asset, code) for asset, code, side in executed if side == "buy"}
    eligible_buys = 0.0
    by_horizon = {}
    stock_candidates = []
    etf_candidates = []
    for row in report["tickets"]:
        if (row["side"] != "buy" or row.get("blocked") or row.get("reference_only")
                or (row["asset_type"], row["code"]) in unavailable
                or (progress and row["code"] in progress["unresolved_fills"])):
            continue
        cost = row.get("estimated_cost", 0)
        eligible_buys += cost
        if row["asset_type"] == "stock" and report.get("asset_scope") == "stock":
            stock_candidates.append(row)
        if row["asset_type"] == "etf" and report.get("asset_scope") == "etf":
            etf_candidates.append(row)
        if row.get("campaign_ticket_id") and (horizon := row.get("horizon")):
            by_horizon[horizon] = by_horizon.get(horizon, 0.0) + cost
    withdrawals = float(conn.execute(text("""
        SELECT COALESCE(sum(amount),0) FROM real_event WHERE account_alias=:a AND event_date=:d AND kind='withdraw'
    """), {"a": alias, "d": day}).scalar()) if stock_candidates or etf_candidates else 0
    purchase_issues = _stock_live_risk(report.get("stock_risk"), orders, fills.values(),
                                      ledger_fills, stock_candidates, now.date(), withdrawals=withdrawals)
    if etf_candidates:
        params = {"alias": alias, "day": report["day"]}
        equity = conn.execute(text("""
            SELECT total_equity FROM real_snapshot WHERE account_alias=:alias AND trade_date=:day
        """), params).scalar()
        holdings = conn.execute(text("""
            SELECT code,shares,close FROM real_position_snapshot
            WHERE account_alias=:alias AND trade_date=:day AND asset_type='etf' AND shares>0
        """), params).mappings().all()
        limits = settings.etf_plan.risk
        if progress is not None:
            limits = limits.model_copy(update={
                "max_symbol_weight": min(limits.max_symbol_weight, campaign["parameters"]["max_weight"]),
                "max_index_weight": min(limits.max_index_weight, campaign["parameters"]["max_index_weight"]),
            })
        rules = load_etf_rules(settings.etf_plan.exchange_rules_path)
        purchase_issues.update(live_purchase_issues(limits, rules, now.date(), max(0, float(equity or 0) - withdrawals),
            payload.get("available_cash", 0), holdings, orders, _bought_marks("etf", fills.values(), ledger_fills), etf_candidates))
    for ticket in report["tickets"]:
        change = order_changes(ticket, orders, prior={"trigger": ticket.get("old_trigger"),
                               "limit": ticket.get("old_limit")} if not valid and ticket.get("old_trigger") is not None else None)
        issues = list(purchase_issues.get(ticket["key"], []))
        if missing.intersection(change["active_ids"]):
            change.update(operation="review_previous", cancel_ids=[])
            issues.append("此前的在途委托未出现在最新快照，请补报最终状态")
        ref = closing_tickets.link(ticket)
        if report.get("asset_scope") and ticket["shares"] > 0 and not ref and not ticket.get("reference_only"):
            issues.append("日报票据尚未按新版归档，请重新核对决策日")
        if not valid:
            issues.append("请导入本执行日仍有效的券商快照")
        if (ticket["asset_type"], ticket["code"], ticket["side"]) in executed and ticket["role"] != "cancel_only":
            side_text = "买入" if ticket["side"] == "buy" else "卖出"
            issues.append(f"已有本执行日同标的{side_text}成交，请核对成交并等待后续日报")
        if ticket.get("campaign_ticket_id"):
            if progress is None:
                issues.append("建仓计划已关闭或变更")
            elif ticket["code"] in progress["retired_targets"]:
                issues.append("原建仓目标已进入复评")
            elif progress["ticket_fills"].get(ticket["campaign_ticket_id"], 0):
                issues.append("该票据已有成交，请核对在途余量并等待后续日报更新")
            elif ticket["code"] in progress["unresolved_fills"]:
                issues.append("券商成交待关联建仓票据或说明无关")
            elif progress["unpriced"] or progress["differences"] or eligible_buys > progress["remaining"] + .001:
                issues.append("建仓剩余预算、在途占用或成交待复核")
            elif (horizon := ticket.get("horizon")) and by_horizon.get(horizon, 0) > progress["horizons"].get(
                    horizon, {}).get("remaining", 0) + .001:
                issues.append("本周期累计成本和在途占用超过预算")
        elif ticket["side"] == "buy" and build and report.get("asset_scope") and (
                not campaign or campaign["id"] != build["id"] or campaign["state"] != "completed"):
            issues.append("本账本建仓状态已变更，请重新核对日常买入票据")
        if not unchanged:
            issues.append("决策日券商对账已改变，请复核报告")
        if version_issue:
            issues.append(version_issue)
        if change["cancel_ids"]:
            issues.append("先在券商核对撤单结果并刷新快照")
        if change["operation"] == "review_protection":
            issues.append("已有卖出保护或待核实卖单，请在券商核对保护连续性")
        if ticket["side"] == "buy" and max(ticket.get("estimated_cost") or 0, eligible_buys) > payload.get("available_cash", 0) + .001:
            issues.append("券商可用资金不足以覆盖剩余候选买单")
        if ticket["side"] == "sell" and ticket["shares"] > payload.get("sellable", {}).get(ticket["code"], 0):
            issues.append("券商可卖份额不足或待确认")
        etf = ticket["asset_type"] == "etf"
        path = cfg.quote_snapshots_path if etf else settings.closing_report.stock_quote_snapshots_path
        protective = ticket["side"] == "sell" and ticket["role"] in {"protection_stop", "exit"}
        quote = review_quote(path, ticket["code"], now, cfg.quote_max_age_seconds, require_iopv=etf and not protective,
                             uploaded=quotes.get(ticket["code"]))
        if change["operation"] == "new" and not ticket.get("reference_only"):
            if ticket.get("limit") is None:
                issues.append("缺少可核对的委托限价")
            else:
                issues.extend(ticket_quote_issues(quote, ticket, settings))
        matching = (ticket["asset_type"], ticket["code"], ticket["side"])
        broker_total = sum(row["filled"] for row in fills.values() if ref and closing_tickets.link(row) == ref)
        ledger_total = sum(row["shares"] for row in ledger_fills if ref and row["plan_id"] == ref)
        unlinked = sum(row["filled"] for row in fills.values()
                       if not closing_tickets.link(row)
                       and (row.get("asset_type", "etf"), row["code"], row["side"]) == matching)
        inflight = sum(o["shares"] - o["filled"] for o in orders
                       if o["state"] in ACTIVE and (o.get("asset_type", "etf"), o["code"], o["side"]) == matching
                       and closing_tickets.link(o) in (ref, None))
        snapshot_expiry = snapshot["observed_at"] + timedelta(seconds=cfg.broker_snapshot_max_age_seconds) if snapshot else None
        expiry = (min(snapshot_expiry, quote["expires_at"], now.replace(hour=15, minute=0, second=0, microsecond=0))
                  if snapshot_expiry and quote.get("expires_at") else None)
        status = {"planned": ticket["shares"], "broker_filled": broker_total, "ledger_filled": ledger_total,
                  "unlinked_filled": unlinked, "pending": inflight,
                  "remaining": None if unlinked else max(0, ticket["shares"] - max(broker_total, ledger_total) - inflight)}
        results[ticket["key"]] = {**change, "issues": issues, "quote": quote, "trace": status, "valid_until": expiry,
                                  "broker": {"source": (snapshot or {}).get("payload", {}).get("source"),
                                             "observed_at": (snapshot or {}).get("observed_at"), "expires_at": snapshot_expiry,
                                             "available_cash": payload.get("available_cash"),
                                             "sellable": payload.get("sellable", {}).get(ticket["code"])},
                                  "may_submit": not issues and not ticket.get("reference_only") and
                                  not ticket.get("blocked") and change["operation"] == "new" and ticket["shares"] > 0}
    groups = {}
    for ticket in report["tickets"]:
        if group := ticket.get("oco_group"):
            groups.setdefault(group, []).append(ticket)
    for group, members in groups.items():
        legs = {row["role"]: results[row["key"]] for row in members}
        stop, profit = legs.get("protection_stop"), legs.get("take_profit")
        if not stop or not profit or len(members) != 2:
            for row in members:
                result = results[row["key"]]
                result["may_submit"] = False
                result["issues"].append("互斥委托缺少完整两腿")
            continue
        paired = payload.get("oco_supported") is True and settings.closing_report.sell_oco_supported
        submit_group = bool(paired and stop["may_submit"] and profit["may_submit"])
        both_kept = bool(paired and stop["operation"] == profit["operation"] == "keep")
        for leg in (stop, profit):
            leg["oco"] = {"group": group, "may_submit_group": submit_group, "confirmed": paired}
        profit["may_submit"] = False
        if submit_group:
            expiry = min(stop["valid_until"], profit["valid_until"])
            stop["valid_until"] = profit["valid_until"] = expiry
            stop["may_submit"] = False
        elif not both_kept:
            profit["issues"].append("互斥委托未通过整组复核，止盈票据仅供参考")
            if stop["may_submit"] and stop["active_ids"]:
                stop["may_submit"] = False
                stop["issues"].append("同组已有在途委托，请先在券商核对整组保护")
    return results
