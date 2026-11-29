"""真实账本绩效：TWR / XIRR / 基准超额 / 四桶归因。

口径（与 `docs/design/real-ledger.md` §4、`docs/real-use.md` 一致）：

* **TWR**：逐日链接，外部现金流（入金/出金）按**期初**计入分母：
  `r_t = E_t / (E_{t-1} + F_t) - 1`。分红/利息不算外部流——它们是投资收益。
* **XIRR**：期初权益 + 每笔外部现金流 + 期末权益，复用 `backtest._xirr`
  （二分法，能处理多次符号翻转）。
* **基准**：510300 **价格收益**（不复权收盘价），与账本同一交易日历。
* **只统计 complete 快照**：缺价的日子不进收益链，但会在 `skipped` 里报出来，
  不静默跳过。

四桶归因是**近似**，不是标准 Brinson——项目没有指数成分表，选股桶只能用
「持仓篮子收益 − 基准收益」按仓位加权近似（见 §4.5 的诚实前提）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date

from app.analysis.backtest import _annualize_twr, _xirr
from app.ledger.csvio import EXTERNAL_KINDS, LedgerEvent

TRADING_DAYS_PER_YEAR = 244

#: XIRR 的最短窗口（自然日）。几天赚 10%，年化出来是 3000 万%——数学正确但
#: 没有意义。短于这个窗口就不给年化，改看累计收益。
MIN_XIRR_DAYS = 30


@dataclass(slots=True)
class Performance:
    start: date | None
    end: date | None
    trading_days: int
    twr: float | None
    annual: float | None
    xirr: float | None
    benchmark: float | None
    excess: float | None
    ir: float | None
    max_drawdown: float | None
    total_fee: float
    skipped: list[date] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "trading_days": self.trading_days,
            "twr": self.twr,
            "annual": self.annual,
            "xirr": self.xirr,
            "benchmark": self.benchmark,
            "excess": self.excess,
            "ir": self.ir,
            "max_drawdown": self.max_drawdown,
            "total_fee": self.total_fee,
            "skipped": [d.isoformat() for d in self.skipped],
        }


def external_flows(events: Iterable[LedgerEvent]) -> dict[date, float]:
    """外部现金流（入金为正、出金为负），按日汇总。分红/利息不计入。"""
    flows: dict[date, float] = {}
    for event in events:
        if event.kind not in EXTERNAL_KINDS:
            continue
        signed = event.amount if event.kind == "deposit" else -event.amount
        flows[event.event_date] = flows.get(event.event_date, 0.0) + signed
    return flows


def daily_returns(
    snapshots: Sequence[Mapping], flows: Mapping[date, float]
) -> tuple[list[tuple[date, float, float]], list[date]]:
    """逐日收益链。

    Returns:
        ([(日期, 组合日收益, 仓位)], 被跳过的日期)。仓位 = 市值 / 权益，
        用于归因；空仓（权益为 0）的日期直接跳过。
    """
    series: list[tuple[date, float, float]] = []
    skipped: list[date] = []
    prev_equity: float | None = None
    prev_day: date | None = None
    flow_days = iter(sorted(flows.items()))
    next_flow = next(flow_days, None)

    for snap in snapshots:
        day = snap["trade_date"]
        if snap.get("status") != "complete" or snap.get("total_equity") is None:
            skipped.append(day)
            continue
        equity = float(snap["total_equity"])
        external_flow = 0.0
        while next_flow is not None and next_flow[0] <= day:
            if prev_day is not None and next_flow[0] > prev_day:
                external_flow += next_flow[1]
            next_flow = next(flow_days, None)
        prev_day = day
        if prev_equity is None:
            prev_equity = equity
            continue
        base = prev_equity + external_flow
        if base <= 0:
            skipped.append(day)
            prev_equity = equity
            continue
        weight = float(snap.get("market_value") or 0.0) / equity if equity > 0 else 0.0
        series.append((day, equity / base - 1.0, weight))
        prev_equity = equity
    return series, skipped


def twr(series: Sequence[tuple[date, float, float]]) -> float | None:
    if not series:
        return None
    total = 1.0
    for _, ret, _ in series:
        total *= 1.0 + ret
    return total - 1.0


def max_drawdown(snapshots: Sequence[Mapping]) -> float | None:
    peak: float | None = None
    worst = 0.0
    for snap in snapshots:
        equity = snap.get("total_equity")
        if snap.get("status") != "complete" or equity is None:
            continue
        equity = float(equity)
        peak = equity if peak is None else max(peak, equity)
        if peak and peak > 0:
            worst = min(worst, equity / peak - 1.0)
    return worst


def benchmark_returns(
    prices: Mapping[tuple[date, str, str], float], code: str, asset_type: str = "etf"
) -> dict[date, float]:
    """把基准收盘价转成日收益。"""
    points = sorted(
        (d, px) for (d, c, at), px in prices.items() if c == code and at == asset_type
    )
    out: dict[date, float] = {}
    prev: float | None = None
    for day, px in points:
        if prev is not None and prev > 0:
            out[day] = px / prev - 1.0
        prev = px
    return out


def benchmark_cumulative(
    prices: Mapping[tuple[date, str, str], float], code: str, start: date, end: date
) -> float | None:
    series = sorted(
        (d, px) for (d, c, at), px in prices.items()
        if c == code and at == "etf" and start <= d <= end
    )
    if len(series) < 2:
        return None
    first, last = series[0][1], series[-1][1]
    return last / first - 1.0 if first > 0 else None


def performance(
    *,
    snapshots: Sequence[Mapping],
    events: Sequence[LedgerEvent],
    prices: Mapping[tuple[date, str, str], float],
    benchmark_code: str = "510300",
) -> Performance:
    flows = external_flows(events)
    series, skipped = daily_returns(snapshots, flows)
    if not snapshots:
        return Performance(None, None, 0, None, None, None, None, None, None, None, 0.0, skipped)

    complete = [s for s in snapshots if s.get("status") == "complete" and s.get("total_equity") is not None]
    start = complete[0]["trade_date"] if complete else None
    end = complete[-1]["trade_date"] if complete else None

    total_return = twr(series)
    days = len(series)
    annual = _annualize_twr(total_return, (end - start).days) if total_return is not None and start and end else None

    # XIRR：期初权益为负（投入），外部流按方向，期末权益为正（收回）
    xirr_value: float | None = None
    if complete and start and end and (end - start).days >= MIN_XIRR_DAYS:
        cashflows: list[tuple[date, float]] = [(start, -float(complete[0]["total_equity"]))]
        for day, amount in sorted(flows.items()):
            if start < day <= end:
                cashflows.append((day, -amount))  # 入金是投入（负），出金是收回（正）
        cashflows.append((end, float(complete[-1]["total_equity"])))
        if len(cashflows) >= 2:
            xirr_value = _xirr(cashflows)

    bench = benchmark_cumulative(prices, benchmark_code, start, end) if start and end else None
    excess = (total_return - bench) if total_return is not None and bench is not None else None

    # IR：超额日收益的均值 / 标准差 × √244
    ir_value: float | None = None
    bench_daily = benchmark_returns(prices, benchmark_code)
    pairs = [(ret, bench_daily[d]) for d, ret, _ in series if d in bench_daily]
    if len(pairs) >= 20:
        diffs = [r - b for r, b in pairs]
        mean = sum(diffs) / len(diffs)
        var = sum((x - mean) ** 2 for x in diffs) / (len(diffs) - 1)
        std = var ** 0.5
        if std > 0:
            ir_value = mean / std * (TRADING_DAYS_PER_YEAR ** 0.5)

    total_fee = sum(e.fee for e in events)

    return Performance(
        start=start,
        end=end,
        trading_days=days,
        twr=total_return,
        annual=annual,
        xirr=xirr_value,
        benchmark=bench,
        excess=excess,
        ir=ir_value,
        max_drawdown=max_drawdown(snapshots),
        total_fee=total_fee,
        skipped=skipped,
    )


# ---------------------------------------------------------------------------
# 四桶归因（P4）
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Attribution:
    """四桶归因结果。数值均为区间累计收益率（不是年化）。

    **可加性按日分解保证**：每一天把实际收益 r_t 拆成四块并把当日残差
    全部归入「行为」，所以 `仓位+择时+选股+行为` 等于**算术累计收益**。
    与几何 TWR 的差是复利项（`residual`），四周窗口通常在 0.1pp 以内，
    窗口越长越大——这是复利本身的性质，不是口径错误。

    现金拖累（相对基准的机会成本）**不进桶**：它是相对量，混进绝对桶
    会让 99% 空仓的账户凭空多出 −3.5% 的「行为亏损」。
    """

    total: float
    exposure: float        # 仓位：平均仓位 × 基准日收益
    timing: float          # 择时：仓位偏离均值 × 基准日收益
    selection: float       # 选股：仓位加权 ×（篮子收益 − 基准收益）
    behavior: float        # 行为：当日残差（费用、现金、执行偏差、取整）
    residual: float        # 复利项（几何 TWR − 四桶算术和）
    avg_weight: float
    days: int
    skipped: int
    cash_drag: float = 0.0  # 相对基准的机会成本，**不计入四桶**
    note: str = ""

    @property
    def explained(self) -> float:
        return self.exposure + self.timing + self.selection + self.behavior


def attribute(
    *,
    snapshots: Sequence[Mapping],
    events: Sequence[LedgerEvent],
    prices: Mapping[tuple[date, str, str], float],
    benchmark_code: str = "510300",
    total_return: float | None = None,
) -> Attribution:
    """把区间收益拆成 仓位 / 择时 / 选股 / 行为 四桶。

    公式（w=仓位、r_b=基准日收益、r_p=持仓篮子日收益）：

        仓位 = w̄ · R_b
        择时 = Σ (w_t − w̄) · r_b,t
        选股 = Σ w_t · (r_p,t − r_b,t)
        行为 = 交易成本率 + 现金拖累
        残差 = 实际总收益 − 四桶和

    **选股桶是近似**：没有指数成分表，无法做标准 Brinson，只能用
    「持仓篮子 vs 基准」的收益差按仓位加权。报告里必须带这句说明。
    """
    flows = external_flows(events)
    series, skipped = daily_returns(snapshots, flows)
    bench_daily = benchmark_returns(prices, benchmark_code)

    if not series:
        return Attribution(0, 0, 0, 0, 0, 0, 0, 0, len(skipped), note="无完整快照，无法归因")

    by_date = {s["trade_date"]: s for s in snapshots}
    # 每日净买入（含费用）用于还原「不含申赎的篮子收益」
    trade_flow: dict[date, float] = {}
    for e in events:
        if e.kind == "buy":
            delta = e.shares * e.price + e.fee
        elif e.kind == "sell":
            delta = -(e.shares * e.price - e.fee)
        else:
            continue
        trade_flow[e.event_date] = trade_flow.get(e.event_date, 0.0) + delta

    avg_weight = sum(w for _, _, w in series) / len(series)

    exposure = 0.0
    timing = 0.0
    selection = 0.0
    behavior = 0.0
    cash_drag = 0.0
    prev_mv: float | None = None

    # 逐日分解：当日四项之和 == 当日实际收益，差额（费用/现金/取整）归行为桶。
    # 这样「四桶和 = 算术累计收益」是构造出来的，不是碰巧对上。
    for day, day_return, weight in series:
        snap = by_date.get(day)
        if snap is None:
            continue
        r_b = bench_daily.get(day, 0.0)
        mv = float(snap.get("market_value") or 0.0)
        net_buy = trade_flow.get(day, 0.0)
        if prev_mv is not None and (prev_mv + net_buy) > 0:
            r_p = mv / (prev_mv + net_buy) - 1.0
        else:
            r_p = r_b  # 首日没有前值，无法分离选股，按「与基准相同」处理

        a = avg_weight * r_b
        b = (weight - avg_weight) * r_b
        c = weight * (r_p - r_b)
        d = day_return - (a + b + c)
        exposure += a
        timing += b
        selection += c
        behavior += d
        cash_drag += (1.0 - weight) * (-r_b)
        prev_mv = mv

    actual = total_return if total_return is not None else twr(series) or 0.0
    residual = actual - (exposure + timing + selection + behavior)

    return Attribution(
        total=actual,
        exposure=exposure,
        timing=timing,
        selection=selection,
        behavior=behavior,
        residual=residual,
        avg_weight=avg_weight,
        days=len(series),
        skipped=len(skipped),
        cash_drag=cash_drag,
        note="选股桶为近似口径（无指数成分表，非标准 Brinson）",
    )
