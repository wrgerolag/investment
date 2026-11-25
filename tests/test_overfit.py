"""过拟合概率（CSCV / PBO）的单元测试。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.analysis.overfit import cscv_pbo


def _frame(columns: dict[str, np.ndarray], days: int) -> pd.DataFrame:
    index = pd.bdate_range("2018-01-02", periods=days)
    return pd.DataFrame(columns, index=index)


def test_pbo_low_when_one_variant_dominates() -> None:
    rng = np.random.default_rng(3)
    days = 600
    good = rng.normal(0.0009, 0.009, days)
    columns = {f"noise{i}": rng.normal(0.0, 0.01, days) for i in range(6)}
    columns["good"] = good
    result = cscv_pbo(_frame(columns, days), n_blocks=10)
    assert result["pbo"] < 0.2
    assert result["mean_is_sharpe"] > 0.5
    assert result["n_variants"] == 7


def test_pbo_near_half_for_pure_noise() -> None:
    rng = np.random.default_rng(11)
    days = 500
    columns = {f"v{i}": rng.normal(0.0, 0.01, days) for i in range(10)}
    result = cscv_pbo(_frame(columns, days), n_blocks=10)
    assert 0.2 <= result["pbo"] <= 0.8
    assert result["n_combos"] == 252


def test_pbo_rejects_bad_inputs() -> None:
    rng = np.random.default_rng(5)
    one = _frame({"only": rng.normal(0.0, 0.01, 300)}, 300)
    with pytest.raises(ValueError):
        cscv_pbo(one)
    two = _frame({"a": rng.normal(0.0, 0.01, 300), "b": rng.normal(0.0, 0.01, 300)}, 300)
    with pytest.raises(ValueError):
        cscv_pbo(two, n_blocks=5)


def test_pbo_handles_short_history() -> None:
    rng = np.random.default_rng(7)
    short = _frame({"a": rng.normal(0.0, 0.01, 15), "b": rng.normal(0.0, 0.01, 15)}, 15)
    with pytest.raises(ValueError):
        cscv_pbo(short, n_blocks=10)
