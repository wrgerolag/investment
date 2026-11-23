"""回归测试：模拟仓必须把**基金分红计入现金**。

背景（真实的功能性缺陷）
------------------------
场外基金除息日 `unit_nav` 会下跌，但那不是亏损——钱以现金分红发了出去。
模拟仓原来只用净值估值，于是**把分红当成了亏损**：
份额不变、净值下降、现金也不增加。

实测（A 账户持有 009267，2024-03-22 起 5107 份）：
持有期内 10 次分红、每份累计 0.0897 元，被当成亏损约 458 元
（占该账户初始资金 **2.29%**）。更严重的是这些假跌会打进
`peak_equity`/`drawdown`，**可能触发假止损**。

数据事实（本公司库内真实数据）：
    009267 25 次分红、每份累计 0.2474 元
    008163 30 次、0.7006 元
    110020 / 110022 **0 次**（不分红，作为对照）
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.analysis.prices import DIVIDEND_MIN_PER_SHARE
from app.sim.engine import (
    AccountState,
    MarketData,
    SimPositionState,
    detect_dividends,
)


@pytest.fixture
def nav_frame() -> pd.DataFrame:
    """构造一段含"除息"的净值序列（daily_return 按**百分数**存）。"""
    return pd.DataFrame(
        {
            "nav_date": pd.to_datetime(
                ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"]
            ),
            # 第 3 天除息：净值从 1.20 掉到 1.10（发 0.10 元/份）
            "unit_nav": [1.0, 1.20, 1.10, 1.12],
            # 官方日增长率：除息日 = +0.00%（含分红，持有人没亏）
            "daily_return": [0.0, 20.0, 0.0, 1.8182],
        }
    )


class TestDetectDividends:
    def test_finds_ex_dividend_day(self, nav_frame: pd.DataFrame) -> None:
        div = detect_dividends(nav_frame)
        # 第 3 天：应有净值 1.20×(1+0) = 1.20，实际 1.10 -> 分红 0.10
        assert div.iloc[2] == pytest.approx(0.10, abs=1e-9)
        assert div.iloc[0] == 0.0, "第一天没有昨净值，不该算分红"
        assert div.iloc[1] == 0.0, "正常上涨日无分红"
        assert div.iloc[3] == 0.0

    def test_no_dividend_fund_gets_zero(self) -> None:
        """**不分红的基金必须得到 0**——否则舍入噪声会累加成假分红。

        实测：不加阈值时不分红的 110020 被累加出 0.0290 元/份。
        """
        frame = pd.DataFrame(
            {
                "nav_date": pd.date_range("2024-01-01", periods=5, freq="D"),
                "unit_nav": [1.0, 1.01, 1.02, 1.03, 1.04],
                "daily_return": [0.0, 1.0, 0.99, 0.98, 0.97],
            }
        )
        div = detect_dividends(frame)
        assert div.sum() == 0.0, f"不分红基金不该有分红，实得 {div.sum()}"

    def test_small_noise_is_filtered(self) -> None:
        """小于阈值的差异视为舍入噪声，不算分红。"""
        noise = DIVIDEND_MIN_PER_SHARE * 0.5
        frame = pd.DataFrame(
            {
                "nav_date": pd.date_range("2024-01-01", periods=2, freq="D"),
                "unit_nav": [1.0, 1.0 - noise],
                "daily_return": [0.0, 0.0],
            }
        )
        assert detect_dividends(frame).sum() == 0.0

    def test_exactly_at_threshold_counts(self) -> None:
        """恰好等于阈值应算作分红（闭区间）。"""
        frame = pd.DataFrame(
            {
                "nav_date": pd.date_range("2024-01-01", periods=2, freq="D"),
                "unit_nav": [1.0, 1.0 - DIVIDEND_MIN_PER_SHARE],
                "daily_return": [0.0, 0.0],
            }
        )
        assert detect_dividends(frame).sum() == pytest.approx(DIVIDEND_MIN_PER_SHARE)

    def test_empty_frame_is_safe(self) -> None:
        assert detect_dividends(pd.DataFrame()).empty


class TestCreditDividends:
    """分红要真的进现金，而且按**持有份额**算。"""

    @staticmethod
    def _market_with(per_share: float, day: date) -> MarketData:
        market = MarketData()
        market.dividends["009267"] = {day: per_share}
        return market

    def test_cash_increases_by_shares_times_per_share(self) -> None:
        from app.config import AppSettings
        from app.sim.engine import SimEngine

        day = date(2024, 3, 25)
        eng = SimEngine(AppSettings())
        eng.market = self._market_with(0.0095, day)
        state = AccountState(
            account_id="x", name="x", strategy_name="inv-vol",
            initial_cash=20000.0, cash=10000.0,
        )
        state.positions["009267"] = SimPositionState(
            code="009267", asset_type="fund", shares=5107.0
        )

        credited = eng._credit_dividends(state, day)

        assert credited == pytest.approx(0.0095 * 5107, rel=1e-9)
        assert state.cash == pytest.approx(10000.0 + 0.0095 * 5107, rel=1e-9)

    def test_no_dividend_day_credits_nothing(self) -> None:
        from app.config import AppSettings
        from app.sim.engine import SimEngine

        eng = SimEngine(AppSettings())
        eng.market = self._market_with(0.0095, date(2024, 3, 25))
        state = AccountState(
            account_id="x", name="x", strategy_name="inv-vol",
            initial_cash=20000.0, cash=10000.0,
        )
        state.positions["009267"] = SimPositionState(
            code="009267", asset_type="fund", shares=5107.0
        )
        # 换一天：没有分红事件
        assert eng._credit_dividends(state, date(2024, 3, 26)) == 0.0
        assert state.cash == pytest.approx(10000.0)

    def test_no_position_no_credit(self) -> None:
        """没持仓就不该拿分红（这是最容易写错的地方）。"""
        from app.config import AppSettings
        from app.sim.engine import SimEngine

        day = date(2024, 3, 25)
        eng = SimEngine(AppSettings())
        eng.market = self._market_with(0.0095, day)
        state = AccountState(
            account_id="x", name="x", strategy_name="inv-vol",
            initial_cash=20000.0, cash=10000.0,
        )
        assert eng._credit_dividends(state, day) == 0.0
        assert state.cash == pytest.approx(10000.0)

    def test_zero_share_position_no_credit(self) -> None:
        from app.config import AppSettings
        from app.sim.engine import SimEngine

        day = date(2024, 3, 25)
        eng = SimEngine(AppSettings())
        eng.market = self._market_with(0.0095, day)
        state = AccountState(
            account_id="x", name="x", strategy_name="inv-vol",
            initial_cash=20000.0, cash=10000.0,
        )
        state.positions["009267"] = SimPositionState(
            code="009267", asset_type="fund", shares=0.0
        )
        assert eng._credit_dividends(state, day) == 0.0
