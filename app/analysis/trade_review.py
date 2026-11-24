"""逐笔交易的事后评价：成交口径为主，信号口径为辅。

背景
----
模拟仓的策略在 D 日收盘产生信号、D+1 成交（见 app.sim.runner）。评价一次
"操作"是否做对，有两种起算点：

* **成交口径**（主）：以实际成交价为基准，看之后第 1/5/20 个交易日的收盘。
  这是交易者真正能拿到的价格，不含无法成交的信号日收盘价。
* **信号口径**（辅）：以信号日 D 的收盘为基准，看 D+N（= 成交日 + N-1）。
  它衡量的是"信号方向"本身，与成交口径的差额就是隔夜跳空 + 成交滑点，
  也就是实现成本（implementation shortfall）。

单独看信号口径会把"看对但买贵"算成对；单独看成交口径又无法区分
"信号差"和"执行差"。所以本模块两个口径都算，报告以成交口径为主。

口径与边界
----------
* 收益是**价格收益**，不含手续费；手续费单独按 bps 列示。
* 卖出按"卖出后下跌 = right"记，但卖出大量来自再平衡（C 双动量），
  方向判读只作参考；买入命中率才是方向能力的主指标。
* 每只标的选择与成交价同基准的行情序列（qfq 或 raw），避免把复权
  口径差当成交易损益；选择依据是成交价与当日收盘的偏离中位数。
* 数据不足（未来交易日还没到）记 pending；标的完全没有行情记 no_price_data。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any

import pandas as pd

from app.analysis.paper_tracking import judge_order, wilson_interval
from app.analysis.prices import load_bars

logger = logging.getLogger(__name__)

HORIZONS: tuple[int, ...] = (1, 5, 20)

#: 成交价与当日收盘偏离中位数超过该阈值，视为行情序列与成交价不同基准。
BASIS_TOLERANCE = 0.02

PRICE_ASSET_TYPES = frozenset({"stock", "etf"})

TRADES_SQL = """
SELECT id, account_id, trade_date, code, name, side, price, shares, amount, total_fee
FROM sim_trade
ORDER BY trade_date, id
"""

ASSET_SQL = """
SELECT code, asset_type FROM instruments WHERE code IN :codes
"""


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    try:
        return pd.Timestamp(value).date()
    except (TypeError, ValueError):
        return None


def _series_from_frame(frame: pd.DataFrame) -> pd.Series:
    """把 load_bars 的 DataFrame 转成按交易日索引的收盘价序列。"""
    if frame is None or frame.empty or "close" not in frame.columns:
        return pd.Series(dtype="float64")
    out = frame.loc[:, ["trade_date", "close"]].copy()
    out["trade_date"] = pd.to_datetime(out["trade_date"])
    series = out.set_index("trade_date")["close"].astype(float).sort_index()
    return series[~series.index.duplicated(keep="last")]


def load_close_series(
    engine: Any, code: str, asset_type: str, adjust: str
) -> tuple[pd.Series, dict[str, Any]]:
    """读一只标的的收盘价序列（方案 A 读层，自带 qfq/raw 回退）。"""
    frame, meta = load_bars(
        code, asset_type, adjust=adjust, columns=("close",), engine=engine
    )
    return _series_from_frame(frame), meta


def _median_abs_gap(series: pd.Series, trades: Iterable[dict[str, Any]]) -> float | None:
    gaps: list[float] = []
    for trade in trades:
        day = _as_date(trade.get("trade_date"))
        if day is None:
            continue
        ts = pd.Timestamp(day)
        if ts not in series.index:
            continue
        close = float(series.loc[ts])
        if close <= 0:
            continue
        gaps.append(abs(float(trade["price"]) / close - 1.0))
    if not gaps:
        return None
    gaps.sort()
    mid = len(gaps) // 2
    return gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2


def choose_basis(
    engine: Any,
    code: str,
    asset_type: str,
    trades: Sequence[dict[str, Any]],
    *,
    tolerance: float = BASIS_TOLERANCE,
) -> dict[str, Any] | None:
    """选择与成交价同基准的行情序列。

    qfq 优先；若 qfq 的成交价偏离中位数超过 tolerance，而 raw 更贴近，
    说明该标的的复权序列与成交价不可比（例如 510500 的因子历史缺口），
    改用 raw 并在报告里标出。
    """
    if asset_type not in PRICE_ASSET_TYPES:
        return None
    qfq, qfq_meta = load_close_series(engine, code, asset_type, "qfq")
    raw, raw_meta = load_close_series(engine, code, asset_type, "none")
    candidates: list[dict[str, Any]] = []
    for adjust, series, meta in (("qfq", qfq, qfq_meta), ("raw", raw, raw_meta)):
        if series.empty:
            continue
        gap = _median_abs_gap(series, trades)
        candidates.append({
            "adjust": adjust,
            "series": series,
            "meta": meta,
            "median_abs_gap": gap,
        })
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item["median_abs_gap"] is None, item["median_abs_gap"] or 0.0))
    best = candidates[0]
    best["basis_ok"] = best["median_abs_gap"] is not None and best["median_abs_gap"] <= tolerance
    best["candidates"] = [
        {"adjust": item["adjust"], "median_abs_gap": item["median_abs_gap"]} for item in candidates
    ]
    return best


def evaluate_trade(
    trade: dict[str, Any],
    series: pd.Series,
    *,
    adjust: str,
    basis_median_gap: float | None = None,
    basis_ok: bool = True,
    factor_dates: Sequence[date] = (),
    horizons: Sequence[int] = HORIZONS,
) -> dict[str, Any]:
    """评价一笔交易；series 为该标的的收盘价序列（与成交价同基准）。"""
    row: dict[str, Any] = {
        "trade_id": trade.get("id"),
        "account_id": trade.get("account_id"),
        "trade_date": _as_date(trade.get("trade_date")),
        "code": str(trade.get("code")),
        "name": trade.get("name"),
        "side": str(trade.get("side") or "").lower(),
        "price": float(trade.get("price") or 0.0),
        "amount": float(trade.get("amount") or 0.0),
        "total_fee": float(trade.get("total_fee") or 0.0),
        "adjust": adjust,
        "basis_median_gap": basis_median_gap,
        "basis_ok": basis_ok,
        "close_fill": None,
        "signal_close": None,
        "fill_gap": None,
        "entry_gap": None,
        "status": "ok",
        "reason": "",
    }
    # 先填满每个持有期的字段，行情缺失时汇总函数仍能按列取值。
    for horizon in horizons:
        row[f"fwd_{horizon}"] = None
        row[f"sig_{horizon}"] = None
        row[f"judge_fill_{horizon}"] = "no_data"
        row[f"judge_signal_{horizon}"] = "no_data"
        row[f"signed_{horizon}"] = None
    if row["amount"] > 0:
        row["fee_bps"] = row["total_fee"] / row["amount"] * 10000.0
    else:
        row["fee_bps"] = None

    day = row["trade_date"]
    if day is None or series.empty:
        row["status"] = "no_price_data"
        row["reason"] = "no_bar_series"
        return row
    ts = pd.Timestamp(day)
    if ts not in series.index:
        row["status"] = "no_price_data"
        row["reason"] = "no_bar_on_fill_day"
        return row

    pos = int(series.index.get_loc(ts))
    close_fill = float(series.iloc[pos])
    row["close_fill"] = close_fill
    if close_fill > 0:
        row["fill_gap"] = row["price"] / close_fill - 1.0
    signal_day = series.index[pos - 1] if pos > 0 else None
    signal_close = float(series.iloc[pos - 1]) if signal_day is not None else None
    row["signal_close"] = signal_close
    if signal_close is not None and signal_close > 0:
        # 成交价相对"信号日收盘"的偏离：买贵了多少（正=买贵/卖便宜）。
        row["entry_gap"] = row["price"] / signal_close - 1.0

    scored = False
    pending = False
    for horizon in horizons:
        future_pos = pos + horizon
        future_close = float(series.iloc[future_pos]) if future_pos < len(series) else None
        if future_close is not None and row["price"] > 0:
            fwd = future_close / row["price"] - 1.0
        else:
            fwd = None
        if signal_close is not None and signal_close > 0 and future_pos - 1 < len(series):
            # 信号口径的第 N 天 = 成交日 + N - 1（D+N）
            sig = float(series.iloc[future_pos - 1]) / signal_close - 1.0
        else:
            sig = None
        judge_fill = judge_order(fwd, row["side"]) if fwd is not None else "pending"
        if sig is not None:
            judge_sig = judge_order(sig, row["side"])
        else:
            judge_sig = "no_data" if signal_close is None else "pending"
        signed = None
        if fwd is not None:
            signed = fwd if row["side"] == "buy" else -fwd
        row[f"fwd_{horizon}"] = fwd
        row[f"sig_{horizon}"] = sig
        row[f"judge_fill_{horizon}"] = judge_fill
        row[f"judge_signal_{horizon}"] = judge_sig
        row[f"signed_{horizon}"] = signed
        if judge_fill in {"right", "wrong"}:
            scored = True
        elif judge_fill == "pending":
            pending = True
        if future_close is not None and factor_dates:
            start_day = day
            end_day = series.index[future_pos].date()
            if any(start_day < event <= end_day for event in factor_dates):
                row.setdefault("div_in_window", []).append(horizon)
    if not scored:
        row["status"] = "pending" if pending else "no_data"
    return row


def evaluate_trades(
    engine: Any, *, horizons: Sequence[int] = HORIZONS
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """从 sim_trade 读取全部成交并逐笔评价。"""
    from sqlalchemy import bindparam, text

    with engine.connect() as conn:
        trades = [dict(row) for row in conn.execute(text(TRADES_SQL)).mappings()]
        codes = sorted({str(trade["code"]) for trade in trades})
        asset_map: dict[str, str] = {}
        if codes:
            rows = conn.execute(
                text(ASSET_SQL).bindparams(bindparam("codes", expanding=True)),
                {"codes": codes},
            ).all()
            asset_map = {str(code): str(asset_type) for code, asset_type in rows}

    from app.data.factor import load_steps

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for trade in trades:
        code = str(trade["code"])
        asset_type = asset_map.get(code, "")
        grouped.setdefault((code, asset_type), []).append(trade)

    evaluated: list[dict[str, Any]] = []
    basis_meta: dict[str, Any] = {}
    for (code, asset_type), items in sorted(grouped.items()):
        basis = choose_basis(engine, code, asset_type, items) if asset_type in PRICE_ASSET_TYPES else None
        if basis is None:
            for trade in items:
                evaluated.append(evaluate_trade(trade, pd.Series(dtype="float64"), adjust="none", horizons=horizons))
            basis_meta[code] = {"adjust": None, "reason": "no_price_series", "asset_type": asset_type}
            continue
        factor_dates: list[date] = []
        if basis["adjust"] == "raw" and asset_type in PRICE_ASSET_TYPES:
            try:
                steps = load_steps(engine, code, asset_type)
                factor_dates = [ts.date() for ts in steps.index]
            except Exception:  # pragma: no cover - 只影响事件标记
                factor_dates = []
        basis_meta[code] = {
            "adjust": basis["adjust"],
            "asset_type": asset_type,
            "median_abs_gap": basis["median_abs_gap"],
            "basis_ok": basis["basis_ok"],
            "n_trades": len(items),
            "candidates": basis["candidates"],
            "series_start": str(basis["series"].index.min().date()) if len(basis["series"]) else None,
            "series_end": str(basis["series"].index.max().date()) if len(basis["series"]) else None,
            "source": basis["meta"].get("source"),
            "reason": basis["meta"].get("reason"),
        }
        for trade in items:
            evaluated.append(
                evaluate_trade(
                    trade,
                    basis["series"],
                    adjust=basis["adjust"],
                    basis_median_gap=basis["median_abs_gap"],
                    basis_ok=basis["basis_ok"],
                    factor_dates=factor_dates,
                    horizons=horizons,
                )
            )

    meta = {
        "n_trades": len(trades),
        "n_priced": sum(1 for row in evaluated if row["status"] != "no_price_data"),
        "n_unpriced": sum(1 for row in evaluated if row["status"] == "no_price_data"),
        "codes": basis_meta,
        "horizons": list(horizons),
    }
    return evaluated, meta


def _bucket(rows: Sequence[dict[str, Any]], horizon: int, basis: str) -> dict[str, Any]:
    judged = [row for row in rows if row[f"judge_{basis}_{horizon}"] in {"right", "wrong"}]
    right = sum(1 for row in judged if row[f"judge_{basis}_{horizon}"] == "right")
    wrong = len(judged) - right
    field = "fwd" if basis == "fill" else "sig"
    returns = [row[f"{field}_{horizon}"] for row in rows if row[f"{field}_{horizon}"] is not None]
    signed = [
        (ret if row["side"] == "buy" else -ret)
        for row in rows
        if (ret := row[f"{field}_{horizon}"]) is not None
    ]
    hit_rate = right / len(judged) if judged else None
    wilson = wilson_interval(right, len(judged)) if judged else None
    return {
        "n_scored": len(judged),
        "right": right,
        "wrong": wrong,
        "hit_rate": round(hit_rate, 4) if hit_rate is not None else None,
        "wilson95": [round(x, 4) for x in wilson] if wilson else None,
        "n_returns": len(returns),
        "mean_return": round(sum(returns) / len(returns), 6) if returns and basis == "fill" else None,
        "mean_signed": round(sum(signed) / len(signed), 6) if signed else None,
        "median_signed": round(sorted(signed)[len(signed) // 2], 6) if signed else None,
        "pending": sum(1 for row in rows if row[f"judge_{basis}_{horizon}"] == "pending"),
        "no_data": sum(1 for row in rows if row[f"judge_{basis}_{horizon}"] == "no_data"),
    }


def summarize(
    rows: Sequence[dict[str, Any]], *, horizons: Sequence[int] = HORIZONS
) -> dict[str, Any]:
    """汇总命中率、Wilson 区间、收益期望；按 horizon/方向/账户拆分。"""
    summary: dict[str, Any] = {
        "n_trades": len(rows),
        "horizons": {},
        "fill_gap": {},
        "entry_gap": {},
    }
    entry_gaps = [row["entry_gap"] for row in rows if row.get("entry_gap") is not None]
    if entry_gaps:
        side_stats: dict[str, Any] = {}
        for side in ("buy", "sell"):
            values = [
                row["entry_gap"]
                for row in rows
                if row.get("entry_gap") is not None and row["side"] == side
            ]
            if not values:
                continue
            favorable = sum(1 for value in values if (value < 0 if side == "buy" else value > 0))
            side_stats[side] = {
                "n": len(values),
                "mean": round(sum(values) / len(values), 6),
                "median": round(sorted(values)[len(values) // 2], 6),
                "favorable_share": round(favorable / len(values), 4),
            }
        ordered = sorted(entry_gaps)
        summary["entry_gap"] = {
            "n": len(ordered),
            "mean": round(sum(ordered) / len(ordered), 6),
            "median": round(ordered[len(ordered) // 2], 6),
            "median_abs": round(sorted(abs(x) for x in ordered)[len(ordered) // 2], 6),
            "by_side": side_stats,
        }
    gaps = sorted(abs(row["fill_gap"]) for row in rows if row.get("fill_gap") is not None)
    if gaps:
        summary["fill_gap"] = {
            "n": len(gaps),
            "median_abs": round(gaps[len(gaps) // 2], 6),
            "p90_abs": round(gaps[int(0.9 * (len(gaps) - 1))], 6),
            "n_over_2pct": sum(1 for gap in gaps if gap > 0.02),
        }
    for horizon in horizons:
        fill = _bucket(rows, horizon, "fill")
        signal = _bucket(rows, horizon, "signal")
        flips = sum(
            1
            for row in rows
            if row[f"judge_fill_{horizon}"] in {"right", "wrong"}
            and row[f"judge_signal_{horizon}"] in {"right", "wrong"}
            and row[f"judge_fill_{horizon}"] != row[f"judge_signal_{horizon}"]
        )
        by_side: dict[str, Any] = {}
        for side in ("buy", "sell"):
            subset = [row for row in rows if row["side"] == side]
            by_side[side] = {
                "n_trades": len(subset),
                "fill": _bucket(subset, horizon, "fill"),
                "signal": _bucket(subset, horizon, "signal"),
            }
        by_account: dict[str, Any] = {}
        for account in sorted({str(row["account_id"]) for row in rows}):
            subset = [row for row in rows if str(row["account_id"]) == account]
            by_account[account] = {
                "n_trades": len(subset),
                "fill": _bucket(subset, horizon, "fill"),
            }
        summary["horizons"][str(horizon)] = {
            "fill": fill,
            "signal": signal,
            "flips": flips,
            "by_side": by_side,
            "by_account": by_account,
        }
    return summary
