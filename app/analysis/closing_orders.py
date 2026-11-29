"""Daily stock signals and whole-share condition tickets for manual execution."""

from __future__ import annotations

import csv
import math
from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path

from app.analysis.indicators import atr_latest
from app.bt.rules import board_of, limit_prices, round_price, stamp_tax_rate
from app.sim.broker import compute_fees


@dataclass(frozen=True)
class Horizon:
    fast: int
    slow: int
    days: int
    atrs: float
    reward: float


HORIZONS = {
    "short": Horizon(8, 20, 10, 1.8, 2),
    "medium": Horizon(20, 60, 40, 2.4, 2.5),
    "long": Horizon(50, 150, 180, 3, 3),
}
ETF_PROTECTION = Horizon(20, 60, 0, 2, 2)
MIN_STOCK_AMOUNT = 30_000_000
VALUATION_MAX_AGE = 45


def fundamentals(path: Path) -> dict:
    results = {}
    if not path.is_file():
        return results
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for line, row in enumerate(csv.DictReader(stream), 2):
            try:
                published = date.fromisoformat(row["published_date"])
                pe = float(row["pe_ttm"])
                growth = float(row["profit_yoy"])
                source = row["source"].strip()
                code = row["code"].strip()
                if len(code) != 6 or not code.isascii() or not code.isdigit() or not source or not all(map(math.isfinite, (pe, growth))):
                    raise ValueError
                stamped = (row.get("valuation_date") or "").strip()
                valuation = date.fromisoformat(stamped) if stamped else None
                valuation_source = (row.get("valuation_source") or "").strip()
                if valuation is not None and (valuation < published or not valuation_source):
                    raise ValueError
                key = published, valuation
                if key in results.get(code, {}):
                    raise ValueError
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"股票财报与估值第 {line} 行无效或重复") from exc
            results.setdefault(code, {})[key] = (pe, growth, source, valuation_source)
    return results


def financial_check(records, code, day):
    available = []
    latest_publication = None
    for key, result in records.get(code, {}).items():
        if isinstance(key, date):
            published = valuation = key
            pe, growth, source = result
            valuation_source = source
        else:
            published, valuation = key
            pe, growth, source, valuation_source = result
        if day - timedelta(days=190) <= published < day:
            latest_publication = max(latest_publication or published, published)
        if (valuation is not None and day - timedelta(days=190) <= published <= valuation < day
                and (day - valuation).days <= VALUATION_MAX_AGE):
            available.append((published, valuation, pe, growth, source, valuation_source))
    if not available or all(item[0] != latest_publication for item in available):
        return None
    published, valuation, pe, growth, source, valuation_source = max(available, key=lambda record: record[:2])
    return {"qualified": 0 < pe <= 35 and growth >= 0, "published_date": str(published),
            "pe_ttm": pe, "profit_yoy": growth, "source": source,
            "valuation_date": str(valuation), "valuation_source": valuation_source}


@dataclass(frozen=True)
class StockHistory:
    dates: tuple[date, ...]
    usable: frozenset[date]
    suspended: frozenset[date]

    def ready(self, horizon, day, calendar=()):
        needed = HORIZONS[horizon].slow + 5
        if day not in self.usable or bisect_right(self.dates, day) < needed:
            return False
        index = bisect_right(calendar, day)
        return all(d in self.usable or d in self.suspended for d in calendar[max(0, index - needed):index])


def stock_history(raw, adjusted):
    if (not {"trade_date", "close", "amount", "volume"}.issubset(raw)
            or not {"trade_date", "low", "high", "close"}.issubset(adjusted)):
        return StockHistory((), frozenset(), frozenset())
    prices = (raw["close"].gt(0) & raw["close"].lt(math.inf) & raw["amount"].gt(0)
              & raw["amount"].lt(math.inf) & raw["volume"].gt(0) & raw["volume"].lt(math.inf))
    adjusted_prices = (adjusted["low"].gt(0) & adjusted["high"].lt(math.inf)
                       & adjusted["close"].between(adjusted["low"], adjusted["high"]))
    raw_dates = frozenset(raw.loc[prices, "trade_date"].dt.date)
    adj_dates = frozenset(adjusted.loc[adjusted_prices, "trade_date"].dt.date)
    usable = raw_dates & adj_dates
    return StockHistory(tuple(sorted(usable)), usable, frozenset(raw.loc[raw["volume"].eq(0), "trade_date"].dt.date))


def stock_features(raw, adjusted, horizon, *, quality=True):
    profile = HORIZONS.get(horizon, ETF_PROTECTION)
    if raw.empty or adjusted.empty:
        return None
    price = float(raw.close.iloc[-1])
    scaled = float(adjusted.close.iloc[-1])
    if not math.isfinite(price) or price <= 0 or not math.isfinite(scaled) or scaled <= 0:
        return None
    if not {"high", "low"}.issubset(adjusted.columns):
        return None
    close = adjusted.close
    atr = atr_latest(adjusted.high, adjusted.low, close, 14)
    if not atr or not math.isfinite(atr):
        return None
    ratio = price / scaled
    amount = float(raw.amount.tail(20).median()) if "amount" in raw and len(raw) >= 20 else 0
    fast = float(close.tail(profile.fast).mean()) * ratio
    slow = float(close.tail(profile.slow).mean()) * ratio
    prior_fast = float(close.iloc[:-5].tail(profile.fast).mean()) * ratio if len(close) > profile.fast + 5 else fast
    valid = bool(quality and len(close) >= profile.slow + 5 and math.isfinite(fast) and math.isfinite(slow))
    trend = bool(valid and price >= fast > slow and fast > prior_fast and price <= 1.06 * fast)
    return {"price": price, "atr": atr * ratio, "fast": fast, "slow": slow,
            "momentum": price / slow - 1 if slow > 0 else 0,
            "trend_broken": bool(valid and price < slow), "eligible": bool(trend and amount >= MIN_STOCK_AMOUNT),
            "history_ready": valid, "amount": amount if math.isfinite(amount) else None}


def stock_gap_loss(code, price, shares, day):
    return shares * (price - limit_prices(price, code, "stock", day)[1])


def stock_pending(orders, session):
    from app.ledger.broker_review import ACTIVE

    exposures, risk, unknown = {}, 0.0, set()
    for order in orders:
        if order.get("asset_type", "etf") != "stock" or order["side"] != "buy" or order["state"] not in ACTIVE:
            continue
        code, price = order["code"], order.get("limit")
        if price is None:
            unknown.add(code)
            continue
        shares = order["shares"] - order["filled"]
        exposures[code] = exposures.get(code, 0) + price * shares
        risk += stock_gap_loss(code, price, shares, session)
    return exposures, risk, unknown


def stock_buy_size(code, notional, budget, risk_budget, stop, limit, trading, day, *, portfolio_risk=math.inf):
    step = 1 if board_of(code, "stock") in {"star", "bse"} else 100
    minimum = 200 if board_of(code, "stock") == "star" else 100
    costs = replace(trading.to_cost_settings(), slippage_rate=0, stamp_tax_rate=stamp_tax_rate(day))
    gap_per_share = stock_gap_loss(code, limit, 1, day)
    # Reserve both sides' fees and account for the actual buying unit.
    lo, hi = 0, max(0, int(min(notional, budget) / (limit * step)))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        shares = mid * step
        commission = compute_fees(side="buy", price=limit, shares=shares, asset_type="stock", costs=costs)[1].total
        sell_fee = compute_fees(side="sell", price=stop, shares=shares, asset_type="stock", costs=costs)[1].total
        stop_loss = shares * (limit - stop) + commission + sell_fee
        stressed_loss = max(stop_loss, shares * gap_per_share + commission + sell_fee)
        if shares * limit + commission <= budget and stop_loss <= risk_budget and stressed_loss <= portfolio_risk:
            lo = mid
        else:
            hi = mid - 1
    shares = lo * step
    if shares < minimum:
        return 0, 0.0, 0.0
    buy_fee = compute_fees(side="buy", price=limit, shares=shares, asset_type="stock", costs=costs)[1].total
    sell_fee = compute_fees(side="sell", price=stop, shares=shares, asset_type="stock", costs=costs)[1].total
    return shares, shares * limit + buy_fee, shares * (limit - stop) + buy_fee + sell_fee


def buy_ticket(code, horizon, features, session, equity, cash, settings, *, exposure=0, portfolio_risk=math.inf):
    profile = HORIZONS[horizon]
    price, atr = features["price"], features["atr"]
    upper, lower = limit_prices(price, code, "stock", session)
    trigger = round_price(price, "stock")
    limit = min(upper, round_price(price * 1.003, "stock"))
    stop = max(.01, round_price(trigger - profile.atrs * atr, "stock"))
    if trigger < lower or limit < trigger or stop >= limit:
        return None
    take_profit = round_price(limit + profile.reward * (limit - stop), "stock")
    name_room = equity * settings.risk_budget.max_weight_per_position - exposure
    shares, needs, intended_loss = stock_buy_size(code, name_room, cash, equity * settings.risk_budget.risk_per_trade,
        stop, limit, settings.trading, session, portfolio_risk=portfolio_risk)
    fee = max(0, intended_loss - shares * (limit - stop))
    stressed_loss = max(intended_loss, stock_gap_loss(code, limit, shares, session) + fee)
    return {"code": code, "asset_type": "stock", "horizon": horizon, "role": "entry", "side": "buy",
            "operator": ">=", "trigger": trigger, "limit": limit, "shares": shares,
            "stop_loss": stop, "take_profit": take_profit, "estimated_risk": round(intended_loss, 2),
            "stress_risk": round(stressed_loss, 2),
            "estimated_cost": round(needs, 2), "reason": "均线趋势与流动性通过，按次日限价入场"}


def stock_entries(settings, day, session, equity, cash, holding_codes, universe, financials, *,
                  live_horizons=(), initial_targets=None, horizon_cash=None, replacement_horizons=(),
                  exposures=None, committed_risk=0, pending_codes=(), data_ready=None):
    """Rank executable entries across a shared candidate pool."""
    weights = settings.closing_report.stock_budgets
    selected = (holding_codes - set(initial_targets or {})) | set(pending_codes)
    position_count = len(holding_codes | set(pending_codes))
    remaining_risk = max(0, equity * settings.risk_budget.portfolio_risk_limit - committed_risk)
    exposures = exposures or {}
    tickets = []
    for horizon in ("medium", "short", "long"):
        budget = (min(cash, horizon_cash.get(horizon, 0)) if horizon_cash is not None
                  else min(cash, cash * weights.get(horizon, 0)))
        ranked = []
        for code, (name, raw, adjusted) in universe.items():
            if data_ready is not None and code not in data_ready[horizon]:
                continue
            if ((initial_targets or replacement_horizons) and (initial_targets or {}).get(code) != horizon
                    and horizon not in replacement_horizons):
                continue
            feature = stock_features(raw, adjusted, horizon)
            if not feature or not feature["eligible"]:
                continue
            check = financial_check(financials, code, day) if horizon == "long" else None
            if horizon == "long" and (not check or not check["qualified"]):
                continue
            ranked.append((feature["momentum"], code, name, feature, check))
        observation = None
        for _, code, name, feature, check in sorted(ranked, key=lambda item: (-item[0], item[1])):
            ticket = buy_ticket(code, horizon, feature, session, equity, budget, settings,
                                exposure=exposures.get(code, 0), portfolio_risk=remaining_risk)
            if ticket is None:
                continue
            ticket.update(name=name, financials=check,
                          signal={k: feature[k] for k in ("price", "atr", "fast", "slow", "amount")})
            if horizon not in live_horizons:
                reason = "研究观察，本周期尚未启用"
            elif code in selected:
                reason = "标的已持有、选中或有在途买单"
            elif code not in holding_codes and position_count >= settings.risk_budget.max_positions:
                reason = "已达到持仓数量上限"
            elif not ticket["shares"]:
                reason = "单只权重、周期资金或组合压力风险额度不足最低申报数量"
            else:
                tickets.append(ticket)
                selected.add(code)
                position_count += code not in holding_codes
                remaining_risk = max(0, remaining_risk - ticket["stress_risk"])
                break
            if observation is None:
                observation = {**ticket, "blocked": reason}
        else:
            if observation:
                tickets.append(observation)
    return tickets


def protect_position(position, features, session, held_days, prior, *, force_exit_reason="", is_st=False,
                     exchange_pct=None, oco=False):
    asset, code = position["asset_type"], position["code"]
    horizon = position.get("horizon")
    profile = HORIZONS.get(horizon, ETF_PROTECTION)
    cost, close, atr = position["cost"], features["price"], features["atr"]
    tick = .001 if asset == "etf" else .01
    prior = prior or {}
    prior_stop = prior.get("stop_loss")
    proposal = round_price(max(tick, cost - profile.atrs * atr, close - profile.atrs * atr), asset)
    stop = proposal
    if prior_stop:
        stop = proposal if proposal - prior_stop >= max(tick, .25 * atr) else prior_stop
    target_proposal = round_price(cost + profile.reward * profile.atrs * atr, asset)
    prior_target = prior.get("take_profit")
    target = prior_target or target_proposal
    target_changed = bool(prior_target and prior_stop and stop > prior_stop and close < prior_target
                          and target_proposal > close + atr
                          and abs(target_proposal - prior_target) >= max(tick, .5 * atr))
    if target_changed:
        target = target_proposal
    upper, lower = limit_prices(close, code, asset, session, is_st=is_st, exchange_pct=exchange_pct)
    shares = position["sellable"]
    if shares < position["shares"]:
        board = board_of(code, asset)
        if board in {"star", "bse"}:
            shares = shares if shares >= (200 if board == "star" else 100) else 0
        else:
            shares = shares // 100 * 100
    base = {"asset_type": asset, "code": code, "side": "sell", "shares": shares, "horizon": horizon,
            "entry_date": position["entry_date"], "stop_loss": stop, "take_profit": target,
            "risk_if_held": round(max(0, close - stop) * position["shares"], 2),
            "gap_loss_at_limit_down": round(max(0, close - lower) * position["shares"], 2)}
    reason = (force_exit_reason or ("收盘触及止损" if close <= stop else
              "收盘达到止盈" if close >= target else "持有期限结束" if profile.days and held_days >= profile.days else
              "收盘跌破趋势线" if asset == "stock" and features.get("trend_broken") else ""))
    if reason:
        buffer = .01 if asset == "etf" else .005
        floor = max(tick, lower, round_price(close * (1 - buffer), asset))
        return [{**base, "role": "exit", "operator": ">=", "trigger": floor, "limit": floor, "reason": reason}]
    buffer = .005 if asset == "etf" else .01
    orders = []
    if lower <= stop <= upper:
        orders.append({**base, "role": "protection_stop", "operator": "<=", "trigger": stop,
                       "limit": max(tick, lower, round_price(stop * (1 - buffer), asset)),
                       "reason": "移动保护价上调" if prior_stop and stop > prior_stop else "维持持仓保护"})
    if lower <= target <= upper:
        orders.append({**base, "role": "take_profit", "operator": ">=", "trigger": target, "limit": target,
                       "reference_only": not (oco and bool(orders)),
                       "reason": "保护价已上调，按波动变化更新止盈" if target_changed else "达到已设定的止盈目标"})
    if not any(t["role"] == "protection_stop" for t in orders):
        orders.append({**base, "role": "protection_stop", "operator": "<=", "trigger": stop,
                       "limit": None, "reference_only": True, "reason": "保护触发价超出次日涨跌幅区间"})
    return orders
