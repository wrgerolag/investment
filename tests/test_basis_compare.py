"""037 双读比对的纯计算测试（不起数据库）。"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from app.data.import_pkg.basis import (
    METRIC_KEYS,
    MIN_POINTS,
    compare_series,
    macd,
    metric_values,
    momentum,
    rebuild_qfq,
    rel_diff,
    summarize,
    volatility,
)


def _frame(prices: list[float], factors: list[float]) -> tuple[pd.Series, pd.Series]:
    index = pd.date_range("2024-01-01", periods=len(prices), freq="B")
    return pd.Series(prices, index=index), pd.Series(factors, index=index)


def test_rebuild_anchors_last_day_at_raw_price() -> None:
    raw, factor = _frame([10.0, 10.0, 5.0, 5.0], [1.0, 1.0, 2.0, 2.0])
    rebuilt = rebuild_qfq(raw, factor)
    # 2:1 拆股：因子翻倍，前复权价应当连续
    assert rebuilt.tolist() == pytest.approx([5.0, 5.0, 5.0, 5.0])
    assert rebuilt.iloc[-1] == pytest.approx(float(raw.iloc[-1]))


def test_rebuild_drops_dates_without_factor_instead_of_filling_one() -> None:
    raw, factor = _frame([10.0, 11.0, 12.0], [1.0, float("nan"), 1.2])
    rebuilt = rebuild_qfq(raw, factor)
    assert len(rebuilt) == 2
    assert pd.Timestamp("2024-01-02") not in rebuilt.index


def test_rebuild_returns_empty_without_factor() -> None:
    raw, _ = _frame([10.0, 11.0], [1.0, 1.0])
    empty = rebuild_qfq(raw, pd.Series(dtype="float64"))
    assert empty.empty


def test_rebuild_ignores_non_positive_values() -> None:
    raw, factor = _frame([10.0, 0.0, 12.0], [1.0, 1.0, 1.0])
    rebuilt = rebuild_qfq(raw, factor)
    assert 0.0 not in rebuilt.tolist()
    assert len(rebuilt) == 2


def test_momentum_matches_manual_ratio() -> None:
    closes = [float(value) for value in range(1, 31)]
    series = pd.Series(closes)
    assert momentum(series) == pytest.approx(closes[-1] / closes[-21] - 1.0)


def test_momentum_needs_enough_points() -> None:
    assert momentum(pd.Series([1.0] * 20)) is None


def test_volatility_zero_for_constant_returns() -> None:
    series = pd.Series([10.0 * (1.01**i) for i in range(80)])
    assert volatility(series) == pytest.approx(0.0, abs=1e-12)


def test_volatility_scales_with_return_std() -> None:
    # 交替 ±1% 的日收益，样本标准差 ≈ 1.005%，年化后乘 sqrt(252)
    prices = [10.0]
    for i in range(100):
        prices.append(prices[-1] * (1.01 if i % 2 == 0 else 0.99))
    series = pd.Series(prices)
    value = volatility(series)
    assert value is not None
    returns = series.pct_change().dropna().tail(60)
    assert value == pytest.approx(float(returns.std(ddof=1)) * math.sqrt(252))


def test_macd_is_scale_invariant() -> None:
    prices = [10.0 + 0.05 * i for i in range(80)]
    base = macd(pd.Series(prices))
    scaled = macd(pd.Series([value * 3 for value in prices]))
    assert base is not None and scaled is not None
    # MACD / close 无量纲：整体缩放后完全相同
    assert base == pytest.approx(scaled, rel=1e-9)


def test_macd_none_for_short_series() -> None:
    assert macd(pd.Series([10.0] * 20)) is None


def test_metric_values_returns_all_keys() -> None:
    values = metric_values(pd.Series([10.0] * 80))
    assert set(values) == set(METRIC_KEYS)


def test_rel_diff_none_when_old_is_zero_or_missing() -> None:
    assert rel_diff(0.0, 1.0) is None
    assert rel_diff(None, 1.0) is None
    assert rel_diff(2.0, 2.2) == pytest.approx(0.1)


def test_compare_series_identical_when_factor_is_constant() -> None:
    close = pd.Series([10.0 + 0.1 * i for i in range(80)])
    factor = pd.Series([1.0] * 80)
    row = compare_series(close, close, factor)
    assert row["n_old"] == 80 and row["n_new"] == 80
    for key in METRIC_KEYS:
        assert row[f"{key}_rel"] == pytest.approx(0.0, abs=1e-12)


def test_compare_series_aligns_common_dates() -> None:
    # 旧 qfq 比因子多一天（晚更新），窗口错位不能被算成口径差异
    raw = pd.Series([10.0 + 0.1 * i for i in range(80)])
    factor = pd.Series([2.0] * 80)
    old = pd.concat([raw * 2.0, pd.Series([999.0])], ignore_index=True)
    row = compare_series(old, raw, factor)
    assert row["n_old"] == 81 and row["n_common"] == 80
    for key in METRIC_KEYS:
        assert row[f"{key}_rel"] == pytest.approx(0.0, abs=1e-12)


def test_compare_series_marks_short_new_series() -> None:
    close = pd.Series([10.0 + 0.1 * i for i in range(80)])
    short = MIN_POINTS - 15  # 15 个点：动量/波动/MACD 都算不出来
    raw = pd.Series([10.0 + 0.1 * i for i in range(short)])
    factor = pd.Series([1.0] * short)
    row = compare_series(close, raw, factor)
    assert row["n_new"] == short
    # 点数不够时新口径的三个指标全是 None，不会用半截数据凑结论
    for key in METRIC_KEYS:
        assert row[f"{key}_new"] is None


def test_summarize_reports_coverage_and_tails() -> None:
    rows = [
        {"momentum_20_rel": 0.02, "vol_60_rel": -0.01, "macd_rel": 0.5},
        {"momentum_20_rel": None, "vol_60_rel": 0.03, "macd_rel": -0.2},
        {"momentum_20_rel": -0.2, "vol_60_rel": None, "macd_rel": None},
    ]
    summary = summarize(rows)
    assert summary["codes"] == 3
    momentum_stats = summary["metrics"]["momentum_20"]
    assert momentum_stats["n"] == 2
    assert momentum_stats["missing"] == 1
    assert momentum_stats["n_over_10pct"] == 1
    assert momentum_stats["max_abs"] == pytest.approx(0.2)
