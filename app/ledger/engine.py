"""真实账本回放与估值（纯函数，不碰数据库）。

把事件流按日期回放成「每日的现金 + 持仓」，再用不复权收盘价估值。
这一层不做任何 I/O，所有输入都是显式的，方便用构造数据测试口径。

**为什么纯函数**：账本出错最难查——错一位就是全部数字失真。把回放和估值
做成纯函数后，可以用「10 条事件 + 3 天价格」的小数据把边界（卖空、清仓、
送转、缺价）全部钉死在测试里。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, time
from decimal import Decimal
from itertools import groupby

Key = tuple[str, str]  # (code, asset_type)


@dataclass(slots=True)
class Position:
    """一个持仓。`cost` 是**总成本**（含买入费用），不是单价。"""

    shares: float = 0.0
    cost: float = 0.0
    opened_on: date | None = field(default=None, compare=False)
    opening_plan: str | None = field(default=None, compare=False)

    @property
    def cost_price(self) -> float:
        return self.cost / self.shares if self.shares > 1e-12 else 0.0


@dataclass(slots=True)
class Book:
    cash: float = 0.0
    positions: dict[Key, Position] = field(default_factory=dict)

    def copy(self) -> Book:
        return Book(
            cash=self.cash,
            positions={k: Position(v.shares, v.cost, v.opened_on, v.opening_plan) for k, v in self.positions.items()},
        )

    def shares_of(self, key: Key) -> float:
        pos = self.positions.get(key)
        return pos.shares if pos else 0.0

    def held(self) -> dict[Key, Position]:
        """只保留还有股数的持仓（清仓后不留 0 股残影）。"""
        return {k: v for k, v in self.positions.items() if v.shares > 1e-9}


class LedgerError(ValueError):
    """回放过程中发现的账本错误（卖超、校准成负数等）。"""


def apply_event(book: Book, event) -> None:  # noqa: ANN001 - 避免循环导入
    """把一条事件作用到账本上（就地修改）。

    现金不允许为负——但**买入/卖出的资金检查必须放在最后**：早期写法在买入
    分支里直接 `return`，跳过了负现金检查，于是「账上 10 元买 100 股」能悄悄
    记账成功，直到某天算净值才炸。
    """
    book.cash += event.cash_delta

    if event.kind == "opening_position":
        key = (event.code, event.asset_type)
        if key in book.positions:
            raise LedgerError(f"{event.code} 已有持仓，请核对期初记录或历史成交")
        book.positions[key] = Position(event.shares, event.amount, event.opening_date)

    elif event.kind == "buy":
        key = (event.code, event.asset_type)
        pos = book.positions.setdefault(key, Position(opened_on=event.event_date, opening_plan=event.plan_id))
        pos.shares += event.shares
        # 成本含费用：卖出时才能算出「扣费后是否真的赚」
        pos.cost += event.shares * event.price + event.fee

    elif event.kind == "sell":
        key = (event.code, event.asset_type)
        pos = book.positions.get(key)
        if pos is None or pos.shares + 1e-9 < event.shares:
            raise LedgerError(
                f"{event.event_date} 卖出 {event.code} {event.shares} 股，"
                f"但当时只持有 {pos.shares if pos else 0} 股"
            )
        # 按平均成本结转，剩余成本按比例减少
        cost_out = pos.cost * (event.shares / pos.shares)
        pos.shares -= event.shares
        pos.cost -= cost_out
        if pos.shares <= 1e-9:
            book.positions.pop(key, None)

    elif event.kind == "adjust":
        key = (event.code, event.asset_type)
        pos = book.positions.setdefault(key, Position(opened_on=event.event_date))
        pos.shares += event.shares  # 送转为正、缩股为负
        if pos.shares < -1e-9:
            raise LedgerError(
                f"{event.event_date} 校准 {event.code} 后股数为负（{pos.shares}）"
            )
        if pos.shares <= 1e-9:
            book.positions.pop(key, None)

    # 所有分支统一在这里检查，别再提前 return
    if book.cash < -1e-6:
        raise LedgerError(
            f"{event.event_date} 现金为负（{book.cash:.2f}），检查是否漏记入金"
        )


def replay(events: Iterable, initial_cash: float) -> list[tuple[date, Book]]:  # noqa: ANN001
    """按日及券商提供的顺序回放，保留旧文件的历史行为。"""
    ordered = []
    for day, entries in groupby(sorted(events, key=lambda e: e.event_date), key=lambda e: e.event_date):
        items = list(entries)
        ordered.extend(e for e in items if e.kind == "opening_position")
        rows = [e for e in items if e.kind != "opening_position"]
        explicit = [e for e in rows if e.broker_time is not None or e.broker_sequence is not None]
        if explicit:
            # 手工入金/费用可以只记日期。券商成交同日跨文件须使用一套可比较的顺序。
            trades = [e for e in rows if e.kind in {"buy", "sell", "adjust"}]
            by_time = all(e.broker_time is not None for e in explicit)
            by_sequence = all(e.broker_sequence is not None for e in explicit)
            if any(e not in explicit for e in trades) or not (by_time or by_sequence):
                raise LedgerError(f"{day} 券商流水顺序不完整，请为同日成交或份额调整提供时间或顺序")
            keys = {e.event_id: (e.broker_time or time.min, e.broker_sequence or 0) if by_time
                    else (time.min, e.broker_sequence) for e in explicit}
            if len(set(keys.values())) != len(keys):
                raise LedgerError(f"{day} 券商流水时间重复，请提供同秒顺序")
            leading = [e for e in rows if e not in explicit and e.cash_delta >= 0]
            trailing = [e for e in rows if e not in explicit and e.cash_delta < 0]
            ordered.extend(leading + sorted(explicit, key=lambda e: keys[e.event_id]) + trailing)
        else:
            ordered.extend(sorted(rows, key=lambda e: (0 if e.cash_delta >= 0 else 1, e.event_id)))
    book = Book(cash=initial_cash, positions={})
    series: list[tuple[date, Book]] = []
    current: date | None = None

    for event in ordered:
        if current is not None and event.event_date != current:
            series.append((current, book.copy()))
        current = event.event_date
        apply_event(book, event)
    if current is not None:
        series.append((current, book.copy()))
    return series


def book_on(series: list[tuple[date, Book]], day: date, initial_cash: float = 0.0) -> Book:
    """取 `day` 当天收盘后的账本；当天没有事件就沿用最近一次的状态。"""
    last: Book | None = None
    for when, book in series:
        if when > day:
            break
        last = book
    return last.copy() if last is not None else Book(cash=initial_cash)


def value(book: Book, prices: Mapping[Key, float | None]) -> tuple[float, list[Key]]:
    """按给定价格估值，返回 (持仓市值, 缺价的标的列表)。

    缺价返回在 missing 里而不是抛异常：调用方要能写出「今天缺 2 只、不计入净值」
    这条记录，而不是整批失败。
    """
    total = 0.0
    missing: list[Key] = []
    for key, pos in book.held().items():
        price = prices.get(key)
        if price is None or price <= 0:
            missing.append(key)
            continue
        total += pos.shares * price
    return total, missing


@dataclass(slots=True)
class DayValuation:
    """一天的估值结果。"""

    trade_date: date
    cash: float
    market_value: float | None
    total_equity: float | None
    position_count: int
    status: str  # complete / incomplete
    missing: list[Key] = field(default_factory=list)
    positions: list[dict] = field(default_factory=list)


def value_day(book: Book, prices: Mapping[Key, float | None], day: date) -> DayValuation:
    held = book.held()
    market_value, missing = value(book, prices)
    rows: list[dict] = []
    for (code, asset_type), pos in sorted(held.items()):
        price = prices.get((code, asset_type))
        rows.append(
            {
                "code": code,
                "asset_type": asset_type,
                "shares": pos.shares,
                "close": price,
                "market_value": (pos.shares * price) if price else None,
                "cost_price": pos.cost_price,
            }
        )
    # 空仓时市值为 0 而不是「缺价」——这是 complete 的合法情况
    complete = not missing
    return DayValuation(
        trade_date=day,
        cash=book.cash,
        market_value=market_value if complete else None,
        total_equity=(book.cash + market_value) if complete else None,
        position_count=len(held),
        status="complete" if complete else "incomplete",
        missing=missing,
        positions=rows,
    )


@dataclass(slots=True)
class ReconcileResult:
    """日终对账结果。"""

    passed: bool
    cash_diff: float
    shares_diff: int
    detail: list[str] = field(default_factory=list)


def reconcile(
    book: Book,
    *,
    broker_cash: float,
    broker_positions: Mapping[Key, float],
    tolerance: float = 0.01,
) -> ReconcileResult:
    """把算出来的账本与券商给的现金/持仓比对。

    通过条件（与 `docs/real-use.md` 一致）：**份额逐只一致 且 现金差 < 0.01 元**。
    只对总数不对明细是不够的：两只各差 100 股、总和相等时总股数一致，
    但持仓是错的。
    """
    detail: list[str] = []
    cash_diff = float(Decimal(str(round(book.cash, 6))) - Decimal(str(broker_cash)))
    if abs(cash_diff) >= tolerance:
        detail.append(f"现金差 {cash_diff:+.2f} 元（账面 {book.cash:.2f} / 券商 {broker_cash:.2f}）")

    held = {k: v.shares for k, v in book.held().items()}
    keys = set(held) | set(broker_positions)
    shares_diff = 0
    for key in sorted(keys):
        mine = held.get(key, 0.0)
        theirs = float(broker_positions.get(key, 0.0))
        delta = mine - theirs
        if abs(delta) > 1e-6:
            shares_diff += 1
            detail.append(
                f"{key[0]}（{key[1]}）股数不一致：账面 {mine:g} / 券商 {theirs:g}"
            )

    passed = (not detail) and abs(cash_diff) < tolerance and shares_diff == 0
    return ReconcileResult(passed=passed, cash_diff=cash_diff, shares_diff=shares_diff, detail=detail)
