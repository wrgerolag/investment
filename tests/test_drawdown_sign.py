"""max_drawdown 符号统一为负数（0 ~ -1）。"""

from __future__ import annotations

import pandas as pd
import pytest

from app.analysis.fund import fund_metrics
from app.analysis.prices import compute_metrics


def test_backtest_metrics_negative_drawdown() -> None:
    equity = pd.Series([100.0, 120.0, 60.0, 90.0])
    metrics = compute_metrics(equity, initial_cash=100.0)
    assert metrics["max_drawdown"] == pytest.approx(-0.5)


def test_fund_metrics_negative_drawdown() -> None:
    index = pd.date_range("2023-01-02", periods=5, freq="B")
    nav = pd.Series([1.0, 1.2, 0.6, 0.9, 1.0], index=index)
    assert fund_metrics(nav)["max_drawdown"] == pytest.approx(-0.5)
