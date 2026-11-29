"""Deliver calendar-day reports and keep immutable versions on disk."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import Lock

from loguru import logger
from sqlalchemy import text

from app.analysis.closing_orders import (
    ETF_PROTECTION,
    HORIZONS,
    stock_entries,
    financial_check,
    fundamentals,
    protect_position,
    stock_pending,
    stock_features,
    stock_history,
)
from app.analysis.closing_review import decision_versions, order_changes
from app.analysis.etf_plan import ModelHolding, ModelState, build_etf_plan, effective_equity
from app.analysis.prices import load_bars
from app.bt.actions import load_actions
from app.bt.rules import etf_rule_for, load_etf_rules, round_price
from app.data.calendar import TradingCalendar
from app.data.risk_names import is_delisting_name, is_st_name
from app.db import get_engine
from app.ledger import closing_tickets, forward_review, investment, store
from app.ledger.broker_review import ACTIVE, MARKET_ZONE, snapshot_for_day, working_orders

_generation = Lock()
STATUS = {
    "actions": "有操作建议", "none": "今日无新增操作", "market": "行情待齐",
    "account": "对账待确认", "failed": "生成失败", "closed": "休市", "missed": "历史补记",
}


def scoped_settings(settings, asset):
    if asset is None:
        return settings
    return settings.model_copy(update={"closing_report": settings.closing_report.model_copy(
        update={"directory": settings.closing_report.directory / asset})})


class AccountPending(ValueError):
    pass


def load_report(settings, day: date) -> dict | None:
    try:
        return json.loads((settings.closing_report.directory / f"{day}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeError):
        logger.warning("收盘日报索引异常，将以新版本恢复 {}", day)
        return None


def _atomic(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temp = Path(stream.name)
        stream.write(content)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _publish(settings, payload, now, *, make_current=True):
    directory = settings.closing_report.directory
    day = date.fromisoformat(payload["day"])
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
    revision = hashlib.sha256(encoded.encode()).hexdigest()
    existing = load_report(settings, day)
    if existing and existing["revision"] == revision:
        return existing
    report = {**payload, "revision": revision, "generated_at": now.isoformat()}
    archived = directory / day.isoformat() / f"{revision}.json"
    if archived.exists():
        serialized = archived.read_text(encoding="utf-8")
        report = json.loads(serialized)
    else:
        serialized = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        _atomic(archived, serialized)
    if make_current:
        _atomic(directory / f"{day}.md", render(report))
        _atomic(directory / f"{day}.json", serialized)
    return report


def render(report):
    lines = [f"# 收盘操作日报 · {report['day']}", "",
             f"状态 **{STATUS[report['status']]}** · 账本 {report.get('account') or '待确认'}",
             f"建议适用日 {report.get('execution_day') or '待核对'}",
             "", *[f"- {msg}" for msg in report["messages"]]]
    if gaps := report.get("protection_gaps"):
        lines.extend(["", "## 持仓保护缺口", ""])
        for gap in gaps:
            lines.append(f"- {gap['code']} · {gap['shares']} 股或份 · {gap['value']:.2f} 元 · {gap['reason']}")
    for row in report["tickets"]:
        lines.extend(["", f"### {row['code']} · {row['asset_type']} · {row['operation']}",
                      f"- {row['reason']}",
                      f"- 触发 {row['operator']} {row['trigger']} · 限价 {row['limit']} · {row['shares']} 股或份"])
        if row.get("stop_loss") is not None:
            lines.append(f"- 止损 {row['stop_loss']} · 止盈 {row['take_profit']}")
        if row.get("old_trigger") is not None:
            lines.append(f"- 上版触发 {row['old_trigger']} · 委托限价 {row['old_limit']}")
        if row.get("cancel_ids"):
            lines.append(f"- 待撤单编号 {'、'.join(row['cancel_ids'])}")
        if row.get("blocked"):
            lines.append(f"- {row['blocked']}")
        if ticket_id := closing_tickets.link(row):
            lines.append(f"- 票据编号 `{ticket_id}`")
    return "\n".join(lines) + "\n"


def _prior_report(settings, day: date, account: str | None):
    for i in range(1, 32):
        prior = load_report(settings, day - timedelta(days=i))
        if prior and prior.get("account") == account and prior["tickets"]:
            return prior
    return None


EXECUTION_STATUSES = {"actions", "none"}


def reports_for_day(settings, day: date, *, include_blocked=False):
    report = load_report(settings, day)
    execution = None
    for i in range(1, 32):
        prior = load_report(settings, day - timedelta(days=i))
        statuses = EXECUTION_STATUSES | {"account", "market", "failed"} if include_blocked else EXECUTION_STATUSES
        if prior and (prior.get("execution_day") or prior.get("next_session")) == str(day) and prior["status"] in statuses:
            execution = prior
            break
        if not include_blocked and prior and (prior.get("execution_day") or prior.get("next_session")) == str(day):
            versions = archived_reports(settings, prior["day"])
            execution = next((item for item in versions if item["status"] in EXECUTION_STATUSES
                              and item.get("execution_day") == str(day) and item.get("account")), None)
            if execution:
                break
    return report, execution


def archived_reports(settings, day):
    reports = []
    for path in (settings.closing_report.directory / str(day)).glob("*.json"):
        try:
            reports.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(reports, key=lambda item: item["generated_at"], reverse=True)


def _account_state(conn, alias, day, *, as_of=False):
    book = store.get_account(conn, alias)
    if book is None:
        raise AccountPending("请先启用命名券商账本")
    locks = store.load_day_locks(conn, alias, day, day)
    snaps = store.load_snapshots(conn, alias, day, day, reconciled_only=True)
    if not locks or not snaps or snaps[0]["status"] != "complete" or locks[0]["broker_available_cash"] is None:
        raise AccountPending("需要同一决策日的完整对账和券商可用资金")
    if not as_of and conn.execute(text("SELECT 1 FROM real_event WHERE account_alias=:a AND event_date>:d LIMIT 1"),
                    {"a": alias, "d": day}).scalar():
        raise AccountPending("账本已有后续流水，请重新核对")
    from app.ledger.engine import book_on, replay

    cash = float(book["initial_cash"])
    holdings = book_on(replay(store.load_events(conn, alias, until=day), cash), day, cash).held()
    plan_ids = [p.opening_plan for p in holdings.values()
                if p.opening_plan and p.opening_plan.startswith(("build-", "day-"))]
    horizons = dict(conn.execute(text("""
        SELECT t.id,g.horizon FROM investment_ticket t JOIN investment_target g USING (campaign_id,code)
        JOIN investment_campaign c ON c.id=t.campaign_id
        WHERE c.account_alias=:a AND t.id=ANY(:ids)
        UNION ALL
        SELECT id,payload->>'horizon' FROM closing_execution_ticket
        WHERE account_alias=:a AND id=ANY(:ids)
    """), {"a": alias, "ids": plan_ids}).all()) if plan_ids else {}
    positions = []
    for row in conn.execute(text("""
        SELECT code,asset_type,shares,sellable_shares,cost_price,close
        FROM real_position_snapshot WHERE account_alias=:a AND trade_date=:d AND shares>0 ORDER BY asset_type,code
    """), {"a": alias, "d": day}).mappings():
        key = row["code"], row["asset_type"]
        origin = holdings.get(key)
        if not row["cost_price"] or not row["close"] or row["shares"] != int(row["shares"]) or not origin or not origin.opened_on:
            raise AccountPending("持仓成本、份额、收盘价或建仓日期需要核对")
        positions.append({"code": key[0], "asset_type": key[1], "shares": int(row["shares"]),
                          "sellable": min(int(row["shares"]), int(row["sellable_shares"] or 0)),
                          "cost": float(row["cost_price"]), "price": float(row["close"]),
                          "entry_date": str(origin.opened_on), "opening_horizon": horizons.get(origin.opening_plan)})
    return float(snaps[0]["total_equity"]), float(locks[0]["broker_available_cash"]), positions


def _bars(engine, code, asset, day):
    start = day - timedelta(days=430)
    raw, _ = load_bars(code, asset, start=start, end=day, adjust="none", engine=engine)
    adj, meta = load_bars(code, asset, start=start, end=day, engine=engine)
    for frame in (raw, adj):
        if frame.empty or frame.trade_date.iloc[-1].date() != day:
            return None, None, False
    return raw, adj, meta["adjust"] == "qfq" and all(float(frame.volume.iloc[-1]) > 0 for frame in (raw, adj))


def _stock_tickets(settings, engine, day, session, equity, cash, positions, codes, messages, financials, *,
                   live=False, initial_targets=None, horizon_cash=None, excluded_codes=(), replacement_horizons=(),
                   exposures=None, committed_risk=0, pending_codes=(), readiness=None, known_sessions=()):
    cfg = settings.closing_report
    if not codes:
        messages.append("股票候选池待配置，可使用自选股或 closing_report.stock_codes")
        if readiness is not None:
            readiness["candidate_configured"] = False
        return []
    holding_codes = {p["code"] for p in positions if p["asset_type"] == "stock"}
    with engine.connect() as conn:
        instruments = conn.execute(text("""
            SELECT code,name,tradable,list_date,delist_date FROM instruments
            WHERE asset_type='stock' AND code=ANY(:codes)
        """), {"codes": codes}).mappings().all()
    universe = {}
    unavailable = set(codes)
    suspended = []
    histories = {}
    required_horizons = set(cfg.stock_live_horizons) | set(cfg.stock_budgets) or {"medium"}
    for item in instruments:
        code = item["code"]
        if code in excluded_codes or (code in holding_codes and code not in (initial_targets or {})):
            unavailable.discard(code)
            continue
        if not item["tradable"] or is_st_name(item["name"]) or is_delisting_name(item["name"]):
            unavailable.discard(code)
            continue
        if item["list_date"] is None:
            continue
        if (day - item["list_date"]).days < 30 or (item["delist_date"] and day >= item["delist_date"]):
            unavailable.discard(code)
            continue
        raw, adj, quality = _bars(engine, code, "stock", day)
        if raw is not None and float(raw.volume.iloc[-1]) == 0:
            suspended.append(code)
            unavailable.discard(code)
            continue
        if raw is not None and quality:
            universe[code] = (item["name"], raw, adj)
            unavailable.discard(code)
            histories[code] = stock_history(raw, adj)
    data_ready = {horizon: {code for code, history in histories.items() if history.ready(horizon, day, known_sessions)}
                  for horizon in HORIZONS}
    missing_history = {horizon: sorted(universe.keys() - data_ready[horizon]) for horizon in sorted(required_horizons)}
    missing_financials = (sorted(code for code in universe if not financial_check(financials, code, day))
                          if "long" in required_horizons else [])
    if readiness is not None:
        readiness.update(candidate_configured=True, missing_candidates=sorted(unavailable),
                         missing_financials=missing_financials, missing_history=missing_history, suspended=sorted(suspended))
    if unavailable:
        messages.append(f"股票行情、复权或上市资料待齐 {len(unavailable)} 只，暂停新增股票风险")
    if not financials:
        messages.append("长线新入场等待带披露日期的财报与估值数据")
    if missing_financials:
        messages.append(f"长线候选缺有效公开财报或估值 {len(missing_financials)} 只，暂停长线新入场")
    horizons = set(cfg.stock_live_horizons) if live and not unavailable else set()
    names = {"short": "短线", "medium": "中线", "long": "长线"}
    for horizon, codes_missing in missing_history.items():
        if codes_missing:
            messages.append(f"{names[horizon]}历史量价或复权不足 {len(codes_missing)} 只，暂停该周期入场")
            horizons.discard(horizon)
    if suspended:
        messages.append(f"当日有零成交记录 {len(suspended)} 只，已排除该日申报")
    if missing_financials:
        horizons.discard("long")
    return stock_entries(settings, day, session, equity, cash, holding_codes, universe, financials,
                         live_horizons=horizons,
                         initial_targets=initial_targets, horizon_cash=horizon_cash,
                         replacement_horizons=replacement_horizons, exposures=exposures,
                         committed_risk=committed_risk, pending_codes=pending_codes, data_ready=data_ready)


def _same_position(prior, position, day, actions):
    if not prior:
        return None
    for row in prior["tickets"]:
        if row.get("entry_date") != position["entry_date"] or row["code"] != position["code"] or row["asset_type"] != position["asset_type"]:
            continue
        if any(a.code == row["code"] and a.asset_type == row["asset_type"]
               and prior["day"] < str(a.ex_date) <= str(day) for a in actions):
            continue
        return row
    return None


def _position_advice(settings, position, day, actions, alias):
    earliest = date.fromisoformat(position["entry_date"]) - timedelta(days=31)
    for path in sorted(settings.closing_report.directory.glob("????-??-??.json"), reverse=True):
        try:
            archived_day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if archived_day >= day:
            continue
        if archived_day < earliest:
            break
        report = load_report(settings, archived_day)
        if not report or report["account"] != alias:
            continue
        previous = _same_position(report, position, day, actions)
        if previous:
            return previous
        if report["execution_day"] == position["entry_date"]:
            for ticket in report["tickets"]:
                if (ticket["code"] == position["code"] and ticket["asset_type"] == position["asset_type"]
                        and ticket["side"] == "buy" and not ticket.get("blocked")
                        and ticket.get("stop_loss") and not any(
                            a.code == ticket["code"] and a.asset_type == ticket["asset_type"]
                            and report["day"] < str(a.ex_date) <= str(day) for a in actions)):
                    return ticket
    return None


def _make_report(settings, day, now, payload):
    cfg = settings.closing_report
    engine = get_engine(settings)
    asset_scope = payload.get("asset_scope")
    calendar = TradingCalendar.from_database(engine, today=day)
    upcoming = calendar.next_trading_day(day)
    session = upcoming if upcoming and calendar.is_known(upcoming) else None
    payload["next_session"] = str(session) if session else None
    if not calendar.is_known(day):
        payload.update(status="market", messages=["交易日历待确认"])
        return
    if not calendar.is_trading_day(day):
        with engine.connect() as conn:
            scoped = investment.book(conn, asset_scope) if asset_scope else None
            aliases = [row for row in store.list_accounts(conn) if not row["asset_scope"]] if not asset_scope else []
            alias = (scoped or {}).get("account_alias") if asset_scope else (
                cfg.account_alias or (aliases[0]["account_alias"] if len(aliases) == 1 else None))
            campaign = investment.current_campaign(conn, alias) if alias and asset_scope else None
            latest = conn.execute(text("""
                SELECT observed_at,payload FROM broker_execution_snapshot WHERE account_alias=:a
                  AND observed_at<=:now ORDER BY observed_at DESC LIMIT 1
            """), {"a": alias, "now": now}).mappings().first() if alias else None
            progress = (investment.campaign_progress(conn, campaign, day, latest["payload"]["orders"] if latest else [],
                                                    settings.trading) if campaign else None)
        pending = [row["order_id"] for row in latest["payload"]["orders"] if row["state"] in ACTIVE] if latest else []
        payload.update(status="closed", account=alias, messages=["休市，核对原有委托有效期"] +
                       ([f"截至 {latest['observed_at'].astimezone(MARKET_ZONE).isoformat()}，待核对委托 {'、'.join(pending)}"] if pending else []))
        if campaign:
            first = investment.effective_start(calendar, campaign["requested_day"], campaign["created_at"],
                                               ledger_start=scoped["start_date"])
            payload["campaign"] = {**progress, "id": campaign["id"], "budget": float(campaign["budget"]),
                                   "effective_start": str(first) if first else None, "state": campaign["state"]}
        return
    if session is None:
        payload.update(status="market", messages=["下一交易日的日历待确认"])
        return
    if session < now.date() or (session == now.date() and now.time() >= time(15, 0)):
        payload.update(status="missed", messages=["适用交易日已结束，保留原交付状态供核对"])
        return
    if day == now.date() and now.time() < time(15, 0):
        payload.update(status="market", messages=["等待今日收盘及行情"])
        return
    previous = load_report(settings, day) if asset_scope and session == now.date() else None
    verified_protection = {row["key"]: row for row in (previous or {}).get("tickets", []) if row.get("sellable_observed_at")}
    with engine.connect() as conn:
        market = asset_scope == "stock" or conn.execute(text("""
            SELECT EXISTS(SELECT 1 FROM daily_bars WHERE asset_type='etf' AND code='510300'
                AND trade_date=:d AND adjust='none' AND close>0 AND volume>0)
        """), {"d": day}).scalar()
        scoped = investment.book(conn, asset_scope) if asset_scope else None
        aliases = [row for row in store.list_accounts(conn) if not row["asset_scope"]] if not asset_scope else []
        alias = (scoped or {}).get("account_alias") if asset_scope else (
            cfg.account_alias or (aliases[0]["account_alias"] if len(aliases) == 1 else None))
        payload["account"] = alias
        account_ready = False
        problem = "请启用命名账本，多个账户时配置 closing_report.account_alias"
        equity = cash = 0.0
        positions = []
        if alias:
            try:
                equity, cash, positions = _account_state(conn, alias, day, as_of=bool(asset_scope))
                account_ready = True
            except AccountPending as exc:
                problem = str(exc)
        observed = snapshot_for_day(conn, alias, day, now) if alias else None
        orders, _ = working_orders(conn, alias, day, observed, now) if alias else ([], set())
        # Settlement releases T+1 quantities on the execution day. Keep the decision-day cost and holdings.
        session_snapshot = snapshot_for_day(conn, alias, session, now) if account_ready and asset_scope and session == now.date() else None
        if session_snapshot and (now - session_snapshot["observed_at"]).total_seconds() <= settings.etf_plan.broker_snapshot_max_age_seconds:
            session_orders, _ = working_orders(conn, alias, session, session_snapshot, now)
            has_sell = {o["code"] for o in session_orders if o["state"] in ACTIVE and o["side"] == "sell"}
            sellable = session_snapshot["payload"]["sellable"]
            for position in positions:
                code = position["code"]
                if code not in sellable or code in has_sell:
                    continue
                position["execution_sellable"] = min(position["shares"], sellable[code])
                position["sellable_observed_at"] = session_snapshot["observed_at"].isoformat()
        campaign = investment.current_campaign(conn, alias) if alias and asset_scope else None
        first = (investment.effective_start(calendar, campaign["requested_day"], campaign["created_at"],
                                            ledger_start=scoped["start_date"]) if campaign else None)
        building = bool(campaign and campaign["state"] == "open" and first and session >= first)
        managing = bool(campaign and campaign["state"] == "completed"
                        and day > campaign["closed_at"].astimezone(MARKET_ZONE).date())
        active, retired, slots = investment.campaign_targets(conn, campaign["id"]) if building else ({}, {}, {})
        stock_targets = {code: row["horizon"] for code, row in active.items()} if building and asset_scope == "stock" else None
        stock_progress = (investment.campaign_progress(conn, campaign, day, orders,
                                                       settings.trading, until=now) if stock_targets is not None else None)
        codes = cfg.stock_codes or settings.watchlist.stocks
        if asset_scope != "etf" and campaign and campaign["state"] != "cancelled":
            codes = campaign["parameters"]["stock_codes"] or codes
        stock_inputs = [*codes, *(p["code"] for p in positions)] if asset_scope == "stock" else []
        versions = (decision_versions(settings, conn, alias, day, session, asset_scope, stock_inputs)
                    if account_ready and asset_scope else None)
    prior = _prior_report(settings, day, alias)
    payload["execution_day"] = str(session)
    actions = load_actions(settings.etf_plan.corporate_actions_path)
    rules = load_etf_rules(settings.etf_plan.exchange_rules_path)
    unsafe = {(a.code, a.asset_type) for a in actions if a.ex_date == session}
    etfs = {p["code"]: p for p in positions if p["asset_type"] == "etf"}
    etf_cash = cash if asset_scope == "etf" else cash * max(0, 1 - sum(cfg.stock_budgets.values()))
    etf = None
    tickets = []
    messages = payload["messages"]
    try:
        financials = fundamentals(cfg.stock_fundamentals_path) if asset_scope != "etf" else {}
    except ValueError as exc:
        messages.append(f"长线财报待核对 · {exc}")
        financials = {}
    if not account_ready:
        messages.append(problem)
    if not market:
        messages.append("待补决策日 ETF 基准收盘量价")
        payload["etf_waiting"] = True
    if campaign:
        messages.append(f"最早建仓日 {campaign['requested_day']}，有效建仓日 {first or '待日历确认'}")
        if campaign["state"] == "open":
            ceiling = float(campaign["budget"]) - float(campaign["parameters"]["reserve_cash"])
            etf_cash = min(etf_cash, ceiling)
    etf_equity = etf_cash + sum(p["shares"] * p["price"] for p in etfs.values())
    if asset_scope != "stock" and market and (etf_equity > 0 or not account_ready):
        try:
            state = ModelState(equity=etf_equity, cash=etf_cash, holdings={
                code: ModelHolding(code=code, shares=p["shares"], entry_price=p["cost"],
                                   entry_date=date.fromisoformat(p["entry_date"]), score=0)
                for code, p in etfs.items()
            })
            if building:
                risk = settings.etf_plan.risk.model_copy(update={
                    "max_symbol_weight": min(settings.etf_plan.risk.max_symbol_weight, campaign["parameters"]["max_weight"]),
                    "max_index_weight": min(settings.etf_plan.risk.max_index_weight, campaign["parameters"]["max_index_weight"]),
                })
                etf_settings = settings.model_copy(update={"etf_plan": settings.etf_plan.model_copy(update={"risk": risk})})
            else:
                etf_settings = settings
            etf = build_etf_plan(etf_settings, as_of=day, daily=True, initial_entry=building,
                                 excluded_entries=set(retired),
                                 equity=etf_equity if account_ready else effective_equity(settings),
                                 cash=etf_cash if account_ready else None,
                                 real_state=state if account_ready else None,
                                 sellable_shares={c: p["sellable"] for c, p in etfs.items()} if account_ready else None,
                                 engine=engine)
            payload["etf_coverage"] = etf.coverage
            for row in etf.execution["rows"]:
                if row["side"] and (not building or row["side"] == "buy"):
                    ticket = {**row, "asset_type": "etf", "role": "rebalance", "operator": row["trigger_operator"],
                              "reason": "ETF 首次建仓" if building else "ETF 周频调仓",
                              "estimated_cost": round(row["limit_amount"] + row["estimated_fee"], 2)}
                    stop = row.get("reference_stop")
                    if row["side"] == "buy" and stop and stop < row["limit"]:
                        distance = row["limit"] - stop
                        ticket.update(stop_loss=stop, take_profit=round_price(row["limit"] + ETF_PROTECTION.reward * distance, "etf"),
                                      estimated_risk=round(row["shares"] * distance, 2))
                    if not account_ready:
                        ticket.update(blocked="ETF 模型观察，等待真实账户对账", shares=0, estimated_risk=None)
                    tickets.append(ticket)
        except ValueError as exc:
            messages.append(f"ETF 调仓暂停 · {exc}")
            payload["etf_waiting"] = True
    planned_sales = {row["code"] for row in tickets if row["side"] == "sell" and not row.get("blocked")}
    stock_holdings = [p["code"] for p in positions if p["asset_type"] == "stock"]
    known_sessions = [d for d in calendar.trading_days(day - timedelta(days=430), day) if calendar.is_known(d)]
    protection_gaps = []
    held_stock_risk = 0.0
    missing_stock_holdings = set()
    with engine.connect() as conn:
        stock_names = dict(conn.execute(text("SELECT code,name FROM instruments WHERE asset_type='stock' AND code=ANY(:codes)"),
                                        {"codes": stock_holdings}).all()) if stock_holdings else {}
    for position in positions:
        code, asset = position["code"], position["asset_type"]
        if asset not in {"stock", "etf"}:
            continue
        if asset == "etf" and code in planned_sales:
            protection_gaps.append({"code": code, "shares": position["shares"],
                                    "value": round(position["price"] * position["shares"], 2),
                                    "reason": "调仓卖单成交前仍有敞口，请在券商核对原有保护与调仓顺序"})
            for row in tickets:
                if row["code"] == code and row["asset_type"] == asset:
                    row["entry_date"] = position["entry_date"]
            continue
        earlier = _position_advice(settings, position, day, actions, alias)
        prior_upgrade = next((verified_protection.get(f"{asset}/{code}/{role}") for role in ("protection_stop", "exit")
                              if f"{asset}/{code}/{role}" in verified_protection), None)
        if prior_upgrade and "execution_sellable" not in position:
            position["execution_sellable"] = min(position["shares"], prior_upgrade.get("protection_sellable", prior_upgrade["shares"]))
            position["sellable_observed_at"] = prior_upgrade["sellable_observed_at"]
        if asset == "stock":
            position["horizon"] = (cfg.stock_holding_horizons.get(code) or position.get("opening_horizon")
                                   or (earlier or {}).get("horizon") or "medium")
        raw, adj, quality = _bars(engine, code, asset, day)
        feature = stock_features(raw, adj, position.get("horizon"), quality=quality) if raw is not None else None
        if not feature or not quality or abs(feature["price"] / position["price"] - 1) > .00001:
            messages.append(f"{code} 持仓行情、复权或账本估值待复核，核对原有保护单")
            notional = position["price"] * position["shares"]
            protection_gaps.append({"code": code, "shares": position["shares"], "value": round(notional, 2),
                                    "reason": "持仓行情或复权未核实，保护价待复核"})
            if asset == "stock":
                held_stock_risk += notional
                missing_stock_holdings.add(code)
            continue
        days = len(calendar.trading_days(date.fromisoformat(position["entry_date"]), day)) - 1
        if asset == "stock" and not stock_history(raw, adj).ready(position["horizon"], day, known_sessions):
            messages.append(f"{code} 持仓历史量价不足，继续核对价格保护")
            missing_stock_holdings.add(code)
        exchange_pct = etf_rule_for(rules, code, session)[0] if asset == "etf" else None
        financial = financial_check(financials, code, day) if position.get("horizon") == "long" else None
        if position.get("horizon") == "long" and financial is None:
            messages.append(f"{code} 长线持仓缺有效财报或估值，继续核对价格保护")
            missing_stock_holdings.add(code)
        force_exit = "最新公开财报或估值不再满足长线持有条件" if financial and not financial["qualified"] else ""
        protection_position = {**position, "sellable": position.get("execution_sellable", position["sellable"])}
        protected = protect_position(protection_position, feature, session, days, earlier, is_st=is_st_name(stock_names.get(code)),
                                     exchange_pct=exchange_pct, oco=cfg.sell_oco_supported, force_exit_reason=force_exit)
        paired = cfg.sell_oco_supported and len(protected) == 2 and not any(row.get("reference_only") for row in protected)
        for row in protected:
            row["protection_ceiling"] = position["shares"]
            sellable_qty = row["protection_sellable"] = protection_position["sellable"]
            if "sellable_observed_at" in position and (prior_upgrade or sellable_qty != position["sellable"]):
                previous_ticket = verified_protection.get(f"{asset}/{code}/{row['role']}", {})
                row["sellable_observed_at"] = (previous_ticket["sellable_observed_at"]
                    if sellable_qty == previous_ticket.get("protection_sellable", previous_ticket.get("shares"))
                    else position["sellable_observed_at"])
            if paired:
                row["oco_group"] = f"{asset}/{code}/{session}"
            if not row["shares"]:
                row["blocked"] = "可卖份额待确认"
            if asset == "stock" and code not in stock_names:
                row["blocked"] = "股票交易制度待核对"
                missing_stock_holdings.add(code)
            tickets.append(row)
        stop = next((row for row in protected if row["role"] in {"protection_stop", "exit"}), None)
        uncovered = position["shares"] - (stop["shares"] if stop and not stop.get("reference_only")
                     and not stop.get("blocked") and (code, asset) not in unsafe else 0)
        if uncovered:
            protection_gaps.append({"code": code, "shares": uncovered,
                                    "value": round(uncovered * position["price"], 2),
                                    "reason": "保护价、交易规则或可卖份额导致部分持仓待保护"})
        if asset == "stock":
            base_risk = max(protected[0]["gap_loss_at_limit_down"], protected[0]["risk_if_held"])
            held_stock_risk += base_risk * (1 - uncovered / position["shares"]) + uncovered * position["price"]
    if protection_gaps:
        payload["protection_gaps"] = protection_gaps
    if asset_scope != "etf":
        readiness = {"candidate_configured": False, "missing_candidates": [], "missing_financials": [],
                     "missing_holdings": sorted(missing_stock_holdings)}
        stock_settings = settings
        stock_cash = cash
        if campaign and campaign["state"] != "cancelled":
            plan = campaign["parameters"]
            stock_cash = min(stock_cash, float(investment.campaign_cash(campaign))) if building else stock_cash
            stock_settings = settings.model_copy(update={
                "closing_report": cfg.model_copy(update={"stock_budgets": plan["stock_weights"]}),
                "risk_budget": settings.risk_budget.model_copy(update={
                    "max_weight_per_position": min(settings.risk_budget.max_weight_per_position, plan["max_weight"])}),
            })
        try:
            pending, pending_risk, unknown = stock_pending(orders, session)
            stock_positions = {p["code"]: {"shares": p["shares"], "price": p["price"]}
                               for p in positions if p["asset_type"] == "stock"}
            exposures = dict(pending)
            for code, position in stock_positions.items():
                exposures[code] = exposures.get(code, 0) + position["shares"] * position["price"]
            if account_ready:
                risk = stock_settings.risk_budget
                payload["stock_risk"] = {"equity": equity, "holdings": stock_positions, "held_loss": held_stock_risk,
                                         "name_cap": equity * risk.max_weight_per_position,
                                         "portfolio_cap": equity * risk.portfolio_risk_limit,
                                         "max_positions": risk.max_positions}
            if unknown:
                messages.append("股票在途买单缺委托限价，暂停新增风险敞口")
            horizon_cash = {k: h["remaining"] for k, h in stock_progress["horizons"].items()} if stock_progress else None
            tickets.extend(_stock_tickets(stock_settings, engine, day, session, equity, stock_cash, positions, codes,
                                          messages, financials, live=account_ready, initial_targets=stock_targets,
                                          horizon_cash=horizon_cash,
                                          excluded_codes={*retired, *(code for code, asset in unsafe if asset == "stock")},
                                          replacement_horizons=set(slots.values()), exposures=exposures,
                                          committed_risk=float("inf") if unknown else held_stock_risk + pending_risk,
                                          pending_codes=set(pending) | unknown,
                                          readiness=readiness if asset_scope == "stock" else None,
                                          known_sessions=known_sessions))
        except ValueError as exc:
            messages.append(f"股票研究暂停 · {exc}")
            readiness["error"] = str(exc)
        if asset_scope == "stock":
            readiness["ready"] = (readiness["candidate_configured"] and not any(
                readiness.get(key) for key in ("missing_candidates", "missing_financials", "missing_holdings", "error"))
                and not any(readiness.get("missing_history", {}).values()))
            payload["stock_readiness"] = readiness
            payload["stock_waiting"] = not readiness["ready"]
    expected = {(row["asset_type"], row["code"], row["side"]) for row in tickets}
    expired = {}
    for order in orders:
        asset, code, side = order.get("asset_type", "etf"), order["code"], order["side"]
        if order["state"] in ACTIVE and order.get("role") and order.get("valid_on") == str(day) and (asset, code, side) not in expected:
            expired.setdefault((asset, code, side), []).append(order["order_id"])
    for (asset, code, side), ids in expired.items():
        tickets.append({"asset_type": asset, "code": code, "role": "cancel_only", "side": side,
                        "operator": "", "trigger": None, "limit": None, "shares": 0,
                        "cancel_targets": sorted(ids), "reason": "旧单已到单日有效期，请在券商确认失效或撤销"})
    for row in tickets:
        code, asset, role = row["code"], row["asset_type"], row["role"]
        suffix = row["side"] if role == "cancel_only" else row.get("horizon") if role == "entry" else None
        row["key"] = f"{asset}/{code}/{role}" + (f"/{suffix}" if suffix else "")
        row["valid_on"] = str(session)
        if (code, asset) in unsafe:
            row["blocked"] = "下一交易日存在除权或清算，复核新价格与原委托"
        if row["side"] == "buy" and asset_scope and not building and not managing:
            row["blocked"] = ("尚未到建仓日" if campaign and campaign["state"] == "open" else
                              "本次已转日常管理，等下一份收盘日报" if campaign and campaign["state"] == "completed"
                              else "等待创建或恢复本账本建仓计划")
        last = next((t for t in (prior or {}).get("tickets", []) if t["key"] == row["key"]), None)
        row.update(order_changes(row, orders, last))
    if not observed:
        messages.append("券商日终委托快照待提供，盘中挂单前核对原单及可用资金")
    if versions:
        with engine.connect() as conn:
            checked = decision_versions(settings, conn, alias, day, session, asset_scope, stock_inputs)
        if checked != versions:
            messages.append("报告生成期间决策输入已改变，等待重新生成")
            payload.update(status="market")
            return
        payload["decision_versions"] = versions
    if campaign:
        with engine.begin() as conn:
            progress = (investment.limit_new_tickets(conn, campaign, session, day, tickets, orders, settings,
                            after_close_snapshot=bool(observed and observed["observed_at"].astimezone(MARKET_ZONE).time() >= time(15)),
                            until=now)
                        if building and account_ready else investment.campaign_progress(conn, campaign, day, orders, settings.trading,
                                                                                      until=now))
        payload["campaign"] = {**progress, "id": campaign["id"], "budget": float(campaign["budget"]),
                                "effective_start": str(first) if first else None,
                                "state": ("completed" if progress.get("completed") else
                                          "building" if any(t.get("campaign_ticket_id") and not t.get("blocked") for t in tickets)
                                          else "waiting" if building else campaign["state"])}
        if progress.get("suggested_tranches"):
            messages.append(f"首批额度不足，现有候选可尝试合并为 {progress['suggested_tranches']} 批。请在账本核对并确认。")
        if slots:
            messages.append(f"已安排复评 {'、'.join(slots)} 的未成交目标，等候符合策略与剩余额度的替代标的。")
        for row in tickets:
            if row.get("blocked"):
                row["operation"] = "reference"
    if asset_scope and account_ready:
        frozen_params = campaign["parameters"] if campaign and campaign["state"] != "cancelled" else None
        budget = campaign["budget"] if frozen_params is not None else None
        payload["forward_version"] = forward_review.strategy_version(settings, asset_scope, frozen_params, budget=budget)
        payload["strict_execution_contract"] = True
        with engine.begin() as conn:
            closing_tickets.archive(conn, alias, day, session, tickets)
    market_waiting = payload.get("etf_waiting") or payload.get("stock_waiting")
    settled_quantity = any(t.get("sellable_observed_at") for t in tickets)
    payload.update(tickets=tickets, status=("account" if not account_ready
                                           else "actions" if any(t["operation"] != "reference" for t in tickets)
                                           else "market" if market_waiting and not settled_quantity else "none"))


def deliver(settings, day: date | None = None, now: datetime | None = None, *, recover=False, asset=None):
    now = now.astimezone(MARKET_ZONE) if now else datetime.now(MARKET_ZONE)
    day = day or now.date()
    if day > now.date():
        raise ValueError("日报日期不能在未来")
    with _generation:
        existing = load_report(settings, day)
        if day < now.date() and existing and not (recover and asset) and (
            existing["status"] not in {"market", "account", "failed", "missed"}
            and not (existing.get("etf_waiting") or existing.get("stock_waiting"))
            or (existing.get("next_session") and existing["next_session"] < str(now.date()))):
            return existing
        payload = {"day": str(day), "execution_day": None, "account": None, "status": "failed", "messages": [], "tickets": []}
        if asset:
            payload["asset_scope"] = asset
        if day < now.date() and not existing and not recover:
            payload.update(status="missed", messages=["服务未记录当天报告，已补记交付状态"])
        else:
            if not existing:
                _publish(settings, {**payload, "status": "market", "messages": ["已开始核对，等待收盘数据和账本"]}, now)
            try:
                _make_report(settings, day, now, payload)
            except Exception as exc:
                logger.exception("收盘报告生成失败 {}", day)
                payload.update(status="failed", messages=[f"生成失败，等待重试（{type(exc).__name__}）"], tickets=[])
        if existing and payload["status"] == "missed":
            return existing
        if (asset and existing and existing["status"] in EXECUTION_STATUSES and existing.get("execution_day")
                and payload["status"] not in EXECUTION_STATUSES):
            _publish(settings, payload, now, make_current=False)
            return existing
        return _publish(settings, payload, now)


def refresh_protection(settings, alias, snapshot):
    """Publish settlement changes immediately after a same-session broker upload."""
    now = datetime.now(MARKET_ZONE)
    asset = {"investment-etf": "etf", "investment-stock": "stock"}.get(alias)
    age = (now - snapshot.observed_at).total_seconds()
    if not asset or now.hour >= 15 or not 0 <= age <= settings.etf_plan.broker_snapshot_max_age_seconds:
        return
    scope = scoped_settings(settings, asset)
    try:
        _, execution = reports_for_day(scope, now.date(), include_blocked=True)
        if execution and execution.get("account") == alias and any(
            row["role"] in {"protection_stop", "exit"} and row.get("protection_ceiling")
            and row["code"] in snapshot.sellable
            and min(row["protection_ceiling"], snapshot.sellable[row["code"]]) != row.get("protection_sellable", row["shares"])
            for row in execution["tickets"]
        ):
            deliver(scope, date.fromisoformat(execution["day"]), now, recover=True, asset=asset)
    except OSError:
        logger.exception("券商快照已保存，保护日报归档失败 {}", asset)


def tick(settings, now: datetime | None = None, *, asset=None):
    now = now.astimezone(MARKET_ZONE) if now else datetime.now(MARKET_ZONE)
    deadline = time.fromisoformat(settings.closing_report.delivery_time)
    current = load_report(settings, now.date())
    if now.time() >= deadline and (asset or current is None or current["status"] in {"market", "account", "failed"}
                                    or current.get("etf_waiting") or current.get("stock_waiting")):
        current = deliver(settings, now=now, asset=asset)
    for i in range(settings.closing_report.catchup_days, 0, -1):
        day = now.date() - timedelta(days=i)
        if load_report(settings, day) is None:
            deliver(settings, day, now, asset=asset)
    if now.time() < time(15, 0) or (current and current["status"] == "closed"):
        try:
            calendar = TradingCalendar.from_database(get_engine(settings), today=now.date())
            previous = calendar.prev_trading_day(now.date())
            session = calendar.next_trading_day(previous) if previous else None
            if (previous and session and calendar.is_known(session) and
                    1 <= (now.date() - previous).days <= settings.closing_report.catchup_days and
                    (session > now.date() or session == now.date() and now.time() < time(15, 0))):
                deliver(settings, previous, now, recover=True, asset=asset)
        except Exception as exc:
            logger.warning("待执行日报补齐未完成 {}", type(exc).__name__)
    return current


def scheduled_tick(settings, now=None):
    for asset in ("etf", "stock"):
        try:
            tick(scoped_settings(settings, asset), now, asset=asset)
        except OSError:
            logger.exception("资产日报交付失败 {}", asset)
