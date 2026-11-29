"""成交撮合：把目标权重变成真实成交（设计稿 §9）。

规则（全部来自规则表，不写死在撮合逻辑里）
------------------------------------------
* 信号日收盘算目标，**次日开盘成交**；
* 买入开盘价 >= 涨停价 → 放弃（追不上就不追）；卖出开盘价 <= 跌停价 → 顺延；
* 停牌（无开盘价）→ 顺延，最多 5 个交易日；
* T+1：当日买入的持仓当日不可卖（撮合顺序也保证了这一点）；
* 费用：佣金 + 印花税（按历史档位）+ 过户费 + 滑点（按 ADV 分档）；
* 容量：单只单日成交额 <= participation * 20 日均成交额。

撮合层只做"能不能成交、成交多少"，不判断该不该买——那是策略层的事。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import date

import pandas as pd

from app.bt import rules
from app.bt.portfolio import Target
from app.sim.broker import TradingCostSettings, compute_fees

MAX_RETRY_DAYS = 5
MIN_TRADE_WEIGHT = 0.004


@dataclass
class Position:
    """组合里的一只持仓。"""

    code: str
    asset_type: str
    shares: float
    entry_date: date
    entry_price: float
    score: float = 0.0

    def market_value(self, price: float) -> float:
        return float(self.shares) * float(price)


@dataclass
class Order:
    """调仓意图：把 weight 从当前调到目标。"""

    code: str
    asset_type: str
    side: str  # buy / sell / exit
    weight: float
    reason: str
    score: float = 0.0
    retry: int = 0
    exit_all: bool = False
    shares: int | None = None
    trigger: float | None = None
    limit: float | None = None
    valid_on: date | None = None


@dataclass
class Fill:
    """一笔真实成交（含全部费用明细）。"""

    trade_date: date
    code: str
    asset_type: str
    side: str
    price: float
    shares: float
    amount: float
    commission: float
    stamp_tax: float
    transfer_fee: float
    slippage_cost: float
    total_fee: float
    reason: str
    status: str = "filled"
    score: float = 0.0
    target_weight: float = 0.0


@dataclass
class ExecutionResult:
    fills: list[Fill]
    cash: float
    positions: dict[str, Position]
    carried: list[Order] = field(default_factory=list)


def diff_orders(
    targets: list[Target],
    positions: dict[str, Position],
    prices: pd.Series,
    equity: float,
    *,
    min_trade_weight: float = MIN_TRADE_WEIGHT,
) -> list[Order]:
    """当前仓位 vs 目标权重 -> 先卖后买的调仓单。"""
    if equity <= 0:
        return []
    target_by_code = {t.code: t for t in targets}
    sells: list[Order] = []
    buys: list[Order] = []
    for target in targets:
        price = _series_get(prices, target.code)
        if price is None or price <= 0:
            continue
        pos = positions.get(target.code)
        current = (pos.shares * price / equity) if pos else 0.0
        delta = target.weight - current
        if delta > min_trade_weight:
            buys.append(
                Order(
                    code=target.code,
                    asset_type=target.asset_type,
                    side="buy",
                    weight=round(delta, 6),
                    reason="rebalance",
                    score=target.score,
                )
            )
        elif delta < -min_trade_weight:
            sells.append(
                Order(
                    code=target.code,
                    asset_type=target.asset_type,
                    side="sell",
                    weight=round(-delta, 6),
                    reason="rebalance",
                    score=target.score,
                )
            )
    for code, pos in positions.items():
        if code in target_by_code:
            continue
        # 缺信号日行情时保留清仓意图，执行日再校验停牌与涨跌停。
        if pos.shares <= 0:
            continue
        price = _series_get(prices, code) or pos.entry_price
        current = pos.shares * max(0.0, price) / equity
        sells.append(
            Order(
                code=code,
                asset_type=pos.asset_type,
                side="sell",
                weight=round(current, 6),
                reason="exit",
                score=pos.score,
                exit_all=True,
            )
        )
    sells.sort(key=lambda o: o.weight, reverse=True)
    buys.sort(key=lambda o: o.score, reverse=True)
    return sells + buys


def execute_orders(
    orders: list[Order],
    *,
    day: date,
    i: int,
    panel,
    cash: float,
    positions: dict[str, Position],
    costs: TradingCostSettings | None = None,
    participation: float = 0.05,
    st_codes: frozenset[str] | set[str] = frozenset(),
    max_retry: int = MAX_RETRY_DAYS,
    equity: float | None = None,
    fill: str = "open",
    slippage_rate: float | None = None,
    slippage_multiplier: float = 1.0,
    price_basis: str = "raw",
    etf_rules: dict[str, tuple] | None = None,
) -> ExecutionResult:
    """在 day 的开盘执行调仓单（卖先于买，现金约束逐笔检查）。

    equity 是**信号日收盘**的权益（不是当天收盘，避免开盘决策用到未来价）。

    fill / slippage_rate 只给 Level B 对账（app.bt.sim_bridge）对齐口径，
    默认值保持既有行为逐位不变：

    * fill="open"（默认）：用当日开盘价成交，涨跌停按开盘价判；
      fill="close"：用当日收盘价成交（SimEngine 的口径），涨跌停按收盘价判。
    * slippage_rate is None（默认）：滑点走 rules.slippage_bps(adv20) 的
      ADV 分档；给一个数值则覆盖成固定滑点（SimEngine 的口径）。
    """
    costs = costs or TradingCostSettings()
    if fill not in ("open", "close"):
        raise ValueError(f"fill 只能是 open 或 close，收到 {fill!r}")
    raw_row = panel.raw_close.iloc[i] if fill == "close" else panel.raw_open.iloc[i]
    adjusted = panel.close.iloc[i] if fill == "close" else panel.open.iloc[i]
    price_row = adjusted if price_basis == "adjusted" else raw_row
    prev_raw_close = panel.raw_close.iloc[i - 1] if i > 0 else None
    prev_amount = panel.amount.iloc[i - 1] if i > 0 else None
    adv = panel.adv20.iloc[i - 1] if i > 0 else None
    pre_close = getattr(panel, "raw_pre_close", None)
    high = getattr(panel, "raw_high", None)

    fills: list[Fill] = []
    carried: list[Order] = []
    positions = dict(positions)
    if equity is not None and equity > 0:
        equity_hint = float(equity)
    else:
        equity_hint = cash + sum(
            p.shares * (_series_get(price_row, p.code) or p.entry_price)
            for p in positions.values()
        )

    initial_cash = cash
    for order in orders:
        conditional = order.valid_on is not None
        if conditional and order.valid_on != day:
            fills.append(_rejected(day, order, 0.0, status="expired"))
            continue
        price = _series_get(price_row, order.code)
        raw = _series_get(raw_row, order.code)
        if price is None or price <= 0 or raw is None:
            _carry_or_drop(fills, carried, day, order, price, "suspended", 0 if conditional else max_retry)
            continue

        prev = _series_get(pre_close.iloc[i], order.code) if pre_close is not None else None
        prev = prev or _series_get(prev_raw_close, order.code)
        exchange_pct, t0 = rules.etf_rule_for(etf_rules, order.code, day) if order.asset_type == "etf" else (None, False)
        if prev is not None and prev > 0:
            up, down = rules.limit_prices(
                prev, order.code, order.asset_type, day, is_st=order.code in st_codes, exchange_pct=exchange_pct
            )
            if order.side == "buy" and raw >= up - 1e-9:
                fills.append(_rejected(day, order, price, status="limit_up"))
                continue
            if order.side != "buy" and raw <= down + 1e-9:
                _carry_or_drop(
                    fills, carried, day, order, price, "limit_down", 0 if conditional else max_retry
                )
                continue

        if conditional:
            if (order.shares is None or order.shares <= 0 or order.trigger is None or order.limit is None
                    or not math.isfinite(order.trigger) or not math.isfinite(order.limit)
                    or order.trigger <= 0 or order.limit <= 0):
                fills.append(_rejected(day, order, price, status="bad_ticket"))
                continue
            session_high = _series_get(high.iloc[i], order.code) if high is not None else None
            if price < order.trigger:
                status = "intraday_unknown" if session_high is None or session_high >= order.trigger else "not_triggered"
                fills.append(_rejected(day, order, price, status=status))
                continue
            if order.side == "buy" and price > order.limit:
                fills.append(_rejected(day, order, price, status="gap_over_limit"))
                continue
            if order.side != "buy" and price < order.limit:
                fills.append(_rejected(day, order, price, status="gap_below_limit"))
                continue

        capacity = _capacity_shares(adv, prev_amount, order.code, price, participation)
        if slippage_rate is None:
            slip = rules.slippage_bps(_series_get(adv, order.code)) / 10000.0
        else:
            slip = float(slippage_rate)
        slip *= slippage_multiplier
        if conditional:
            # A marketable limit cannot fill worse than its limit after slippage.
            room = (order.limit / price - 1) if order.side == "buy" else (1 - order.limit / price)
            slip = min(slip, max(0.0, room))
        cost_cfg = replace(
            costs,
            slippage_rate=slip,
            stamp_tax_rate=rules.stamp_tax_rate(day),
        )

        if order.side == "buy":
            target_value = max(order.weight, MIN_TRADE_WEIGHT) * equity_hint
            shares = order.shares if conditional else _round_lot(target_value / price)
            if capacity is not None:
                shares = min(shares, capacity)
            budget = min(cash, initial_cash) if conditional else cash
            shares = _affordable_shares(shares, budget, price, cost_cfg, order.asset_type)
            if shares < 100:
                fills.append(_rejected(day, order, price, status="below_lot"))
                continue
            fill = _execute(
                day, order, price, shares, "buy", cost_cfg, reason=order.reason, status="filled"
            )
            cash -= fill.amount + fill.total_fee
            if conditional:
                initial_cash -= fill.amount + fill.total_fee
            existing = positions.get(order.code)
            if existing is None:
                positions[order.code] = Position(
                    code=order.code,
                    asset_type=order.asset_type,
                    shares=float(shares),
                    entry_date=day,
                    entry_price=fill.price,
                    score=order.score,
                )
            else:
                total_shares = existing.shares + shares
                existing.entry_price = (
                    existing.entry_price * existing.shares + fill.price * shares
                ) / total_shares
                existing.shares = float(total_shares)
            fills.append(fill)
            continue

        pos = positions.get(order.code)
        if pos is None:
            continue
        if pos.entry_date >= day and not t0:
            # T+1：当日买入当日不可卖（防御性，正常流程不会触发）
            _carry_or_drop(fills, carried, day, order, price, "t_plus_one", 0 if conditional else max_retry)
            continue
        if conditional:
            shares = order.shares
        elif order.exit_all:
            shares = pos.shares
        else:
            shares = _round_lot(max(order.weight, 0.0) * equity_hint / price)
        shares = min(float(shares), float(pos.shares))
        if capacity is not None:
            shares = min(shares, float(capacity))
        if shares < 100 and not order.exit_all:
            fills.append(_rejected(day, order, price, status="below_lot"))
            continue
        if shares <= 0:
            continue
        fill = _execute(
            day, order, price, shares, "sell", cost_cfg, reason=order.reason, status="filled"
        )
        cash += fill.amount - fill.total_fee
        remaining = pos.shares - shares
        if remaining <= 1e-9:
            positions.pop(order.code, None)
        else:
            pos.shares = float(remaining)
            if not conditional and order.exit_all and (retry := _retry(order, "capacity", max_retry)) is not None:
                carried.append(retry)
        fills.append(fill)

    return ExecutionResult(fills=fills, cash=float(cash), positions=positions, carried=carried)


def _execute(day, order, price, shares, side, cost_cfg, *, reason, status) -> Fill:
    fill_price, fee = compute_fees(
        side=side, price=float(price), shares=float(shares), asset_type=order.asset_type, costs=cost_cfg
    )
    amount = float(fill_price) * float(shares)
    return Fill(
        trade_date=day,
        code=order.code,
        asset_type=order.asset_type,
        side=side,
        price=float(fill_price),
        shares=float(shares),
        amount=amount,
        commission=float(fee.commission),
        stamp_tax=float(fee.stamp_tax),
        transfer_fee=float(fee.transfer_fee),
        slippage_cost=float(fee.slippage_cost),
        total_fee=float(fee.total),
        reason=reason,
        status=status,
        score=order.score,
        target_weight=order.weight,
    )


def _rejected(
    day: date, order: Order, price: float, *, status: str, reason: str | None = None
) -> Fill:
    """未成交记录：写入 bt_trade 便于审计，amount/shares 为 0。"""
    return Fill(
        trade_date=day,
        code=order.code,
        asset_type=order.asset_type,
        side=order.side,
        price=float(price),
        shares=0.0,
        amount=0.0,
        commission=0.0,
        stamp_tax=0.0,
        transfer_fee=0.0,
        slippage_cost=0.0,
        total_fee=0.0,
        reason=reason if reason is not None else order.reason,
        status=status,
        score=order.score,
        target_weight=order.weight,
    )


def _retry(order: Order, status: str, max_retry: int) -> Order | None:
    """顺延单：重试计数 +1；已达上限返回 None（由调用方记为放弃）。"""
    if order.retry >= max_retry:
        return None
    return Order(
        code=order.code,
        asset_type=order.asset_type,
        side=order.side,
        weight=order.weight,
        reason=order.reason,
        score=order.score,
        retry=order.retry + 1,
        exit_all=order.exit_all,
    )


def _short_reason(reason: str, status: str) -> str:
    """未成交原因写进 bt_trade.reason（VARCHAR(32)）。"""
    return f"{reason}:{status}"[:32]


def _carry_or_drop(
    fills: list[Fill],
    carried: list[Order],
    day: date,
    order: Order,
    price: float | None,
    status: str,
    max_retry: int,
) -> None:
    """顺延一次；已到上限则写一条 dropped 记录并放弃（不再无限挂着）。

    首版在达到上限后仍每天顺延并把 status 追加进 reason，
    连续停牌/跌停几天后 reason 会突破 VARCHAR(32) 直接报错。
    """
    retried = _retry(order, status, max_retry)
    if retried is not None:
        carried.append(retried)
        return
    fills.append(
        _rejected(
            day,
            order,
            float(price or 0.0),
            status=status if order.valid_on is not None else "dropped",
            reason=_short_reason(order.reason, status),
        )
    )


def _round_lot(value: float) -> int:
    """按 100 股整数手向下取整。"""
    if not math.isfinite(value) or value <= 0:
        return 0
    return int(value // 100) * 100


def _capacity_shares(adv, prev_amount, code: str, price: float, participation: float) -> int | None:
    """单日成交额上限对应的股数（None = 无限制）。"""
    if participation <= 0:
        return None
    amount = _series_get(adv, code)
    if amount is None:
        amount = _series_get(prev_amount, code) if prev_amount is not None else None
    if amount is None or not math.isfinite(amount) or amount <= 0:
        return None
    return int(max(participation * float(amount) / price, 0) // 100) * 100


def _affordable_shares(
    shares: int, cash: float, price: float, costs: TradingCostSettings, asset_type: str
) -> int:
    """在现金约束下能买多少股（含费用），返回 100 的整数倍。"""
    if shares < 100 or cash <= 0:
        return 0
    lo, hi = 0, shares // 100
    while lo < hi:
        lots = (lo + hi + 1) // 2
        amount = lots * 100
        fill_price, fee = compute_fees(side="buy", price=price, shares=amount, asset_type=asset_type, costs=costs)
        if amount * fill_price + fee.total <= cash + 1e-6:
            lo = lots
        else:
            hi = lots - 1
    return lo * 100


def _series_get(series, key: str):
    """从 Series 里取一个值；不存在或非数值返回 None。"""
    if series is None:
        return None
    try:
        value = float(series.get(key))  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value


def mark_equity(cash: float, positions: dict[str, Position], close: pd.Series) -> float:
    """按收盘价给组合估值。"""
    total = float(cash)
    for pos in positions.values():
        price = _series_get(close, pos.code) or pos.entry_price
        total += pos.shares * price
    return float(total)


__all__ = [
    "Fill",
    "Order",
    "Position",
    "ExecutionResult",
    "MAX_RETRY_DAYS",
    "MIN_TRADE_WEIGHT",
    "diff_orders",
    "execute_orders",
    "mark_equity",
]
