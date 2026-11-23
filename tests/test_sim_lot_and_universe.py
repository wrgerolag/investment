"""回归测试：A 股整手约束与可交易标的隔离。

两个真实缺陷（本轮审计发现）
----------------------------
1. **卖出零股不合规**：`round_lot(side="sell")` 只做 `floor()`（取整到 1 股），
   于是产生 148 笔"非整百且卖出后仍有剩余"的委托，例如
   `510300 卖 642 份（持有 1300，余 658）`。交易所不接受这种委托——
   **回测能成交、实盘会被拒**，成交序列不可复现，调仓精度被高估。
   （场外基金不受此约束：按份额申赎，可以卖 3.7 份。）

2. **基准指数混进可买标的**：`load_market_data` 装载的是所有账户 universe
   的并集 + 基准指数，然后原封不动传给每个账户。于是 `inv-vol` 在
   1,376 个决策日把基准 000300 当成可买对象（平均占目标 14.1%），
   而指数"一手"≈42 万元永远买不起，全部以「不足 1 手」被静默丢弃。
"""

from __future__ import annotations

from datetime import date

import pytest

from app.sim.broker import MarketSnapshot, OrderGuard, TradingCostSettings


@pytest.fixture
def guard() -> OrderGuard:
    # 零滑点，方便断言份数
    return OrderGuard(TradingCostSettings(slippage_rate=0.0))


@pytest.fixture
def etf_snap() -> MarketSnapshot:
    return MarketSnapshot(
        code="510300", trade_date=date(2026, 10, 15), close=4.0, asset_type="etf"
    )


@pytest.fixture
def fund_snap() -> MarketSnapshot:
    return MarketSnapshot(
        code="009267", trade_date=date(2026, 10, 15), close=1.2232, asset_type="fund"
    )


class TestSellLotRule:
    """交易所标的卖出必须是 100 的整数倍，只有清仓才允许零股。"""

    @pytest.mark.parametrize(
        "want,hold,expected",
        [
            (642, 1300, 600),   # 实测里的真实案例：原实现卖 642
            (123, 900, 100),    # 原实现卖 123
            (399, 400, 300),    # 原实现卖 399（持有 400 却只卖 399）
            (1300, 1300, 1300),  # 清仓：允许零股
            (400, 400, 400),
            (57, 1000, 0),      # 不足一手且非清仓 -> 不能卖，退回 0
            (900, 900, 900),
        ],
    )
    def test_etf_sell_is_whole_lots(
        self, guard: OrderGuard, etf_snap: MarketSnapshot, want, hold, expected
    ) -> None:
        order = guard.plan_sell(
            code="510300", shares_wanted=want, snapshot=etf_snap, sellable=hold
        )
        assert order.shares == pytest.approx(expected)

    def test_partial_sell_is_always_multiple_of_100(
        self, guard: OrderGuard, etf_snap: MarketSnapshot
    ) -> None:
        """非清仓的部分卖出，必须是整百——这是交易所的硬性要求。"""
        for want in (123, 642, 399, 257, 1001):
            order = guard.plan_sell(
                code="510300", shares_wanted=want, snapshot=etf_snap, sellable=5000
            )
            assert order.shares % 100 == 0, f"卖 {want} 得到 {order.shares}，不是整百"

    def test_liquidation_may_sell_odd_lot(
        self, guard: OrderGuard, etf_snap: MarketSnapshot
    ) -> None:
        """持有 1234 股（含零股）时可以一次清掉：这是规则允许的例外。"""
        order = guard.plan_sell(
            code="510300", shares_wanted=1234, snapshot=etf_snap, sellable=1234
        )
        assert order.shares == pytest.approx(1234)

    def test_fund_sell_has_no_lot_constraint(
        self, guard: OrderGuard, fund_snap: MarketSnapshot
    ) -> None:
        """场外基金按份额申赎，可以卖任意份额（3.7 份也合法）。"""
        for want in (3.7, 50.5, 0.5, 100.0):
            order = guard.plan_sell(
                code="009267", shares_wanted=want, snapshot=fund_snap, sellable=1000.0
            )
            assert order.shares == pytest.approx(want), f"基金应可卖 {want}"

    def test_buy_is_still_whole_lots(
        self, guard: OrderGuard, etf_snap: MarketSnapshot
    ) -> None:
        """买入一直要求整手（原有行为不能退化）。"""
        order = guard.plan_buy(
            code="510300", target_amount=1000.0, snapshot=etf_snap, cash=10_000.0
        )
        assert order.shares % 100 == 0


class TestRoundLotDirect:
    """直接测 round_lot 的边界。"""

    def test_sell_without_sellable_falls_back_to_whole_lots(self, guard: OrderGuard) -> None:
        """不传 sellable 时按整手处理（保守）。"""
        assert guard.round_lot(642, side="sell") == 600
        assert guard.round_lot(57, side="sell") == 0

    def test_buy_rounds_down(self, guard: OrderGuard) -> None:
        assert guard.round_lot(299, side="buy") == 200
        assert guard.round_lot(300, side="buy") == 300
        assert guard.round_lot(99, side="buy") == 0

    def test_non_positive_is_zero(self, guard: OrderGuard) -> None:
        assert guard.round_lot(0) == 0.0
        assert guard.round_lot(-5) == 0.0


class TestTradableUniverseIsolation:
    """策略能看到的标的 = 该账户自己的 universe，**基准指数不在其中**。

    审计发现：`load_market_data` 装载所有账户 universe 的并集 + 基准，
    然后原封不动传给每个账户，于是 `inv-vol` 把 000300 当成可买对象。
    """

    @staticmethod
    def _engine_with(monkeypatch, codes: list[str], universe: list[str]):
        """造一个最小可用引擎：假行情 + 一个账户。

        注意：`class FakeMarket` 的**类体不参与闭包**，
        类体里直接引用外层函数的 `codes` 会 NameError（踩过）。
        所以用工厂函数在闭包里建类。
        """
        pd = pytest.importorskip("pandas")
        from app.sim.engine import AccountState, SimEngine
        from app.strategies.base import BarHistory
        from app.strategies.regime import RegimeDetector

        settings = pytest.importorskip("app.config").AppSettings()
        code_list = list(codes)

        def make_market():  # noqa: ANN202
            class FakeMarket:
                codes = code_list

                def bar_history(self, code, _day):  # noqa: ANN001, ANN202
                    # BarHistory 要求 trade_date 列 + 日期升序
                    frame = pd.DataFrame(
                        {
                            "trade_date": pd.to_datetime(
                                ["2026-10-14", "2026-10-15"]
                            ),
                            "open": [1.0, 1.05],
                            "high": [1.1, 1.15],
                            "low": [0.95, 1.0],
                            "close": [1.0, 1.1],
                        }
                    )
                    return BarHistory(
                        frame=frame,
                        decision_day=date(2026, 10, 15),
                        code=code,
                    )

            return FakeMarket()

        eng = SimEngine(settings, benchmark="000300")
        eng.market = make_market()
        eng.accounts["x"] = AccountState(
            account_id="x", name="x", strategy_name="inv-vol",
            initial_cash=10000.0, cash=10000.0, universe=list(universe),
        )
        eng._detectors["x"] = RegimeDetector()
        return eng

    def test_benchmark_excluded_from_strategy_view(self, monkeypatch) -> None:
        eng = self._engine_with(
            monkeypatch,
            codes=["000300", "510300", "510500"],
            universe=["510300", "510500"],
        )
        ctx = eng._build_context("x", date(2026, 10, 15), eng._detectors["x"])
        assert "000300" not in ctx.bars, "基准指数不该出现在策略的可买池里"
        assert set(ctx.bars) == {"510300", "510500"}

    def test_empty_universe_falls_back_to_all(self, monkeypatch) -> None:
        """没配 universe 时退回全部（向后兼容），但这是不推荐的状态。"""
        eng = self._engine_with(
            monkeypatch, codes=["000300", "510300"], universe=[]
        )
        ctx = eng._build_context("x", date(2026, 10, 15), eng._detectors["x"])
        assert set(ctx.bars) == {"000300", "510300"}

    def test_regime_detector_still_gets_benchmark(self, monkeypatch) -> None:
        """基准被排除出**可买池**，但仍要用于判定市场状态。"""
        eng = self._engine_with(
            monkeypatch, codes=["000300", "510300"], universe=["510300"]
        )
        ctx = eng._build_context("x", date(2026, 10, 15), eng._detectors["x"])
        assert "000300" not in ctx.bars, "不在可买池"
        # 市场状态仍然算出来了（说明基准数据被单独用于 regime）
        regime = ctx.regime_of()
        assert regime in ("uptrend", "range", "downtrend", "crisis"), regime
