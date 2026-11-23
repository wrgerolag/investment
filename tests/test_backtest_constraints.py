"""策略页回测的涨跌停/停牌约束（与模拟仓 OrderGuard 同一套标准）。"""

from __future__ import annotations

import pandas as pd

from app.analysis.backtest import _snapshot_for, backtest_dual_ma


def _frame(closes: list[float], *, volume: list[float] | None = None, ohlc: bool = True) -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-02", periods=len(closes))
    data = {
        "trade_date": dates,
        "close": closes,
    }
    if ohlc:
        data["open"] = closes
        data["high"] = closes
        data["low"] = closes
    if volume is not None:
        data["volume"] = volume
    return pd.DataFrame(data)


def _rise(base: float = 1.0, days: int = 8, step: float = 0.10) -> list[float]:
    return [round(base * (1 + step) ** i, 6) for i in range(1, days + 1)]


def test_limit_up_blocks_buy() -> None:
    closes = [1.0] * 12 + _rise(days=8)
    frame = _frame(closes, volume=[1e6] * len(closes))
    blocked = backtest_dual_ma(frame, fast=2, slow=4, asset_type="etf", code="510300")
    allowed = backtest_dual_ma(
        frame, fast=2, slow=4, asset_type="etf", code="510300", enforce_constraints=False
    )
    assert blocked.params["拦截买入"] > 0
    assert blocked.trade_count == 0
    assert allowed.trade_count > 0


def test_limit_down_blocks_sell() -> None:
    normal_rise = [round(1.0 * 1.02**i, 6) for i in range(1, 7)]
    limit_down = [round(normal_rise[-1] * 0.9**i, 6) for i in range(1, 7)]
    closes = [1.0] * 12 + normal_rise + limit_down
    frame = _frame(closes, volume=[1e6] * len(closes))
    blocked = backtest_dual_ma(frame, fast=2, slow=4, asset_type="etf", code="510300")
    allowed = backtest_dual_ma(
        frame, fast=2, slow=4, asset_type="etf", code="510300", enforce_constraints=False
    )
    assert any(t.side == "buy" for t in blocked.trades)
    assert not any(t.side == "sell" for t in blocked.trades)
    assert blocked.params["拦截卖出"] > 0
    assert any(t.side == "sell" for t in allowed.trades)


def test_zero_volume_is_suspension() -> None:
    closes = [1.0] * 12 + _rise(days=8, step=0.02)
    volume = [1e6] * 12 + [0.0] * 8
    frame = _frame(closes, volume=volume)
    result = backtest_dual_ma(frame, fast=2, slow=4, asset_type="etf", code="510300")
    assert result.params["拦截买入"] > 0
    assert result.trade_count == 0


def test_snapshot_none_when_no_volume() -> None:
    frame = _frame([1.0, 1.0], volume=[1000.0, 0.0])
    snapshot = _snapshot_for(
        frame, 1, day=frame["trade_date"].iloc[1].date(), asset_type="etf", code="510300", name=""
    )
    assert snapshot is None


def test_fund_not_blocked_by_missing_volume() -> None:
    closes = [1.0] * 12 + _rise(days=6, step=0.02)
    frame = _frame(closes, ohlc=False)
    result = backtest_dual_ma(frame, fast=2, slow=4, asset_type="fund", code="110022")
    assert result.params["拦截买入"] == 0
    assert result.trade_count > 0


def test_normal_etf_still_trades() -> None:
    closes = [1.0] * 12 + _rise(days=6, step=0.02)
    frame = _frame(closes, volume=[1e6] * len(closes))
    result = backtest_dual_ma(frame, fast=2, slow=4, asset_type="etf", code="510300")
    assert result.trade_count > 0
    assert result.params["拦截买入"] == 0
