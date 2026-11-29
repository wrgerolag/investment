"""Level B 对账（回测引擎 <-> SimEngine）的单元测试。

全部使用合成面板与假策略，不连数据库：验证
1. 目标权重经 bridge 的袖子映射后能被 build_targets 精确复现；
2. bridge 构造的行情只到决策日，不含未来；
3. 空目标但有持仓时会发占位目标，让 bt 引擎生成清仓卖单；
4. 三个比较函数在完全一致时判 pass、人为偏移时能指出第一处差异；
5. execute_orders 的 fill/slippage 口径开关生效且默认行为不变。
"""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from app.bt.execute import Order, Position, diff_orders, execute_orders
from app.bt.panel import Panel
from app.bt.portfolio import build_targets
from app.bt.sim_bridge import (
    SimStrategyPolicy,
    compare_decisions,
    compare_level_b,
    compare_trades,
    frames_from_panel,
)
from app.sim.broker import TradingCostSettings
from app.strategies.base import BaseStrategy, StrategyDecision

CODES = ("510300", "510500", "511010")
BASE_PRICE = {"510300": 4.0, "510500": 5.5, "511010": 1.02}
DAY0 = date(2024, 1, 2)


def _trading_days(n: int = 30) -> list[date]:
    return [DAY0 + timedelta(days=step) for step in range(n)]


def _constant_frame(index: pd.Index, value: float) -> pd.DataFrame:
    return pd.DataFrame(
        {code: np.full(len(index), value, dtype="float64") for code in CODES}, index=index
    )


def _panel(n: int = 30) -> Panel:
    days = _trading_days(n)
    index = pd.Index(pd.to_datetime(days))
    close: dict[str, np.ndarray] = {}
    open_: dict[str, np.ndarray] = {}
    for rank, code in enumerate(CODES):
        base = BASE_PRICE[code]
        close[code] = np.array(
            [base * (1.0 + 0.001 * (step + rank)) for step in range(n)], dtype="float64"
        )
        open_[code] = close[code] * 0.999
    close_df = pd.DataFrame(close, index=index)
    open_df = pd.DataFrame(open_, index=index)
    return Panel(
        dates=days,
        codes=list(CODES),
        asset_types={code: "etf" for code in CODES},
        close=close_df,
        open=open_df,
        raw_close=close_df.copy(),
        raw_open=open_df.copy(),
        volume=_constant_frame(index, 1e6),
        amount=_constant_frame(index, 5e8),
    )


class FixedWeights(BaseStrategy):
    """固定目标权重策略：记录每次 decide 收到的上下文。"""

    name = "fixed"
    label = "固定权重"
    description = "测试用固定权重"
    source_note = "test"

    def __init__(self, weights: dict[str, float] | None = None) -> None:
        super().__init__({})
        self.weights = dict(weights or {})
        self.contexts = []

    def decide(self, ctx, account):
        self.contexts.append(ctx)
        return StrategyDecision(trade_date=ctx.trade_date, targets=dict(self.weights))


def test_plan_reproduces_target_weights_exactly() -> None:
    panel = _panel()
    weights = {"510300": 0.45, "510500": 0.25, "511010": 0.10}
    strategy = FixedWeights(weights)
    bridge = SimStrategyPolicy(strategy, codes=list(CODES), initial_cash=100_000.0)
    bridge.prepare(panel)
    i = 10

    plan = bridge.plan(panel, None, i, equity=100_000.0, positions={})
    targets = build_targets(plan, panel, i, 100_000.0, liquidity_participation=0.0)

    got = {target.code: target.weight for target in targets}
    assert got == pytest.approx(weights, rel=0.0, abs=1e-12)
    sleeve = plan.sleeves[0]
    assert sleeve.gross_budget == pytest.approx(sum(weights.values()))
    assert sleeve.max_names == len(weights)
    assert sleeve.max_weight == pytest.approx(1.0)
    assert sleeve.min_weight == 0.0
    for candidate in sleeve.candidates:
        assert candidate.sigma == pytest.approx(1.0 / weights[candidate.code])
    recorded = bridge.decisions[panel.dates[i]]
    assert recorded.targets == pytest.approx(weights)
    assert recorded.flat_proxy is False


def test_plan_only_uses_bars_up_to_decision_day() -> None:
    panel = _panel()
    strategy = FixedWeights({"510300": 0.5})
    bridge = SimStrategyPolicy(strategy, codes=list(CODES), initial_cash=100_000.0)
    bridge.prepare(panel)
    i = 12

    bridge.plan(panel, None, i, equity=100_000.0, positions={})

    ctx = strategy.contexts[-1]
    assert ctx.trade_date == panel.dates[i]
    for code in CODES:
        bar = ctx.bars[code]
        closes = bar.close()
        assert closes.index[-1].date() == panel.dates[i]
        assert len(closes) == i + 1
        # 帧里带着未来数据（has_future=True），但可见区间被截断到决策日
        assert bar.has_future is True
        assert bar.available_days == i + 1
        assert len(bar.ohlc()) == i + 1


def test_frames_from_panel_carry_ohlc_columns() -> None:
    panel = _panel()
    frames = frames_from_panel(panel, list(CODES))
    frame = frames["510300"]
    assert list(frame.columns) == ["trade_date", "open", "high", "low", "close", "volume", "amount"]
    # 面板没有 high/low：用收盘兜底，但 open 仍是面板开盘价（与收盘不同）
    assert frame["high"].equals(frame["close"])
    assert frame["open"].iloc[0] != frame["close"].iloc[0]


def test_empty_targets_with_holdings_produce_exit_orders() -> None:
    panel = _panel()
    strategy = FixedWeights({})
    bridge = SimStrategyPolicy(strategy, codes=list(CODES), initial_cash=100_000.0)
    bridge.prepare(panel)
    i = 5
    positions = {
        "510300": Position(
            code="510300",
            asset_type="etf",
            shares=1000,
            entry_date=panel.dates[i - 1],
            entry_price=4.0,
        )
    }

    plan = bridge.plan(panel, None, i, equity=100_000.0, positions=positions)
    assert plan.rebalance and plan.empty()
    targets = build_targets(plan, panel, i, 100_000.0, liquidity_participation=0.0)
    orders = diff_orders(targets, positions, panel.close.iloc[i - 1], 100_000.0)

    assert [order.side for order in orders] == ["sell"]
    sell = orders[0]
    assert sell.code == "510300"
    assert sell.exit_all is True
    assert sell.reason == "exit"
    decision = bridge.decisions[panel.dates[i]]
    assert decision.flat_proxy is False
    assert decision.targets == {}
    assert decision.sleeve_weights == {}


def test_compare_level_b_exact_and_shifted() -> None:
    days = _trading_days(3)
    sim = {day: {"equity": 100.0 + rank, "cash": 10.0 + rank} for rank, day in enumerate(days)}
    bt = {day: {"equity": 100.0 + rank, "cash": 10.0 + rank} for rank, day in enumerate(days)}

    exact = compare_level_b(sim, bt)
    assert exact["status"] == "exact"
    assert exact["max_abs_equity_diff"] == 0.0
    assert exact["first_diff_date"] is None
    assert exact["days"] == 3

    moved = dict(bt)
    moved[days[1]] = {"equity": 102.5, "cash": 11.0}
    diff = compare_level_b(sim, moved)
    assert diff["status"] == "explained"
    assert diff["first_diff_date"] == days[1].isoformat()
    assert diff["max_abs_equity_diff"] == pytest.approx(1.5)
    assert diff["first_diff"]["sim_equity"] == pytest.approx(101.0)
    assert diff["first_diff"]["bt_equity"] == pytest.approx(102.5)
    # 权益差全部落在持仓市值上（现金一致），报告里的 mv_diff 用于区分现金差/市值差
    assert diff["first_diff"]["mv_diff"] == pytest.approx(-1.5)
    assert diff["worst_days"][0]["mv_diff"] == pytest.approx(-1.5)

    within = compare_level_b(sim, moved, npv_tolerance=2.0)
    assert within["status"] == "exact"
    assert within["first_diff_date"] == days[1].isoformat()


def test_compare_decisions_detects_drift() -> None:
    days = _trading_days(2)
    sim = {days[0]: {"510300": 0.5}, days[1]: {"510300": 0.4, "510500": 0.1}}
    bt = {days[0]: {"510300": 0.5}, days[1]: {"510300": 0.35, "510500": 0.1}}

    out = compare_decisions(sim, bt)
    assert out["status"] == "fail"
    assert out["max_abs_weight_diff"] == pytest.approx(0.05)
    assert out["n_mismatch_days"] == 1
    assert out["mismatch_days"] == [days[1].isoformat()]
    assert out["examples"][0]["code"] == "510300"
    assert out["examples"][0]["trade_date"] == days[1].isoformat()

    same = compare_decisions(sim, sim)
    assert same["status"] == "pass"
    assert same["max_abs_weight_diff"] == 0.0


def test_compare_trades_marks_unmatched_and_size_diff() -> None:
    day = _trading_days(1)[0]
    sim = [
        {"trade_date": day, "code": "510300", "side": "buy", "shares": 100, "amount": 400.0, "total_fee": 0.04},
        {"trade_date": day, "code": "510500", "side": "buy", "shares": 200, "amount": 1100.0, "total_fee": 0.11},
    ]
    bt = [
        {"trade_date": day, "code": "510300", "side": "buy", "shares": 100, "amount": 400.0, "total_fee": 0.04},
        {"trade_date": day, "code": "511010", "side": "sell", "shares": 100, "amount": 102.0, "total_fee": 0.10},
    ]

    out = compare_trades(sim, bt)
    assert out["sim_trades"] == 2
    assert out["bt_trades"] == 2
    assert out["matched_keys"] == 1
    assert out["n_unmatched_sim"] == 1
    assert out["n_unmatched_bt"] == 1
    assert out["max_abs_shares_diff"] == 0.0

    bigger = [dict(bt[0], shares=200, amount=800.0)]
    out2 = compare_trades([sim[0]], bigger)
    assert out2["max_abs_shares_diff"] == 100.0
    assert out2["max_abs_amount_diff"] == pytest.approx(400.0)
    assert out2["examples"]

    # 同一决策下的 1 手订单落在不同交易日：按 (代码, 方向) 配对并量化价格影响
    shifted_sim = [
        {"trade_date": day, "code": "510300", "side": "buy", "shares": 100, "amount": 400.0, "total_fee": 0.04}
    ]
    shifted_bt = [
        {
            "trade_date": day + timedelta(days=3),
            "code": "510300",
            "side": "buy",
            "shares": 100,
            "amount": 410.0,
            "total_fee": 0.04,
        }
    ]
    paired = compare_trades(shifted_sim, shifted_bt)
    assert paired["n_shift_pairs"] == 1
    pair = paired["shift_pairs"][0]
    assert pair["code"] == "510300"
    assert pair["side"] == "buy"
    assert pair["day_gap"] == 3
    assert pair["sim_price"] == pytest.approx(4.0)
    assert pair["bt_price"] == pytest.approx(4.1)
    assert pair["sim_better"] == pytest.approx(10.0)  # 买入价低 0.1 * 100 股
    assert paired["shift_pairs_sim_better"] == pytest.approx(10.0)


def test_execute_orders_fill_mode_and_slippage_override() -> None:
    panel = _panel()
    i = 5
    day = panel.dates[i]
    order = Order(code="510300", asset_type="etf", side="buy", weight=0.5, reason="rebalance")
    open_price = float(panel.open.iloc[i]["510300"])
    close_price = float(panel.close.iloc[i]["510300"])
    assert open_price != close_price

    opened = execute_orders(
        [order],
        day=day,
        i=i,
        panel=panel,
        cash=100_000.0,
        positions={},
        costs=TradingCostSettings(slippage_rate=0.0),
        participation=0.0,
        fill="open",
        slippage_rate=0.0,
    )
    closed = execute_orders(
        [order],
        day=day,
        i=i,
        panel=panel,
        cash=100_000.0,
        positions={},
        costs=TradingCostSettings(slippage_rate=0.0),
        participation=0.0,
        fill="close",
        slippage_rate=0.0,
    )
    assert opened.fills[0].price == pytest.approx(open_price)
    assert closed.fills[0].price == pytest.approx(close_price)

    # 默认 slippage_rate=None 时仍走 ADV 分档（本面板 5 亿 -> 5bps）
    tiered = execute_orders(
        [order],
        day=day,
        i=i,
        panel=panel,
        cash=100_000.0,
        positions={},
        costs=TradingCostSettings(slippage_rate=0.0),
        participation=0.0,
        fill="close",
    )
    assert tiered.fills[0].price == pytest.approx(close_price * 1.0005)

    with pytest.raises(ValueError):
        execute_orders(
            [order],
            day=day,
            i=i,
            panel=panel,
            cash=100_000.0,
            positions={},
            costs=TradingCostSettings(slippage_rate=0.0),
            participation=0.0,
            fill="vwap",
        )


def test_raw_lots_and_single_day_conditions():
    from types import SimpleNamespace

    import pandas as pd

    day = date(2024, 1, 2)
    raw = pd.DataFrame({"510300": [2.]})
    adjusted = pd.DataFrame({"510300": [1.]})
    panel = SimpleNamespace(raw_close=raw, raw_open=raw, open=adjusted, close=adjusted,
                            raw_high=raw * 1.02, amount=raw, adv20=raw)
    common = dict(day=day, i=0, panel=panel, cash=1000., positions={}, equity=1000.,
                  slippage_rate=0.0)
    order = Order("510300", "etf", "buy", .15, "audit")
    assert execute_orders([order], **common).fills[0].status == "below_lot"
    order.shares, order.trigger, order.limit, order.valid_on = 100, 2.01, 2.02, day
    assert execute_orders([order], **common).fills[0].status == "intraday_unknown"
    order.trigger, order.limit = 1.98, 1.99
    assert execute_orders([order], **common).fills[0].status == "gap_over_limit"
    order.limit = 2.01
    assert execute_orders([order], **common).fills[0].price == 2.0
