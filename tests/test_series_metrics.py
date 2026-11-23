"""价格序列指标单测：从 fund.py 上移到 series.py 后行为必须不变。"""

from __future__ import annotations

import pandas as pd

from app.analysis.series import (
    MIN_DAYS_FOR_ANNUALIZED,
    fund_metrics,
    price_metrics,
    window_return,
)


def _series(values: list[float]) -> pd.Series:
    index = pd.date_range("2020-01-01", periods=len(values), freq="D")
    return pd.Series(values, index=index)


def test_fund_metrics_is_price_metrics_alias():
    assert fund_metrics is price_metrics


def test_short_series_gives_no_annualized_numbers():
    metrics = price_metrics(_series([1.0, 1.1, 1.2, 1.3]))
    assert metrics["days"] == 0
    assert metrics["annual_return"] is None
    assert metrics["sharpe"] is None


def test_annualized_only_after_min_days():
    values = [1.0 + 0.001 * i for i in range(40)]
    metrics = price_metrics(_series(values))
    assert metrics["days"] == 40
    assert metrics["annual_return"] is None  # 不足 60 天

    values = [1.0 + 0.001 * i for i in range(MIN_DAYS_FOR_ANNUALIZED)]
    metrics = price_metrics(_series(values))
    assert metrics["annual_return"] is not None
    assert metrics["sharpe"] is not None


def test_drawdown_is_negative_and_total_return_matches():
    metrics = price_metrics(_series([1.0, 1.2, 0.9, 1.1, 1.05, 1.1]))
    assert metrics["total_return"] == round(1.1 / 1.0 - 1, 6)
    assert metrics["max_drawdown"] == round(0.9 / 1.2 - 1, 6) < 0


def test_window_return_requires_full_window():
    daily = pd.date_range("2020-01-01", periods=400, freq="D")
    series = pd.Series([1.0 + 0.001 * i for i in range(400)], index=daily)
    assert window_return(series, 12) is not None
    assert window_return(series, 120) is None  # 历史不足


def test_window_return_value():
    daily = pd.date_range("2020-01-01", periods=400, freq="D")
    values = [1.0] * 400
    values[-1] = 1.1
    series = pd.Series(values, index=daily)
    got = window_return(series, 1)
    assert got is not None and abs(got - 0.1) < 1e-9
