"""回测核心单元测试：规则表、撮合、组合构建、特征与报告指标。"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.bt import features as ft
from app.bt import rules
from app.bt.execute import Order, Position, diff_orders, execute_orders
from app.bt.policy import Candidate, Plan, Sleeve
from app.bt.portfolio import Target, build_targets
from app.bt.report import compute_metrics
from app.bt.universe import detect_anomalies

DAYS = [date(2024, 1, 2), date(2024, 1, 3)]


class TestRules:
    def test_board_of(self) -> None:
        assert rules.board_of("600000", "stock") == "main"
        assert rules.board_of("300001", "stock") == "chinext"
        assert rules.board_of("301001", "stock") == "chinext"
        assert rules.board_of("688001", "stock") == "star"
        assert rules.board_of("920001", "stock") == "bse"
        assert rules.board_of("830001", "stock") == "bse"
        assert rules.board_of("510300", "etf") == "etf"
        assert rules.board_of("000300", "index") == "index"

    def test_limit_pct_history(self) -> None:
        assert rules.limit_pct("600000", "stock", date(1996, 12, 1)) == pytest.approx(1.0)
        assert rules.limit_pct("600000", "stock", date(1997, 1, 2)) == pytest.approx(0.10)
        assert rules.limit_pct("300001", "stock", date(2015, 1, 5)) == pytest.approx(0.10)
        assert rules.limit_pct("300001", "stock", date(2021, 1, 5)) == pytest.approx(0.20)
        assert rules.limit_pct("688001", "stock", date(2019, 8, 1)) == pytest.approx(0.20)
        assert rules.limit_pct("920001", "stock", date(2022, 1, 4)) == pytest.approx(0.30)
        assert rules.limit_pct("510300", "etf", date(2024, 1, 2)) == pytest.approx(0.10)
        assert rules.limit_pct("600000", "stock", date(2024, 1, 2), is_st=True) == pytest.approx(0.05)

    def test_limit_prices(self) -> None:
        assert rules.limit_prices(10.0, "600000", "stock", date(2024, 1, 2)) == (11.0, 9.0)
        assert rules.limit_prices(10.0, "600000", "stock", date(2024, 1, 2), is_st=True) == (10.5, 9.5)
        up, down = rules.limit_prices(10.0, "000300", "index", date(2024, 1, 2))
        assert up == float("inf") and down == 0.0

    def test_stamp_tax_and_slippage(self) -> None:
        assert rules.stamp_tax_rate(date(2023, 8, 27)) == 0.001
        assert rules.stamp_tax_rate(date(2023, 8, 28)) == 0.0005
        assert rules.slippage_bps(6e8) == 5.0
        assert rules.slippage_bps(1e8) == 10.0
        assert rules.slippage_bps(9.9e7) == 20.0
        assert rules.slippage_bps(None) == 20.0


def _fake_panel(
    code: str = "600000",
    *,
    open1: float = 10.0,
    close1: float = 10.2,
    prev_close: float = 10.0,
    adv: float = 1e9,
) -> SimpleNamespace:
    index = pd.DatetimeIndex(DAYS)

    def frame(values: list[float]) -> pd.DataFrame:
        return pd.DataFrame({code: values}, index=index)

    return SimpleNamespace(
        open=frame([prev_close, open1]),
        raw_open=frame([prev_close, open1]),
        raw_close=frame([prev_close, close1]),
        close=frame([prev_close, close1]),
        amount=frame([adv, adv]),
        adv20=frame([adv, adv]),
    )


class TestExecute:
    def test_buy_fills_at_open_with_slippage(self) -> None:
        panel = _fake_panel()
        order = Order(code="600000", asset_type="stock", side="buy", weight=0.10, reason="rebalance")
        result = execute_orders([order], day=DAYS[1], i=1, panel=panel, cash=1_000_000, positions={})
        assert len(result.fills) == 1
        fill = result.fills[0]
        assert fill.status == "filled"
        assert fill.shares == 10_000
        assert fill.price == pytest.approx(10.0 * 1.0005)
        assert result.positions["600000"].shares == 10_000
        assert result.cash < 1_000_000
        assert fill.total_fee > 0

    def test_buy_rejected_on_limit_up_open(self) -> None:
        panel = _fake_panel(open1=11.0, prev_close=10.0)
        order = Order(code="600000", asset_type="stock", side="buy", weight=0.10, reason="rebalance")
        result = execute_orders([order], day=DAYS[1], i=1, panel=panel, cash=1_000_000, positions={})
        assert result.fills[0].status == "limit_up"
        assert result.fills[0].shares == 0
        assert "600000" not in result.positions

    def test_sell_carried_on_limit_down_open(self) -> None:
        panel = _fake_panel(open1=9.0, prev_close=10.0)
        positions = {"600000": Position("600000", "stock", 1000, DAYS[0], 10.0)}
        order = Order(code="600000", asset_type="stock", side="sell", weight=0.10, reason="rebalance")
        result = execute_orders([order], day=DAYS[1], i=1, panel=panel, cash=0.0, positions=positions)
        assert result.fills == []
        assert len(result.carried) == 1
        assert result.carried[0].retry == 1
        assert result.positions["600000"].shares == 1000

    def test_suspended_open_is_carried(self) -> None:
        panel = _fake_panel(open1=float("nan"))
        order = Order(code="600000", asset_type="stock", side="buy", weight=0.10, reason="rebalance")
        result = execute_orders([order], day=DAYS[1], i=1, panel=panel, cash=1_000_000, positions={})
        assert result.fills == []
        assert result.carried[0].retry == 1

    def test_t_plus_one_blocks_same_day_sell(self) -> None:
        panel = _fake_panel()
        positions = {"600000": Position("600000", "stock", 1000, DAYS[1], 10.0)}
        order = Order(code="600000", asset_type="stock", side="sell", weight=0.10, reason="rebalance")
        result = execute_orders([order], day=DAYS[1], i=1, panel=panel, cash=0.0, positions=positions)
        assert result.fills == []
        assert result.carried[0].retry == 1
        assert result.positions["600000"].shares == 1000


    def test_retry_drops_after_max_days(self) -> None:
        panel = _fake_panel(open1=float("nan"))
        # retry 已到上限（5 次顺延用尽）：应写一条 dropped 记录，不再继续挂着
        order = Order(
            code="600000",
            asset_type="stock",
            side="buy",
            weight=0.10,
            reason="rebalance",
            retry=5,
        )
        result = execute_orders([order], day=DAYS[1], i=1, panel=panel, cash=1_000_000, positions={})
        assert result.carried == []
        assert result.fills[0].status == "dropped"
        assert result.fills[0].shares == 0
        assert len(result.fills[0].reason) <= 32

    def test_retry_keeps_reason_short(self) -> None:
        panel = _fake_panel(open1=9.0, prev_close=10.0)
        positions = {"600000": Position("600000", "stock", 1000, DAYS[0], 10.0)}
        order = Order(
            code="600000",
            asset_type="stock",
            side="sell",
            weight=0.10,
            reason="rebalance",
            retry=1,
        )
        result = execute_orders([order], day=DAYS[1], i=1, panel=panel, cash=0.0, positions=positions)
        assert result.carried[0].reason == "rebalance"
        assert result.carried[0].retry == 2

    def test_capacity_caps_shares(self) -> None:
        panel = _fake_panel(adv=1e6)
        order = Order(code="600000", asset_type="stock", side="buy", weight=0.50, reason="rebalance")
        result = execute_orders(
            [order], day=DAYS[1], i=1, panel=panel, cash=1_000_000, positions={}, participation=0.05
        )
        assert result.fills[0].shares == 5000

    def test_diff_orders_sells_before_buys(self) -> None:
        prices = pd.Series({"A": 10.0, "B": 20.0, "C": 10.0})
        positions = {
            "A": Position("A", "etf", 6000, DAYS[0], 10.0),
            "C": Position("C", "etf", 1000, DAYS[0], 10.0),
        }
        targets = [
            Target("A", 0.30, 1.0, 0.2, "etf"),
            Target("B", 0.30, 0.5, 0.2, "etf"),
        ]
        orders = diff_orders(targets, positions, prices, 100_000)
        sides = [o.side for o in orders]
        assert sides == ["sell", "sell", "buy"]
        assert {o.code for o in orders[:2]} == {"A", "C"}
        assert orders[-1].code == "B"


def _panel_adv(values: dict[str, float]) -> SimpleNamespace:
    return SimpleNamespace(
        adv20=pd.DataFrame([values], index=[pd.Timestamp("2024-01-02")], columns=list(values))
    )


class TestPortfolio:
    def _sleeve(self) -> Sleeve:
        return Sleeve(
            name="etf",
            asset_types={"etf"},
            candidates=[Candidate("A", 1.0, 0.2, "etf"), Candidate("B", 0.9, 0.4, "etf")],
            gross_budget=0.8,
            max_names=2,
            max_weight=0.6,
        )

    def test_inverse_vol_and_budget(self) -> None:
        plan = Plan(sleeves=[self._sleeve()], regime="bull")
        targets = build_targets(plan, _panel_adv({"A": 1e9, "B": 1e9}), 0, 1_000_000)
        weights = {t.code: t.weight for t in targets}
        assert sum(weights.values()) == pytest.approx(0.8)
        assert weights["A"] > weights["B"]

    def test_liquidity_cap(self) -> None:
        plan = Plan(sleeves=[self._sleeve()], regime="bull")
        targets = build_targets(plan, _panel_adv({"A": 1e5, "B": 1e9}), 0, 1_000_000)
        weights = {t.code: t.weight for t in targets}
        assert weights["A"] == pytest.approx(0.005)
        assert weights["B"] == pytest.approx(0.6)



class TestAnomalyDetect:
    @staticmethod
    def _panel(closes: list[float]) -> SimpleNamespace:
        dates = [date(2024, 1, 2) + timedelta(days=i) for i in range(len(closes))]
        return SimpleNamespace(
            raw_close=pd.DataFrame({"600000": closes}),
            dates=dates,
            codes=["600000"],
        )

    def test_flags_jump_with_cooldown(self) -> None:
        closes = [10.0] * 5 + [20.0] + [20.0] * 4
        days = detect_anomalies(self._panel(closes), cooldown=2)
        assert (("600000", date(2024, 1, 7))) in days
        assert (("600000", date(2024, 1, 8))) in days
        assert (("600000", date(2024, 1, 9))) in days
        # 冷却期结束
        assert (("600000", date(2024, 1, 10))) not in days

    def test_ignores_normal_moves(self) -> None:
        closes = [10.0, 10.2, 10.5, 9.8]
        assert detect_anomalies(self._panel(closes)) == set()

class TestFeatures:
    def test_momentum_and_ma(self) -> None:
        close = pd.Series([10.0, 11.0, 12.0, 11.0, 13.0])
        assert ft.momentum(close, 2).iloc[2] == pytest.approx(12.0 / 10.0 - 1.0)
        assert ft.moving_average(close, 3).iloc[2] == pytest.approx(11.0)

    def test_flat_series_has_zero_vol(self) -> None:
        vol = ft.realized_vol(pd.Series([10.0] * 80), 60)
        assert vol.iloc[-1] == pytest.approx(0.0)


class TestReportMetrics:
    def test_metrics_from_synthetic_curve(self) -> None:
        dates = pd.bdate_range("2023-01-02", periods=260)
        rng = np.random.default_rng(3)
        rets = 0.0004 + rng.normal(0.0, 0.002, len(dates))
        equity = 1_000_000 * np.cumprod(1.0 + rets)
        equity[0] = 1_000_000.0
        curve = pd.Series(equity)
        eq = pd.DataFrame(
            {
                "trade_date": dates,
                "equity": equity,
                "cash": equity * 0.2,
                "market_value": equity * 0.8,
                "positions": 1,
                "benchmark": equity / 1_000_000.0,
                "drawdown": curve / curve.cummax() - 1.0,
            }
        )
        trades = pd.DataFrame(
            [
                {
                    "trade_date": dates[0],
                    "code": "600000",
                    "asset_type": "stock",
                    "side": "buy",
                    "shares": 1000,
                    "amount": 10_000.0,
                    "total_fee": 5.0,
                    "status": "filled",
                },
                {
                    "trade_date": dates[20],
                    "code": "600000",
                    "asset_type": "stock",
                    "side": "sell",
                    "shares": 1000,
                    "amount": 11_000.0,
                    "total_fee": 6.0,
                    "status": "filled",
                },
            ]
        )
        holdings = pd.DataFrame({"trade_date": dates, "code": "600000"})
        metrics = compute_metrics({"cash_start": 1_000_000.0, "run_id": "x"}, eq, trades, holdings)
        assert metrics["total_return"] == pytest.approx(equity[-1] / 1_000_000.0 - 1.0)
        assert metrics["max_drawdown"] <= 0
        assert metrics["sharpe"] is not None
        assert metrics["avg_holding_days"] == pytest.approx(28.0)
        assert metrics["benchmark"]["beta"] == pytest.approx(1.0, abs=1e-6)
        assert metrics["benchmark"]["correlation"] == pytest.approx(1.0, abs=1e-9)
        assert metrics["fee_bps"] == pytest.approx(11.0 / curve.mean() * 10000.0, rel=1e-9)
        assert 2023 in metrics["yearly"]
