"""交易成本模型与 A 股交易约束的单元测试。

覆盖：
    * 用户提供的真实费率（股票 0.000085540 / ETF 0.0001）
    * 印花税只卖出收、ETF 免征
    * 过户费只股票收
    * 滑点方向正确
    * 最小交易单位（1 手 = 100 份）
    * T+1 可卖数量
    * 涨停买不进、跌停卖不出、停牌跳过
"""

from __future__ import annotations

from datetime import date

import pytest

from app.sim.broker import (
    LOT_SIZE,
    MarketSnapshot,
    OrderGuard,
    SimPositionState,
    TradingCostSettings,
    compute_fees,
    lots_from_json,
    lots_to_json,
    total_equity,
)

DAY = date(2024, 5, 6)


@pytest.fixture
def costs() -> TradingCostSettings:
    """用户提供的真实费率。"""
    return TradingCostSettings()


@pytest.fixture
def flat_costs() -> TradingCostSettings:
    """把滑点设为 0，让费用断言可以写成精确值。

    滑点存在时成交价不等于参考价，费用是按**成交价**算的（这是对的），
    但断言就该用成交价。为了让"费率断言"聚焦在费率本身，
    这里用零滑点隔离掉这一层。
    """
    return TradingCostSettings(slippage_rate=0.0)


@pytest.fixture
def guard(costs: TradingCostSettings) -> OrderGuard:
    return OrderGuard(costs)


def snap(
    close: float = 4.0,
    *,
    high: float | None = None,
    low: float | None = None,
    prev_close: float | None = None,
    asset_type: str = "etf",
    code: str = "510300",
    name: str = "",
) -> MarketSnapshot:
    return MarketSnapshot(
        code=code,
        trade_date=DAY,
        open=close,
        high=high if high is not None else close,
        low=low if low is not None else close,
        close=close,
        prev_close=prev_close,
        asset_type=asset_type,
        name=name,
    )


# ---------------------------------------------------------------------------
# 成本
# ---------------------------------------------------------------------------


class TestCostModel:
    def test_user_commission_rates_are_defaults(self, costs: TradingCostSettings) -> None:
        """默认费率必须等于用户提供的真实费率（不能被改成别的手续费）。"""
        assert costs.stock_commission_rate == pytest.approx(0.000085540)
        assert costs.etf_commission_rate == pytest.approx(0.0001)

    def test_commission_by_asset_type(self, costs: TradingCostSettings) -> None:
        assert costs.commission_rate("stock") == pytest.approx(0.000085540)
        assert costs.commission_rate("etf") == pytest.approx(0.0001)
        assert costs.commission_rate("fund") == pytest.approx(0.0001)

    def test_etf_has_no_stamp_tax_on_sell(self, costs: TradingCostSettings) -> None:
        """ETF 免征印花税——这是 ETF 相对股票的重要成本优势。"""
        _, fee = compute_fees(side="sell", price=4.0, shares=1000, asset_type="etf", costs=costs)
        assert fee.stamp_tax == 0.0

    def test_stock_has_stamp_tax_on_sell_only(self, flat_costs: TradingCostSettings) -> None:
        _, buy = compute_fees(side="buy", price=12.0, shares=1000, asset_type="stock", costs=flat_costs)
        _, sell = compute_fees(side="sell", price=12.0, shares=1000, asset_type="stock", costs=flat_costs)
        assert buy.stamp_tax == 0.0, "买入不收印花税"
        assert sell.stamp_tax == pytest.approx(12000 * 0.0005), "卖出收 0.05% 印花税"

    def test_transfer_fee_only_for_stock(self, flat_costs: TradingCostSettings) -> None:
        _, stock = compute_fees(side="buy", price=12.0, shares=1000, asset_type="stock", costs=flat_costs)
        _, etf = compute_fees(side="buy", price=4.0, shares=1000, asset_type="etf", costs=flat_costs)
        assert stock.transfer_fee == pytest.approx(12000 * 0.00001)
        assert etf.transfer_fee == 0.0

    def test_slippage_direction(self, costs: TradingCostSettings) -> None:
        """买入成交价上浮、卖出成交价下浮——滑点永远对交易者不利。"""
        buy_price, _ = compute_fees(side="buy", price=4.0, shares=100, asset_type="etf", costs=costs)
        sell_price, _ = compute_fees(side="sell", price=4.0, shares=100, asset_type="etf", costs=costs)
        assert buy_price > 4.0
        assert sell_price < 4.0

    def test_zero_slippage_means_exact_price(self) -> None:
        # 必须**显式**把各类最低佣金都设 0，否则默认的"股票/ETF 不免五"
        # 会让这笔 400 元的单子被收 5 元最低佣金（这正是真实规则）。
        free = TradingCostSettings(
            slippage_rate=0.0,
            stock_commission_rate=0.0,
            etf_commission_rate=0.0,
            stock_min_commission=0.0,
            etf_min_commission=0.0,
            fund_min_commission=0.0,
            min_commission=0.0,
        )
        price, fee = compute_fees(side="buy", price=4.0, shares=100, asset_type="etf", costs=free)
        assert price == 4.0
        assert fee.total == 0.0

    def test_min_commission_differs_by_asset_type(self) -> None:
        """用户口径：**基金与 ETF 都免五，只有股票不免五**。

        用一个"佣金费率设为 0"的配置隔离出最低佣金的效果：
        400 元的单子，股票收 5 元最低佣金，ETF/基金按比例（免五收 0）。
        """
        costs = TradingCostSettings(
            slippage_rate=0.0,
            stock_commission_rate=0.0,
            etf_commission_rate=0.0,
            fund_purchase_rate=0.0,
            stock_min_commission=5.0,
            etf_min_commission=0.0,
            fund_min_commission=0.0,
        )
        _, stock_fee = compute_fees(side="buy", price=4.0, shares=100, asset_type="stock", costs=costs)
        _, etf_fee = compute_fees(side="buy", price=4.0, shares=100, asset_type="etf", costs=costs)
        _, fund_fee = compute_fees(side="buy", price=4.0, shares=100, asset_type="fund", costs=costs)

        assert stock_fee.commission == pytest.approx(5.0), "股票不免五"
        assert etf_fee.commission == pytest.approx(0.0), "ETF 按基金对待，免五"
        assert fund_fee.commission == pytest.approx(0.0), "场外基金免五"

    def test_etf_commission_is_proportional_not_minimum(self) -> None:
        """ETF 免五后，佣金应严格按比例：2063 元 × 0.0001 = 0.2063 元。

        这是模拟仓的真实均额。若误按 5 元最低收，单笔成本会被放大 24 倍
        （5.00 vs 0.21），2 万本金的账户整轮成本会被严重高估。

        注意把滑点设为 0：默认 0.0005 会让成交价变成 1.0005，
        于是佣金是 2064.03×0.0001 = 0.2064 而不是 0.2063——
        那条断言看起来"差一点"，其实是在测滑点而不是测佣金。
        """
        costs = TradingCostSettings(
            slippage_rate=0.0, etf_commission_rate=0.0001, etf_min_commission=0.0
        )
        _, fee = compute_fees(side="buy", price=1.0, shares=2063, asset_type="etf", costs=costs)
        assert fee.gross == pytest.approx(2063.0)
        assert fee.commission == pytest.approx(0.2063, rel=1e-6)

    def test_stock_commission_still_hits_minimum(self) -> None:
        """同样金额下，股票会撞上 5 元最低——正是两者的差别。"""
        costs = TradingCostSettings(
            slippage_rate=0.0, stock_commission_rate=0.000085540, stock_min_commission=5.0
        )
        _, fee = compute_fees(side="buy", price=1.0, shares=2063, asset_type="stock", costs=costs)
        assert fee.commission == pytest.approx(5.0), "2063 × 0.00008554 = 0.18 元，不足 5 元"

    def test_fund_redemption_is_free_after_holding_period(self) -> None:
        """用户口径：基金"卖岀的话是持有一段时间就可以不用手续费了"。

        一直按短期费率扣，会把长期持有算得过贵——
        这正是模拟仓原来把 009267（持有数年）赎回费算成 0.5% 的错因。
        """
        costs = TradingCostSettings(
            slippage_rate=0.0, fund_redemption_rate=0.005, fund_redemption_free_days=30
        )
        _, short = compute_fees(
            side="sell", price=1.0, shares=10_000, asset_type="fund",
            costs=costs, holding_days=10,
        )
        _, long = compute_fees(
            side="sell", price=1.0, shares=10_000, asset_type="fund",
            costs=costs, holding_days=400,
        )
        assert short.commission == pytest.approx(50.0), "持有 10 天（7–29 天短期档）按 0.5% 收"
        assert long.commission == pytest.approx(0.0), "持有 400 天免费"

    def test_fund_redemption_punitive_under_7_days(self) -> None:
        """持有 <7 天触发监管惩罚性赎回费（≥1.5%）。

        漏掉这一档会**低估短期换手成本**，让频繁申赎的策略期望虚高。
        满 7 天回到短期档（0.5%），满 free_days 天免费——三档边界都要钉死。
        """
        costs = TradingCostSettings(
            slippage_rate=0.0, fund_redemption_rate=0.005,
            fund_redemption_free_days=30,
            fund_redemption_punitive_days=7, fund_redemption_punitive_rate=0.015,
        )
        assert costs.fund_redemption_rate_for(0) == pytest.approx(0.015)
        assert costs.fund_redemption_rate_for(6) == pytest.approx(0.015)
        assert costs.fund_redemption_rate_for(7) == pytest.approx(0.005), "满 7 天回到短期档"
        _, fee = compute_fees(
            side="sell", price=1.0, shares=10_000, asset_type="fund",
            costs=costs, holding_days=3,
        )
        assert fee.commission == pytest.approx(150.0), "持有 3 天按 1.5% 惩罚档收"

    def test_fund_redemption_unknown_holding_is_conservative(self) -> None:
        """持有期未知时按短期费率（宁可高估成本）。"""
        costs = TradingCostSettings(slippage_rate=0.0, fund_redemption_rate=0.005)
        _, fee = compute_fees(
            side="sell", price=1.0, shares=10_000, asset_type="fund",
            costs=costs, holding_days=None,
        )
        assert fee.commission == pytest.approx(50.0)

    def test_min_commission_uniform_default_is_honoured(self) -> None:
        """未分资产类型设置时，兜底 min_commission 生效。"""
        from app.sim.broker import TradingCostSettings as Costs

        c = Costs(min_commission=3.0, stock_min_commission=3.0,
                  etf_min_commission=3.0, fund_min_commission=0.0)
        assert c.min_commission_for("stock") == 3.0
        assert c.min_commission_for("etf") == 3.0
        assert c.min_commission_for("fund") == 0.0
        assert c.min_commission_for("unknown") == 3.0

    def test_fund_has_no_min_commission_by_default(self) -> None:
        """用户口径：场外基金**免五**（按申赎费比例收，无最低佣金）。"""
        costs = TradingCostSettings()
        assert costs.min_commission_for("fund") == 0.0

    def test_fund_redemption_free_days_boundary(self) -> None:
        """赎回免费天数是**闭区间**：恰好满 N 天即免费。"""
        costs = TradingCostSettings(fund_redemption_rate=0.005, fund_redemption_free_days=30)
        assert costs.fund_redemption_rate_for(29) == pytest.approx(0.005)
        assert costs.fund_redemption_rate_for(30) == 0.0
        assert costs.fund_redemption_rate_for(31) == 0.0

    def test_holding_days_ignored_for_non_fund(self) -> None:
        """持有期参数只对场外基金有意义，不应影响 ETF/股票费用。"""
        costs = TradingCostSettings(
            slippage_rate=0.0, etf_commission_rate=0.0001,
            etf_min_commission=0.0, stamp_tax_rate=0.0005,
        )
        _, a = compute_fees(side="sell", price=10.0, shares=1000, asset_type="etf",
                            costs=costs, holding_days=1)
        _, b = compute_fees(side="sell", price=10.0, shares=1000, asset_type="etf",
                            costs=costs, holding_days=9999)
        assert a.total == pytest.approx(b.total)

    def test_fee_total_is_sum_of_parts(self, costs: TradingCostSettings) -> None:
        _, fee = compute_fees(side="sell", price=12.0, shares=1000, asset_type="stock", costs=costs)
        assert fee.total == pytest.approx(fee.commission + fee.stamp_tax + fee.transfer_fee)

    def test_etf_round_trip_is_cheaper_than_stock(self, costs: TradingCostSettings) -> None:
        """同样的金额，ETF 双边成本应显著低于股票（印花税差异）。"""
        _, etf_buy = compute_fees(side="buy", price=1.0, shares=20000, asset_type="etf", costs=costs)
        _, etf_sell = compute_fees(side="sell", price=1.0, shares=20000, asset_type="etf", costs=costs)
        _, st_buy = compute_fees(side="buy", price=1.0, shares=20000, asset_type="stock", costs=costs)
        _, st_sell = compute_fees(side="sell", price=1.0, shares=20000, asset_type="stock", costs=costs)
        assert (etf_buy.total + etf_sell.total) < (st_buy.total + st_sell.total)

    def test_fund_uses_purchase_and_redemption_rates(self, flat_costs: TradingCostSettings) -> None:
        _, buy = compute_fees(side="buy", price=1.0, shares=10000, asset_type="fund", costs=flat_costs)
        _, sell = compute_fees(side="sell", price=1.0, shares=10000, asset_type="fund", costs=flat_costs)
        assert buy.commission == pytest.approx(10000 * flat_costs.fund_purchase_rate)
        assert sell.commission == pytest.approx(10000 * flat_costs.fund_redemption_rate)
        assert buy.stamp_tax == 0.0 and sell.stamp_tax == 0.0


# ---------------------------------------------------------------------------
# 交易单位与约束
# ---------------------------------------------------------------------------


class TestOrderGuard:
    def test_lot_size_is_100(self) -> None:
        assert LOT_SIZE == 100

    @pytest.mark.parametrize(
        "wanted,expected",
        [(0, 0), (50, 0), (99, 0), (100, 100), (150, 100), (199, 100), (1000, 1000)],
    )
    def test_buy_rounds_down_to_lot(
        self, guard: OrderGuard, wanted: int, expected: int
    ) -> None:
        assert guard.round_lot(wanted, side="buy") == expected

    def test_buy_rejects_below_one_lot(self, guard: OrderGuard) -> None:
        order = guard.plan_buy(code="510300", target_amount=300.0, snapshot=snap(4.0), cash=10000.0)
        assert not order.ok
        assert "手" in order.rejected_reason

    def test_buy_rejects_when_cash_too_small(self, guard: OrderGuard) -> None:
        order = guard.plan_buy(code="510300", target_amount=5000.0, snapshot=snap(4.0), cash=50.0)
        assert not order.ok

    def test_buy_plan_respects_target_amount(self, guard: OrderGuard) -> None:
        order = guard.plan_buy(code="510300", target_amount=4000.0, snapshot=snap(4.0), cash=20000.0)
        assert order.ok
        assert order.shares == 900  # 4000/4.0 扣掉费用后只能买 9 手
        assert order.amount <= 4000.0

    def test_limit_up_blocks_buy(self, guard: OrderGuard) -> None:
        """一字涨停：最高==最低且涨 10% -> 买不进。"""
        board = snap(11.0, high=11.0, low=11.0, prev_close=10.0, asset_type="stock")
        assert board.limit_move() == 1
        ok, why = guard.can_buy(board)
        assert not ok and "涨停" in why

    def test_limit_down_blocks_sell(self, guard: OrderGuard) -> None:
        """一字跌停：卖不出。"""
        board = snap(9.0, high=9.0, low=9.0, prev_close=10.0, asset_type="stock")
        assert board.limit_move() == -1
        ok, why = guard.can_sell(board, sellable=1000)
        assert not ok and "跌停" in why

    def test_normal_move_is_not_limit(self) -> None:
        """有振幅的正常交易日不算涨跌停（即使是 +10%）。"""
        normal = snap(11.0, high=11.2, low=10.5, prev_close=10.0, asset_type="stock")
        assert normal.limit_move() == 0

    def test_fund_is_not_subject_to_price_limit(self, guard: OrderGuard) -> None:
        """L-4：场外基金按净值申赎，+10% 一字也不是涨跌停。"""
        nav = snap(
            1.10, high=1.10, low=1.10, prev_close=1.0,
            asset_type="fund", code="009267",
        )
        assert nav.limit_move() == 0
        ok, why = guard.can_buy(nav)
        assert ok, why

    def test_chinext_10_percent_is_not_limit(self) -> None:
        """L-4：创业板 ±20%，+10% 一字不是涨停。"""
        board = snap(
            11.0, high=11.0, low=11.0, prev_close=10.0,
            asset_type="stock", code="300750",
        )
        assert board.limit_move() == 0

    def test_chinext_20_percent_is_limit(self) -> None:
        board = snap(
            12.0, high=12.0, low=12.0, prev_close=10.0,
            asset_type="stock", code="300750",
        )
        assert board.limit_move() == 1

    def test_bse_920_is_30_percent(self) -> None:
        board = snap(
            13.0, high=13.0, low=13.0, prev_close=10.0,
            asset_type="stock", code="920001",
        )
        assert board.limit_move() == 1

    def test_main_board_st_is_5_percent(self) -> None:
        board = snap(
            10.5, high=10.5, low=10.5, prev_close=10.0,
            asset_type="stock", code="600000", name="ST某某",
        )
        assert board.limit_move() == 1

    def test_latin_st_substring_is_not_st(self) -> None:
        not_st = snap(
            10.5, high=10.5, low=10.5, prev_close=10.0,
            asset_type="stock", code="600000", name="BEST科技",
        )
        assert not_st.limit_move() == 0

    def test_suspended_stock_cannot_trade(self, guard: OrderGuard) -> None:
        """停牌 = 当日无行情记录。"""
        ok, why = guard.can_buy(None)
        assert not ok and "停牌" in why
        ok, why = guard.can_sell(None, sellable=1000)
        assert not ok and "停牌" in why

    def test_t_plus_1_blocks_same_day_sell(self, guard: OrderGuard) -> None:
        """T+1：当日买入的份额不可卖。"""
        ok, why = guard.can_sell(snap(4.0), sellable=0)
        assert not ok
        assert "T+1" in why

    def test_sell_limited_by_sellable(self, guard: OrderGuard) -> None:
        order = guard.plan_sell(
            code="510300", shares_wanted=10000, snapshot=snap(4.0), sellable=500
        )
        assert order.ok
        assert order.shares == 500, "卖出不能超过可卖份额"

    def test_sell_zero_sellable_rejected(self, guard: OrderGuard) -> None:
        order = guard.plan_sell(code="510300", shares_wanted=100, snapshot=snap(4.0), sellable=0)
        assert not order.ok


# ---------------------------------------------------------------------------
# 持仓与权益
# ---------------------------------------------------------------------------


class TestPositionState:
    def test_market_value(self) -> None:
        pos = SimPositionState(code="510300", shares=1000, cost_price=3.0)
        assert pos.market_value(4.0) == pytest.approx(4000.0)

    def test_market_value_falls_back_to_cost_without_price(self) -> None:
        """取不到行情时用成本估值，避免总权益瞬间归零。"""
        pos = SimPositionState(code="510300", shares=1000, cost_price=3.0)
        assert pos.market_value(None) == pytest.approx(3000.0)

    def test_unrealized_pnl(self) -> None:
        pos = SimPositionState(code="510300", shares=1000, cost_price=3.0)
        assert pos.unrealized_pnl(4.0) == pytest.approx(1000.0)
        assert pos.unrealized_pct(4.0) == pytest.approx(1 / 3)

    def test_drawdown_from_peak(self) -> None:
        pos = SimPositionState(code="510300", shares=1000, cost_price=3.0, highest_price=5.0)
        assert pos.drawdown_from_peak(4.0) == pytest.approx(-0.2)
        assert pos.drawdown_from_peak(5.0) == pytest.approx(0.0)

    def test_drawdown_is_zero_without_peak(self) -> None:
        pos = SimPositionState(code="510300", shares=1000, cost_price=3.0)
        assert pos.drawdown_from_peak(4.0) == 0.0

    def test_total_equity(self) -> None:
        positions = [
            SimPositionState(code="510300", shares=1000, cost_price=3.0),
            SimPositionState(code="510500", shares=500, cost_price=6.0),
        ]
        equity = total_equity(2000.0, positions, {"510300": 4.0, "510500": 5.0})
        assert equity == pytest.approx(2000.0 + 4000.0 + 2500.0)


# ---------------------------------------------------------------------------
# H-8：场外基金买入侧与卖出侧对称（不再被强制整手 100 份）
# ---------------------------------------------------------------------------


class TestFundBuyIsNotLotRounded:
    """模块自述原则"场外基金不受整手约束"必须**买入侧也成立**。

    早先只有 `plan_sell` 对 fund 豁免，`plan_buy` 无条件 `round_lot(100)`：
    009267 净值 1.0438，2 万账户 5% 权重 = 1000 元 -> 应申购 958.14 份，
    实买 900 份；权重越小相对偏差越大，且"卖掉 3.7 份后永远买不回 3.7 份"。
    """

    def test_buy_fund_keeps_fractional_shares(self, guard: OrderGuard) -> None:
        order = guard.plan_buy(
            code="009267", target_amount=1000.0,
            snapshot=snap(1.0438, asset_type="fund"), cash=20000.0,
        )
        assert order.ok
        # 1000 / (1.0438 × 1.0015) ≈ 956.6，按 0.01 取整后必须落在 956~957 份之间
        assert 956.0 < order.shares < 957.0, f"基金申购不应被取整到百份，实际 {order.shares}"
        assert order.shares != 900.0

    def test_buy_etf_still_lot_rounded(self, guard: OrderGuard) -> None:
        """交易所标的保持整手（回归保护：别把基金豁免扩大到 ETF）。"""
        order = guard.plan_buy(
            code="510300", target_amount=1000.0,
            snapshot=snap(4.0, asset_type="etf"), cash=20000.0,
        )
        assert order.ok
        assert order.shares % LOT_SIZE == 0

    def test_fund_buy_reserves_purchase_fee_not_commission(self, guard: OrderGuard) -> None:
        """预算按**申购费**（0.15%）预留，不是 commission_rate（0.01%）。

        否则现金恰好等于目标金额时，成交阶段实收 0.15% 会以"现金不足"
        把订单丢掉——报错误导（H-8 顺带修的那条）。
        """
        costs = guard.costs
        nav = 1.0
        target = 1000.0
        order = guard.plan_buy(
            code="009267", target_amount=target,
            snapshot=snap(nav, asset_type="fund"), cash=target,  # 现金恰好等于目标
        )
        assert order.ok, "现金恰好等于目标金额时必须能成交（费用已按真实费率预留）"
        fill_price, fee = compute_fees(
            side="buy", price=nav, shares=order.shares, asset_type="fund", costs=costs
        )
        assert fee.gross + fee.total <= target + 1e-6, (
            f"含费总成本 {fee.gross + fee.total:.4f} 不应超过预算 {target}"
        )

    def test_fund_buy_sell_round_trip_is_symmetric(self, guard: OrderGuard) -> None:
        """买了 3.7 份的零头，就能卖回 3.7 份（不再"卖得掉买不回"）。"""
        bought = guard.plan_buy(
            code="009267", target_amount=500.0,
            snapshot=snap(1.0438, asset_type="fund"), cash=1000.0,
        )
        assert bought.ok
        sold = guard.plan_sell(
            code="009267", shares_wanted=bought.shares,
            snapshot=snap(1.0438, asset_type="fund"), sellable=bought.shares,
        )
        assert sold.ok
        assert sold.shares == pytest.approx(bought.shares), (
            "基金买入/卖出精度必须对称（0.01 份），否则零头永远补不回来"
        )

    def test_round_lot_fund_early_exit(self, guard: OrderGuard) -> None:
        assert guard.round_lot(958.14, side="buy", asset_type="fund") == 958.14
        assert guard.round_lot(3.756, side="buy", asset_type="fund") == 3.75
        assert guard.round_lot(3.756, side="sell", asset_type="fund") == 3.75
        # 非基金仍然整手
        assert guard.round_lot(958.14, side="buy", asset_type="etf") == 900

    def test_fund_has_no_slippage(self, flat_costs: TradingCostSettings) -> None:
        """场外基金未知价法成交，没有买卖价差——不套滑点（L-5）。"""
        costs = TradingCostSettings(slippage_rate=0.0005)
        fund_price, _ = compute_fees(side="buy", price=1.0, shares=1000, asset_type="fund", costs=costs)
        etf_price, _ = compute_fees(side="buy", price=1.0, shares=1000, asset_type="etf", costs=costs)
        assert fund_price == 1.0, "基金成交价应等于净值（无滑点）"
        assert etf_price > 1.0, "交易所标的仍按滑点成交"


class TestFundShareClassFees:
    """L-5：场外基金按 A/C/E 份额类别取申购费率。"""

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("南方标普红利低波50ETF联接A", "A"),
            ("广发双债添利债券E", "E"),
            ("某某成长混合C类", "C"),
            ("某某纯债基金", "A"),
            ("某某基金 C", "C"),
            ("", "A"),
        ],
    )
    def test_share_class_parsing(self, name: str, expected: str) -> None:
        from app.sim.broker import fund_share_class

        assert fund_share_class(name) == expected

    def test_c_class_has_no_purchase_fee(self) -> None:
        costs = TradingCostSettings(slippage_rate=0.0)
        _, a = compute_fees(
            side="buy", price=1.0, shares=10000, asset_type="fund",
            costs=costs, share_class="A",
        )
        _, c = compute_fees(
            side="buy", price=1.0, shares=10000, asset_type="fund",
            costs=costs, share_class="C",
        )
        assert a.commission == pytest.approx(15.0)
        assert c.commission == 0.0, "C 类通常免申购费，不能继续按 A 类 0.15% 扣"

    def test_plan_buy_uses_share_class_in_budget(self, guard: OrderGuard) -> None:
        a = snap(
            close=1.0, prev_close=1.0, asset_type="fund", code="000001", name="某基金A"
        )
        c = snap(
            close=1.0, prev_close=1.0, asset_type="fund", code="000002", name="某基金C"
        )
        order_a = guard.plan_buy(code="000001", target_amount=1000.0, snapshot=a, cash=10000.0)
        order_c = guard.plan_buy(code="000002", target_amount=1000.0, snapshot=c, cash=10000.0)
        assert order_c.shares > order_a.shares, "C 类免申购费，同样预算应买到更多份额"


class TestPositionLots:
    """L-6：买入批次账本与 FIFO 赎回费的基础契约。"""

    def test_take_lots_is_fifo_and_keeps_remainder(self) -> None:
        recent = date(2026, 3, 1)
        old = date(2025, 12, 1)
        pos = SimPositionState(
            code="009267", asset_type="fund", shares=200.0,
            open_date=old, lots=[(old, 100.0), (recent, 100.0)],
        )
        portions = pos.take_lots(150.0, date(2026, 4, 1))
        assert portions[0][0] == pytest.approx(100.0)
        assert portions[0][1] == (date(2026, 4, 1) - old).days
        assert portions[1][0] == pytest.approx(50.0)
        assert portions[1][1] == (date(2026, 4, 1) - recent).days
        assert pos.lots == [(recent, 50.0)]

    def test_missing_lots_falls_back_to_open_date(self) -> None:
        opened = date(2026, 1, 1)
        pos = SimPositionState(
            code="009267", asset_type="fund", shares=100.0, open_date=opened
        )
        portions = pos.take_lots(40.0, date(2026, 2, 1))
        assert portions == [(40.0, 31)]

    def test_lots_json_roundtrip(self) -> None:
        lots = [(date(2025, 1, 2), 123.45), (date(2026, 3, 4), 67.89)]
        assert lots_from_json(lots_to_json(lots)) == lots

    def test_bad_lots_json_is_empty(self) -> None:
        assert lots_from_json("{bad") == []
        assert lots_from_json(None) == []
        assert lots_from_json('{"not": "a list"}') == []
