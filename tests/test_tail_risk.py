"""尾部风险画像测试（离线）：VaR/CVaR、自举分布、情景压力、压力期相关性。

全部用合成收益序列，不连库、不联网。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.analysis.portfolio import PortfolioReturnMatrix, estimate_portfolio_vol_detail
from app.analysis.tail_risk import (
    bootstrap_terminal_distribution,
    build_tail_risk,
    distribution_stats,
    historical_var_cvar,
    scenario_returns,
    stress_correlation,
)


def _returns(n: int = 300, k: int = 3, *, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2022-01-03", periods=n)
    common = rng.normal(0.0002, 0.012, n)
    data = {}
    for i in range(k):
        data[f"asset{i}"] = common * (0.6 + 0.1 * i) + rng.normal(0, 0.006, n)
    return pd.DataFrame(data, index=idx)


def test_var_cvar_ordering_and_negative_tail():
    """95% VaR 应为负、CVaR 不高于 VaR；样本不足返回 None。"""
    idx = pd.bdate_range("2024-01-01", periods=200)
    rng = np.random.default_rng(1)
    series = pd.Series(rng.normal(0, 0.01, 200), index=idx)
    var, cvar = historical_var_cvar(series, 0.95)
    assert var is not None and cvar is not None
    assert var < 0
    assert cvar <= var

    assert historical_var_cvar(series.head(5), 0.95) == (None, None)


def test_var_99_is_fatter_than_95():
    """99% 分位应比 95% 更靠左（更极端的亏损）。"""
    idx = pd.bdate_range("2024-01-01", periods=500)
    rng = np.random.default_rng(2)
    series = pd.Series(rng.standard_t(df=4, size=500) * 0.01, index=idx)
    var95, _ = historical_var_cvar(series, 0.95)
    var99, _ = historical_var_cvar(series, 0.99)
    assert var99 < var95


def test_distribution_stats_flags_fat_tail():
    """t 分布样本应给出正的超额峰度（肥尾）。"""
    rng = np.random.default_rng(3)
    series = pd.Series(rng.standard_t(df=4, size=800) * 0.01)
    stats = distribution_stats(series)
    assert stats["excess_kurtosis"] is not None
    assert stats["excess_kurtosis"] > 0


def test_bootstrap_is_deterministic_and_ordered():
    """同一份数据 + 固定种子 → 同一分布；分位数必须单调。"""
    idx = pd.bdate_range("2024-01-01", periods=300)
    rng = np.random.default_rng(4)
    series = pd.Series(rng.normal(0, 0.01, 300), index=idx)
    first = bootstrap_terminal_distribution(series, paths=2000, horizon=60)
    second = bootstrap_terminal_distribution(series, paths=2000, horizon=60)
    assert first is not None and second is not None
    assert first["percentiles"] == second["percentiles"]
    p = first["percentiles"]
    assert p["p1"] <= p["p5"] <= p["p25"] <= p["p50"] <= p["p75"] <= p["p95"] <= p["p99"]
    assert 0.0 <= first["prob_loss_gt_15pct"] <= 1.0


def test_bootstrap_needs_enough_samples():
    """不足 60 天不做蒙特卡洛。"""
    series = pd.Series(np.zeros(30))
    assert bootstrap_terminal_distribution(series) is None


def test_scenario_returns_marks_uncovered_window_unavailable():
    """2015 窗口不被 2022 起的行情覆盖 → 明确不可用，不用短窗口冒充。"""
    returns = _returns(n=260, k=2)
    weights = {"asset0": 0.5, "asset1": 0.5}
    results = {row["name"]: row for row in scenario_returns(returns, weights)}
    assert results["2015 股灾"]["available"] is False
    assert "不覆盖" in results["2015 股灾"]["reason"]
    # 2022 全年在样本内（起点 2022-01-03，容忍 45 天）→ 应可用
    assert results["2022 熊市"]["available"] is True
    assert results["2022 熊市"]["return"] is not None


def test_scenario_returns_flags_thin_coverage():
    """窗口内有效标的覆盖不足 80% → 不可用。"""
    returns = _returns(n=260, k=2)
    weights = {"asset0": 0.2, "asset1": 0.8}
    returns = returns.copy()
    returns["asset1"] = np.nan  # 权重 0.8 的大头标的缺失，仅剩 20% 覆盖
    results = {row["name"]: row for row in scenario_returns(returns, weights)}
    assert results["2022 熊市"]["available"] is False
    assert "覆盖" in results["2022 熊市"]["reason"]


def test_stress_correlation_reports_delta():
    """压力期相关性应可计算，并给出正常期、压力期与差值。"""
    returns = _returns(n=400, k=3)
    weights = {"asset0": 1 / 3, "asset1": 1 / 3, "asset2": 1 / 3}
    result = stress_correlation(returns, weights)
    assert result is not None
    assert -1.0 <= result["normal_avg"] <= 1.0
    assert -1.0 <= result["stress_avg"] <= 1.0
    assert abs(result["delta"] - (result["stress_avg"] - result["normal_avg"])) < 1e-12
    assert result["stress_days"] >= 20


def test_stress_correlation_needs_two_assets():
    """单标的没有「相关性」可言。"""
    returns = _returns(n=300, k=1)
    assert stress_correlation(returns, {"asset0": 1.0}) is None


def test_build_tail_risk_payload_shape():
    """完整画像包含 VaR/CVaR、蒙特卡洛、情景、压力相关性与口径说明。"""
    returns = _returns(n=400, k=3)
    matrix = PortfolioReturnMatrix(
        returns=returns,
        weights={"asset0": 0.4, "asset1": 0.3, "asset2": 0.3},
        coverage=0.95,
        observations=len(returns),
    )
    payload = build_tail_risk(matrix)
    assert payload is not None
    assert payload["observations"] > 200
    assert payload["var_95_daily"] < 0
    assert payload["cvar_95_daily"] <= payload["var_95_daily"]
    assert payload["monte_carlo"]["method"] == "bootstrap_iid"
    assert isinstance(payload["stress"], list) and len(payload["stress"]) >= 5
    assert payload["stress_correlation"] is not None
    assert any("历史模拟" in note for note in payload["notes"])


def test_build_tail_risk_handles_empty():
    """空矩阵返回 None，不抛异常。"""
    empty = PortfolioReturnMatrix(returns=pd.DataFrame(), weights={}, coverage=0.0, observations=0)
    assert build_tail_risk(empty) is None
    assert build_tail_risk(None) is None


# ---------------------------------------------------------------------------
# 组合波动：收缩协方差路径
# ---------------------------------------------------------------------------


def test_portfolio_vol_uses_covariance_when_data_sufficient(monkeypatch, settings):
    """两只高相关标的、300 天对齐样本 → 走 covariance_shrinkage，且低于单只加权和。"""
    import app.analysis.portfolio as portfolio

    returns = _returns(n=300, k=2, seed=11)
    prices = (1.0 + returns).cumprod() * 100.0

    def fake_load(s, code, **kwargs):
        idx = prices.index
        return pd.DataFrame({"trade_date": idx, "close": prices[code].to_numpy()})

    monkeypatch.setattr(portfolio, "load_price_frame", fake_load)
    from types import SimpleNamespace

    views = [
        SimpleNamespace(code="asset0", market_value=5000.0, asset_type="etf"),
        SimpleNamespace(code="asset1", market_value=5000.0, asset_type="etf"),
    ]
    detail = estimate_portfolio_vol_detail(settings, views, total=10000.0)
    assert detail.method == "covariance_shrinkage"
    assert detail.estimated is True
    assert detail.observations >= 200
    assert detail.annualized is not None and detail.annualized > 0
    # 组合波动应低于两只标的波动的简单加权和（分散化）
    single = returns.std() * np.sqrt(244)
    assert detail.annualized < float((single * 0.5).sum())


def test_portfolio_vol_falls_back_when_coverage_thin(monkeypatch, settings):
    """价格覆盖不足 80% 时退回近似路径并标注方法，绝不冒充协方差。"""
    import app.analysis.portfolio as portfolio

    monkeypatch.setattr(portfolio, "_portfolio_return_matrix", lambda *a, **k: None)
    monkeypatch.setattr(portfolio, "_asset_daily_vol", lambda *a, **k: 0.02)
    from types import SimpleNamespace

    views = [
        SimpleNamespace(code="asset0", market_value=6000.0, asset_type="etf"),
        SimpleNamespace(code="asset1", market_value=4000.0, asset_type="etf"),
    ]
    detail = estimate_portfolio_vol_detail(settings, views, total=10000.0)
    assert detail.method == "sum_weighted_vol"
    assert detail.estimated is True
    assert any("保守近似" in note for note in detail.notes)
