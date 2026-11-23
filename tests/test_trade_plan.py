"""回归测试：ATR、头寸规模、可执行订单计划。

这些是**用户拿着去下单的数字**，错了会直接造成亏损，所以必须逐项锁住。
每条公式都注明专业出处（见 docs/TRADING_STANDARDS.md）。

专业依据
--------
* 真实波幅 TR（J. Welles Wilder, 1978）：
      TR = max(H−L, |H−C_prev|, |L−C_prev|)
* 头寸规模（海龟交易法则）：
      单位 = (账户 × 单笔风险%) / (ATR × 每点价值)
* 止损 2N（海龟法则）；中线 2×ATR、短线 1.5×ATR
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.analysis.indicators import (
    a_share_price_limits,
    atr,
    atr_latest,
    atr_percent,
    atr_stop_price,
    position_size,
    price_limit_pct,
    true_range,
)
from app.analysis.order_plan import (
    MIN_STOP_PCT_FUND,
    build_order_plan,
    portfolio_heat,
    scale_to_risk_budget,
)


class TestTrueRange:
    """TR 必须把跳空缺口算进去——只用 High−Low 会低估波动。"""

    def test_textbook_example(self) -> None:
        """手工算例：逐根核对三个候选值的最大值。"""
        high = pd.Series([10.0, 12.0, 11.0])
        low = pd.Series([8.0, 9.0, 10.0])
        close = pd.Series([9.0, 11.0, 10.5])
        tr = true_range(high, low, close)
        assert pd.isna(tr.iloc[0]), "第一根没有前收盘价，必须是 NaN"
        # 第 2 根: max(12-9=3, |12-9|=3, |9-9|=0) = 3
        assert tr.iloc[1] == pytest.approx(3.0)
        # 第 3 根: max(11-10=1, |11-11|=0, |10-11|=1) = 1
        assert tr.iloc[2] == pytest.approx(1.0)

    def test_gap_up_counts_via_prev_close(self) -> None:
        """跳空缺口：High−Low 很小，但 |Low − 前收| 很大 -> TR 取后者。"""
        high = pd.Series([10.0, 20.0])
        low = pd.Series([9.0, 19.5])
        close = pd.Series([9.5, 19.8])
        tr = true_range(high, low, close)
        # 第 2 根: max(20-19.5=0.5, |20-9.5|=10.5, |19.5-9.5|=10) = 10.5
        assert tr.iloc[1] == pytest.approx(10.5)

    def test_missing_high_low_falls_back_to_close_diff(self) -> None:
        """场外基金没有日内高低点 -> 退化为「收盘对收盘的绝对变动」。"""
        close = pd.Series([1.0, 1.05, 1.02])
        tr = true_range(None, None, close)
        assert pd.isna(tr.iloc[0])
        assert tr.iloc[1] == pytest.approx(0.05, abs=1e-9)
        assert tr.iloc[2] == pytest.approx(0.03, abs=1e-9)


class TestATR:
    """ATR 用 Wilder 原始递归平滑，不是简单均线。"""

    def test_seed_is_simple_average_of_first_period(self) -> None:
        """恒定 1.0 的 TR 序列：ATR 应当恒为 1.0（种子 + 递归都成立）。"""
        n = 30
        high = pd.Series([10.5] * n)
        low = pd.Series([9.5] * n)
        close = pd.Series([10.0] * n)
        series = atr(high, low, close, period=14)
        assert series.iloc[:13].isna().all(), "前 13 根应为 NaN"
        assert series.iloc[13] == pytest.approx(1.0)
        assert series.iloc[-1] == pytest.approx(1.0)

    def test_recursive_smoothing_weights_latest_more(self) -> None:
        """出现一根大 TR 后，ATR 应上移但不是直接跳到该值。"""
        n = 30
        high = pd.Series([10.5] * n)
        low = pd.Series([9.5] * n)
        close = pd.Series([10.0] * n)
        # 最后一根制造巨幅波动：H=15, L=9.5, prevC=10 -> TR = max(5.5, 5, 0.5) = 5.5
        high.iloc[-1] = 15.0
        series = atr(high, low, close, period=14)
        prev = series.iloc[-2]
        last = series.iloc[-1]
        assert last > prev
        # Wilder 平滑：(prev*13 + TR)/14
        assert last == pytest.approx((prev * 13 + 5.5) / 14, rel=1e-9)

    def test_too_few_bars_returns_none(self) -> None:
        """**数据不足必须返回 None**——不能给一个瞎猜的止损位。"""
        close = pd.Series([1.0] * 5)
        assert atr_latest(None, None, close) is None
        assert atr_latest(pd.Series([1.1] * 5), pd.Series([0.9] * 5), close) is None

    def test_period_must_be_at_least_two(self) -> None:
        with pytest.raises(ValueError):
            atr(pd.Series([1.0]), pd.Series([1.0]), pd.Series([1.0]), period=1)

    def test_atr_percent(self) -> None:
        assert atr_percent(10.0, 0.2) == pytest.approx(0.02)
        assert atr_percent(0.0, 0.2) is None
        assert atr_percent(10.0, None) is None


class TestPositionSizing:
    """海龟头寸公式：波动大的标的自动买得少，单笔亏损金额恒定。"""

    def test_turtle_formula(self) -> None:
        """权益 2 万、风险 2% = 400 元；每股风险 2 元 -> 200 股。"""
        ps = position_size(equity=20000, risk_pct=0.02, entry=10.0, stop=8.0)
        assert ps.shares == pytest.approx(200)
        assert ps.actual_risk == pytest.approx(400)
        assert ps.amount == pytest.approx(2000)

    def test_high_volatility_buys_less(self) -> None:
        """同样的风险预算，止损距离拉大 -> 买得更少。"""
        narrow = position_size(equity=100000, risk_pct=0.02, entry=10.0, stop=9.5)
        wide = position_size(equity=100000, risk_pct=0.02, entry=10.0, stop=8.0)
        assert wide.shares < narrow.shares
        # 两者的风险金额应接近（这就是"恒定风险"的意义）
        assert wide.actual_risk == pytest.approx(narrow.actual_risk, rel=0.25)

    def test_lot_rounding(self) -> None:
        """A 股必须整手；不能返回 137 股这种数。"""
        ps = position_size(equity=20000, risk_pct=0.02, entry=7.3, stop=6.8, lot_size=100)
        assert ps.shares % 100 == 0

    def test_fund_lot_is_one_share(self) -> None:
        """场外基金按份额，可以买 1 份。"""
        ps = position_size(equity=20000, risk_pct=0.02, entry=1.2, stop=1.15, lot_size=1)
        assert ps.shares == pytest.approx(int(ps.shares))
        assert ps.shares > 0

    def test_amount_budget_caps_position(self) -> None:
        """**金额预算必须能管住合计**——实测三只股票各按 20% 上限买占掉 60%。"""
        ps = position_size(
            equity=155000, risk_pct=0.02, entry=7.4, stop=7.1, amount_budget=7500
        )
        assert ps.amount <= 7500 + 7.4 * 100, "金额不该超过预算加一手误差"

    def test_insufficient_for_one_lot_reports_why(self) -> None:
        """买不起时要**说清是哪一种买不起**，因为处理方式不同。"""
        ps = position_size(equity=20000, risk_pct=0.02, entry=1300.0, stop=1250.0)
        assert ps.shares == 0
        assert "不足 1 手" in ps.note
        assert ps.ok is False

    def test_invalid_params(self) -> None:
        assert position_size(equity=0, risk_pct=0.02, entry=10, stop=9).shares == 0
        assert position_size(equity=1000, risk_pct=0.02, entry=10, stop=10).shares == 0

    def test_stop_above_entry_is_handled(self) -> None:
        """止损价高于入场价（做空逻辑）时用绝对值算风险，不该出负数。"""
        ps = position_size(equity=20000, risk_pct=0.02, entry=8.0, stop=10.0)
        assert ps.risk_per_share == pytest.approx(2.0)
        assert ps.shares > 0


class TestASharePriceLimits:
    """A 股涨跌停：止损价低于跌停价会**永远不触发**。"""

    @pytest.mark.parametrize(
        "code,name,expected_low",
        [
            ("600000", "浦发银行", 9.0),   # 主板 ±10%
            ("000001", "平安银行", 9.0),
            ("300750", "宁德时代", 8.0),   # 创业板 ±20%
            ("688111", "金山办公", 8.0),   # 科创板 ±20%
        ],
    )
    def test_board_limits(self, code: str, name: str, expected_low: float) -> None:
        low, _high = a_share_price_limits(10.0, code, name)
        assert low == pytest.approx(expected_low)

    def test_st_has_five_percent(self) -> None:
        low, high = a_share_price_limits(10.0, "600000", "ST某某")
        assert low == pytest.approx(9.5)
        assert high == pytest.approx(10.5)

    @pytest.mark.parametrize(
        "code,name,expected",
        [
            ("600000", "浦发银行", 0.10),
            ("000001", "平安银行", 0.10),
            ("300750", "宁德时代", 0.20),
            ("301000", "创业板新股", 0.20),
            ("688111", "金山办公", 0.20),
            ("830799", "北交所老股", 0.30),
            ("920001", "北交所新股", 0.30),  # L-23：920 段不能被当主板
            ("600000", "ST某某", 0.05),
            ("600000", "*ST某某", 0.05),
            ("600000", "BEST科技", 0.10),  # L-23：拉丁字母子串不是 ST
            ("300750", "ST宁德", 0.20),  # 创业板 ST 仍是 20%
        ],
    )
    def test_price_limit_pct_by_board(self, code: str, name: str, expected: float) -> None:
        assert price_limit_pct(code, name) == pytest.approx(expected)

    def test_bse_920_has_30_percent_limits(self) -> None:
        low, high = a_share_price_limits(10.0, "920001", "北交所新股")
        assert low == pytest.approx(7.0)
        assert high == pytest.approx(13.0)

    def test_latin_st_substring_is_not_treated_as_st(self) -> None:
        """L-23：`"ST" in name` 会把 "BEST" 之类的名称误判成 ST ±5%。"""
        low, _high = a_share_price_limits(10.0, "600000", "BEST科技")
        assert low == pytest.approx(9.0)

    def test_atr_stop_helper(self) -> None:
        assert atr_stop_price(10.0, 1.0, multiple=2.0) == pytest.approx(8.0)


def _bars(closes: list[float], spread: float = 0.02) -> pd.DataFrame:
    """构造一段行情：高低点围绕收盘价，便于验证 ATR 与价格档位。"""
    frame = pd.DataFrame({"close": closes})
    frame["high"] = frame["close"] * (1 + spread)
    frame["low"] = frame["close"] * (1 - spread)
    return frame


class TestOrderPlan:
    """订单计划：每条推荐都要给出可直接下单的价格。"""

    def test_generates_all_required_price_levels(self) -> None:
        """用户要的「什么价格买入、什么价格卖出」必须齐全。"""
        bars = _bars([10.0 + i * 0.02 for i in range(60)])
        plan = build_order_plan(
            code="600000",
            name="浦发银行",
            asset_type="stock",
            bars=bars,
            as_of=date(2026, 10, 15),
            equity=155000,
            cash=30000,
            score=70,
        )
        assert plan.entry_trigger > 0
        assert plan.entry_limit > 0
        assert plan.stop_price > 0
        assert len(plan.take_profit) >= 2, "至少两档止盈"
        assert plan.shares > 0
        assert plan.risk_amount > 0
        assert "跟踪止盈" in plan.trailing_stop_note

    def test_pullback_entry_is_below_last_price(self) -> None:
        """默认回调买入：触发价应当**低于**现价（等回踩，不追高）。"""
        bars = _bars([10.0 + i * 0.05 for i in range(60)])
        plan = build_order_plan(
            code="600000", name="x", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=100000, cash=50000,
        )
        assert plan.entry_style == "pullback"
        assert plan.entry_trigger < plan.last_price

    def test_stop_is_below_entry(self) -> None:
        bars = _bars([10.0 + i * 0.02 for i in range(60)])
        plan = build_order_plan(
            code="600000", name="x", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=100000, cash=50000,
        )
        assert plan.stop_price < plan.entry_limit

    def test_take_profit_above_entry(self) -> None:
        bars = _bars([10.0 + i * 0.02 for i in range(60)])
        plan = build_order_plan(
            code="600000", name="x", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=100000, cash=50000,
        )
        for tp in plan.take_profit:
            assert tp.price > plan.entry_limit

    def test_low_volatility_gets_stop_floor(self) -> None:
        """**这是实测踩到的坑**：债券基金 ATR 只有 0.04%，
        1.5×ATR 止损离入场 0.10%，任何正常波动都会打掉。

        现在有百分比下限，止损不会落进噪音里。
        容差 0.1%：价格取整到 3 位小数，1.2 元的标的相对误差可达 0.04%。
        """
        # 极其平稳的净值序列（模拟债券基金）
        closes = [1.2 + i * 0.00001 for i in range(60)]
        bars = pd.DataFrame({"close": closes})  # 无 high/low -> 基金口径
        plan = build_order_plan(
            code="009267", name="债券基金", asset_type="fund", bars=bars,
            as_of=date(2026, 10, 15), equity=100000, cash=50000,
        )
        distance = abs(plan.entry_limit - plan.stop_price) / plan.entry_limit
        assert distance >= MIN_STOP_PCT_FUND * 0.999, (
            f"止损距离 {distance:.4%} 明显小于下限 {MIN_STOP_PCT_FUND:.1%}"
        )
        assert "低于最小止损距离" in plan.stop_basis, "应说明触发了下限"

    def test_take_profit_also_has_floor(self) -> None:
        """止盈也必须有下限：2×ATR = 0.07% 的"止盈"扣掉申赎费什么都不剩。"""
        closes = [1.2 + i * 0.00001 for i in range(60)]
        bars = pd.DataFrame({"close": closes})
        plan = build_order_plan(
            code="009267", name="债券基金", asset_type="fund", bars=bars,
            as_of=date(2026, 10, 15), equity=100000, cash=50000,
        )
        first_tp = plan.take_profit[0].price / plan.entry_limit - 1
        assert first_tp >= MIN_STOP_PCT_FUND * 0.999, (
            f"首止盈 {first_tp:.4%} 明显小于最小止损距离 {MIN_STOP_PCT_FUND:.1%}"
        )
        # 盈亏比不该低于 0.99（下限保证了它接近 1）
        assert plan.risk_reward is not None
        assert plan.risk_reward >= 0.98

    def test_risk_reward_is_reported(self) -> None:
        bars = _bars([10.0 + i * 0.05 for i in range(60)])
        plan = build_order_plan(
            code="600000", name="x", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=100000, cash=50000,
        )
        assert plan.risk_reward is not None
        assert plan.risk_reward > 0

    def test_insufficient_bars_is_blocked_not_guessed(self) -> None:
        """行情不足时**必须 blocked**，不能编一个价格出来。"""
        bars = _bars([10.0] * 5)
        plan = build_order_plan(
            code="600000", name="x", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=100000, cash=50000,
        )
        assert plan.blocked
        assert plan.shares == 0
        assert plan.tradable is False

    def test_expensive_stock_blocked_for_small_account(self) -> None:
        """贵州茅台：2 万元账户买不起一手 -> blocked 且说明原因。"""
        bars = _bars([1300.0 + i for i in range(60)])
        plan = build_order_plan(
            code="600519", name="贵州茅台", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=20000, cash=20000,
        )
        assert plan.shares == 0
        assert "不足 1 手" in plan.blocked

    def test_render_lines_contains_actionable_numbers(self) -> None:
        """渲染出的文本要能直接抄进条件单。"""
        bars = _bars([10.0 + i * 0.05 for i in range(60)])
        plan = build_order_plan(
            code="600000", name="浦发银行", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=100000, cash=50000,
        )
        text = "\n".join(plan.render_lines())
        for key in ("触发价", "止损价", "止盈", "数量", "盈亏比"):
            assert key in text, f"缺少 {key}"

    def test_budget_limits_share_count(self) -> None:
        """金额预算必须能限制股数（否则多只标的合计会超预算）。"""
        bars = _bars([10.0 + i * 0.02 for i in range(60)])
        plan = build_order_plan(
            code="600000", name="x", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=100000,
            amount_budget=5000,
        )
        assert plan.amount <= 5000 + 10 * 100


class TestPortfolioRiskBudget:
    """组合风险预算：回答"会不会亏超我能接受的"。"""

    @staticmethod
    def _plan(risk_amount: float, shares: float = 100.0) -> object:
        from app.analysis.order_plan import OrderPlan

        p = OrderPlan(
            code="x", name="x", asset_type="stock", action="buy",
            last_price=10.0, as_of=date(2026, 10, 15),
        )
        p.shares = shares
        p.entry_limit = 10.0
        p.stop_price = 9.0
        p.risk_amount = risk_amount
        p.risk_pct = risk_amount / 100000
        return p

    def test_heat_sums_risk(self) -> None:
        plans = [self._plan(1000), self._plan(2000)]
        heat = portfolio_heat(plans, equity=100000, limit=0.16)
        assert heat.total_risk == pytest.approx(3000)
        assert heat.total_risk_pct == pytest.approx(0.03)
        assert heat.over_limit is False
        assert heat.headroom == pytest.approx(0.13)

    def test_over_limit_detected(self) -> None:
        plans = [self._plan(10000), self._plan(10000)]
        heat = portfolio_heat(plans, equity=100000, limit=0.16)
        assert heat.over_limit is True
        assert heat.headroom < 0

    def test_scale_down_brings_within_budget(self) -> None:
        """超预算时按比例缩减，缩完必须合规。"""
        plans = [self._plan(10000, shares=1000), self._plan(10000, shares=1000)]
        scaled, note = scale_to_risk_budget(plans, equity=100000, limit=0.16)
        heat = portfolio_heat(scaled, equity=100000, limit=0.16)
        assert heat.total_risk_pct <= 0.16 + 1e-9
        assert "超预算" in note

    def test_no_scaling_when_within_budget(self) -> None:
        plans = [self._plan(1000, shares=1000)]
        scaled, note = scale_to_risk_budget(plans, equity=100000, limit=0.16)
        assert note == ""
        assert scaled[0].shares == pytest.approx(1000)

    def test_scaling_keeps_lot_multiples(self) -> None:
        """缩到非整手会让下单失败——必须保持整百。"""
        plans = [self._plan(20000, shares=1000)]
        scaled, _ = scale_to_risk_budget(plans, equity=100000, limit=0.16)
        assert scaled[0].shares % 100 == 0


class TestOrderPlanAssetTypeRules:
    """M-2/M-3/M-4：交易所规则与场外基金规则的显式分流、计划实盘可用性。"""

    def test_stock_quotes_rounded_to_tick(self) -> None:
        """M-2：股票报价必须落在 0.01 tick 上（12.3 元不能出现 12.345）。"""
        bars = _bars([12.3 + i * 0.01 for i in range(60)])
        plan = build_order_plan(
            code="600000", name="浦发银行", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=30000,
        )
        for price in (plan.entry_trigger, plan.entry_limit, plan.stop_price):
            assert price == pytest.approx(round(price, 2), abs=1e-9), (
                f"股票价 {price} 不是 0.01 的整数倍（tick 违规，抄进条件单会被拒）"
            )

    def test_etf_quotes_rounded_to_etf_tick(self) -> None:
        """M-2：ETF 报价必须落在 0.001 tick 上。"""
        bars = _bars([4.0 + i * 0.002 for i in range(60)])
        plan = build_order_plan(
            code="510300", name="沪深300ETF", asset_type="etf", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=30000,
        )
        for price in (plan.entry_trigger, plan.entry_limit, plan.stop_price):
            assert price == pytest.approx(round(price, 3), abs=1e-9), (
                f"ETF 价 {price} 不是 0.001 的整数倍"
            )

    def test_fund_quotes_keep_nav_precision(self) -> None:
        """M-2：场外基金保持净值 4 位精度。"""
        bars = _bars([1.0438 + i * 0.0002 for i in range(60)])
        plan = build_order_plan(
            code="009267", name="某债基", asset_type="fund", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=30000,
        )
        assert plan.stop_price == pytest.approx(round(plan.stop_price, 4), abs=1e-9)

    def test_fund_uses_explicit_1_5_atr_multiple(self) -> None:
        """L-25：基金 1.5×ATR 是有名字的常量，不是 ETF 短止损的副作用。"""
        bars = _bars([1.0438 + i * 0.0002 for i in range(60)])
        plan = build_order_plan(
            code="009267", name="某债基", asset_type="fund", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=30000,
            holding_mode="trading",
        )
        assert plan.stop_basis.startswith("1.5×ATR")

    def test_trailing_stop_declares_not_pre_hangable(self) -> None:
        """M-3：跟踪止盈必须说明"依赖未来最高价、无法预挂固定价"。"""
        bars = _bars([10.0 + i * 0.02 for i in range(60)])
        plan = build_order_plan(
            code="600000", name="浦发银行", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=30000,
        )
        assert "跟踪止盈" in plan.trailing_stop_note
        assert "无法" in plan.trailing_stop_note and "最高价" in plan.trailing_stop_note, (
            "跟踪止盈依赖未来最高价，客观上无法预挂固定价条件单——计划必须说清"
        )

    def test_take_profit_ladder_has_concrete_shares(self) -> None:
        """M-3：止盈阶梯每档都要给出具体份数（条件单必填项）。"""
        bars = _bars([10.0 + i * 0.02 for i in range(60)])
        plan = build_order_plan(
            code="600000", name="浦发银行", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=30000,
        )
        assert plan.shares > 0
        for level in plan.take_profit:
            assert "本档约" in level.note, f"止盈档位缺具体份数：{level.note}"
        # 股票按整手给份数
        for level in plan.take_profit:
            digits = level.note.split("本档约")[1]
            assert "股" in digits, "交易所标的应按整手给份数"

    def test_add_only_tops_up_to_target(self) -> None:
        """M-4：加仓只补到目标仓位的差额，不把完整头寸再叠一遍。"""
        bars = _bars([10.0 + i * 0.02 for i in range(60)])
        base = build_order_plan(
            code="600000", name="浦发银行", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=30000,
        )
        assert base.shares > 0
        # 已持有目标仓位的一半 -> add 只应补差额
        held = base.shares / 2
        plan = build_order_plan(
            code="600000", name="浦发银行", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=30000,
            action="add", current_shares=held,
        )
        assert plan.shares == pytest.approx(base.shares - held, abs=1e-6), (
            "加仓量应为 目标仓位 − 已持有，而不是完整风险头寸（会突破单标的上限）"
        )

    def test_add_blocked_when_already_at_target(self) -> None:
        """M-4：已达目标仓位时明确说"无需加仓"，而不是静默叠仓。"""
        bars = _bars([10.0 + i * 0.02 for i in range(60)])
        base = build_order_plan(
            code="600000", name="浦发银行", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=30000,
        )
        plan = build_order_plan(
            code="600000", name="浦发银行", asset_type="stock", bars=bars,
            as_of=date(2026, 10, 15), equity=155000, cash=30000,
            action="add", current_shares=base.shares * 2,
        )
        assert plan.blocked, "已超目标仓位必须给出明确说明"
        assert "无需加仓" in plan.blocked


class TestSellPlansHaveNoBuySidePrices:
    """L-3：减仓/清仓是卖出计划，不应携带买入侧触发价/止损/止盈。

    回归背景：`build_order_plan` 之前对 reduce/exit 也完整计算了买入侧
    ATR 止损与止盈阶梯，只靠渲染层的 action 分支隐藏。一旦落库或走
    JSON API，这些"从没打算执行"的价格就会暴露给下游。
    """

    @pytest.mark.parametrize("action", ["reduce", "exit"])
    def test_sell_plan_has_no_buy_side_levels(self, action: str) -> None:
        bars = _bars([10.0 + i * 0.02 for i in range(60)])
        plan = build_order_plan(
            code="510300", name="沪深300ETF", asset_type="etf", bars=bars,
            as_of=date(2026, 10, 15), equity=100000, cash=None,
            action=action, current_shares=5000,
        )
        assert plan.last_price > 0
        assert plan.entry_trigger == 0.0
        assert plan.entry_limit == 0.0
        assert plan.stop_price == 0.0
        assert plan.take_profit == []
        assert plan.risk_reward is None
        assert plan.stop_basis == "卖出计划不适用买入止损/止盈"
        assert any("卖出计划" in r for r in plan.risks)

        text = "\n".join(plan.render_lines())
        assert "① 买入方式" not in text
        assert "② 止损价" not in text
        assert "③ 止盈" not in text


class TestPortfolioHeatIncludesHoldings:
    """M-5：组合风险预算必须含**现有持仓**的止损风险。

    回归背景：`portfolio_heat` 只统计新推荐，持仓风险完全不计入——
    "同时被打掉亏多少"系统性偏小，持仓越多偏差越大。
    """

    @staticmethod
    def _holding(code: str, price: float, shares: float, stop: float):
        from app.analysis.trade_plan import HoldingAction

        action = HoldingAction(
            code=code, name=code, asset_type="etf", action="reduce", reason="测试",
            current_shares=shares, current_price=price, current_weight=0.2,
            target_weight=0.1,
        )
        action.plan = build_order_plan(
            code=code, name=code, asset_type="etf",
            bars=_bars([10.0 + i * 0.02 for i in range(60)]),
            as_of=date(2026, 10, 15), equity=100000, cash=50000,
            action="reduce", current_shares=shares,
        )
        # 强制一个已知止损价，便于精确断言
        action.plan.stop_price = stop
        return action

    def test_holdings_risk_added_to_total(self) -> None:
        from app.analysis.trade_plan import _add_holdings_risk

        heat = portfolio_heat([], equity=100000, limit=0.16)
        assert heat.total_risk == 0.0

        holdings = [self._holding("510300", price=4.0, shares=5000, stop=3.7)]
        missing = _add_holdings_risk(heat, holdings, equity=100000)

        assert missing == 0
        # 5000 × (4.0 − 3.7) = 1500 元 = 1.5%
        assert heat.total_risk == pytest.approx(1500.0)
        assert heat.holdings_risk_pct == pytest.approx(0.015)
        assert heat.new_risk_pct == 0.0

    def test_holding_without_plan_is_estimated_not_skipped(self) -> None:
        """F04-3：没有止损计划的持仓**不能跳过**，要按代理估算并标注。"""
        from app.analysis.trade_plan import HoldingAction, _add_holdings_risk

        heat = portfolio_heat([], equity=100000, limit=0.16)
        blank = HoldingAction(
            code="009267", name="债基", asset_type="fund", action="hold",
            reason="维持", current_shares=1000, current_price=1.2,
            current_weight=0.1, target_weight=0.1,
        )
        estimated = _add_holdings_risk(heat, [blank], equity=100000)
        assert estimated == 1, "没有止损计划的持仓必须如实计入'估算'桶"
        assert len(heat.holdings) == 1
        code, risk, pct, is_estimated = heat.holdings[0]
        assert code == "009267"
        assert is_estimated is True
        # 市值 1200 元 × 代理 0.15 = 180 元
        assert risk == pytest.approx(180.0)
        assert pct == pytest.approx(0.0018)
        assert heat.estimated_risk_pct == pytest.approx(0.0018)

    def test_over_limit_detected_with_holdings(self) -> None:
        """新开仓未超限、但加上持仓后超限 -> 必须判超限。"""
        from app.analysis.trade_plan import _add_holdings_risk

        plan = build_order_plan(
            code="600000", name="浦发银行", asset_type="stock",
            bars=_bars([10.0 + i * 0.02 for i in range(60)]),
            as_of=date(2026, 10, 15), equity=100000, cash=50000,
        )
        heat = portfolio_heat([plan], equity=100000, limit=0.16)
        before = heat.over_limit
        holdings = [self._holding("510300", price=4.0, shares=15000, stop=3.0)]
        _add_holdings_risk(heat, holdings, equity=100000)
        # 持仓风险 15000×1.0 = 15000 元 = 15%，加上新开仓 ~1.4% -> 超 16% 上限
        assert heat.over_limit is True
        assert before is False, "只有新开仓时不应超限（否则本用例没有区分度）"
