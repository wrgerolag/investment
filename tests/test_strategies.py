"""策略与市场状态识别的单元测试。

重点覆盖任务要求的四项：
    1. **信号生成**：策略在给定行情下给出合理的目标权重
    2. **无未来函数**：`BarHistory` 必须物理上拒绝读取决策日之后的数据
    3. **参数边界**：极端/非法参数不产生崩溃或荒谬结果
    4. **风控存在**：每个策略都有独立的止损/仓位上限逻辑
"""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from app.sim.broker import SimPositionState
from app.strategies import (
    DualMomentumTop,
    InvVolAllocation,
    LookaheadError,
    TrendFollowGuard,
    build_strategy,
    list_strategies,
)
from app.strategies.base import AccountView, BarHistory, MarketContext, StrategyDecision
from app.strategies.regime import (
    REGIME_LABELS,
    REGIMES,
    RegimeConfig,
    RegimeDetector,
    detect_series,
)

START = date(2022, 1, 3)


def make_frame(
    *,
    days: int = 500,
    start: float = 1.0,
    daily: float = 0.0005,
    noise: float = 0.008,
    seed: int = 42,
) -> pd.DataFrame:
    """构造一段行情：默认缓慢上行并带噪声。

    **默认必须带噪声**（noise=0.008）。原因是完全无噪声的复利序列，
    日收益率的样本标准差会退化成浮点级的 ~0，策略会（正确地）判定
    "波动率异常"而拒绝交易——那是数据不真实，不是策略有 bug。
    真实市场不存在零波动，所以默认值要贴近现实。
    确实需要零波动时请显式传 noise=0.0。
    """
    rng = np.random.default_rng(seed)
    rows = []
    price = start
    day = START
    for _ in range(days):
        price *= 1.0 + daily + (rng.normal(0, noise) if noise else 0.0)
        rows.append(
            {
                "trade_date": pd.Timestamp(day),
                "open": price,
                "high": price * 1.005,
                "low": price * 0.995,
                "close": price,
                "volume": 1_000_000.0,
            }
        )
        day += timedelta(days=1)
    return pd.DataFrame(rows)


def make_ctx(
    frames: dict[str, pd.DataFrame],
    decision_day: date,
    *,
    regime: str = "uptrend",
) -> MarketContext:
    """构造决策上下文（regime 直接给定，便于隔离测试策略逻辑）。"""
    bars = {
        code: BarHistory(frame, decision_day, code=code) for code, frame in frames.items()
    }

    class _State:
        def __init__(self, name: str) -> None:
            self.regime = name
            self.label = REGIME_LABELS.get(name, name)

    return MarketContext(
        trade_date=decision_day,
        bars=bars,
        regimes={"__market__": _State(regime)},
    )


def empty_account(cash: float = 20000.0, **positions: SimPositionState) -> AccountView:
    return AccountView(
        account_id="test",
        cash=cash,
        equity=cash + sum(p.market_value(None) for p in positions.values()),
        peak_equity=cash,
        positions=dict(positions),
        initial_cash=cash,
    )


# ---------------------------------------------------------------------------
# 无未来函数（硬防护）
# ---------------------------------------------------------------------------


class TestNoLookahead:
    """未来函数是回测里最难自查的错误，必须让代码自己拒绝。"""

    def test_bar_history_only_exposes_data_up_to_decision_day(self) -> None:
        frame = make_frame(days=300)
        decision_day = frame["trade_date"].iloc[149].date()
        bar = BarHistory(frame, decision_day, code="TEST")

        assert bar.available_days == 150, "只能看到决策日及之前的 150 根"
        assert bar.has_future, "数据里确实有决策日之后的部分"
        assert len(bar.close()) == 150
        assert bar.close().index[-1].date() == decision_day

    def test_close_series_never_contains_future(self) -> None:
        frame = make_frame(days=300)
        decision_day = frame["trade_date"].iloc[99].date()
        bar = BarHistory(frame, decision_day, code="TEST")
        assert bar.close().index.max().date() <= decision_day

    def test_allow_future_raises(self) -> None:
        frame = make_frame(days=100)
        bar = BarHistory(frame, frame["trade_date"].iloc[49].date(), code="TEST")
        with pytest.raises(LookaheadError, match="禁止访问决策日"):
            bar._slice(allow_future=True)

    def test_price_on_future_date_raises(self) -> None:
        frame = make_frame(days=200)
        decision_day = frame["trade_date"].iloc[99].date()
        bar = BarHistory(frame, decision_day, code="TEST")
        future_day = frame["trade_date"].iloc[150].date()
        with pytest.raises(LookaheadError):
            bar.price_on(future_day)

    def test_momentum_uses_only_past(self) -> None:
        """同一决策日，后面接上完全不同的未来行情，动量必须一模一样。"""
        frame = make_frame(days=300, seed=1)
        decision_day = frame["trade_date"].iloc[199].date()

        tampered = frame.copy()
        tampered.loc[250:, "close"] = tampered.loc[250:, "close"] * 10.0

        first = BarHistory(frame, decision_day, code="T").momentum(120)
        second = BarHistory(tampered, decision_day, code="T").momentum(120)
        assert first == pytest.approx(second), "未来数据改变了动量 -> 有未来函数"

    def test_latest_snapshot_is_decision_day(self) -> None:
        frame = make_frame(days=100)
        decision_day = frame["trade_date"].iloc[59].date()
        bar = BarHistory(frame, decision_day, code="T")
        snapshot = bar.latest()
        assert snapshot is not None
        assert snapshot.trade_date == decision_day

    def test_prev_close_is_the_day_before(self) -> None:
        frame = make_frame(days=100)
        decision_day = frame["trade_date"].iloc[59].date()
        bar = BarHistory(frame, decision_day, code="T")
        snapshot = bar.latest()
        assert snapshot is not None
        assert snapshot.prev_close == pytest.approx(float(frame["close"].iloc[58]))

    def test_empty_frame_is_safe(self) -> None:
        bar = BarHistory(pd.DataFrame(), START, code="T")
        assert bar.available_days == 0
        assert bar.latest() is None
        assert bar.momentum(20) == float("-inf")


# ---------------------------------------------------------------------------
# 市场状态识别
# ---------------------------------------------------------------------------


class TestRegimeDetector:
    def test_all_four_regimes_are_reachable(self) -> None:
        assert set(REGIMES) == {"uptrend", "range", "downtrend", "crisis"}
        assert all(k in REGIME_LABELS for k in REGIMES)

    def test_uptrend_detected(self) -> None:
        frame = make_frame(days=700, daily=0.0015)
        states = detect_series(frame.set_index("trade_date")["close"])
        assert states[-1].regime == "uptrend"

    def test_downtrend_detected(self) -> None:
        frame = make_frame(days=700, daily=-0.0015)
        states = detect_series(frame.set_index("trade_date")["close"])
        assert states[-1].regime in ("downtrend", "crisis")

    def test_flat_market_is_range(self) -> None:
        frame = make_frame(days=700, daily=0.0, noise=0.002)
        states = detect_series(frame.set_index("trade_date")["close"])
        assert states[-1].regime == "range"

    def test_breadth_is_recorded_but_not_used_in_decision(self) -> None:
        """L-28：广度只记录、不改变判定（文档与实现必须一致）。"""
        frame = make_frame(days=700, daily=0.0015)
        closes = frame.set_index("trade_date")["close"]
        detector = RegimeDetector(RegimeConfig())
        raw_without, _metrics_without, _ = detector.classify(closes)
        raw_with, metrics_with, reasons = detector.classify(closes, breadth=0.05)
        assert raw_with == raw_without
        assert metrics_with["breadth"] == pytest.approx(0.05)
        assert any("市场广度" in r for r in reasons)

    def test_insufficient_data_defaults_to_range(self) -> None:
        """数据不足时不能瞎猜，应保守地按震荡处理。"""
        frame = make_frame(days=30)
        states = detect_series(frame.set_index("trade_date")["close"])
        assert states[-1].regime == "range"
        assert any("数据不足" in r for r in states[-1].reasons)

    def test_hysteresis_prevents_flapping(self) -> None:
        """状态切换需要连续确认——没有滞后就会在边界反复横跳。

        判据：一段 700 天的单边上涨行情里，状态切换次数应远少于天数。
        允许少量切换是正常的（初始 + 进入上升趋势 + 中途短暂震荡）。
        """
        config = RegimeConfig(confirm_days=3)
        detector = RegimeDetector(config)
        frame = make_frame(days=700, daily=0.0018, noise=0.003)
        closes = frame.set_index("trade_date")["close"]

        switches = 0
        previous = None
        for i in range(len(closes)):
            state = detector.update(closes.index[i].date(), closes.iloc[: i + 1])
            if previous is not None and state.regime != previous:
                switches += 1
            previous = state.regime
        assert switches <= 5, f"状态切换过于频繁：{switches} 次 / {len(closes)} 天"
        assert detector.current == "uptrend"

    def test_regime_no_lookahead(self) -> None:
        """未来数据不能影响当天的状态判定。"""
        frame = make_frame(days=600, seed=7)
        closes = frame.set_index("trade_date")["close"]
        day_index = 400

        clean = RegimeDetector(RegimeConfig())
        state_clean = clean.update(closes.index[day_index].date(), closes.iloc[: day_index + 1])

        tampered = closes.copy()
        tampered.iloc[day_index + 50 :] = tampered.iloc[day_index + 50 :] * 3.0
        dirty = RegimeDetector(RegimeConfig())
        state_dirty = dirty.update(tampered.index[day_index].date(), tampered.iloc[: day_index + 1])

        assert state_clean.regime == state_dirty.regime

    def test_state_dict_is_serializable(self) -> None:
        frame = make_frame(days=700, daily=0.0015)
        states = detect_series(frame.set_index("trade_date")["close"])
        row = states[-1].to_row()
        assert row["regime"] in REGIMES
        assert isinstance(row["reasons"], list)


# ---------------------------------------------------------------------------
# 策略注册表
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_three_strategies_registered(self) -> None:
        names = list_strategies()
        assert "trend-guard" in names
        assert "inv-vol" in names
        assert "dual-momentum" in names
        assert len(names) >= 3

    def test_no_grid_strategy(self) -> None:
        """按用户要求：不要网格交易。"""
        assert not any("grid" in n.lower() for n in list_strategies())

    def test_build_with_params(self) -> None:
        strategy = build_strategy("trend-guard", {"slow_window": 150})
        assert strategy.params["slow_window"] == 150
        assert strategy.params["fast_window"] == 60, "未覆盖的参数保留默认值"

    def test_unknown_strategy_raises_readable_error(self) -> None:
        with pytest.raises(KeyError, match="未知策略"):
            build_strategy("不存在的策略")

    def test_every_strategy_declares_source(self) -> None:
        """任务要求：注明灵感来源，且不能照搬受版权保护的代码。"""
        for name in list_strategies():
            strategy = build_strategy(name)
            assert strategy.source_note, f"{name} 未注明来源"
            assert "自行实现" in strategy.source_note, f"{name} 未声明自行实现"
            assert strategy.description, f"{name} 缺少说明"


# ---------------------------------------------------------------------------
# 策略 A：慢趋势跟踪 + 回撤止损
# ---------------------------------------------------------------------------


class TestTrendFollowGuard:
    def test_enters_uptrend(self) -> None:
        frames = {"510300": make_frame(days=500, daily=0.0015)}
        ctx = make_ctx(frames, frames["510300"]["trade_date"].iloc[-1].date(), regime="uptrend")
        decision = TrendFollowGuard().decide(ctx, empty_account())
        assert decision.targets.get("510300", 0) > 0, "上升趋势里应该建仓"
        assert decision.adaptations["regime"] == "uptrend"

    def test_crisis_forces_flat(self) -> None:
        frames = {"510300": make_frame(days=500, daily=0.0015)}
        day = frames["510300"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="crisis")
        account = empty_account(
            cash=15000.0,
            **{"510300": SimPositionState(code="510300", shares=1000, cost_price=1.0, highest_price=2.0)},
        )
        decision = TrendFollowGuard().decide(ctx, account)
        assert decision.force_flat
        assert decision.targets["510300"] == 0.0, "危机必须清仓"

    def test_position_cap_by_regime(self) -> None:
        """震荡市仓位上限必须低于上升趋势。"""
        frames = {"510300": make_frame(days=500, daily=0.001) }
        day = frames["510300"]["trade_date"].iloc[-1].date()
        strategy = TrendFollowGuard()

        up = strategy.decide(make_ctx(frames, day, regime="uptrend"), empty_account())
        rng = strategy.decide(make_ctx(frames, day, regime="range"), empty_account())
        assert up.adaptations["position_cap"] > rng.adaptations["position_cap"]

    def test_trailing_stop_triggers(self) -> None:
        """从持仓最高价回撤超过阈值 -> 无条件清仓。"""
        frames = {"510300": make_frame(days=500, daily=0.0, noise=0.0, start=1.0)}
        day = frames["510300"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="range")
        # 成本 1.0，最高价 2.0 -> 当前 1.0 相对峰值回撤 -50%
        account = empty_account(
            cash=1000.0,
            **{"510300": SimPositionState(code="510300", shares=1000, cost_price=1.0, highest_price=2.0)},
        )
        decision = TrendFollowGuard().decide(ctx, account)
        assert decision.targets["510300"] == 0.0
        assert "止损" in decision.reasons["510300"]

    def test_downtrend_does_not_open_new_positions(self) -> None:
        frames = {"510300": make_frame(days=500, daily=-0.001)}
        day = frames["510300"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="downtrend")
        decision = TrendFollowGuard().decide(ctx, empty_account())
        assert decision.targets.get("510300", 0.0) == 0.0, "下降趋势不应开新仓"
        assert decision.adaptations["allow_entry"] is False

    def test_no_trade_on_non_rebalance_day(self) -> None:
        """非调仓日不应轮换标的——这是换手率的关键。

        注意：第二天的输入必须是一个**真的持有仓位**的账户
        （第一天调仓后引擎会建立持仓），否则策略没有东西可以"维持"。
        """
        frames = {"510300": make_frame(days=500, daily=0.0015, noise=0.005)}
        day = frames["510300"]["trade_date"].iloc[-1].date()
        price = float(frames["510300"]["close"].iloc[-1])
        ctx = make_ctx(frames, day, regime="uptrend")
        strategy = TrendFollowGuard({"rebalance_days": 20})

        # 第一天：空账户 -> 调仓
        first = strategy.decide(ctx, empty_account())
        assert first.targets.get("510300", 0) > 0, "调仓日应建仓"
        assert strategy._days_since_rebalance == 0, "调仓后计数归零"

        # 第二天：账户已按第一天目标建好仓
        weight = first.targets["510300"]
        equity = 20000.0
        held = SimPositionState(
            code="510300",
            shares=weight * equity / price,
            sellable=weight * equity / price,
            cost_price=price,
            highest_price=price,
        )
        account = AccountView(
            account_id="test",
            cash=equity * (1 - weight),
            equity=equity,
            peak_equity=equity,
            positions={"510300": held},
            initial_cash=equity,
        )

        second = strategy.decide(ctx, account)
        assert strategy._days_since_rebalance == 1
        assert "不轮换标的" in second.notes, f"实际说明：{second.notes}"
        assert second.targets.get("510300", 0) > 0, "非调仓日应继续持有，不应清仓"

    def test_exit_buffer_prevents_flip_flopping(self) -> None:
        """退出带缓冲：价格只是在慢线附近抖动时不应触发退出。

        回归背景：原版"价格跌破慢线就退出、站上就买入"会在慢线附近
        反复进出，是双均线换手高的直接原因。
        """
        frames = {"510300": make_frame(days=500, daily=0.0015, noise=0.005)}
        day = frames["510300"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="uptrend")
        strategy = TrendFollowGuard({"exit_buffer": 0.05})
        account = empty_account(
            cash=10000.0,
            **{"510300": SimPositionState(
                code="510300", shares=5000, cost_price=1.0, highest_price=10.0
            )},
        )
        exits = strategy._check_exits(ctx, account)
        assert not exits, "价格未跌破缓冲带，不应判定退出"


class TestTargetCapCoversNewPicks:
    """调仓日的仓位上限必须覆盖**新入选标的**，不能只压已持仓。

    回归背景：原实现只统计 `code in account.positions` 的目标权重，
    调仓日新入选的标的还不在持仓里 -> 不计入 cap 总额 -> 当日总敞口可达
    `cap + 新标的预算`（最坏 2×cap），次日才被压回，白白多一次换手。
    """

    def test_cap_scales_new_picks_and_holdings_together(self) -> None:
        decision = StrategyDecision(
            trade_date=START,
            targets={"HELD": 0.60, "NEW": 0.40},
            reasons={"HELD": "趋势仍完好，继续持有", "NEW": "趋势确认入选"},
        )
        TrendFollowGuard()._apply_target_cap(decision, 0.70)
        assert sum(decision.targets.values()) <= 0.70 + 1e-9
        assert decision.targets["HELD"] == pytest.approx(0.42)
        assert decision.targets["NEW"] == pytest.approx(0.28), "新入选标的也必须被缩"
        assert "风控压仓" in decision.reasons["NEW"]
        assert "目标总权重" in decision.reasons["HELD"]
        assert "原策略判断：趋势确认入选" in decision.reasons["NEW"]

    def test_no_scaling_when_total_within_cap(self) -> None:
        decision = StrategyDecision(
            trade_date=START, targets={"HELD": 0.30, "NEW": 0.20}, reasons={"NEW": "入选"}
        )
        TrendFollowGuard()._apply_target_cap(decision, 0.70)
        assert decision.targets == {"HELD": 0.30, "NEW": 0.20}
        assert decision.reasons == {"NEW": "入选"}, "未压仓就不该改写理由"

    def test_zero_and_negative_targets_untouched(self) -> None:
        decision = StrategyDecision(trade_date=START, targets={"A": 0.0, "B": -0.2, "C": 0.9})
        TrendFollowGuard()._apply_target_cap(decision, 0.5)
        assert decision.targets["A"] == 0.0
        assert decision.targets["B"] == -0.2
        assert decision.targets["C"] == pytest.approx(0.5)

    def test_rebalance_day_total_exposure_within_cap(self) -> None:
        """端到端：持仓 60% + 新入选预算，震荡市 cap=50% -> 总目标必须 ≤50%。"""
        frames = {
            "510300": make_frame(days=500, daily=0.0015, noise=0.005),
            "510500": make_frame(days=500, daily=0.0012, noise=0.005, seed=7),
        }
        day = frames["510300"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="range")
        equity = 20000.0
        # 518880 已持仓 60%，但 ctx 里没有它的行情 -> 不会进入新入选候选
        held = SimPositionState(code="518880", shares=12000, cost_price=1.0, highest_price=1.0)
        account = AccountView(
            account_id="test",
            cash=equity * 0.4,
            equity=equity,
            peak_equity=equity,
            positions={"518880": held},
            initial_cash=equity,
        )
        strategy = TrendFollowGuard({"rebalance_days": 1, "max_positions": 2})
        decision = strategy.decide(ctx, account)
        cap = decision.adaptations["position_cap"]
        assert cap == 0.50
        assert decision.targets["518880"] < 0.60, "已持仓部分也应被压仓"
        assert sum(w for w in decision.targets.values() if w > 0) <= cap + 1e-9, (
            f"调仓日总敞口突破上限：{decision.targets}"
        )
        new_picks = [c for c in decision.targets if c != "518880" and decision.targets[c] > 0]
        assert new_picks, "调仓日应有新入选标的，否则本用例没测到目标场景"
        assert any("风控压仓" in decision.reasons[c] for c in new_picks)


# ---------------------------------------------------------------------------
# 策略 B：逆波动率配置
# ---------------------------------------------------------------------------


class TestInvVolAllocation:
    def test_lower_vol_gets_higher_weight(self) -> None:
        """逆波动率的核心：波动小的资产拿到更高权重。

        把单资产上限放宽到 0.9，让逆波动率的权重差异能真正体现出来——
        上限 0.45 时两个资产都会被钉在上限，反而看不出差异。
        """
        low_vol = make_frame(days=400, daily=0.0004, noise=0.002, seed=1)
        high_vol = make_frame(days=400, daily=0.0004, noise=0.02, seed=2)
        frames = {"LOW": low_vol, "HIGH": high_vol}
        day = low_vol["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="uptrend")
        decision = InvVolAllocation(
            {"rebalance_days": 1, "max_single_weight": 0.90}
        ).decide(ctx, empty_account())
        assert decision.targets["LOW"] > decision.targets["HIGH"], (
            f"低波动资产权重应更高：LOW={decision.targets['LOW']:.4f} "
            f"HIGH={decision.targets['HIGH']:.4f}"
        )

    def test_momentum_gate_blocks_negative(self) -> None:
        """动量为负的资产应被闸门拦掉（避免越跌越买）。"""
        falling = make_frame(days=400, daily=-0.002)
        rising = make_frame(days=400, daily=0.001, seed=3)
        frames = {"FALL": falling, "RISE": rising}
        day = falling["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="uptrend")
        decision = InvVolAllocation({"rebalance_days": 1}).decide(ctx, empty_account())
        assert "FALL" not in decision.targets or decision.targets["FALL"] == 0.0
        assert decision.targets.get("RISE", 0) > 0

    def test_all_blocked_goes_to_cash(self) -> None:
        frames = {"A": make_frame(days=400, daily=-0.002, seed=4)}
        day = frames["A"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="uptrend")
        decision = InvVolAllocation({"rebalance_days": 1}).decide(ctx, empty_account())
        assert sum(decision.targets.values()) == 0.0

    def test_gross_cap_by_regime(self) -> None:
        frames = {"A": make_frame(days=400, daily=0.001, seed=5)}
        day = frames["A"]["trade_date"].iloc[-1].date()
        strategy = InvVolAllocation({"rebalance_days": 1})
        up = strategy.decide(make_ctx(frames, day, regime="uptrend"), empty_account())
        crisis = InvVolAllocation({"rebalance_days": 1}).decide(
            make_ctx(frames, day, regime="crisis"), empty_account()
        )
        assert sum(up.targets.values()) > sum(crisis.targets.values())

    def test_non_rebalance_day_keeps_weights(self) -> None:
        # 加噪声让波动率不为 0（无噪声的复利序列标准差会退化到 ~0）
        frames = {"A": make_frame(days=400, daily=0.001, noise=0.01, seed=6)}
        day = frames["A"]["trade_date"].iloc[-1].date()
        strategy = InvVolAllocation({"rebalance_days": 20})
        first = strategy.decide(make_ctx(frames, day, regime="uptrend"), empty_account())
        assert first.targets, "首次应当算出权重"
        second = strategy.decide(make_ctx(frames, day, regime="uptrend"), empty_account())
        assert first.targets == second.targets
        assert "不调仓" in second.notes

    def test_single_weight_cap_respected(self) -> None:
        """单资产上限必须真的生效（回归：简单裁剪会突破上限）。

        回归背景：`min(w, cap)` 后归一化会把砍掉的额度按比例加回去，
        实测得到 0.35 > cap 0.30。现在用"削减 + 再分配"迭代收敛。
        """
        frames = {"A": make_frame(days=400, daily=0.001, noise=0.005, seed=7)}
        day = frames["A"]["trade_date"].iloc[-1].date()
        decision = InvVolAllocation(
            {"rebalance_days": 1, "max_single_weight": 0.30}
        ).decide(make_ctx(frames, day, regime="uptrend"), empty_account())
        assert decision.targets, "应当有持仓"
        for code, weight in decision.targets.items():
            assert weight <= 0.30 + 1e-6, f"{code} 权重 {weight} 超过单资产上限"

    def test_weight_cap_with_multiple_assets(self) -> None:
        """多资产下上限同样成立，且总额不超过 100%。"""
        frames = {
            "A": make_frame(days=400, daily=0.002, noise=0.005, seed=1),
            "B": make_frame(days=400, daily=0.0015, noise=0.008, seed=2),
        }
        day = frames["A"]["trade_date"].iloc[-1].date()
        decision = InvVolAllocation(
            {"rebalance_days": 1, "max_single_weight": 0.40}
        ).decide(make_ctx(frames, day, regime="uptrend"), empty_account())
        assert sum(decision.targets.values()) <= 1.0 + 1e-6
        for weight in decision.targets.values():
            assert weight <= 0.40 + 1e-6


# ---------------------------------------------------------------------------
# 策略 C：双动量
# ---------------------------------------------------------------------------


class TestDualMomentum:
    def test_picks_strongest(self) -> None:
        strong = make_frame(days=400, daily=0.002, seed=1)
        weak = make_frame(days=400, daily=0.0002, seed=2)
        frames = {"STRONG": strong, "WEAK": weak}
        day = strong["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="uptrend")
        decision = DualMomentumTop({"rebalance_days": 1, "top_n": 1}).decide(ctx, empty_account())
        assert "STRONG" in decision.targets
        assert decision.targets.get("WEAK", 0.0) == 0.0

    def test_top_n_diversification(self) -> None:
        """改造点之一：top-1 改 top-2，降低集中度。"""
        frames = {
            "A": make_frame(days=400, daily=0.002, seed=1),
            "B": make_frame(days=400, daily=0.0018, seed=2),
            "C": make_frame(days=400, daily=0.0001, seed=3),
        }
        day = frames["A"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="uptrend")
        decision = DualMomentumTop({"rebalance_days": 1, "top_n": 2}).decide(ctx, empty_account())
        held = [c for c, w in decision.targets.items() if w > 0]
        assert len(held) == 2
        assert "C" not in held

    def test_absolute_momentum_floor(self) -> None:
        """改造点之一：连无风险门槛都跑不过就空仓。"""
        frames = {"A": make_frame(days=400, daily=0.0001, seed=1)}
        day = frames["A"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="uptrend")
        decision = DualMomentumTop(
            {"rebalance_days": 1, "abs_momentum_floor": 0.50}
        ).decide(ctx, empty_account())
        assert sum(decision.targets.values()) == 0.0, "门槛设为 50% 时不可能入选"

    def test_crisis_liquidates(self) -> None:
        frames = {"A": make_frame(days=400, daily=0.002, seed=1)}
        day = frames["A"]["trade_date"].iloc[-1].date()
        account = empty_account(
            cash=1000.0,
            **{"A": SimPositionState(code="A", shares=1000, cost_price=1.0, highest_price=1.0)},
        )
        decision = DualMomentumTop().decide(make_ctx(frames, day, regime="crisis"), account)
        assert decision.force_flat

    def test_switch_buffer_reduces_turnover(self) -> None:
        """改造点之一：缓冲带——新资产动量优势不足时不换仓。

        注意：策略现在从**账户真实持仓**同步状态（修复了状态脱节导致
        长期空仓的 bug），所以必须通过 account.positions 表达"已持有 B"。
        """
        frames = {
            "A": make_frame(days=400, daily=0.0020, noise=0.004, seed=1),
            "B": make_frame(days=400, daily=0.0019, noise=0.004, seed=2),
        }
        day = frames["A"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="uptrend")

        # 已持有 B：给一个真实的持仓
        held = SimPositionState(
            code="B", shares=5000.0, sellable=5000.0, cost_price=1.0, highest_price=1.5
        )
        account = AccountView(
            account_id="test",
            cash=5000.0,
            equity=10000.0,
            peak_equity=10000.0,
            positions={"B": held},
            initial_cash=10000.0,
        )

        # 缓冲带设得很大 -> 不应换仓
        wide = DualMomentumTop({"rebalance_days": 1, "top_n": 1, "switch_buffer": 0.50})
        decision_wide = wide.decide(ctx, account)
        assert decision_wide.targets.get("A", 0.0) == 0.0, (
            f"优势不足缓冲带时不应换入 A：{decision_wide.targets}"
        )
        assert decision_wide.targets.get("B", 0.0) > 0, "应继续持有 B"

        # 缓冲带设为 0 -> 允许换仓到更强的 A
        narrow = DualMomentumTop({"rebalance_days": 1, "top_n": 1, "switch_buffer": 0.0})
        decision_narrow = narrow.decide(ctx, account)
        assert decision_narrow.targets.get("A", 0.0) > 0, (
            f"无缓冲带时应换入更强的 A：{decision_narrow.targets}"
        )


# ---------------------------------------------------------------------------
# 参数边界
# ---------------------------------------------------------------------------


class TestParameterBoundaries:
    @pytest.mark.parametrize("name", ["trend-guard", "inv-vol", "dual-momentum"])
    def test_zero_windows_do_not_crash(self, name: str) -> None:
        """窗口设为 0 是非法参数，但不能崩，只能退化。

        这里特意用带噪声的行情：完全无噪声的复利序列，日收益率的
        样本标准差会退化成 ~0（浮点级），策略会因"波动率异常"而拒绝开仓，
        那是数据的问题，不是策略的问题。
        """
        frames = {"A": make_frame(days=300, daily=0.001, noise=0.01)}
        day = frames["A"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day)
        strategy = build_strategy(
            name,
            {"fast_window": 0, "slow_window": 0, "vol_window": 0, "momentum_window": 0,
             "lookback_days": 0, "rebalance_days": 1},
        )
        decision = strategy.decide(ctx, empty_account())
        assert isinstance(decision.targets, dict)

    @pytest.mark.parametrize("name", ["trend-guard", "inv-vol", "dual-momentum"])
    def test_huge_windows_yield_empty_not_crash(self, name: str) -> None:
        """窗口大于数据长度时应给出空仓，而不是报错。"""
        frames = {"A": make_frame(days=100, daily=0.001)}
        day = frames["A"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day)
        strategy = build_strategy(
            name, {"slow_window": 5000, "momentum_window": 5000, "lookback_days": 5000,
                   "rebalance_days": 1}
        )
        decision = strategy.decide(ctx, empty_account())
        assert sum(abs(w) for w in decision.targets.values()) == 0.0

    @pytest.mark.parametrize("name", ["trend-guard", "inv-vol", "dual-momentum"])
    def test_weights_never_exceed_one(self, name: str) -> None:
        """任何参数下总权重都不能超过 100%（否则会买爆账户）。"""
        frames = {
            "A": make_frame(days=400, daily=0.002, seed=1),
            "B": make_frame(days=400, daily=0.0015, seed=2),
            "C": make_frame(days=400, daily=0.001, seed=3),
            "D": make_frame(days=400, daily=0.0008, seed=4),
        }
        day = frames["A"]["trade_date"].iloc[-1].date()
        ctx = make_ctx(frames, day, regime="uptrend")
        for params in ({}, {"max_single_weight": 1.0, "top_n": 10, "max_positions": 10,
                           "rebalance_days": 1, "min_weight": 0.0}):
            decision = build_strategy(name, params).decide(ctx, empty_account())
            total = sum(decision.targets.values())
            assert total <= 1.0 + 1e-6, f"{name} 总权重 {total} 超过 100%"
            for weight in decision.targets.values():
                assert weight >= 0.0, "不应出现负权重（不做空）"

    @pytest.mark.parametrize("name", ["trend-guard", "inv-vol", "dual-momentum"])
    def test_empty_universe_is_safe(self, name: str) -> None:
        ctx = MarketContext(trade_date=START, bars={}, regimes={})
        decision = build_strategy(name).decide(ctx, empty_account())
        assert sum(decision.targets.values()) == 0.0

    def test_normalize_weights_scales_down(self) -> None:
        result = TrendFollowGuard.normalize_weights({"A": 0.8, "B": 0.8}, cap=1.0)
        assert sum(result.values()) == pytest.approx(1.0)

    def test_normalize_weights_drops_negatives(self) -> None:
        result = TrendFollowGuard.normalize_weights({"A": 0.5, "B": -0.3, "C": 0.0})
        assert result == {"A": 0.5}

    @pytest.mark.parametrize(
        "vol,target,expected_positive",
        [(0.10, 0.12, True), (0.30, 0.12, True), (0.0, 0.12, True)],
    )
    def test_vol_target_scale_bounds(
        self, vol: float, target: float, expected_positive: bool
    ) -> None:
        scale = TrendFollowGuard.vol_target_scale(vol, target)
        assert 0.0 <= scale <= 1.0
        if expected_positive:
            assert scale > 0.0

    def test_vol_target_never_levers_up(self) -> None:
        """保守定位：低波动时最多满仓，不加杠杆。"""
        assert TrendFollowGuard.vol_target_scale(0.01, 0.20) <= 1.0


class TestRegimeDowngradeOnNonRebalanceDays:
    """M-15：非调仓日也必须响应 regime 降级（风控不等调仓周期）。

    回归背景：只有 crisis 有即时通道；uptrend → downtrend 之后最多 20 个
    交易日仍按原仓位裸跑，downtrend 的 25% 上限形同虚设。
    """

    def _primed(self) -> tuple[object, dict, date]:
        """跑一次 uptrend 调仓，让策略进入"已初始化 + 有持仓"状态。"""
        from app.strategies import build_strategy

        frames = {
            "510300": make_frame(days=500, daily=0.0015),
            "511010": make_frame(days=500, daily=0.0008),
        }
        day = frames["510300"]["trade_date"].iloc[-1].date()
        strategy = build_strategy("dual-momentum", {})
        strategy.decide(make_ctx(frames, day, regime="uptrend"), empty_account())
        return strategy, frames, day

    @staticmethod
    def _account() -> AccountView:
        return empty_account(
            cash=10000.0,
            **{
                "510300": SimPositionState(code="510300", shares=4000, cost_price=2.5, highest_price=2.5),
                "511010": SimPositionState(code="511010", shares=4000, cost_price=2.5, highest_price=2.5),
            },
        )

    def test_dual_momentum_scales_down_mid_cycle(self) -> None:
        strategy, frames, day = self._primed()
        decision = strategy.decide(make_ctx(frames, day, regime="downtrend"), self._account())

        total = sum(decision.targets.values())
        assert total <= 0.25 + 1e-6, (
            f"downtrend 上限 25%，非调仓日实得 {total:.0%}——状态降级未生效"
        )
        assert "风控不等调仓日" in decision.notes

    def test_dual_momentum_uptrend_keeps_weights(self) -> None:
        """上升趋势（cap 1.0）不得压降：目标应等于持仓权重本身。"""
        strategy, frames, day = self._primed()
        account = self._account()
        held = sum(p.market_value(None) for p in account.positions.values()) / account.equity
        decision = strategy.decide(make_ctx(frames, day, regime="uptrend"), account)
        total = sum(decision.targets.values())
        assert total == pytest.approx(held, abs=1e-6), "上升趋势不应被压降"
        assert "风控不等调仓日" not in decision.notes

    def test_inv_vol_scales_down_mid_cycle(self) -> None:
        """基线仓位 60% + downtrend cap 45% -> 非调仓日必须压到 45%。"""
        from app.strategies import build_strategy

        frames = {
            "510300": make_frame(days=500, daily=0.0015),
            "511010": make_frame(days=500, daily=0.0008),
        }
        day = frames["510300"]["trade_date"].iloc[-1].date()
        strategy = build_strategy("inv-vol", {})
        strategy.decide(make_ctx(frames, day, regime="uptrend"), empty_account())
        # 人为把基线设成 60%（模拟上一轮满仓调仓的结果），确保超过 45% 上限
        strategy._last_targets = {"510300": 0.30, "511010": 0.30}
        strategy._initialized = True
        strategy._days_since_rebalance = 1

        decision = strategy.decide(make_ctx(frames, day, regime="downtrend"), self._account())
        total = sum(decision.targets.values())
        assert total <= 0.45 + 1e-6, (
            f"downtrend 上限 45%，非调仓日实得 {total:.0%}——状态降级未生效"
        )
        assert "风控不等调仓日" in decision.notes

    def test_inv_vol_does_not_buy_back_mid_cycle(self) -> None:
        """压降后即使上限放宽，也不在非调仓日买回来（避免多付成本）。"""
        from app.strategies import build_strategy

        frames = {
            "510300": make_frame(days=500, daily=0.0015),
            "511010": make_frame(days=500, daily=0.0008),
        }
        day = frames["510300"]["trade_date"].iloc[-1].date()
        strategy = build_strategy("inv-vol", {})
        strategy.decide(make_ctx(frames, day, regime="range"), empty_account())
        downs = strategy.decide(make_ctx(frames, day, regime="downtrend"), self._account())
        downs_total = sum(downs.targets.values())

        # 次日回到 uptrend：非调仓日不应恢复满仓（等下一个调仓日）
        up = strategy.decide(make_ctx(frames, day, regime="uptrend"), self._account())
        assert sum(up.targets.values()) == pytest.approx(downs_total, abs=1e-6), (
            "上限放宽时不得在非调仓日买回来（只压降、不放大）"
        )
