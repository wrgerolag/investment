"""Replay the daily stock profiles on a fixed watchlist, one funded sleeve per symbol."""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, timedelta

from sqlalchemy import text

from app.analysis import holdout, trials
from app.analysis.closing_orders import (
    HORIZONS,
    buy_ticket,
    financial_check,
    fundamentals,
    protect_position,
    stock_entries,
    stock_features,
    stock_history,
)
from app.analysis.prices import load_bars
from app.bt.actions import load_actions
from app.bt.engine import _implementation_version
from app.bt.panel import _data_version
from app.bt.rules import limit_prices, stamp_tax_rate
from app.data.calendar import TradingCalendar
from app.db import get_engine
from app.sim.broker import compute_fees


def opening_fill(ticket, raw_bar, previous_close, day, costs):
    price = float(raw_bar.open)
    if not math.isfinite(price) or price <= 0 or not float(raw_bar.volume or 0) > 0:
        return None, "无开盘报价"
    side = ticket["side"]
    upper, lower = limit_prices(previous_close, ticket["code"], "stock", day)
    if (side == "buy" and price >= upper) or (side == "sell" and price <= lower):
        return None, "开盘涨跌停"
    trigger, limit = ticket["trigger"], ticket["limit"]
    if limit is None:
        return None, "报价范围不足"
    if (ticket["operator"] == ">=" and price < trigger) or (ticket["operator"] == "<=" and price > trigger):
        low, high = float(raw_bar.low), float(raw_bar.high)
        crossed = high >= trigger if ticket["operator"] == ">=" else low <= trigger
        return None, "日内顺序未知" if crossed or not all(map(math.isfinite, (low, high))) else "未触发"
    if (side == "buy" and price > limit) or (side == "sell" and price < limit):
        return None, "跳空越过限价"
    room = (limit / price - 1) if side == "buy" else (1 - limit / price)
    rates = replace(costs, slippage_rate=min(max(0.0, room), costs.slippage_rate),
                    stamp_tax_rate=stamp_tax_rate(day))
    fill, fees = compute_fees(side=side, price=price, shares=ticket["shares"], asset_type="stock", costs=rates)
    return (fill, fees.total), "成交"


def _replay_symbol(code, horizon, raw, adjusted, days, actions, financials, cash_start, settings, listing, *,
                   history=None, known_sessions=()):
    cash, shares, entry, cost = cash_start, 0, None, None
    prior, pending, peak, drawdown, mark = None, [], cash, 0.0, None
    last_close, costs = None, settings.trading.to_cost_settings()
    payable = []
    outcomes = Counter()
    bars = {row.trade_date.date(): (i, row) for i, row in enumerate(raw.itertuples(index=False))}
    adj_freq = {day.date(): i for i, day in enumerate(adjusted.trade_date)} if not adjusted.empty else {}
    days_index = {day: i for i, day in enumerate(days)}
    for day in days:
        if action := actions.get((code, day)):
            if shares and action.cash_per_share:
                payable.append((action.pay_date, shares * action.cash_per_share))
            if shares:
                shares = math.floor(shares * action.share_ratio)
                cost = cost / action.share_ratio if action.share_ratio else None
                mark = mark / action.share_ratio if mark and action.share_ratio else None
                if not shares:
                    entry = None
            pending, prior = [], None
        cash += sum(amount for due, amount in payable if due <= day)
        payable = [(due, value) for due, value in payable if due > day]
        row = bars.get(day)
        if row is None or not math.isfinite(float(row[1].close)) or row[1].close <= 0 or not float(row[1].volume or 0) > 0:
            if pending:
                outcomes["行情缺失或停牌"] += 1
            pending = []
            continue
        index, bar = row
        prior_raw = float(getattr(bar, "pre_close", 0) or 0)
        mismatched = last_close and prior_raw > 0 and abs(prior_raw - last_close) > .015 and (code, day) not in actions
        if mismatched:
            if shares:
                outcomes["持仓遇到未核实公司行动"] += 1
            pending, prior = [], None
        if pending and last_close:
            for ticket in pending:
                result, status = opening_fill(ticket, bar, prior_raw if prior_raw > 0 else last_close, day, costs)
                outcomes[status] += 1
                if result is None:
                    continue
                price, fee = result
                qty = ticket["shares"]
                if ticket["side"] == "buy" and not shares and cash >= price * qty + fee:
                    shares, entry, cost = qty, day, price + fee / qty
                    cash -= price * qty + fee
                    prior = {"stop_loss": ticket["stop_loss"], "take_profit": ticket["take_profit"]}
                    break
                if ticket["side"] == "sell" and shares and entry < day:
                    cash += price * qty - fee
                    shares, entry, prior = 0, None, None
                    break
                outcomes["成交"] -= 1
                outcomes["资金或可卖不足"] += 1
        mark = last_close = float(bar.close)
        equity = cash + shares * mark + sum(a for _, a in payable)
        peak = max(peak, equity)
        drawdown = min(drawdown, equity / peak - 1)
        pending = []
        i = days_index[day]
        if day not in adj_freq or mismatched or i == len(days) - 1 or not listing or (day - listing).days < 30:
            continue
        feature = stock_features(raw.iloc[:index + 1], adjusted.iloc[:adj_freq[day] + 1], horizon)
        if not feature or not feature["history_ready"]:
            continue
        session = days[i + 1]
        if shares:
            age = i - days_index[entry]
            financial = financial_check(financials, code, day) if horizon == "long" else None
            force_exit = "长线持有依据变化" if financial and not financial["qualified"] else ""
            pending = protect_position({"code": code, "asset_type": "stock", "horizon": horizon, "cost": cost,
                "shares": shares, "sellable": shares, "entry_date": str(entry)}, feature, session, age, prior,
                oco=settings.closing_report.sell_oco_supported, force_exit_reason=force_exit)
            prior = pending[0]
            pending = [t for t in pending if not t.get("reference_only") and t["limit"] is not None]
        elif feature["eligible"]:
            if history is not None and not history.ready(horizon, day, known_sessions):
                outcomes["候选行情或复权不足"] += 1
                continue
            quality = financial_check(financials, code, day)
            if horizon == "long" and (not quality or not quality["qualified"]):
                continue
            ticket = buy_ticket(code, horizon, feature, session, equity, cash, settings,
                                portfolio_risk=equity * settings.risk_budget.portfolio_risk_limit)
            if ticket and ticket["shares"]:
                pending = [ticket]
    final = cash + (shares * mark if mark is not None else 0) + sum(a for _, a in payable)
    return {"code": code, "horizon": horizon, "return": round(final / cash_start - 1, 6),
            "max_drawdown": round(drawdown, 6), "observed_bars": sum(d in bars for d in days),
            "attempts": dict(outcomes)}


@dataclass
class ReplayHolding:
    horizon: str
    shares: int
    cost: float
    entry: int
    mark: float
    prior: dict | None


def _replay_portfolio(market, days, actions, financials, cash_start, settings, weights, *, histories=None, known_sessions=()):
    balances = {horizon: cash_start * weight for horizon, weight in weights.items() if weight > 0}
    idle = cash_start - sum(balances.values())
    holdings = {}
    receivables = []
    pending = []
    last_close = {}
    attempts = Counter()
    buys = Counter()
    sells = Counter()
    peak, drawdown, equity = cash_start, 0.0, cash_start
    peak_positions = 0
    costs = settings.trading.to_cost_settings()
    raw_index, adj_index = {}, {}
    for code, (raw, adjusted, _, _) in market.items():
        raw_index[code] = {r.trade_date.date(): (i, r) for i, r in enumerate(raw.itertuples(index=False))}
        adj_index[code] = {d.date(): i for i, d in enumerate(adjusted.trade_date)}
    oco = settings.closing_report.sell_oco_supported
    for i, day in enumerate(days):
        ex_codes = set()
        for code in market:
            if not (action := actions.get((code, day))):
                continue
            ex_codes.add(code)
            if (holding := holdings.get(code)) is None:
                continue
            if action.cash_per_share:
                receivables.append((action.pay_date, holding.horizon, holding.shares * action.cash_per_share))
            holding.shares = math.floor(holding.shares * action.share_ratio)
            holding.prior = None
            if holding.shares:
                holding.cost /= action.share_ratio
                holding.mark /= action.share_ratio
            else:
                holdings.pop(code)
        for due, horizon, value in receivables:
            if due <= day:
                balances[horizon] += value
        receivables = [r for r in receivables if r[0] > day]

        daily = {}
        for code, index in raw_index.items():
            row = index.get(day)
            if not row or not math.isfinite(float(row[1].close)) or row[1].close <= 0 or not row[1].volume > 0:
                continue
            bar = row[1]
            previous = last_close.get(code)
            prior_raw = float(getattr(bar, "pre_close", 0) or 0)
            mismatched = bool(previous and prior_raw > 0 and abs(prior_raw - previous) > .015 and code not in ex_codes)
            if mismatched and code in holdings:
                attempts["持仓遇到未核实公司行动"] += 1
                holdings[code].prior = None
            daily[code] = (row[0], bar, prior_raw if prior_raw > 0 else previous, mismatched)

        for ticket in pending:
            code, horizon = ticket["code"], ticket["horizon"]
            bar = daily.get(code)
            if bar is None:
                attempts["行情缺失或停牌"] += 1
                continue
            if code in ex_codes or bar[3] or not bar[2]:
                attempts["公司行动或昨收待核对"] += 1
                continue
            holding = holdings.get(code)
            if ticket["side"] == "sell" and (holding is None or holding.entry >= i):
                continue
            result, status = opening_fill(ticket, bar[1], bar[2], day, costs)
            if result is None:
                attempts[status] += 1
                continue
            price, fee = result
            qty = ticket["shares"]
            if ticket["side"] == "buy":
                debit = price * qty + fee
                if holding is not None or debit > balances[horizon] or len(holdings) >= settings.risk_budget.max_positions:
                    attempts["资金或仓位不足"] += 1
                    continue
                balances[horizon] -= debit
                prior = {"stop_loss": ticket["stop_loss"], "take_profit": ticket["take_profit"]}
                holdings[code] = ReplayHolding(horizon, qty, debit / qty, i, price, prior)
                buys[horizon] += 1
            else:
                balances[horizon] += price * qty - fee
                holdings.pop(code)
                sells[horizon] += 1
            attempts["成交"] += 1

        pending = []
        for code, (_, bar, _, _) in daily.items():
            last_close[code] = float(bar.close)
            if code in holdings:
                holdings[code].mark = last_close[code]
        cash = idle + sum(balances.values())
        equity = cash + sum(p.shares * p.mark for p in holdings.values()) + sum(r[2] for r in receivables)
        peak_positions = max(peak_positions, len(holdings))
        peak = max(peak, equity)
        drawdown = min(drawdown, equity / peak - 1)
        if i + 1 == len(days):
            break

        session = days[i + 1]
        universe = {}
        held_risk = {code: p.shares * p.mark for code, p in holdings.items()}
        for code, (index, _, _, mismatched) in daily.items():
            raw, adjusted, listed, delisted = market[code]
            adj_pos = adj_index[code].get(day)
            if mismatched or adj_pos is None or (code, session) in actions or not listed or (day - listed).days < 30:
                continue
            if delisted and day >= delisted:
                continue
            recent = day - timedelta(days=430)
            r_from = raw.trade_date.searchsorted(str(recent))
            a_from = adjusted.trade_date.searchsorted(str(recent))
            window, adjusted_window = raw.iloc[r_from:index + 1], adjusted.iloc[a_from:adj_pos + 1]
            if (holding := holdings.get(code)) is None:
                universe[code] = (code, window, adjusted_window)
                continue
            feature = stock_features(window, adjusted_window, holding.horizon)
            if not feature or not feature["history_ready"]:
                continue
            disclosed = financial_check(financials, code, day) if holding.horizon == "long" else None
            force = "长线持有依据变化" if disclosed and not disclosed["qualified"] else ""
            review = protect_position({
                "code": code, "asset_type": "stock", "horizon": holding.horizon, "cost": holding.cost,
                "shares": holding.shares, "sellable": holding.shares, "entry_date": str(days[holding.entry]),
            }, feature, session, i - holding.entry, holding.prior, force_exit_reason=force, oco=oco)
            holding.prior = review[0]
            eligible = [t for t in review if not t.get("reference_only") and t["limit"] is not None]
            pending.extend(eligible)
            if any(t["role"] in {"protection_stop", "exit"} and t["shares"] == holding.shares for t in eligible):
                held_risk[code] = max(review[0]["risk_if_held"], review[0]["gap_loss_at_limit_down"])
        if universe:
            expected = {code for code, (_, _, listed, delisted) in market.items()
                        if listed and (day - listed).days >= 30 and (not delisted or day < delisted)
                        and (code, session) not in actions and code not in holdings
                        and (histories is None or day not in histories[code].suspended)}
            if expected - universe.keys():
                attempts["候选行情或复权不足"] += 1
                continue
            enabled = set(balances)
            ready = ({h: {code for code in universe if histories[code].ready(h, day, known_sessions)}
                      for h in HORIZONS} if histories is not None else None)
            if ready is not None:
                enabled = {h for h in enabled if expected <= ready[h]}
            if "long" in enabled and any(not financial_check(financials, code, day) for code in universe):
                enabled.remove("long")
            candidates = stock_entries(settings, day, session, equity, cash, set(holdings), universe, financials,
                                       live_horizons=enabled, horizon_cash=balances, committed_risk=sum(held_risk.values()),
                                       data_ready=ready)
            pending.extend(t for t in candidates if not t.get("blocked"))
    return {"initial_cash": cash_start, "closing_equity": round(equity, 2),
            "return": round(equity / cash_start - 1, 6), "max_drawdown": round(drawdown, 6),
            "max_open_positions": peak_positions, "attempts": dict(attempts), "unallocated_cash": round(idle, 2),
            "horizons": {name: {"starting_cash": round(cash_start * weights[name], 2), "closing_cash": round(balance, 2),
                                "buys": buys[name], "sells": sells[name]} for name, balance in balances.items()},
            "open_holdings": {code: {"horizon": p.horizon, "shares": p.shares} for code, p in holdings.items()}}


def replay(settings, start: date, end: date, cash: float, purpose: str):
    if start > end or not math.isfinite(cash) or cash <= 0:
        raise ValueError("日期范围或资金无效")
    try:
        holdout.guard_range(start, end, allow_holdout=bool(purpose.strip()), purpose=purpose, caller="股票收盘票据回放")
    except holdout.HoldoutViolation as exc:
        raise ValueError(str(exc)) from exc
    engine = get_engine(settings)
    cfg = settings.closing_report
    codes = list(dict.fromkeys(cfg.stock_codes or settings.watchlist.stocks))
    if not codes:
        raise ValueError("请先配置股票候选池")
    settings_file = cfg.stock_fundamentals_path
    ledger = fundamentals(settings_file)
    actions = {(a.code, a.ex_date): a for a in load_actions(settings.etf_plan.corporate_actions_path) if a.asset_type == "stock"}
    calendar = TradingCalendar.from_database(engine)
    days = [day for day in calendar.trading_days(start, end) if calendar.is_known(day)]
    if not days:
        raise ValueError("回放范围无已知交易日")
    known_sessions = [day for day in calendar.trading_days(start - timedelta(days=430), end) if calendar.is_known(day)]
    unknown_calendar = sum(not calendar.is_known(start + timedelta(days=i)) for i in range((end - start).days + 1))
    with engine.connect() as conn:
        listings = {code: (listed, delisted) for code, listed, delisted in conn.execute(text(
            "SELECT code,list_date,delist_date FROM instruments WHERE asset_type='stock' AND code=ANY(:c)"), {"c": codes})}
    from pathlib import Path

    sources = [Path(__file__), Path(__file__).resolve().parents[1] / "analysis/closing_orders.py", settings_file,
               settings.etf_plan.corporate_actions_path]
    versions = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None for p in sources}
    evidence = {"market_data": _data_version(("stock",), engine), "sources": versions,
                "fees": settings.trading.model_dump(mode="json"), "risk": settings.risk_budget.model_dump(mode="json"),
                "oco": cfg.sell_oco_supported, **_implementation_version()}
    weights = cfg.stock_budgets or dict.fromkeys(HORIZONS, 1 / len(HORIZONS))
    setup = {"codes": codes, "cash": cash, "cash_per_symbol": cash, "weights": weights, "evidence": evidence}
    trials.record_trial(script="股票收盘票据回放", kind="preregistered_comparison", family="closing_stock",
                        account="research", strategy="closing_stock", params=setup, window=[str(start), str(end)],
                        metrics={}, n_obs=0)
    results = []
    missing = []
    market = {}
    histories = {}
    coverage = {horizon: {} for horizon in HORIZONS}
    for code in codes:
        raw, _ = load_bars(code, "stock", start=start - timedelta(days=430), end=end, adjust="none", engine=engine)
        adj, meta = load_bars(code, "stock", start=start - timedelta(days=430), end=end, engine=engine)
        listed, delisted = listings.get(code, (None, None))
        if raw.empty or raw.trade_date.iloc[-1].date() < start or meta["adjust"] != "qfq" or not listed:
            missing.append(code)
            continue
        market[code] = (raw, adj, listed, delisted)
        history = histories[code] = stock_history(raw, adj)
        expected = [day for day in days if (day - listed).days >= 30 and (not delisted or day < delisted)]
        for horizon in HORIZONS:
            coverage[horizon][code] = {
                "sessions": len(expected), "suspended": sum(day in history.suspended for day in expected),
                "missing_history": sum(day not in history.suspended and not history.ready(horizon, day, known_sessions)
                                       for day in expected),
                "missing_valuation": sum(day not in history.suspended and not financial_check(ledger, code, day)
                                         for day in expected) if horizon == "long" else 0,
            }
            results.append({**_replay_symbol(code, horizon, raw, adj, days, actions, ledger, cash, settings, listed,
                                             history=history, known_sessions=known_sessions),
                            "coverage": coverage[horizon][code]})
    portfolio = (_replay_portfolio(market, days, actions, ledger, cash, settings, weights,
                                   histories=histories, known_sessions=known_sessions) if len(market) >= 2 else None)
    insufficient = portfolio is None or bool(missing) or bool(unknown_calendar) or any(
        details["missing_history"] or details["missing_valuation"]
        for horizon in weights for details in coverage[horizon].values())
    trials.record_trial(script="股票收盘票据回放", kind=trials.KIND_PARAM_TRIAL, family="closing_stock",
                        account="research", strategy="closing_stock", params=setup, window=[str(start), str(end)],
                        metrics={"results": results, "missing": missing, "portfolio": portfolio,
                                 "coverage": coverage, "unknown_calendar_days": unknown_calendar}, n_obs=len(days))
    return {**setup, "start": str(start), "end": str(end), "results": results, "missing": missing,
            "portfolio": portfolio, "coverage": coverage, "unknown_calendar_days": unknown_calendar,
            "status": "insufficient_data" if insufficient else "research",
            "scope": "固定候选、同一资金池按周期分配，开盘保守撮合。当前回放缺历史 ST 状态与券商排队证据。"}
