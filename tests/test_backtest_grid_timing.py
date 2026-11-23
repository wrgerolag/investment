"""网格回测时序：穿格信号不能与成交落在同一收盘价。"""

from __future__ import annotations

import pandas as pd

import app.analysis.backtest as bt

CLOSES = [10.0] * 20 + [9.0] * 10
DROP_INDEX = 20


def _price_frame(closes: list[float]) -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-02", periods=len(closes))
    return pd.DataFrame(
        {
            "trade_date": dates,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1e6] * len(closes),
        }
    )


def _run(monkeypatch, closes: list[float], *, lag: int) -> bt.BacktestResult | None:
    frame = _price_frame(closes)
    monkeypatch.setattr(bt, "load_price_frame", lambda *a, **k: frame)
    monkeypatch.setattr(bt, "resolve_asset_type", lambda *a, **k: "etf")
    monkeypatch.setattr(bt, "get_instrument_name", lambda *a, **k: "测试ETF")
    return bt.backtest_grid(None, "510300", step=0.05, signal_lag_days=lag)


def test_signal_and_fill_not_same_close(monkeypatch) -> None:
    result = _run(monkeypatch, CLOSES, lag=1)
    assert result is not None
    assert result.trades
    # 第 21 根（索引 20，收盘 9.0）才跌破两格，成交必须发生在下一根
    assert result.trades[0].trade_date == pd.bdate_range("2024-01-02", periods=len(CLOSES))[
        DROP_INDEX + 1
    ].date()
    assert result.trades[0].side == "buy"


def test_lag_zero_reproduces_same_close_fill(monkeypatch) -> None:
    result = _run(monkeypatch, CLOSES, lag=0)
    assert result is not None
    assert result.trades[0].trade_date == pd.bdate_range("2024-01-02", periods=len(CLOSES))[
        DROP_INDEX
    ].date()


def test_reason_mentions_trigger_day(monkeypatch) -> None:
    result = _run(monkeypatch, CLOSES, lag=1)
    assert "T-1" in result.trades[0].reason
