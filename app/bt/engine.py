"""回测引擎：日频、收盘决策、次日开盘成交（设计稿 §8-§10）。

执行顺序（每个交易日）
----------------------
1. **开盘**：执行上一交易日收盘生成的目标（先卖后买，卖出现金可用于买）；
2. **收盘**：按收盘价估值，写当日净值 / 持仓 / 决策台账；
3. **收盘后**：若当日是调仓日，用当日收盘数据算新目标，留到下一交易日开盘执行。

状态只有三样：现金、持仓字典、待执行目标。任何时点都能从 bt_equity /
bt_holding / bt_day 三张表重建，所以断点续跑与全量重跑结果一致（验收红线）。

费用与成交限量全部走 app.bt.execute；本模块只做编排与落库，不做交易判断。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import text

from app.analysis.prices import load_bars
from app.bt import __version__ as bt_version
from app.bt.execute import (
    Fill,
    Order,
    Position,
    diff_orders,
    execute_orders,
    mark_equity,
)
from app.bt.panel import load_panel
from app.bt.policy import BasePolicy, make_policy
from app.bt.portfolio import Target, build_targets
from app.bt.universe import UniverseSpec, detect_anomalies, load_instruments, pit_universe
from app.data.calendar import get_calendar
from app.db import get_engine, read_df, upsert
from app.models import CONFLICT_KEYS, bt_day, bt_equity, bt_holding, bt_run, bt_trade
from app.sim.broker import TradingCostSettings

WARMUP_DAYS = 550
FLUSH_EVERY = 20


@dataclass
class RunResult:
    run_id: str
    status: str
    start: date
    end: date
    days: int
    equity_final: float
    total_return: float
    summary: dict[str, Any]
    resumed_from: date | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "days": self.days,
            "equity_final": round(self.equity_final, 2),
            "total_return": round(self.total_return, 6),
            "resumed_from": self.resumed_from.isoformat() if self.resumed_from else None,
            "summary": self.summary,
        }


class _Writer:
    """批量落库：每 20 个交易日 flush 一次，保证断点续跑有数据可读。"""

    def __init__(self, engine, run_id: str, seq: int = 0) -> None:
        self.engine = engine
        self.run_id = run_id
        self.seq = seq
        self.equity: list[dict[str, Any]] = []
        self.holdings: list[dict[str, Any]] = []
        self.trades: list[dict[str, Any]] = []
        self.days: list[dict[str, Any]] = []

    def add_equity(self, **row: Any) -> None:
        self.equity.append({"run_id": self.run_id, **row})

    def add_holding(self, **row: Any) -> None:
        self.holdings.append({"run_id": self.run_id, **row})

    def add_day(self, **row: Any) -> None:
        self.days.append({"run_id": self.run_id, **row})

    def add_fills(self, fills: list[Fill]) -> None:
        for fill in fills:
            self.seq += 1
            self.trades.append(
                {
                    "run_id": self.run_id,
                    "seq": self.seq,
                    "trade_date": fill.trade_date,
                    "code": fill.code,
                    "asset_type": fill.asset_type,
                    "side": fill.side,
                    "price": fill.price,
                    "shares": fill.shares,
                    "amount": fill.amount,
                    "commission": fill.commission,
                    "stamp_tax": fill.stamp_tax,
                    "transfer_fee": fill.transfer_fee,
                    "slippage_cost": fill.slippage_cost,
                    "total_fee": fill.total_fee,
                    "reason": fill.reason,
                    "status": fill.status,
                    "score": fill.score,
                    "target_weight": fill.target_weight,
                }
            )

    def pending(self) -> bool:
        return bool(self.equity or self.holdings or self.trades or self.days)

    def flush(self) -> None:
        if self.equity:
            upsert(bt_equity, self.equity, CONFLICT_KEYS["bt_equity"], engine=self.engine)
            self.equity.clear()
        if self.holdings:
            upsert(bt_holding, self.holdings, CONFLICT_KEYS["bt_holding"], engine=self.engine)
            self.holdings.clear()
        if self.trades:
            upsert(bt_trade, self.trades, CONFLICT_KEYS["bt_trade"], engine=self.engine)
            self.trades.clear()
        if self.days:
            upsert(bt_day, self.days, CONFLICT_KEYS["bt_day"], engine=self.engine)
            self.days.clear()


def run_backtest(
    settings=None,
    *,
    cash: float = 1_000_000.0,
    start: date,
    end: date,
    policy: str = "etf_rotation",
    params: dict[str, Any] | None = None,
    universe_spec: UniverseSpec | None = None,
    benchmark: str = "510300",
    name: str = "",
    costs: TradingCostSettings | None = None,
    participation: float = 0.05,
    run_id: str | None = None,
    resume: bool = False,
    progress: Callable[[int, int, float], None] | None = None,
    engine=None,
    codes: Sequence[str] | None = None,
    policy_obj: BasePolicy | None = None,
    fill: str = "open",
    slippage_rate: float | None = None,
) -> RunResult:
    """跑一次回测（resume=True 时从已落库的最后一天继续）。

    codes / policy_obj / fill / slippage_rate 是 Level B 对账（app.bt.sim_bridge）
    要用的可选口子，默认值下行为与之前逐位一致：

    * codes：只把这些代码装进面板（默认 None = 全市场，旧行为）；
    * policy_obj：直接给策略实例，优先于按名字 make_policy（默认 None）；
    * fill / slippage_rate：透传给 execute_orders（默认开盘成交 + ADV 分档滑点）。
    """
    if start > end:
        raise ValueError(f"start {start} 晚于 end {end}")
    engine = engine or get_engine(settings)
    policy_obj = policy_obj or make_policy(policy, params)
    spec = universe_spec or UniverseSpec()
    asset_types = tuple(policy_obj.default_asset_types)
    costs = costs or TradingCostSettings()

    warmup_start = start - timedelta(days=WARMUP_DAYS)
    cal = get_calendar(engine=engine, start=warmup_start, end=end)
    days = cal.trading_days(warmup_start, end)
    if not days:
        raise ValueError("区间内没有交易日")
    panel = load_panel(days, asset_types=asset_types, codes=codes, engine=engine)
    instruments = load_instruments(asset_types=asset_types, engine=engine)
    anomalies = detect_anomalies(panel) if spec.exclude_anomalies else None
    universe = pit_universe(panel, instruments, spec, anomalies=anomalies)
    benchmark_series = _benchmark_series(benchmark, panel, warmup_start, end, engine)
    policy_obj.prepare(panel, universe, benchmark_series)

    st_codes = frozenset(
        instruments.loc[instruments["is_st"], "code"].astype(str).tolist()
    ) if "is_st" in instruments.columns else frozenset()

    run_id = run_id or uuid.uuid4().hex
    state = _load_state(engine, run_id) if resume else None
    if resume and state is None:
        raise ValueError(f"run {run_id} 没有可续跑的落库数据")

    idx_start = _index_of(panel.dates, start)
    idx_end = _index_of(panel.dates, end, last=True)
    pending: list[Target] = []
    carried: list[Order] = []
    seq = 0
    last_day: date | None = None
    if state is not None:
        cash = state["cash"]
        positions = state["positions"]
        last_day = state["last_day"]
        pending = state["pending"]
        carried = state["carried"]
        seq = state["seq"]
        prev_equity = state["last_equity"]
        peak = state["peak"]
        idx_start = _index_after(panel.dates, last_day)
        if idx_start > idx_end:
            return _finish_run(engine, run_id, start, end, cash, [], state_day=last_day)
    else:
        positions = {}
        peak = cash
        prev_equity = cash
        _create_run(engine, run_id, name, policy, params, spec, cash, start, end, benchmark)
    writer = _Writer(engine, run_id, seq=seq)

    bench_base = _bench_base(engine, run_id, last_day, panel, benchmark_series, idx_start)
    n_days = idx_end - idx_start + 1
    all_fills: list[Fill] = []

    for i in range(idx_start, idx_end + 1):
        day = panel.dates[i]
        fills_today: list[Fill] = []
        if pending or carried:
            orders = diff_orders(pending, positions, panel.close.iloc[i - 1], prev_equity) if pending else []
            orders = _merge_carried(carried, orders)
            result = execute_orders(
                orders,
                day=day,
                i=i,
                panel=panel,
                cash=cash,
                positions=positions,
                costs=costs,
                participation=participation,
                st_codes=st_codes,
                equity=prev_equity,
                fill=fill,
                slippage_rate=slippage_rate,
            )
            # 现金按落库精度（NUMERIC(20,6)）取整：续跑读回的值与内存值完全一致，
            # 否则 1e-6 级的舍入差会在逐日复利中放大成续跑与全量重跑不一致。
            cash, positions = round(result.cash, 6), result.positions
            fills_today = result.fills
            carried = result.carried
            pending = []
            writer.add_fills(fills_today)
            all_fills.extend(fills_today)

        close = panel.close.iloc[i]
        market_value = _market_value(positions, close)
        equity = round(float(cash + market_value), 6)
        peak = max(peak, equity)
        drawdown = equity / peak - 1.0 if peak > 0 else 0.0
        bench_value = None
        if bench_base and benchmark_series is not None:
            current = _series_get(benchmark_series, day)
            if current is not None:
                bench_value = current / bench_base

        writer.add_equity(
            trade_date=day,
            equity=equity,
            cash=float(cash),
            market_value=float(market_value),
            positions=len(positions),
            benchmark=bench_value,
            drawdown=drawdown,
        )
        for pos in positions.values():
            price = _series_get(close, pos.code) or pos.entry_price
            writer.add_holding(
                trade_date=day,
                code=pos.code,
                asset_type=pos.asset_type,
                shares=float(pos.shares),
                price=float(price),
                weight=(pos.shares * price / equity) if equity > 0 else 0.0,
                entry_date=pos.entry_date,
                entry_price=pos.entry_price,
                score=pos.score,
            )

        regime = ""
        gross_target = 0.0
        n_targets = 0
        if policy_obj.is_rebalance_day(panel, i):
            plan = policy_obj.plan(panel, universe, i, equity=equity, positions=positions)
            targets = build_targets(
                plan, panel, i, equity, liquidity_participation=participation
            )
            pending = targets
            regime = plan.regime
            gross_target = float(sum(t.weight for t in targets))
            n_targets = len(targets)
            _notes = {
                "targets": [_target_row(t) for t in targets],
                "carried": [_order_row(o) for o in carried],
                "plan": plan.notes,
            }
        else:
            _notes = {"carried": [_order_row(o) for o in carried]} if carried else None

        turnover = sum(f.amount for f in fills_today) / equity if equity > 0 else 0.0
        writer.add_day(
            trade_date=day,
            regime=regime,
            gross_target=gross_target,
            n_targets=n_targets,
            n_fills=sum(1 for f in fills_today if f.shares > 0),
            turnover=turnover,
            notes=json.dumps(_notes, ensure_ascii=False) if _notes else None,
        )
        prev_equity = equity
        if progress is not None:
            progress(i - idx_start + 1, n_days, equity)
        if (i - idx_start + 1) % FLUSH_EVERY == 0:
            writer.flush()

    writer.flush()
    return _finalise(
        engine,
        run_id,
        start,
        end,
        cash,
        positions,
        all_fills,
        panel,
        idx_end,
        resumed_from=last_day,
    )


# ---------------------------------------------------------------------------
# 状态读写
# ---------------------------------------------------------------------------


def _load_state(engine, run_id: str) -> dict[str, Any] | None:
    """从落库数据重建（现金、持仓、最后一天、待执行目标、顺延单、seq、权益峰值）。"""
    last = read_df(
        text("SELECT trade_date FROM bt_equity WHERE run_id = :r ORDER BY trade_date DESC LIMIT 1"),
        {"r": run_id},
        engine=engine,
    )
    if last.empty:
        return None
    last_day = pd.Timestamp(last.iloc[0]["trade_date"]).date()
    equity_row = read_df(
        text("SELECT cash, equity FROM bt_equity WHERE run_id = :r AND trade_date = :d"),
        {"r": run_id, "d": last_day},
        engine=engine,
    )
    if equity_row.empty:
        return None
    cash = float(equity_row.iloc[0]["cash"])
    last_equity = float(equity_row.iloc[0]["equity"])
    peak_row = read_df(
        text("SELECT MAX(equity) AS p FROM bt_equity WHERE run_id = :r"),
        {"r": run_id},
        engine=engine,
    )
    peak = float(peak_row.iloc[0]["p"] or last_equity)
    rows = read_df(
        text(
            "SELECT code, asset_type, shares, entry_date, entry_price, score "
            "FROM bt_holding WHERE run_id = :r AND trade_date = :d"
        ),
        {"r": run_id, "d": last_day},
        engine=engine,
    )
    positions: dict[str, Position] = {}
    for _, row in rows.iterrows():
        positions[str(row["code"])] = Position(
            code=str(row["code"]),
            asset_type=str(row["asset_type"]),
            shares=float(row["shares"]),
            entry_date=pd.Timestamp(row["entry_date"]).date() if row["entry_date"] else last_day,
            entry_price=float(row["entry_price"] or 0.0),
            score=float(row["score"] or 0.0),
        )
    day_row = read_df(
        text("SELECT notes FROM bt_day WHERE run_id = :r AND trade_date = :d"),
        {"r": run_id, "d": last_day},
        engine=engine,
    )
    pending: list[Target] = []
    carried: list[Order] = []
    if not day_row.empty and day_row.iloc[0]["notes"]:
        notes = json.loads(day_row.iloc[0]["notes"])
        pending = [Target(**row) for row in notes.get("targets", [])]
        carried = [Order(**row) for row in notes.get("carried", [])]
    seq_row = read_df(
        text("SELECT COALESCE(MAX(seq), 0) AS s FROM bt_trade WHERE run_id = :r"),
        {"r": run_id},
        engine=engine,
    )
    seq = int(seq_row.iloc[0]["s"] or 0)
    return {
        "cash": cash,
        "positions": positions,
        "last_day": last_day,
        "pending": pending,
        "carried": carried,
        "seq": seq,
        "last_equity": last_equity,
        "peak": peak,
    }


def _create_run(engine, run_id, name, policy, params, spec, cash, start, end, benchmark) -> None:
    upsert(
        bt_run,
        [
            {
                "run_id": run_id,
                "name": name or f"{policy}-{start.isoformat()}-{end.isoformat()}",
                "policy": policy,
                "params": json.dumps(params or {}, ensure_ascii=False),
                "universe_spec": json.dumps(spec.to_dict(), ensure_ascii=False),
                "cash_start": float(cash),
                "start_date": start,
                "end_date": end,
                "benchmark": benchmark,
                "code_version": bt_version,
                "status": "running",
            }
        ],
        CONFLICT_KEYS["bt_run"],
        engine=engine,
    )


def _finish_run(engine, run_id, start, end, cash, fills, state_day=None) -> RunResult:
    summary = {"final_cash": round(float(cash), 2), "n_trades": len(fills)}
    _mark_done(engine, run_id, summary)
    return RunResult(
        run_id=run_id,
        status="done",
        start=start,
        end=end,
        days=0,
        equity_final=float(cash),
        total_return=0.0,
        summary=summary,
        resumed_from=state_day,
    )


def _finalise(
    engine,
    run_id,
    start,
    end,
    cash,
    positions,
    fills,
    panel,
    idx_end,
    *,
    resumed_from: date | None = None,
) -> RunResult:
    """算摘要并落 bt_run.summary。"""
    rows = read_df(
        text(
            "SELECT trade_date, equity, benchmark FROM bt_equity "
            "WHERE run_id = :r ORDER BY trade_date"
        ),
        {"r": run_id},
        engine=engine,
    )
    summary = _compute_summary(rows, cash, fills)
    _mark_done(engine, run_id, summary)
    first_equity = float(rows.iloc[0]["equity"]) if not rows.empty else cash
    final_equity = float(rows.iloc[-1]["equity"]) if not rows.empty else cash
    days = len(rows)
    total_return = (final_equity / first_equity - 1.0) if first_equity > 0 else 0.0
    del positions, panel, idx_end
    return RunResult(
        run_id=run_id,
        status="done",
        start=start,
        end=end,
        days=int(days),
        equity_final=final_equity,
        total_return=float(total_return),
        summary=summary,
        resumed_from=resumed_from,
    )


def _compute_summary(rows: pd.DataFrame, cash: float, fills: list[Fill]) -> dict[str, Any]:
    """日频摘要（完整指标见 app/bt/report.py）。"""
    if rows.empty:
        return {"final_cash": round(float(cash), 2), "n_trades": len(fills)}
    equity = rows["equity"].astype("float64").to_numpy()
    returns = np.diff(equity) / equity[:-1]
    n = len(equity)
    total_return = float(equity[-1] / equity[0] - 1.0) if equity[0] > 0 else 0.0
    years = n / 252.0
    cagr = float((1.0 + total_return) ** (1.0 / years) - 1.0) if years > 0 and total_return > -1 else 0.0
    vol = float(np.std(returns, ddof=1) * np.sqrt(252)) if len(returns) > 1 else 0.0
    sharpe = float(np.mean(returns) / np.std(returns, ddof=1) * np.sqrt(252)) if len(returns) > 1 and np.std(returns, ddof=1) > 0 else 0.0
    peak = np.maximum.accumulate(equity)
    drawdown = equity / peak - 1.0
    fees = float(sum(f.total_fee for f in fills))
    return {
        "final_equity": round(float(equity[-1]), 2),
        "total_return": round(total_return, 6),
        "cagr": round(cagr, 6),
        "volatility": round(vol, 6),
        "sharpe": round(sharpe, 4),
        "max_drawdown": round(float(drawdown.min()), 6),
        "days": int(n),
        "n_trades": sum(1 for f in fills if f.shares > 0),
        "n_rejected": sum(1 for f in fills if f.shares <= 0),
        "total_fee": round(fees, 2),
        "fee_bps": round(fees / float(equity.mean()) * 10000, 2) if float(equity.mean()) > 0 else 0.0,
    }


def _mark_done(engine, run_id: str, summary: dict[str, Any]) -> None:
    """只更新状态三列：插入式 upsert 会因缺 NOT NULL 列而失败，这里用 UPDATE。"""
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE bt_run SET status = 'done', summary = :s, finished_at = :ts "
                "WHERE run_id = :r"
            ),
            {"s": json.dumps(summary, ensure_ascii=False), "ts": datetime.now(), "r": run_id},
        )


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _benchmark_series(code: str, panel, start: date, end: date, engine) -> pd.Series | None:
    if not code:
        return None
    if code in panel.code_index:
        return panel.close[code]
    for asset_type in ("index", "etf", "stock"):
        try:
            frame, _meta = load_bars(
                code,
                asset_type,
                start=start,
                end=end,
                adjust="qfq",
                columns=("close",),
                engine=engine,
            )
        except Exception:  # noqa: BLE001 - 基准缺失不应阻断回测
            continue
        if not frame.empty:
            series = frame.set_index("trade_date")["close"].astype("float64")
            series.index = pd.to_datetime(series.index)
            return series
    return None


def _bench_base(engine, run_id: str, last_day: date | None, panel, series, idx_start: int) -> float | None:
    """基准归一化起点：新跑用首日收盘，续跑沿用已存净值反推，保证曲线连续。"""
    if series is None:
        return None
    if last_day is None:
        return _series_get(series, panel.dates[idx_start])
    stored = read_df(
        text("SELECT benchmark FROM bt_equity WHERE run_id = :r AND trade_date = :d"),
        {"r": run_id, "d": last_day},
        engine=engine,
    )
    if stored.empty or stored.iloc[0]["benchmark"] is None:
        return _series_get(series, panel.dates[idx_start])
    raw = _series_get(series, last_day)
    stored_value = float(stored.iloc[0]["benchmark"])
    if raw is None or stored_value <= 0:
        return _series_get(series, panel.dates[idx_start])
    return raw / stored_value


def _index_of(dates: list[date], target: date, *, last: bool = False) -> int:
    indices = [i for i, day in enumerate(dates) if day <= target] if last else [
        i for i, day in enumerate(dates) if day >= target
    ]
    if not indices:
        return len(dates) - 1 if last else 0
    return indices[-1] if last else indices[0]


def _index_after(dates: list[date], target: date) -> int:
    for i, day in enumerate(dates):
        if day > target:
            return i
    return len(dates)


def _market_value(positions: dict[str, Position], close: pd.Series) -> float:
    total = 0.0
    for pos in positions.values():
        price = _series_get(close, pos.code) or pos.entry_price
        total += pos.shares * price
    return float(total)


def _series_get(series, key):
    if series is None:
        return None
    if isinstance(key, date):
        # 价格宽表的索引是 Timestamp，交易日是 date：不转换会静默取不到值
        key = pd.Timestamp(key)
    try:
        value = float(series.get(key))  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        return None
    if not np.isfinite(value):
        return None
    return value


def _merge_carried(carried: list[Order], orders: list[Order]) -> list[Order]:
    """顺延单优先；同日同一代码不重复下单。"""
    if not carried:
        return orders
    codes = {o.code for o in carried}
    return list(carried) + [o for o in orders if o.code not in codes]


def _target_row(target: Target) -> dict[str, Any]:
    return {
        "code": target.code,
        "weight": float(target.weight),
        "score": float(target.score),
        "sigma": float(target.sigma),
        "asset_type": target.asset_type,
    }


def _order_row(order: Order) -> dict[str, Any]:
    return {
        "code": order.code,
        "asset_type": order.asset_type,
        "side": order.side,
        "weight": float(order.weight),
        "reason": order.reason,
        "score": float(order.score),
        "retry": int(order.retry),
        "exit_all": bool(order.exit_all),
    }


__all__ = ["RunResult", "run_backtest", "mark_equity"]
