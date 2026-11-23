"""M-1：夏普口径统一回归测试。

背景（审计报告 M-1）
------------------
夏普曾经有三套实现：`fund.py` 用**算术**日收益均值年化（正确），
`sim/metrics.py` 与回测主口径用**几何 CAGR** 当分子——与分母（算术
日收益标准差的年化）口径不匹配，系统性低估夏普甚至反号（实测四只
基金反号，而筛选器有「夏普<0 扣 8 分」的硬阈值，反号会把候选排序弄反）。

本测试锁定修复后的口径：
1. `sim/metrics.py` 与 `prices.py::compute_metrics`（全库唯一权威实现）
   对同一条权益曲线算出**同一个**夏普；
2. 在波动足够大的上行曲线上，算术口径显著高于旧的几何分子口径，
   且符号不可能因为口径分裂而翻转。
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from app.analysis.prices import RISK_FREE_RATE, TRADING_DAYS_PER_YEAR, compute_metrics
from app.sim.metrics import compute_metrics as sim_compute_metrics

#: 固定随机种子，保证测试可复现
RNG = np.random.default_rng(20261023)


def _volatile_upward_curve(n_days: int = 400, drift: float = 0.0006, vol: float = 0.018) -> pd.Series:
    """构造一条「上行但波动大」的权益曲线。

    波动 drag 让几何年化明显低于算术均值年化——这正是旧口径
    （几何分子）会低估夏普的场景。
    """
    rets = RNG.normal(loc=drift, scale=vol, size=n_days)
    equity = 100000.0 * np.cumprod(1.0 + rets)
    index = pd.bdate_range("2024-01-02", periods=n_days)
    return pd.Series(equity, index=index)


def _old_geometric_sharpe(equity: pd.Series, initial_cash: float) -> float:
    """复现修复前的错误口径：几何 CAGR 分子 / 年化波动。"""
    values = equity.astype(float)
    days = len(values)
    years = days / TRADING_DAYS_PER_YEAR
    annual_return = (values.iloc[-1] / initial_cash) ** (1.0 / years) - 1.0
    volatility = float(values.pct_change().dropna().std(ddof=1) * math.sqrt(TRADING_DAYS_PER_YEAR))
    return (annual_return - RISK_FREE_RATE) / volatility


class TestSharpeUnification:
    """M-1：模拟仓/回测主口径与基金口径必须一致（算术口径）。"""

    def test_sim_metrics_matches_canonical_implementation(self) -> None:
        """同一条曲线，sim/metrics 与 prices.compute_metrics 夏普必须一致。"""
        equity = _volatile_upward_curve()
        initial_cash = 100000.0

        curve = pd.DataFrame({"trade_date": equity.index, "equity": equity.values})
        sim_metrics = sim_compute_metrics(
            account_id="test", strategy="test", equity_curve=curve, initial_cash=initial_cash
        )
        canonical = compute_metrics(equity, initial_cash=initial_cash)

        assert sim_metrics.sharpe is not None
        assert abs(sim_metrics.sharpe - canonical["sharpe"]) < 1e-3, (
            f"sim/metrics 夏普 {sim_metrics.sharpe} 与权威实现 {canonical['sharpe']} 不一致"
        )

    def test_arithmetic_numerator_not_geometric(self) -> None:
        """修复后不得再退回几何分子口径（上行波动曲线上两者差异显著）。"""
        equity = _volatile_upward_curve()
        initial_cash = 100000.0

        curve = pd.DataFrame({"trade_date": equity.index, "equity": equity.values})
        sim_metrics = sim_compute_metrics(
            account_id="test", strategy="test", equity_curve=curve, initial_cash=initial_cash
        )
        old = _old_geometric_sharpe(equity, initial_cash)

        # 波动 drag 存在时算术口径严格高于旧几何口径；且差距不是舍入级
        assert sim_metrics.sharpe > old + 1e-3, (
            f"夏普 {sim_metrics.sharpe} 未明显高于旧几何口径 {old}，口径可能回退了"
        )

    def test_sign_flip_scenario(self) -> None:
        """旧口径会把正漂移曲线的夏普压到 0 以下（反号），修复后不得反号。

        构造：严格交替的 +3.24% / -3.16% 日收益。
        算术日均 ≈ +0.041%/日（年化 ≈ +10%），但日波动 ≈ 3.2%（年化 ≈ 50%）
        ——波动 drag 把几何 CAGR 吃到约 -2.7%/年，低于无风险利率 2%。
        这正是「实测四只基金夏普反号」的机制：几何分子 < Rf 而算术分子 > Rf。
        """
        n_days = 300
        rets = np.tile([0.0324, -0.0316], n_days // 2)
        equity = 100000.0 * np.cumprod(1.0 + rets)
        index = pd.bdate_range("2024-01-02", periods=n_days)
        series = pd.Series(equity, index=index)
        initial_cash = 100000.0

        curve = pd.DataFrame({"trade_date": series.index, "equity": series.values})
        sim_metrics = sim_compute_metrics(
            account_id="test", strategy="test", equity_curve=curve, initial_cash=initial_cash
        )
        old = _old_geometric_sharpe(series, initial_cash)

        assert sim_metrics.sharpe is not None
        assert sim_metrics.sharpe > 0, f"正漂移曲线夏普不应为负（实得 {sim_metrics.sharpe}）"
        assert old < 0, f"旧几何口径在本场景应反号（实得 {old}，场景失去区分度）"

    def test_short_sample_still_none(self) -> None:
        """样本不足的护栏不变：不足 60 个交易日仍不给夏普。"""
        equity = _volatile_upward_curve(n_days=30)
        curve = pd.DataFrame({"trade_date": equity.index, "equity": equity.values})
        sim_metrics = sim_compute_metrics(
            account_id="test", strategy="test", equity_curve=curve, initial_cash=100000.0
        )
        assert sim_metrics.sharpe is None
        assert sim_metrics.annual_return is None

    def test_canonical_annual_return_gated_by_min_days(self) -> None:
        """P6：prices.compute_metrics 年化与夏普同口径——<60 交易日给 None。

        短序列复利外推会把几天波动放大成「年化 ±几百%」的假象。
        早先 annual_return 声明成非空 float，短序列回测要么崩、要么用假年化误导。
        """
        from app.analysis.prices import MIN_DAYS_FOR_ANNUALIZED

        short = compute_metrics(_volatile_upward_curve(n_days=30), initial_cash=100000.0)
        assert short["annual_return"] is None, "不足 60 天不应给年化"

        boundary = compute_metrics(
            _volatile_upward_curve(n_days=MIN_DAYS_FOR_ANNUALIZED), initial_cash=100000.0
        )
        assert boundary["annual_return"] is not None, "满 60 天应给年化"

        single = compute_metrics(pd.Series([100000.0]), initial_cash=100000.0)
        assert single["annual_return"] is None, "单点曲线无法年化"
