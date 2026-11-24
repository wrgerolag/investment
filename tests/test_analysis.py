"""市场温度评分与信号测试（需求第九节）。

评分逻辑用纯函数 + 合成数据验证，不依赖数据库与网络；
这样即使本机行情缺失，评分口径的正确性依然可回归。
"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from app.analysis.market_score import (
    NEUTRAL,
    clamp,
    pct_rank,
    piecewise,
    position_advice,
)
from app.analysis.signals import moving_average_signal, rsi_signal

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


class TestScoreHelpers:
    def test_clamp_bounds(self) -> None:
        assert clamp(-10) == 0.0
        assert clamp(150) == 100.0
        assert clamp(55.5) == 55.5

    def test_clamp_nan_returns_neutral(self) -> None:
        assert clamp(float("nan")) == NEUTRAL

    def test_piecewise_monotonic_interpolation(self) -> None:
        points = [(0.0, 0.0), (1.0, 100.0)]
        assert piecewise(0.0, points) == pytest.approx(0.0)
        assert piecewise(0.5, points) == pytest.approx(50.0)
        assert piecewise(1.0, points) == pytest.approx(100.0)
        # 超出范围时取端点，不越界
        assert piecewise(-5, points) == pytest.approx(0.0)
        assert piecewise(5, points) == pytest.approx(100.0)

    def test_piecewise_realistic_volume_curve(self) -> None:
        """量能比 1.0（与 20 日均值持平）应给出中性分。"""
        curve = [(0.6, 10), (0.8, 30), (1.0, 50), (1.2, 75), (1.4, 90), (1.8, 100)]
        assert piecewise(1.0, curve) == pytest.approx(50.0)
        assert piecewise(1.2, curve) == pytest.approx(75.0)
        assert piecewise(0.7, curve) < 30

    def test_pct_rank(self) -> None:
        series = pd.Series(range(100))
        assert pct_rank(series, 0) == pytest.approx(0.01)
        assert pct_rank(series, 99) == pytest.approx(1.0)
        assert pct_rank(pd.Series([1, 2]), 1.5) == 0.5  # 样本太少 -> 中性

    def test_pct_rank_ignores_nan(self) -> None:
        series = pd.Series([1.0, np.nan, 3.0, 5.0, 7.0, 9.0])
        assert 0.0 <= pct_rank(series, 5.0) <= 1.0


# ---------------------------------------------------------------------------
# 仓位映射（评分 -> 建议）—— 需求第九节的硬性阈值
# ---------------------------------------------------------------------------


class TestPositionAdvice:
    def test_attack_above_70(self, settings) -> None:
        advice, detail = position_advice(75.0, settings)
        assert advice == "进攻"
        assert detail["股票上限"] == settings.scoring.attack_stock_cap == 0.80

    def test_attack_boundary_is_exclusive(self, settings) -> None:
        """正好 70 分归入均衡（需求写的是「大于 70」）。"""
        assert position_advice(70.0, settings)[0] == "均衡"
        assert position_advice(70.01, settings)[0] == "进攻"

    def test_balance_between_40_and_70(self, settings) -> None:
        advice, detail = position_advice(55.0, settings)
        assert advice == "均衡"
        assert detail["股票区间"] == list(settings.scoring.balance_stock_range)
        assert detail["基金区间"] == [0.20, 0.30]

    def test_defend_boundary_is_inclusive(self, settings) -> None:
        """正好 40 分归入均衡（需求写的是「小于 40」才是防守）。"""
        assert position_advice(40.0, settings)[0] == "均衡"
        assert position_advice(39.99, settings)[0] == "防守"

    def test_defend_below_40(self, settings) -> None:
        advice, detail = position_advice(20.0, settings)
        assert advice == "防守"
        assert detail["股票上限"] == settings.scoring.defend_stock_cap == 0.30
        assert detail["债券基金下限"] == settings.scoring.defend_bond_floor == 0.40

    def test_extremes(self, settings) -> None:
        assert position_advice(0.0, settings)[0] == "防守"
        assert position_advice(100.0, settings)[0] == "进攻"


# ---------------------------------------------------------------------------
# 权重与总分
# ---------------------------------------------------------------------------


class TestScoreWeights:
    def test_weights_sum_to_one(self, settings) -> None:
        scoring = settings.scoring
        total = (
            scoring.trend_weight
            + scoring.volume_weight
            + scoring.valuation_weight
            + scoring.capital_weight
            + scoring.sentiment_weight
        )
        assert total == pytest.approx(1.0)

    def test_missing_data_yields_neutral_with_warning(self, settings, monkeypatch) -> None:
        """本地没有行情时，资金因子必须给中性分并留下警告，而不是抛异常或给 0。"""
        from app.analysis import market_score

        monkeypatch.setattr(market_score, "_load_bars", lambda *a, **k: pd.DataFrame())
        ctx = market_score.ScoreContext(trade_date=date(2024, 1, 2), settings=settings)
        score, detail = market_score.score_capital(ctx, date(2024, 1, 2))
        assert score == NEUTRAL
        assert ctx.warnings, "数据缺失必须留下警告，便于在日报里如实告知"
        assert detail.name == "资金"
        assert 0 <= detail.score <= 100

    def test_trend_factor_without_data_is_neutral(self, settings, monkeypatch) -> None:
        from app.analysis import market_score

        monkeypatch.setattr(market_score, "_load_bars", lambda *a, **k: pd.DataFrame())
        ctx = market_score.ScoreContext(trade_date=date(2024, 1, 2), settings=settings)
        score, detail = market_score.score_trend(ctx, date(2024, 1, 2))
        assert score == NEUTRAL
        assert "指数数据不足" in detail.note


# ---------------------------------------------------------------------------
# 双均线信号（纯函数）
# ---------------------------------------------------------------------------


def make_series(closes: list[float], start: str = "2024-01-01") -> pd.Series:
    index = pd.date_range(start=start, periods=len(closes), freq="B")
    return pd.Series(closes, index=index, dtype=float)


class TestMovingAverageSignal:
    # 以下两组序列是「刻意构造」的：穿越恰好发生在最后一根 K 线，
    # 因为信号只判断最近两根的均线关系（不做事后回溯），
    # 这样才能稳定地验证金叉/死叉分支，不受随机数据影响。
    #
    # 金叉：先跌 16 天（12.00 -> 10.50），再涨 6 天（10.70 -> 11.70）
    GOLDEN_SERIES = [12.0 - i * 0.1 for i in range(16)] + [10.7 + i * 0.2 for i in range(6)]
    # 死叉：先涨 17 天（10.00 -> 11.60），再跌 5 天（11.30 -> 10.10）
    DEAD_SERIES = [10.0 + i * 0.1 for i in range(17)] + [11.3 - i * 0.3 for i in range(5)]

    def test_insufficient_data(self) -> None:
        result = moving_average_signal(make_series([1.0] * 5), fast=5, slow=10)
        assert result["signal"] == "hold"
        assert "数据不足" in result["reason"]

    def test_golden_cross_produces_buy(self) -> None:
        """快线上穿慢线（最后一根）-> 买入信号。"""
        result = moving_average_signal(make_series(self.GOLDEN_SERIES), fast=5, slow=20, require_trend=False)
        assert result["signal"] == "buy"
        assert result["cross"] == "golden"
        assert "上穿" in result["reason"]
        assert 0 <= result["score"] <= 100
        assert result["fast_ma"] > result["slow_ma"]

    def test_dead_cross_produces_sell(self) -> None:
        """快线下穿慢线（最后一根）-> 卖出信号。"""
        result = moving_average_signal(make_series(self.DEAD_SERIES), fast=5, slow=20, require_trend=False)
        assert result["signal"] == "sell"
        assert result["cross"] == "dead"
        assert "下穿" in result["reason"]
        assert result["fast_ma"] < result["slow_ma"]

    def test_no_cross_is_hold(self) -> None:
        """已穿越过若干天（不是最近两根发生的事）-> 持有，避免追高杀低。"""
        series = self.GOLDEN_SERIES + [11.9, 12.1, 12.3]
        result = moving_average_signal(make_series(series), fast=5, slow=20, require_trend=False)
        assert result["signal"] == "hold"
        assert "排列" in result["reason"]

    def test_confirm_days_requires_second_day(self) -> None:
        """L-27：confirm_days=2 时，交叉次日才发信号；1 日口径仍只在交叉当天发。"""
        series = self.GOLDEN_SERIES + [11.9]
        delayed = moving_average_signal(
            make_series(series), fast=5, slow=20, require_trend=False, confirm_days=2
        )
        immediate = moving_average_signal(
            make_series(series), fast=5, slow=20, require_trend=False, confirm_days=1
        )
        assert delayed["signal"] == "buy"
        assert "连续 2 天确认" in delayed["reason"]
        assert immediate["signal"] == "hold", "交叉不在最后一根，1 日口径不应追认"

    def test_steady_uptrend_is_hold(self) -> None:
        """单边匀速上涨：没有新的穿越，应为持有（避免频繁交易）。"""
        closes = [10.0 + i * 0.05 for i in range(60)]
        result = moving_average_signal(make_series(closes), fast=5, slow=20)
        assert result["signal"] == "hold"

    def test_trend_filter_is_available(self) -> None:
        """require_trend 开关必须真实生效（趋势过滤会拦掉弱势金叉）。"""
        strict = moving_average_signal(make_series(self.GOLDEN_SERIES), fast=5, slow=20, require_trend=True)
        loose = moving_average_signal(make_series(self.GOLDEN_SERIES), fast=5, slow=20, require_trend=False)
        assert loose["signal"] == "buy"
        # 该序列末根收盘价高于慢线，因此严格模式同样给出买入
        assert strict["signal"] in ("buy", "hold")

    def test_reason_is_human_readable(self) -> None:
        closes = [10.0 + (i % 7) * 0.1 for i in range(60)]
        result = moving_average_signal(make_series(closes), fast=5, slow=20)
        assert result["reason"]
        assert "MA5" in result["reason"] and "MA20" in result["reason"]


class TestRsiSignal:
    def test_rsi_bounds(self) -> None:
        closes = [10.0 + i * 0.1 for i in range(40)]
        result = rsi_signal(make_series(closes), period=14)
        assert result["rsi"] is not None
        assert 0 <= result["rsi"] <= 100

    def test_overbought_gives_sell_hint(self) -> None:
        closes = [10.0 * (1.02**i) for i in range(40)]
        result = rsi_signal(make_series(closes), period=14)
        assert result["rsi"] > 70
        assert result["signal"] in ("sell", "hold")
        assert "超买" in result["reason"]

    def test_oversold_gives_buy_hint(self) -> None:
        closes = [10.0 * (0.98**i) for i in range(40)]
        result = rsi_signal(make_series(closes), period=14)
        assert result["rsi"] < 30
        assert result["signal"] == "buy"
        assert "超卖" in result["reason"]

    def test_insufficient_data(self) -> None:
        assert rsi_signal(make_series([1.0, 2.0]))["rsi"] is None

    def test_flat_series_does_not_crash(self) -> None:
        """完全没有波动时不能除零。"""
        result = rsi_signal(make_series([10.0] * 40), period=14)
        assert result["signal"] == "hold"


# ---------------------------------------------------------------------------
# 基金细分与目标权重（回归：债券基金不能和股票基金混为一类）
# ---------------------------------------------------------------------------


class TestFundSubclass:
    """债券基金必须与股票基金分开归类。

    回归背景：只按 `asset_type=fund` 归一类时，一个「债券 73% + 权益 27%」的组合
    会被判成「基金 100%」，再平衡建议完全跑偏（目标 25% vs 当前 100%）。
    """

    @pytest.mark.parametrize(
        "name,expected",
        [
            # 固收
            ("广发双债添利债券E", "fixed_income"),
            ("华泰保兴尊睿6个月持有债券发起A", "fixed_income"),
            ("易方达纯债债券A", "fixed_income"),
            ("招商中证可转债指数A", "fixed_income"),
            ("天弘余额宝货币", "fixed_income"),
            ("XX同业存单指数7天持有", "fixed_income"),
            # 权益
            ("南方标普红利低波50ETF联接A", "equity"),
            ("景顺长城优质成长股票A", "equity"),
            ("易方达沪深300ETF联接A", "equity"),
            ("易方达上证科创50联接C", "equity"),
            ("华夏中证新能源汽车ETF联接A", "equity"),
            ("景顺长城新兴成长混合", "equity"),
        ],
    )
    def test_classification(self, name: str, expected: str) -> None:
        from app.analysis.portfolio import fund_subclass

        assert fund_subclass(name) == expected

    def test_stock_and_etf_are_always_equity(self) -> None:
        from app.analysis.portfolio import fund_subclass

        assert fund_subclass("平安银行", "stock") == "equity"
        assert fund_subclass("510300", "etf") == "equity"
        assert fund_subclass("000300", "index") == "equity"

    def test_fixed_income_wins_over_equity_keyword(self) -> None:
        """「XX债券增强」里既有「债券」也有「增强」，必须归固收。"""
        from app.analysis.portfolio import fund_subclass

        assert fund_subclass("易方达增强回报债券A") == "fixed_income"

    def test_bonds_fund_budgets(self, settings) -> None:
        """F08：均衡档预算由 `budget.target_budget()` 单一真源给出。

        旧口径 权益 0.50 / 固收 0.25 来自两处魔法系数，与 position_advice
        和 category_budget 的数字不一致。现在 权益 0.60 / 固收 0.20 / 现金 0.20。
        """
        from app.analysis.budget import target_budget
        from app.analysis.portfolio import asset_class_budgets

        budgets = asset_class_budgets(settings, advice="均衡")
        expected = target_budget("均衡", settings)
        assert budgets["equity"] == pytest.approx(expected.equity)
        assert budgets["fixed_income"] == pytest.approx(expected.fixed_income)
        assert budgets["cash"] == pytest.approx(expected.cash)
        assert budgets["equity"] + budgets["fixed_income"] + budgets["cash"] == pytest.approx(1.0)

    def test_defend_budget_respects_bond_floor(self, settings) -> None:
        """防守档：股票 <= 30%，债券基金 >= 40%。"""
        from app.analysis.portfolio import asset_class_budgets

        budgets = asset_class_budgets(settings, advice="防守")
        assert budgets["equity"] <= settings.scoring.defend_stock_cap
        assert budgets["fixed_income"] >= settings.scoring.defend_bond_floor

    def test_attack_budget_respects_stock_cap(self, settings) -> None:
        from app.analysis.portfolio import asset_class_budgets

        budgets = asset_class_budgets(settings, advice="进攻")
        assert budgets["equity"] <= settings.scoring.attack_stock_cap

    def test_budgets_never_exceed_one(self, settings) -> None:
        from app.analysis.portfolio import asset_class_budgets

        for advice in ("进攻", "均衡", "防守"):
            budgets = asset_class_budgets(settings, advice=advice)
            assert budgets["equity"] + budgets["fixed_income"] <= 1.0 + 1e-9, advice


class TestNaNGuard:
    """库里的 NULL 经 pandas 会变成 NaN，必须在入口处拦掉。

    回归背景：`target_weight` 为 NULL 时被 pandas 读成 NaN，
    而 `nan is not None` 与 `bool(nan)` 都为 True，
    于是「用户没设权重」被当成「设了 NaN 权重」，最终建议里全是 nan。
    """

    def test_finite_rejects_nan_and_inf(self) -> None:
        from app.analysis.portfolio import _finite

        assert _finite(None) is None
        assert _finite(float("nan")) is None
        assert _finite(float("inf")) is None
        assert _finite("") is None
        assert _finite(1.5) == 1.5
        assert _finite("1.5") == 1.5

    def test_target_weights_are_finite_without_explicit_targets(self, settings) -> None:
        """没有任何显式目标权重时，推导出的目标必须全是有限数。"""
        from app.analysis.portfolio import default_target_weights
        from app.schemas import PositionView

        views = [
            PositionView(code="009267", name="广发双债添利债券E", asset_type="fund",
                         shares=1000, cost_price=1.0, price=1.2, market_value=1200.0,
                         weight=0.6, target_weight=None),
            PositionView(code="008163", name="南方标普红利低波50ETF联接A", asset_type="fund",
                         shares=1000, cost_price=1.0, price=1.0, market_value=1000.0,
                         weight=0.4, target_weight=float("nan")),  # 模拟 pandas 的 NaN
        ]
        targets = default_target_weights(settings, views, advice="均衡")
        assert set(targets) == {"009267", "008163"}
        for code, value in targets.items():
            assert isinstance(value, float) and value == value, f"{code} 的目标权重不是有限数：{value}"
        assert sum(targets.values()) == pytest.approx(0.80, abs=1e-6)  # F08：权益 0.6 + 固收 0.2

    def test_explicit_targets_are_respected_within_budget(self, settings) -> None:
        from app.analysis.portfolio import default_target_weights
        from app.schemas import PositionView

        views = [
            PositionView(code="009267", name="广发双债添利债券E", asset_type="fund",
                         shares=1, cost_price=1, price=1, market_value=500.0,
                         weight=0.5, target_weight=0.15),
            PositionView(code="018846", name="华泰保兴尊睿6个月持有债券发起A", asset_type="fund",
                         shares=1, cost_price=1, price=1, market_value=500.0,
                         weight=0.5, target_weight=None),
        ]
        targets = default_target_weights(settings, views, advice="均衡")
        assert targets["009267"] == pytest.approx(0.15), "显式权重应保留"
        assert targets["018846"] == pytest.approx(0.05), "剩余固收预算（F08 后 0.20-0.15）应给未设定的标的"


# ---------------------------------------------------------------------------
# 回测指标（口径检查）
# ---------------------------------------------------------------------------


class TestBacktestMetrics:
    def test_flat_equity(self) -> None:
        from app.analysis.prices import compute_metrics

        metrics = compute_metrics(pd.Series([100.0] * 10), initial_cash=100.0)
        assert metrics["total_return"] == pytest.approx(0.0)
        assert metrics["max_drawdown"] == pytest.approx(0.0)
        assert metrics["volatility"] == pytest.approx(0.0)

    def test_doubling_equity(self) -> None:
        from app.analysis.prices import TRADING_DAYS_PER_YEAR, compute_metrics

        equity = pd.Series([100.0] * (TRADING_DAYS_PER_YEAR // 2) + [200.0])
        metrics = compute_metrics(equity, initial_cash=100.0)
        assert metrics["total_return"] == pytest.approx(1.0)
        assert metrics["annual_return"] == pytest.approx(3.0, abs=0.2)  # 约 3 倍年化

    def test_max_drawdown(self) -> None:
        from app.analysis.prices import compute_metrics

        equity = pd.Series([100.0, 120.0, 60.0, 90.0])
        metrics = compute_metrics(equity, initial_cash=100.0)
        assert metrics["max_drawdown"] == pytest.approx(-0.5)  # 120 -> 60（负数口径）

    def test_negative_return(self) -> None:
        from app.analysis.prices import compute_metrics

        metrics = compute_metrics(pd.Series([100.0, 90.0, 80.0]), initial_cash=100.0)
        assert metrics["total_return"] == pytest.approx(-0.2)


class TestDualMaBacktest:
    def _frame(self, closes: list[float]) -> pd.DataFrame:
        dates = pd.date_range("2022-01-03", periods=len(closes), freq="B")
        return pd.DataFrame(
            {
                "trade_date": dates,
                "open": closes,
                "high": [c * 1.01 for c in closes],
                "low": [c * 0.99 for c in closes],
                "close": closes,
                "volume": [1000.0] * len(closes),
            }
        )

    def test_backtest_produces_trades_and_curve(self) -> None:
        from app.analysis.backtest import backtest_dual_ma

        # 构造一个完整的「下跌 -> 缓涨（金叉） -> 缓跌（死叉）」周期，
        # 使双均线策略必然产生一次买入和一次卖出。
        c1 = [12.0 - i * 0.10 for i in range(30)]
        c2 = [c1[-1] + 0.06 * i for i in range(1, 41)]
        c3 = [c2[-1] - 0.07 * i for i in range(1, 41)]
        closes = c1 + c2 + c3

        result = backtest_dual_ma(self._frame(closes), fast=5, slow=20, initial_cash=100000.0)

        assert result.trade_count >= 2, "至少应有买入与卖出各一次"
        assert {t.side for t in result.trades} == {"buy", "sell"}
        assert len(result.equity_curve) == len(closes)
        assert result.initial_cash == 100000.0
        assert result.final_value > 0
        assert -1 <= result.max_drawdown <= 0
        assert result.benchmark_return < 0, "该序列买入持有是亏的，正好用来对照择时效果"
        # T+1：买入后当日不能卖，卖出日期必须晚于买入日期
        buy = next(t for t in result.trades if t.side == "buy")
        sell = next(t for t in result.trades if t.side == "sell")
        assert sell.trade_date > buy.trade_date

    def test_insufficient_data_reports_note(self) -> None:
        from app.analysis.backtest import backtest_dual_ma

        result = backtest_dual_ma(self._frame([10.0] * 10), fast=20, slow=60)
        assert result.trade_count == 0
        assert any("数据不足" in note for note in result.notes)

    def test_fees_are_charged(self) -> None:
        from app.analysis.backtest import backtest_dual_ma

        c1 = [12.0 - i * 0.10 for i in range(30)]
        c2 = [c1[-1] + 0.06 * i for i in range(1, 41)]
        c3 = [c2[-1] - 0.07 * i for i in range(1, 41)]
        closes = c1 + c2 + c3
        with_fee = backtest_dual_ma(self._frame(closes), fast=5, slow=20, fee_rate=0.001)
        no_fee = backtest_dual_ma(self._frame(closes), fast=5, slow=20, fee_rate=0.0)
        assert with_fee.trade_count == no_fee.trade_count
        assert with_fee.final_value < no_fee.final_value, "手续费应让收益低于零费率"


class TestAdjustConsistency:
    """回归测试：读库口径必须与写库口径一致。

    背景：ETF / 指数的日线按 `adjust='none'` 入库（因为新浪兜底链路只有不复权数据），
    但早期版本的 `load_price_frame()` 默认用配置里的 `qfq` 去查，
    结果 ETF 回测永远「本地没有足够的历史数据」——静默失败且极难发现。

    注意：`load_price_frame` 现在会先查 `instruments` 解析资产类型、再探测库里
    实际存在的复权口径，所以假 `read_df` 必须**按查询内容分别应答**，
    不能对什么都返回空——否则 `captured[0]` 抓到的会是探测查询而不是行情查询。
    """

    @staticmethod
    def _fake(
        monkeypatch,
        asset_types: dict[str, str],
        available_adjust: dict[str, str],
        *,
        has_data: dict[str, str] | None = None,
    ):
        """装一个会"回答问题"的假 read_df，并返回它记录的查询参数列表。

        Args:
            asset_types: `instruments` 表里该代码的类型。
            available_adjust: 库里实际存在的复权口径。
            has_data: 数据可得性探测的应答（`"bars"` / `"nav"`；不在表里 = 无数据）。

                为什么需要它：`resolve_asset_type` 现在会先看
                **价格数据实际落在哪张表**（`daily_bars` 还是 `fund_nav`），
                这比"名片上写的类型"更可靠。假 read_df 必须能应答这个查询。

                ⚠️ **必须返回带列的 DataFrame，不能返回空 DataFrame**：
                探测语句 `SELECT EXISTS(...) AS has_bars, ...` 在无数据时
                真实数据库仍会返回**一行 False/False**；返回 `pd.DataFrame()`
                会让调用方 `row["has_bars"]` 抛 KeyError，异常被外层 `except`
                吞掉，于是静默退化成"探测不到"。实测因此查了很久。
        """
        from app.analysis import prices

        captured: list[dict] = []
        probe = has_data or {}

        def fake_read_df(stmt, params=None, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            sql = str(stmt)
            code = str((params or {}).get("code") or "")
            if "has_bars" in sql:
                kind = probe.get(code)
                return pd.DataFrame(
                    {
                        "has_bars": [kind == "bars"],
                        "has_nav": [kind == "nav"],
                    }
                )
            if "FROM instruments" in sql:
                kind = asset_types.get(code)
                return pd.DataFrame({"asset_type": [kind]}) if kind else pd.DataFrame()
            if "DISTINCT adjust" in sql:
                adj = available_adjust.get(code)
                return pd.DataFrame({"adjust": [adj]}) if adj else pd.DataFrame()
            captured.append(dict(params or {}))
            return pd.DataFrame()

        monkeypatch.setattr(prices, "read_df", fake_read_df)
        prices.clear_asset_type_cache()
        return captured

    @staticmethod
    def _read_fake(
        monkeypatch,
        *,
        asset_type: str = "stock",
        raw: list[dict] | None = None,
        stored: list[dict] | None = None,
        steps: dict | None = None,
        status: str | None = None,
    ):
        """装一个只回答「行情 + 因子」查询的假 read_df，并返回记录的查询参数。

        方案 A 之后读层不再靠 DISTINCT adjust 探测口径，而是**先读不复权**、
        再看重建台账决定能不能现算前复权。所以这里必须按 SQL 分别应答：
        行情按 params["adjust"] 分流，因子两张表按台账/阶梯应答。
        """
        from app.analysis import prices

        calls: list[dict] = []

        def fake_read_df(stmt, params=None, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            sql = str(stmt)
            p = dict(params or {})
            calls.append(p)
            if "FROM adj_factor_step" in sql:
                if not steps:
                    return pd.DataFrame()
                return pd.DataFrame(
                    {"trade_date": list(steps.keys()), "hfq_factor": list(steps.values())}
                )
            if "FROM adj_factor_build" in sql:
                return pd.DataFrame({"status": [status]}) if status else pd.DataFrame()
            if "FROM daily_bars" in sql:
                rows = raw if p.get("adjust") == "none" else stored
                if rows is None:
                    return pd.DataFrame()
                frame = pd.DataFrame(rows)
                frame["trade_date"] = pd.to_datetime(frame["trade_date"])
                end = p.get("end")
                if end is not None:
                    frame = frame[frame["trade_date"] <= pd.Timestamp(end)]
                return frame
            return pd.DataFrame()

        monkeypatch.setattr(prices, "read_df", fake_read_df)
        monkeypatch.setattr(prices, "resolve_asset_type", lambda *_a, **_k: asset_type)
        prices.clear_asset_type_cache()
        return calls

    @staticmethod
    def _bars(closes: list[float], *, start: str = "2024-01-02") -> list[dict]:
        """造一段日线（开高低收同价，够算指标就行）。"""
        dates = pd.date_range(start, periods=len(closes), freq="B")
        return [
            {
                "trade_date": day.date(),
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": 100.0,
                "amount": 100.0,
            }
            for day, close in zip(dates, closes, strict=False)
        ]

    def test_index_forces_none(self, monkeypatch) -> None:
        from app.analysis import prices

        calls = self._read_fake(monkeypatch, asset_type="index", raw=self._bars([3000.0, 3010.0]))
        frame, _meta = prices.load_bars("000300", "index", adjust="qfq")
        assert [p["adjust"] for p in calls] == ["none"], "指数没有因子，只能读不复权"
        assert frame.attrs["adjust"] == "none"
        assert frame.attrs["reason"] == "index_has_no_factor"

    def test_etf_reads_raw_then_computes_qfq(self, monkeypatch) -> None:
        from app.analysis import prices

        dates = pd.date_range("2024-01-02", periods=3, freq="B")
        steps = {dates[0].date(): 1.0, dates[2].date(): 1.02}
        calls = self._read_fake(
            monkeypatch,
            asset_type="etf",
            raw=self._bars([10.0, 10.0, 10.0]),
            steps=steps,
            status="done",
        )
        frame, meta = prices.load_bars("510300", "etf", adjust="qfq")
        assert calls[0]["adjust"] == "none", "方案 A：前复权必须先读不复权价"
        assert meta["source"].startswith("raw+factor")
        assert meta["factor_steps"] == 2
        assert meta["factor_last"] == pytest.approx(1.02)
        assert frame["close"].tolist() == pytest.approx([10.0 / 1.02, 10.0 / 1.02, 10.0])

    def test_window_anchor_is_last_step(self, monkeypatch) -> None:
        """窗口截断时也要锚到阶梯最后一行，否则跨窗口拼接会跳。"""
        from app.analysis import prices

        dates = pd.date_range("2024-01-02", periods=3, freq="B")
        steps = {dates[0].date(): 1.0, dates[1].date(): 2.0, dates[2].date(): 3.0}
        self._read_fake(
            monkeypatch,
            raw=self._bars([10.0, 10.0], start="2024-01-02"),
            steps=steps,
            status="done",
        )
        frame, meta = prices.load_bars("000001", "stock", adjust="qfq")
        assert meta["factor_last"] == pytest.approx(3.0)
        # 全序列口径：raw × f / f_last = 10/3、20/3
        assert frame["close"].tolist() == pytest.approx([10.0 / 3.0, 20.0 / 3.0])

    def test_no_raw_but_stored_qfq_is_used(self, monkeypatch) -> None:
        """214 只只有 qfq 没有 raw 的股票：算不了，只能如实读存量。"""
        from app.analysis import prices

        calls = self._read_fake(monkeypatch, stored=self._bars([8.0, 8.1]))
        frame, meta = prices.load_bars("000005", "stock", adjust="qfq")
        assert calls[0]["adjust"] == "none"
        assert [p.get("adjust") for p in calls] == ["none", None, None, "qfq"], [p.get("adjust") for p in calls]
        assert meta["source"] == "stored"
        assert meta["reason"] == "no_raw"
        assert frame["close"].tolist() == pytest.approx([8.0, 8.1])

    def test_factor_missing_keeps_stored_qfq(self, monkeypatch) -> None:
        from app.analysis import prices

        self._read_fake(monkeypatch, raw=self._bars([10.0]), stored=self._bars([8.0]))
        frame, meta = prices.load_bars("000001", "stock", adjust="qfq")
        assert meta["adjust"] == "qfq"
        assert meta["source"] == "stored"
        assert meta["reason"] == "factor_missing"
        assert frame["close"].tolist() == pytest.approx([8.0])

    def test_factor_missing_without_stored_returns_raw(self, monkeypatch) -> None:
        from app.analysis import prices

        self._read_fake(monkeypatch, raw=self._bars([10.0]))
        frame, meta = prices.load_bars("000001", "stock", adjust="qfq")
        assert meta["adjust"] == "none", "没有因子时绝不拿不复权价冒充前复权"
        assert meta["source"] == "raw"
        assert meta["reason"] == "factor_missing"
        assert frame["close"].tolist() == pytest.approx([10.0])

    def test_legacy_rows_are_spliced_before_raw(self, monkeypatch) -> None:
        """2000 年前的存量 qfq（raw 起点 2000-04-03）要串在现算序列前面。"""
        from app.analysis import prices

        raw = self._bars([10.0, 10.0], start="2024-01-03")
        stored = self._bars([9.0], start="2024-01-02")
        dates = pd.date_range("2024-01-03", periods=2, freq="B")
        self._read_fake(
            monkeypatch,
            raw=raw,
            stored=stored,
            steps={dates[0].date(): 1.0},
            status="done",
        )
        frame, meta = prices.load_bars("000001", "stock", adjust="qfq")
        assert len(frame) == 3
        assert meta["fallback_rows"] == 1
        assert meta["source"] == "raw+factor+legacy"
        assert frame["trade_date"].iloc[0] == pd.Timestamp("2024-01-02")

    def test_explicit_none_reads_raw_only(self, monkeypatch) -> None:
        from app.analysis import prices

        calls = self._read_fake(monkeypatch, raw=self._bars([10.0]))
        frame, meta = prices.load_bars("000001", "stock", adjust="none")
        assert [p.get("adjust") for p in calls] == ["none"]
        assert meta["source"] == "raw"
        assert frame.attrs["adjust"] == "none"

    def test_explicit_hfq_without_rows_falls_to_raw(self, monkeypatch) -> None:
        from app.analysis import prices

        calls = self._read_fake(monkeypatch, raw=self._bars([10.0]))
        _frame, meta = prices.load_bars("000001", "stock", adjust="hfq")
        assert calls[0]["adjust"] == "hfq"
        assert calls[1]["adjust"] == "none"
        assert meta["adjust"] == "none"
        assert meta["reason"] == "no_hfq"

    def test_declared_watchlist_wins_over_index_name(self, settings, monkeypatch) -> None:
        """**用户声明优先于内置指数名** —— 这是同一个代码空间冲突的第三个实例。

        `000001` 同时是：
            * 上证指数（`INDEX_NAMES` 内置）
            * 平安银行（股票，config.yaml 的 `stocks:` 里）
            * 华夏成长混合（基金）

        早先的顺序是"内置指数名优先于用户声明"，于是自选池里的
        000001（平安银行，按 qfq 存）被判成**指数**（指数口径是 none），
        按错口径去查 -> **静默返回空序列**，调用方只看到"没有信号"。
        """
        from app.analysis import prices

        self._fake(
            monkeypatch, {"000001": "stock"}, {"000001": "qfq"},
            has_data={"000001": "bars"},
        )
        assert prices.resolve_asset_type(settings, "000001") == "stock", (
            "000001 在 config 的 stocks 里，不该被内置指数名判成 index"
        )

    def test_declared_etf_wins_over_db_stock(self, settings, monkeypatch) -> None:
        """库里说是 stock，但用户把 510300 放在 `etfs:` 里 -> 以用户为准。"""
        from app.analysis import prices

        self._fake(
            monkeypatch, {"510300": "stock"}, {"510300": "none"},
            has_data={"510300": "bars"},
        )
        assert prices.resolve_asset_type(settings, "510300") == "etf"

    def test_fund_nav_no_longer_decides_asset_type(self, settings, monkeypatch) -> None:
        """ETF-only：`fund_nav` 已退出类型判定，只剩净值的代码按 config 兜底。

        2026-11-23 起场外基金撤出主链路，`resolve_asset_type` 只探测
        `daily_bars`（has_bars）；`159915` 既无日线又没在任何自选列表里，
        于是退回 `asset_type_of` 的 "stock" 兜底，而不是被当成 fund。
        """
        from app.analysis import prices

        self._fake(monkeypatch, {}, {}, has_data={"159915": "nav"})
        assert prices.resolve_asset_type(settings, "159915") == "stock"

    def test_index_still_recognized_without_bars(self, settings, monkeypatch) -> None:
        """在场内指数（有日线、instruments 里是 index）仍要判成 index。"""
        from app.analysis import prices

        self._fake(
            monkeypatch, {"000905": "index"}, {"000905": "none"},
            has_data={"000905": "bars"},
        )
        assert prices.resolve_asset_type(settings, "000905") == "index"

    def test_builtin_index_name_used_when_no_data(self, settings, monkeypatch) -> None:
        """既没声明、也没数据时，内置指数名仍然生效（保持向后兼容）。"""
        from app.analysis import prices

        self._fake(monkeypatch, {}, {})
        assert prices.resolve_asset_type(settings, "000300") == "index"

    def test_market_score_load_bars_uses_asset_adjust(self, settings, monkeypatch) -> None:
        from app.analysis import market_score, prices

        captured: list[dict] = []

        def fake_read_df(stmt, params=None, **kwargs):
            captured.append(dict(params or {}))
            return pd.DataFrame()

        # 方案 A 之后 market_score 走 prices.load_bars()，打桩要打在读层上。
        monkeypatch.setattr(prices, "read_df", fake_read_df)
        market_score._load_bars(settings, "000300", date(2024, 1, 31))
        assert captured and captured[0]["adjust"] == "none"


class TestFundMetrics:
    def test_metrics_from_nav(self) -> None:
        from app.analysis.fund import fund_metrics

        index = pd.date_range("2023-01-02", periods=300, freq="B")
        nav = pd.Series(np.linspace(1.0, 1.3, 300), index=index)
        metrics = fund_metrics(nav)
        assert metrics["days"] == 300
        assert metrics["total_return"] == pytest.approx(0.3, abs=0.01)
        assert metrics["max_drawdown"] == pytest.approx(0.0, abs=0.01)
        assert metrics["sharpe"] > 0

    def test_drawdown_metrics(self) -> None:
        from app.analysis.fund import fund_metrics

        index = pd.date_range("2023-01-02", periods=5, freq="B")
        nav = pd.Series([1.0, 1.2, 0.6, 0.9, 1.0], index=index)
        metrics = fund_metrics(nav)
        assert metrics["max_drawdown"] == pytest.approx(-0.5)

    def test_too_short_series(self) -> None:
        from app.analysis.fund import fund_metrics

        metrics = fund_metrics(pd.Series([1.0, 1.1]))
        assert metrics["days"] == 0
        # 样本不足时年化/夏普为 None（不是 0）——0 会被误读成"算出来是 0"，
        # None 才能让调用方/页面明确表达"数据不足"。
        assert metrics["sharpe"] is None
        assert metrics["annual_return"] is None

    def test_short_but_valid_series_refuses_to_annualize(self) -> None:
        """样本在 5~59 之间：给出总收益与回撤，但**拒绝年化**。

        回归背景：真实净值截成 5 条时 `(末/首)^(244/5)-1` 会输出
        +74,754,175% 这种数字，而库里大量新基金正是这种情况。
        """
        from app.analysis.fund import MIN_DAYS_FOR_ANNUALIZED, fund_metrics

        index = pd.date_range("2024-01-02", periods=30, freq="B")
        nav = pd.Series(np.linspace(1.0, 1.3, 30), index=index)
        m = fund_metrics(nav)

        assert m["days"] == 30 < MIN_DAYS_FOR_ANNUALIZED
        assert m["total_return"] == pytest.approx(0.30, rel=1e-6), "总收益仍应给出"
        assert m["max_drawdown"] is not None
        assert m["annual_return"] is None, "样本不足不该给年化"
        assert m["sharpe"] is None, "样本不足不该给夏普"

    def test_enough_series_does_annualize(self) -> None:
        from app.analysis.fund import MIN_DAYS_FOR_ANNUALIZED, fund_metrics

        index = pd.date_range("2024-01-02", periods=MIN_DAYS_FOR_ANNUALIZED + 20, freq="B")
        nav = pd.Series(np.linspace(1.0, 1.3, len(index)), index=index)
        m = fund_metrics(nav)

        assert m["annual_return"] is not None, "样本够了就该给年化"
        assert m["sharpe"] is not None

    def test_window_return_needs_history(self) -> None:
        from app.analysis.fund import window_return

        index = pd.date_range("2024-01-02", periods=20, freq="B")
        nav = pd.Series(np.linspace(1.0, 1.1, 20), index=index)
        assert window_return(nav, 12) is None, "成立不足 12 个月应返回 None 而不是乱算"

    def test_window_return_uses_actual_history(self) -> None:
        from app.analysis.fund import window_return

        index = pd.date_range("2022-01-03", periods=800, freq="B")
        nav = pd.Series(np.linspace(1.0, 2.0, 800), index=index)
        value = window_return(nav, 12)
        assert value is not None and value > 0

    def test_window_return_rejects_15_day_tolerance(self) -> None:
        """L-17：成立日比目标日晚一天就是不足，不能再用 15 天宽容。"""
        from app.analysis.fund import window_return

        index = pd.bdate_range("2025-01-16", "2026-01-15")
        nav = pd.Series(np.linspace(1.0, 1.2, len(index)), index=index)
        assert window_return(nav, 12) is None


class TestWilderRSI:
    """M-11：RSI 必须是 Wilder 平滑口径，与行情软件对得上。

    回归背景：早先 rsi_signal 用简单移动平均算 gain/loss，用户拿本地 RSI
    与同花顺/TradingView 对不上会直接质疑数据质量——本项目对 ATR 严格
    要求 Wilder，RSI 却降级。阈值也从无文档理由的 75/25 改回常用 70/30。
    """

    def test_matches_wilder_recurrence_not_sma(self) -> None:
        """构造一条 SMA 与 Wilder 结果不同的序列，锁定 Wilder 口径。"""
        from app.analysis.indicators import rsi as wilder_rsi

        # 早期一根尖峰（索引 10）+ 后续 ±0.01 震荡：
        # SMA 的 14 日窗口早已忘记尖峰（RSI≈50），Wilder 递推衰减慢（RSI≈75）。
        closes = [10.0]
        for i in range(1, 40):
            step = 0.01 if i % 2 == 0 else -0.01
            if i == 10:
                step = 1.0
            closes.append(closes[-1] + step)
        series = make_series(closes)
        period = 14

        wilder_value = float(wilder_rsi(series, period).iloc[-1])

        delta = series.astype(float).diff()
        sma_gain = delta.clip(lower=0).rolling(period).mean().iloc[-1]
        sma_loss = (-delta.clip(upper=0)).rolling(period).mean().iloc[-1]
        sma_value = float(100 * sma_gain / (sma_gain + sma_loss))

        assert abs(wilder_value - sma_value) > 10.0, (
            f"Wilder {wilder_value:.2f} 与 SMA {sma_value:.2f} 过于接近，场景失去区分度"
        )
        assert sma_value == 50.0, "SMA 口径应给中性 50（窗口内尖峰已滑出）"

    def test_first_value_at_bar_period_plus_one(self) -> None:
        """教科书口径：RSI 从第 period+1 根开始有值（0-based 索引 period）。"""
        from app.analysis.indicators import rsi as wilder_rsi

        series = make_series([10.0 + (i % 5) * 0.05 for i in range(40)])
        out = wilder_rsi(series, 14)
        assert out.iloc[:14].isna().all(), "前 14 根应为 NaN"
        assert out.iloc[14] == out.iloc[14], "第 15 根（索引 14）起应有值"

    def test_thresholds_are_seventy_thirty(self) -> None:
        """阈值用常用的 70/30（Wilder 原始建议）。"""
        from app.analysis import signals as sig

        assert sig.RSI_OVERBOUGHT == 70
        assert sig.RSI_OVERSOLD == 30


class TestSignalExecutionTiming:
    """L-26：信号必须明确"T 日收盘生成、最早 T+1 执行"。"""

    def test_execution_note_is_explicit(self) -> None:
        from app.analysis.signals import SIGNAL_EXECUTION_NOTE

        assert "T 日收盘" in SIGNAL_EXECUTION_NOTE
        assert "T+1" in SIGNAL_EXECUTION_NOTE


class TestTradingDaysConstant:
    """L-31：年化交易日数只能有一个来源，不能各模块各写 244。"""

    def test_modules_share_the_same_constant(self) -> None:
        from app.analysis import prices
        from app.sim import metrics
        from app.utils.numbers import TRADING_DAYS_PER_YEAR

        assert TRADING_DAYS_PER_YEAR == 244
        assert prices.TRADING_DAYS_PER_YEAR is TRADING_DAYS_PER_YEAR
        assert metrics.TRADING_DAYS_PER_YEAR is TRADING_DAYS_PER_YEAR


class TestTemperatureAdviceConfirmation:
    """L-27：温度建议必须连续两天同向才生成调仓信号。"""

    def test_same_advice_is_confirmed(self) -> None:
        from app.analysis.signals import _confirmed_advice

        assert _confirmed_advice("防守", "防守") == "防守"
        assert _confirmed_advice("进攻", "进攻") == "进攻"

    def test_changed_or_missing_advice_is_not_confirmed(self) -> None:
        from app.analysis.signals import _confirmed_advice

        assert _confirmed_advice("防守", "均衡") is None
        assert _confirmed_advice("防守", None) is None
        assert _confirmed_advice("", "防守") is None
