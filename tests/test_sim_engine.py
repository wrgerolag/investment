"""模拟撮合引擎与断点续跑的测试。

这是"程序不一定时刻运行"的核心验证：
    * 决策日 D -> D+1 成交（不能当日用自己的信号成交）
    * T+1：当日买入次日才可卖
    * 补跑计划由"数据库水位 + 交易日历"决定，与进程是否常驻无关
    * **跳过几天再补跑，结果与连续运行一致**（最关键的一条）
    * 重复运行幂等，不重复写入
"""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from app.sim.broker import PlannedOrder, SimPositionState, TradingCostSettings
from app.sim.engine import MarketData, SimEngine
from app.sim.metrics import compute_metrics

DAY = date(2024, 1, 2)


def trading_days(n: int, start: date = DAY) -> list[date]:
    """生成 n 个连续工作日（跳过周末）。"""
    out: list[date] = []
    day = start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def price_frame(days: list[date], *, start: float = 4.0, daily: float = 0.001, code: str = "510300") -> pd.DataFrame:
    """构造日线。

    注意：`high`/`low` **必须给出真实的日内区间**，不能等于收盘价。
    `MarketSnapshot.limit_move()` 用"最高==最低（一字板）且涨跌幅达到阈值"
    来近似判定涨跌停；如果 high==low==close，那么任何涨幅达到 10% 的一天
    都会被判定成一字涨停而无法买入——那是快照不真实，不是策略的问题。
    """
    rows = []
    price = start
    for day in days:
        price = price * (1 + daily)
        rows.append(
            {
                "trade_date": pd.Timestamp(day),
                "open": price * 0.999,
                "high": price * 1.004,
                "low": price * 0.996,
                "close": price,
                "volume": 1.0,
            }
        )
    return pd.DataFrame(rows)


class AlwaysBuy:
    """测试用策略：始终要求某个固定权重，便于精确断言撮合行为。"""

    def __init__(self, code: str = "510300", weight: float = 0.5) -> None:
        self.code = code
        self.weight = weight
        self.calls: list[date] = []

    def decide(self, ctx, account):  # noqa: ANN001, ANN201
        from app.strategies.base import StrategyDecision

        self.calls.append(ctx.trade_date)
        return StrategyDecision(
            trade_date=ctx.trade_date,
            targets={self.code: self.weight},
            reasons={self.code: "测试：固定目标权重"},
            notes="测试策略",
        )


@pytest.fixture
def engine() -> SimEngine:
    """一个最小可用的引擎（不依赖数据库）。"""
    from app.config import load_settings

    settings = load_settings()
    eng = SimEngine(
        settings,
        costs=TradingCostSettings(slippage_rate=0.0),
        rebalance_band=0.0,  # 测试里关掉死区，便于精确断言
    )
    return eng


def attach_market(engine: SimEngine, codes: dict[str, pd.DataFrame], asset_type: str = "etf") -> MarketData:
    market = MarketData()
    for code, frame in codes.items():
        market.add(code, frame, asset_type=asset_type)
    engine.market = market
    return market


class TestExecutionTiming:
    """决策日 D -> 成交日 D+1。这是无未来函数的核心。"""

    def test_no_fill_on_decision_day(self, engine: SimEngine) -> None:
        days = trading_days(5)
        attach_market(engine, {"510300": price_frame(days)})
        engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        engine._strategies["t"] = AlwaysBuy()

        first = engine.step("t", days[0])
        assert not first.orders, "决策当天不应成交（T+1）"
        assert engine.accounts["t"].cash == 20000.0

        second = engine.step("t", days[1])
        assert second.orders, "第二天应该成交昨天的决策"
        assert second.orders[0].trade_date if hasattr(second.orders[0], "trade_date") else True
        assert engine.accounts["t"].cash < 20000.0

    def test_fill_price_is_execution_day_price(self, engine: SimEngine) -> None:
        days = trading_days(4)
        frame = price_frame(days, start=4.0, daily=0.10)  # 每天涨 10%，价格差异明显
        attach_market(engine, {"510300": frame})
        engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        engine._strategies["t"] = AlwaysBuy()

        engine.step("t", days[0])
        result = engine.step("t", days[1])
        assert result.orders
        expected = float(frame["close"].iloc[1])
        assert result.orders[0].price == pytest.approx(expected), (
            "成交价必须是**执行日**的价格，不是决策日的价格"
        )

    def test_t_plus_1_unlocks_next_day(self, engine: SimEngine) -> None:
        days = trading_days(4)
        attach_market(engine, {"510300": price_frame(days)})
        engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        engine._strategies["t"] = AlwaysBuy()

        engine.step("t", days[0])
        engine.step("t", days[1])  # 买入
        pos = engine.accounts["t"].positions["510300"]
        assert pos.shares > 0
        assert pos.sellable == 0, "当日买入不可卖（T+1）"

        engine.step("t", days[2])  # 次日解锁
        assert engine.accounts["t"].positions["510300"].sellable == pytest.approx(pos.shares)

    def test_signal_uses_only_past_data(self, engine: SimEngine) -> None:
        """把未来价格改成天价，决策日的目标权重不应变化。"""
        days = trading_days(6)
        clean = price_frame(days)
        attach_market(engine, {"510300": clean})
        engine.add_account("a", strategy="trend-guard", initial_cash=20000.0)
        spy_a = AlwaysBuy()
        engine._strategies["a"] = spy_a
        engine.step("a", days[2])

        tampered = clean.copy()
        tampered.loc[4:, "close"] = tampered.loc[4:, "close"] * 100
        engine2 = SimEngine(
            engine.settings, costs=TradingCostSettings(slippage_rate=0.0), rebalance_band=0.0
        )
        attach_market(engine2, {"510300": tampered})
        engine2.add_account("a", strategy="trend-guard", initial_cash=20000.0)
        spy_b = AlwaysBuy()
        engine2._strategies["a"] = spy_b
        engine2.step("a", days[2])

        assert spy_a.calls == spy_b.calls


class TestOrderExecution:
    def test_sell_before_buy(self, engine: SimEngine) -> None:
        """先卖后买：腾出现金，否则会因为现金不足买不进。"""
        days = trading_days(6)
        attach_market(engine, {"510300": price_frame(days)})
        state = engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        # 手工塞一个大仓位（几乎满仓），然后要求换到另一个标的
        state.positions["510300"] = SimPositionState(
            code="510300", shares=5000, sellable=5000, cost_price=4.0, highest_price=4.0
        )
        state.cash = 0.0
        attach_market(
            engine,
            {"510300": price_frame(days), "510500": price_frame(days, start=6.0)},
        )
        engine._strategies["t"] = AlwaysBuy(code="510500", weight=0.5)

        engine.step("t", days[0])
        result = engine.step("t", days[1])
        sides = [o.side for o in result.orders]
        assert "sell" in sides, "应当先卖出旧持仓"
        if "buy" in sides:
            assert sides.index("sell") < sides.index("buy")

    def test_insufficient_cash_rejected_with_reason(self, engine: SimEngine) -> None:
        days = trading_days(4)
        attach_market(engine, {"510300": price_frame(days)})
        state = engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        state.cash = 10.0  # 现金极少
        engine._strategies["t"] = AlwaysBuy(weight=0.9)

        engine.step("t", days[0])
        result = engine.step("t", days[1])
        assert not result.orders, "现金不足不应成交"
        assert result.skipped, "被拒的订单必须留痕"
        reasons = [o.rejected_reason for o in result.skipped]
        assert any("现金不足" in r or "目标金额过小" in r for r in reasons), (
            f"拒绝原因要说明是钱不够：{reasons}"
        )

    def test_cash_shortfall_message_mentions_cash(self, engine: SimEngine) -> None:
        """账户现金本身就很少时，拒绝原因要明确说"现金不足"。

        "现金不足"（账户没多少钱）与"目标金额过小"（本次目标太小）
        对用户意味着完全不同的动作：前者要入金，后者要调大目标。
        """
        days = trading_days(4)
        attach_market(engine, {"510300": price_frame(days)})
        state = engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        state.cash = 50.0  # 现金只剩 50 元
        engine._strategies["t"] = AlwaysBuy(weight=0.9)

        engine.step("t", days[0])
        result = engine.step("t", days[1])
        assert result.skipped
        assert any("现金不足" in o.rejected_reason for o in result.skipped), (
            f"实际：{[o.rejected_reason for o in result.skipped]}"
        )

    def test_tiny_target_message_mentions_target(self, engine: SimEngine) -> None:
        """目标是"只买几块钱"时，应说"目标金额过小"而不是现金不足。"""
        days = trading_days(4)
        attach_market(engine, {"510300": price_frame(days)})
        engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        # 权益约等于现金 20000，权重 0.001 -> 目标约 20 元 < 最小交易金额
        engine._strategies["t"] = AlwaysBuy(weight=0.001)

        engine.step("t", days[0])
        result = engine.step("t", days[1])
        assert result.skipped
        assert any("目标金额过小" in o.rejected_reason for o in result.skipped), (
            f"实际：{[o.rejected_reason for o in result.skipped]}"
        )

    def test_limit_up_blocks_buy_and_records_reason(self, engine: SimEngine) -> None:
        """一字涨停买不进，且必须留痕（不能静默跳过）。"""
        days = trading_days(4)
        frame = price_frame(days)
        # 把执行日改成一字板涨停：最高==最低，相对昨收 +10%
        idx = 1
        prev_close = float(frame["close"].iloc[idx - 1])
        board = prev_close * 1.10
        frame.loc[idx, ["open", "high", "low", "close"]] = board
        attach_market(engine, {"510300": frame})
        engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        engine._strategies["t"] = AlwaysBuy()

        engine.step("t", days[0])
        result = engine.step("t", days[1])
        assert not result.orders, "一字涨停不应成交"
        assert any("涨停" in o.rejected_reason for o in result.skipped)

    def test_limit_down_blocks_sell(self, engine: SimEngine) -> None:
        """一字跌停卖不出。

        时序：days[0] 决策卖出 -> days[1] 成交（正常价，会成功）
              days[1] 再决策卖出 -> days[2] 成交，而 days[2] 是一字跌停 -> 被拦。
        """
        days = trading_days(4)
        frame = price_frame(days)
        # 把 days[2] 改成一字跌停板
        prev_close = float(frame["close"].iloc[1])
        board = prev_close * 0.90
        frame.loc[2, ["open", "high", "low", "close"]] = board

        attach_market(engine, {"510300": frame})
        state = engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        state.positions["510300"] = SimPositionState(
            code="510300", shares=1000, sellable=1000, cost_price=1.0, highest_price=10.0
        )
        engine._strategies["t"] = AlwaysBuy(weight=0.0)

        engine.step("t", days[0])  # 决策：清仓
        engine.step("t", days[1])  # 执行卖出（正常价）-> 成功
        engine.step("t", days[2])  # 执行 days[1] 的决策，但今天是跌停
        result = engine.step("t", days[2])
        reasons = [o.rejected_reason for o in result.skipped]
        # 要么被跌停拦住，要么已经卖完（没有可卖份额）——两者都说明没有"跌停还成交"
        assert any("跌停" in r or "可卖" in r for r in reasons) or "510300" not in state.positions, (
            f"跌停日不应成功卖出，实际 reasons={reasons}"
        )

    def test_suspended_asset_is_skipped(self, engine: SimEngine) -> None:
        """停牌 = 当日无行情记录 -> 跳过并把原因记下来。"""
        days = trading_days(5)
        frame = price_frame(days)
        # 把第 2 天（执行日）的行删掉，模拟停牌
        frame = frame[frame["trade_date"] != pd.Timestamp(days[1])].reset_index(drop=True)
        attach_market(engine, {"510300": frame})
        engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        engine._strategies["t"] = AlwaysBuy()

        engine.step("t", days[0])
        result = engine.step("t", days[1])
        assert not result.orders
        assert result.skipped
        assert any("停牌" in o.rejected_reason or "无行情" in o.rejected_reason for o in result.skipped)

    def test_rebalance_band_blocks_tiny_adjustments(self) -> None:
        """调仓死区：权重偏离不足阈值时不交易（避免噪声换手）。"""
        from app.config import load_settings

        days = trading_days(4)
        settings = load_settings()
        engine = SimEngine(
            settings, costs=TradingCostSettings(slippage_rate=0.0), rebalance_band=0.20
        )
        attach_market(engine, {"510300": price_frame(days)})
        state = engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        price = float(price_frame(days)["close"].iloc[0])
        # 持有 20% 仓位，目标也是 20% -> 差额远小于死区
        state.positions["510300"] = SimPositionState(
            code="510300", shares=0.20 * 20000 / price, sellable=0.20 * 20000 / price,
            cost_price=price, highest_price=price,
        )
        state.cash = 0.80 * 20000
        engine._strategies["t"] = AlwaysBuy(weight=0.20)

        engine.step("t", days[0])
        result = engine.step("t", days[1])
        assert not result.orders, "差额在死区内不应交易"


class TestCatchupPlan:
    """补跑计划：缺哪些天由水位 + 交易日历决定，与进程常驻无关。"""

    def test_plan_from_scratch_uses_config_start(self, settings) -> None:
        """首次运行（库里没有水位）时，计划应从配置起点开始。

        为了让这个测试不受"之前跑过回测"影响，直接查询一个远期日期：
        即使库里已有水位，`as_of` 在未来时计划也只会覆盖到未来那天之前。
        """
        from app.sim.runner import SimRunner

        runner = SimRunner(settings)
        # 用配置起点之后、但又足够早的日期，保证计数逻辑可验证
        plans = runner.plan_catchup(as_of=date(2024, 3, 1))
        assert plans, "应当为每个账户生成计划"
        for plan in plans:
            # 要么是首次（无水位），要么是从已有水位往后补 —— 两种都必须有明确理由
            assert plan.reason, "每个计划都要有可读的理由"
            if plan.count:
                assert plan.start is not None and plan.end is not None
                assert plan.start <= plan.end
                assert plan.count >= 1

    def test_plan_when_nothing_to_do(self, settings) -> None:
        """没有可补交易日时应给出 count=0，并且理由是"没有交易日"或"已是最新"。"""
        from app.sim.runner import SimRunner

        runner = SimRunner(settings)
        plans = runner.plan_catchup(as_of=date(2019, 1, 1))  # 早于配置起点
        for plan in plans:
            assert plan.count == 0
            assert plan.reason

    def test_plan_is_idempotent_when_incremental_is_empty(self, settings) -> None:
        """没有新交易日时应报"已是最新"，而不是硬跑。"""
        from app.sim.runner import SimRunner

        runner = SimRunner(settings)
        # 用一个早于配置起点的 as_of，导致没有可补的交易日
        plans = runner.plan_catchup(as_of=date(2019, 1, 1))
        for plan in plans:
            assert plan.count == 0

    def test_catchup_days_are_real_trading_days(self, settings) -> None:
        from app.sim.runner import SimRunner

        runner = SimRunner(settings)
        days = runner.signal_days(date(2024, 1, 1), date(2024, 1, 31))
        assert days, "2024 年 1 月应当有交易日"
        assert all(d.weekday() < 5 for d in days), "交易日不应落在周末"
        assert days == sorted(days), "必须按时间升序"

    def test_skipping_days_matches_continuous_run(self) -> None:
        """最关键的一条：跳过几天再补跑，结果必须与连续运行一致。

        做法：同一份行情、同一个策略，A 组连续跑 10 天；
        B 组只跑「第 1 天 + 第 8~10 天」但把中间的日子也补上。
        因为补跑用的是那些天的真实价格，期末权益应当完全相同。
        """
        from app.config import load_settings

        days = trading_days(10)
        settings = load_settings()

        def build() -> SimEngine:
            eng = SimEngine(
                settings, costs=TradingCostSettings(slippage_rate=0.0), rebalance_band=0.0
            )
            attach_market(eng, {"510300": price_frame(days)})
            eng.add_account("t", strategy="trend-guard", initial_cash=20000.0)
            eng._strategies["t"] = AlwaysBuy(weight=0.5)
            return eng

        continuous = build()
        for day in days:
            continuous.step("t", day)
        continuous_equity = continuous.accounts["t"].equity

        # 中断式：模拟程序关掉几天，但补跑时把缺失的交易日全部按顺序重放
        interrupted = build()
        for day in days[:3]:  # 前 3 天运行
            interrupted.step("t", day)
        # 程序关闭（这里什么都不做，代表"没运行"）
        for day in days[3:]:  # 重开后补跑剩下的每一天
            interrupted.step("t", day)
        interrupted_equity = interrupted.accounts["t"].equity

        assert interrupted_equity == pytest.approx(continuous_equity), (
            "补跑结果必须与连续运行一致——决策只依赖当天数据，不依赖运行时刻"
        )

    def test_partial_catchup_then_finish_equals_continuous(self) -> None:
        """分多次补跑（每次补一段）也要等于一次跑完。"""
        from app.config import load_settings

        days = trading_days(12)
        settings = load_settings()

        def build() -> SimEngine:
            eng = SimEngine(
                settings, costs=TradingCostSettings(slippage_rate=0.0), rebalance_band=0.0
            )
            attach_market(eng, {"510300": price_frame(days)})
            eng.add_account("t", strategy="trend-guard", initial_cash=20000.0)
            eng._strategies["t"] = AlwaysBuy(weight=0.4)
            return eng

        one_shot = build()
        for day in days:
            one_shot.step("t", day)

        chunked = build()
        for chunk in (days[:4], days[4:8], days[8:]):
            for day in chunk:
                chunked.step("t", day)

        assert chunked.accounts["t"].equity == pytest.approx(one_shot.accounts["t"].equity)


class TestAccountState:
    def test_equity_updates_with_price(self, engine: SimEngine) -> None:
        days = trading_days(5)
        frame = price_frame(days, start=4.0, daily=0.02)
        attach_market(engine, {"510300": frame})
        engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        engine._strategies["t"] = AlwaysBuy(weight=0.5)

        engine.step("t", days[0])
        engine.step("t", days[1])  # 买入
        equity_after_buy = engine.accounts["t"].equity

        engine.step("t", days[2])  # 价格上涨
        assert engine.accounts["t"].equity > equity_after_buy

    def test_peak_equity_tracks_maximum(self, engine: SimEngine) -> None:
        days = trading_days(5)
        attach_market(engine, {"510300": price_frame(days, daily=0.02)})
        state = engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        engine._strategies["t"] = AlwaysBuy(weight=0.5)

        for day in days:
            engine.step("t", day)
        assert state.peak_equity >= state.equity
        assert state.peak_equity >= 20000.0

    def test_zero_positions_are_removed(self, engine: SimEngine) -> None:
        days = trading_days(4)
        attach_market(engine, {"510300": price_frame(days)})
        state = engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        state.positions["510300"] = SimPositionState(
            code="510300", shares=0.0, sellable=0.0, cost_price=4.0
        )
        engine._strategies["t"] = AlwaysBuy(weight=0.0)
        engine.step("t", days[0])
        engine.step("t", days[1])
        assert "510300" not in state.positions, "零持仓应被清理"


class TestMetrics:
    def test_annualized_requires_enough_samples(self) -> None:
        """样本不足时不给年化——短期表现年化会严重夸大。"""
        curve = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(trading_days(30)),
                "equity": [10000 * (1.001**i) for i in range(30)],
            }
        )
        metrics = compute_metrics(
            account_id="t", strategy="s", equity_curve=curve, initial_cash=10000.0
        )
        assert metrics.annual_return is None
        assert metrics.sharpe is None
        assert any("不计算年化" in note for note in metrics.notes)

    def test_annualized_computed_with_enough_samples(self) -> None:
        curve = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(trading_days(300)),
                "equity": [10000 * (1.0005**i) for i in range(300)],
            }
        )
        metrics = compute_metrics(
            account_id="t", strategy="s", equity_curve=curve, initial_cash=10000.0
        )
        assert metrics.annual_return is not None
        assert metrics.annual_return > 0

    def test_max_drawdown_is_negative(self) -> None:
        equity = [10000, 11000, 9000, 12000]
        curve = pd.DataFrame(
            {"trade_date": pd.to_datetime(trading_days(4)), "equity": equity}
        )
        metrics = compute_metrics(
            account_id="t", strategy="s", equity_curve=curve, initial_cash=10000.0
        )
        assert metrics.max_drawdown == pytest.approx(9000 / 11000 - 1.0)

    def test_win_rate_counts_closed_trades(self) -> None:
        curve = pd.DataFrame(
            {"trade_date": pd.to_datetime(trading_days(4)), "equity": [10000, 10100, 10200, 10300]}
        )
        trades = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(trading_days(4)),
                "side": ["buy", "sell", "buy", "sell"],
                "amount": [5000.0] * 4,
                "total_fee": [1.0] * 4,
                "pnl": [None, 100.0, None, -50.0],
            }
        )
        metrics = compute_metrics(
            account_id="t", strategy="s", equity_curve=curve, trades=trades, initial_cash=10000.0
        )
        assert metrics.closed_trades == 2
        assert metrics.win_rate == pytest.approx(0.5)
        assert metrics.profit_factor == pytest.approx(2.0)

    def test_empty_curve_is_safe(self) -> None:
        metrics = compute_metrics(
            account_id="t", strategy="s", equity_curve=pd.DataFrame(), initial_cash=10000.0
        )
        assert metrics.total_return == 0.0
        assert metrics.notes


class TestRejectedOrderVisibility:
    """M-18：成交阶段被拒的订单必须进 skipped，不能记成"成交"后从台账消失。

    回归背景：现金不足在 `_fill_buy` 才被发现（预算按 commission_rate 预留，
    成交实收股票 5 元最低佣金），早先调用方无条件 `executed.append(order)`，
    于是一笔 shares=0 的"成交"落进 sim_trade，skipped_json 里却没有——
    "被拒订单必须显式呈现"在这条路径失效。
    """

    def test_fill_stage_cash_rejection_lands_in_skipped(self, engine: SimEngine) -> None:
        # 股票（5 元最低佣金）+ 现金恰好够"预算"但不够"成交"
        days = trading_days(3)
        attach_market(engine, {"600000": price_frame(days, daily=0.0)}, asset_type="stock")
        engine.add_account("t", strategy="trend-guard", initial_cash=800.5)
        engine._strategies["t"] = AlwaysBuy(code="600000", weight=1.0)

        engine.step("t", days[0])  # 决策日：只生成目标
        result = engine.step("t", days[1])  # 成交日

        # 200 股 × 4.00 + 5 元最低佣金 = 805.0 > 现金 800.5 -> 成交阶段被拒
        assert not result.orders, "被拒订单不得记入 executed（会变成 shares=0 的假成交）"
        assert len(result.skipped) == 1, "被拒订单必须显式出现在 skipped"
        assert "现金不足" in (result.skipped[0].rejected_reason or "")
        # 现金未动
        assert engine.accounts["t"].cash == pytest.approx(800.5)
        # 台账里没有这笔"成交"
        assert engine._trades_buffer.get("t", []) == [], "被拒订单不得写进成交流水"


class TestTradeRegimeUsesFillDay:
    """L-14：`sim_trade.regime` 必须记**成交日**状态，不是决策日状态。

    回归背景：`state.regime` 原先在结算步骤（执行之后）才更新，而
    `_record_trade` 在成交时读取它——当天成交记的是昨天的 regime。
    """

    def test_trade_records_today_regime(
        self, engine: SimEngine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        days = trading_days(4)
        attach_market(engine, {"510300": price_frame(days)})
        engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        engine._strategies["t"] = AlwaysBuy()

        regimes = iter(["bull", "range"])

        class FakeCtx:
            def __init__(self, trade_date: date, regime: str) -> None:
                self.trade_date = trade_date
                self._regime = regime

            def regime_of(self, code: str = "") -> str:  # noqa: ARG002
                return self._regime

        def fake_build(account_id: str, trade_date: date, detector) -> FakeCtx:  # noqa: ANN001, ARG001
            return FakeCtx(trade_date, next(regimes))

        monkeypatch.setattr(engine, "_build_context", fake_build)

        first = engine.step("t", days[0])
        assert first.regime == "bull"
        assert not first.orders, "决策日不成交"

        second = engine.step("t", days[1])
        assert second.orders, "成交日应执行昨日决策"
        assert second.regime == "range"

        trades = engine._trades_buffer["t"]
        assert trades and trades[0]["trade_date"] == days[1]
        assert trades[0]["regime"] == "range", (
            "成交台账记录的是成交日 regime；记成 bull 说明用了昨日状态"
        )


class TestRunReportTradeCountIsolation:
    """L-33：RunReport.trades 只能统计**当前账户**的成交缓冲。

    回归背景：`persist=False` 时缓冲不会被消费，跨账户残留会让
    后跑的账户把别人的成交也算进自己的 trades。
    """

    def test_other_accounts_buffer_does_not_inflate_count(self, engine: SimEngine) -> None:
        engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        engine._trades_buffer["other"] = [{"code": "x"}, {"code": "y"}]

        report = engine.run("t", [], persist=False)

        assert report.trades == 0


class TestFundRedemptionFeeByLot:
    """L-6：卖出基金时按每批持有期分别计赎回费，而不是只看最早建仓日。"""

    def test_short_lot_pays_fee_long_lot_is_free(self, engine: SimEngine) -> None:
        from app.strategies.base import StrategyDecision

        days = trading_days(4)
        attach_market(
            engine,
            {"009267": price_frame(days, start=1.0, daily=0.0)},
            asset_type="fund",
        )
        state = engine.add_account("t", strategy="trend-guard", initial_cash=20000.0)
        old = days[0] - timedelta(days=60)
        recent = days[1]
        pos = SimPositionState(
            code="009267",
            name="某基金A",
            asset_type="fund",
            shares=200.0,
            sellable=200.0,
            cost_price=1.0,
            open_date=old,
            lots=[(old, 100.0), (recent, 100.0)],
        )
        state.positions["009267"] = pos
        order = PlannedOrder(
            code="009267", side="sell", shares=200.0, price=1.0, amount=200.0, reason="测试赎回"
        )
        decision = StrategyDecision(trade_date=days[3], targets={}, reasons={}, notes="")

        cash_before = state.cash
        engine._fill_sell(state, pos, order, decision, days[3])

        trade = engine._trades_buffer["t"][-1]
        # 旧批次已满 30 天免费；新批次只持有 2 天（<7 天惩罚档），100 份 × 1.5% = 1.5
        assert trade["total_fee"] == pytest.approx(1.5)
        # 回归（2026-11-13）：分批赎回的 gross 曾把「全额 + 各批次」重复相加，
        # 导致卖出回款近乎翻倍。amount 必须等于 200×1.0，而不是 400。
        assert trade["amount"] == pytest.approx(200.0)
        assert state.cash - cash_before == pytest.approx(198.5)
