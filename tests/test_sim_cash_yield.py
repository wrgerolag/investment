"""F12-3 / F12-4 / F10-3 回归：现金日度收益、涨跌停收紧、信号标签归因。

覆盖：
    * F12-3 `SimEngine` 现金日度无风险收益——默认 0.0 时净值序列**逐位一致**，
      >0 时现金逐日增长、净值更高，且收益反映在净值曲线里；
    * F12-4 涨跌停判定收紧——「一字板 / 收盘封在涨跌停价」拒单，原因标注
      「基于日线的近似判定，不是真实盘口」，同时保住既有板块阈值口径；
    * F10-3 `signal_tag_breakdown` 分组正确、样本 < 10 标注「样本不足」。
"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from app.config import load_settings
from app.sim.broker import MarketSnapshot, OrderGuard, TradingCostSettings
from app.sim.engine import CASH_YIELD_TRADING_DAYS, AccountState, MarketData, SimEngine
from app.sim.metrics import (
    MIN_SIGNAL_SAMPLES,
    UNKNOWN_SIGNAL_TAG,
    parse_signal_tag,
    signal_tag_breakdown,
)

DAY = date(2024, 5, 6)


class _AlwaysFlat:
    """空仓策略：不产生任何订单，便于把现金收益单独拎出来断言。"""

    def decide(self, ctx, account):  # noqa: ANN001, ANN201
        from app.strategies.base import StrategyDecision

        return StrategyDecision(trade_date=ctx.trade_date, targets={}, reasons={}, notes="")


def _make_engine(monkeypatch, yield_: float, days: int = 6) -> tuple[SimEngine, list[date]]:
    """建一个不依赖数据库、恒定价格、空仓策略的最小引擎。"""
    settings = load_settings()
    settings.simulation.cash_annual_yield = yield_
    eng = SimEngine(settings, costs=TradingCostSettings(slippage_rate=0.0), rebalance_band=0.0)
    frame = pd.DataFrame(
        {
            "trade_date": pd.date_range("2024-01-02", periods=days, freq="B"),
            "open": [4.0] * days,
            "high": [4.02] * days,
            "low": [3.98] * days,
            "close": [4.0] * days,
            "volume": [1.0] * days,
        }
    )
    market = MarketData()
    market.add("510300", frame, asset_type="etf")
    eng.market = market
    eng.add_account("t", strategy="trend-guard", initial_cash=20000.0)
    eng._strategies["t"] = _AlwaysFlat()
    # 消息面是可选增强（会读库），本测试不需要，隔离掉以保证确定性
    monkeypatch.setattr(eng, "_news_for", lambda _day: [])
    return eng, [d.date() for d in frame["trade_date"]]


def _curve(eng: SimEngine, days: list[date]) -> list[float]:
    return [eng.step("t", d).equity for d in days]


def snap(
    close: float,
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


class TestCashYield:
    """F12-3：现金日度无风险收益与 0.0 逐位兼容。"""

    def test_zero_yield_keeps_net_value_sequence_unchanged(self, monkeypatch) -> None:
        """回归底线：0.0 时净值序列逐位等于「没有这段逻辑」的参考引擎。"""
        eng_zero, days = _make_engine(monkeypatch, 0.0)
        curve_zero = _curve(eng_zero, days)

        # 参考：把 _credit_cash_yield 整体替换成纯 no-op（等价于修复前）
        eng_ref, days_ref = _make_engine(monkeypatch, 0.0)
        monkeypatch.setattr(eng_ref, "_credit_cash_yield", lambda state, day: 0.0)
        curve_ref = _curve(eng_ref, days_ref)

        assert curve_zero == curve_ref, "0.0 必须与旧口径逐位一致"
        assert curve_zero == [20000.0] * len(days), "空仓且无收益时净值恒等于初始资金"

    def test_positive_yield_grows_cash_daily_and_equity_higher(self, monkeypatch) -> None:
        eng_zero, days = _make_engine(monkeypatch, 0.0)
        curve_zero = _curve(eng_zero, days)
        eng_pos, _ = _make_engine(monkeypatch, 0.05)
        curve_pos = _curve(eng_pos, days)

        # 现金余额逐日增长 -> 净值曲线严格递增，且高于零收益口径
        assert all(curve_pos[i] < curve_pos[i + 1] for i in range(len(curve_pos) - 1))
        assert curve_pos[-1] > curve_zero[-1]
        # 与闭式解一致：每日现金 *= (1 + annual / 252)
        r = 0.05 / CASH_YIELD_TRADING_DAYS
        expected = [20000.0 * (1 + r) ** (i + 1) for i in range(len(days))]
        assert curve_pos == pytest.approx(expected)

    def test_zero_yield_does_not_touch_cash_at_all(self, monkeypatch) -> None:
        """单元级：0.0（或缺配置字段）时完全不改 cash，无任何浮点扰动。"""
        eng, _ = _make_engine(monkeypatch, 0.0)
        state = AccountState(
            account_id="x", name="x", strategy_name="s", initial_cash=12345.67, cash=12345.67
        )
        before = state.cash
        assert eng._credit_cash_yield(state, DAY) == 0.0
        assert state.cash == before, "必须精确相等，不得有任何浮点扰动"

        # 配置节缺 cash_annual_yield 字段：getattr 可选读取，行为与旧版一致
        eng.settings = SimpleNamespace(simulation=SimpleNamespace(factor_max_age_days=1))
        assert eng._credit_cash_yield(state, DAY) == 0.0
        assert state.cash == before

    def test_positive_yield_credits_exact_daily_amount(self, monkeypatch) -> None:
        eng, _ = _make_engine(monkeypatch, 0.05)
        state = AccountState(
            account_id="x", name="x", strategy_name="s", initial_cash=20000.0, cash=20000.0
        )
        credited = eng._credit_cash_yield(state, DAY)
        r = 0.05 / CASH_YIELD_TRADING_DAYS
        assert credited == pytest.approx(20000.0 * r)
        assert state.cash == pytest.approx(20000.0 * (1 + r))


class TestLimitMoveTightening:
    """F12-4：拒单含「近似」，且封板（非一字）也被收紧拒单。"""

    def test_flat_board_rejected_with_approximation_note(self) -> None:
        guard = OrderGuard(TradingCostSettings())
        board = snap(11.0, high=11.0, low=11.0, prev_close=10.0, asset_type="stock")
        assert board.limit_move() == 1
        ok, why = guard.can_buy(board)
        assert not ok
        assert "涨停" in why, "保持既有拒单原因字段兼容"
        assert "近似" in why and "不是真实盘口" in why, "必须标注近似/非真实盘口"

    def test_sealed_non_flat_board_now_rejected(self) -> None:
        """收紧点：收盘封在最高价（涨停价）但非一字板，旧版放行、新版拒单。"""
        guard = OrderGuard(TradingCostSettings())
        board = snap(11.0, high=11.0, low=10.5, prev_close=10.0, asset_type="stock")
        assert board.limit_move() == 1, "封板也应判涨停"
        ok, why = guard.can_buy(board)
        assert not ok and "近似" in why

    def test_sealed_non_flat_limit_down_rejects_sell(self) -> None:
        guard = OrderGuard(TradingCostSettings())
        board = snap(9.0, high=9.5, low=9.0, prev_close=10.0, asset_type="stock")
        assert board.limit_move() == -1
        ok, why = guard.can_sell(board, sellable=1000)
        assert not ok and "跌停" in why and "近似" in why

    def test_pullback_from_high_is_not_limit(self) -> None:
        """有对手盘（收盘未封在极值）的正常日不拒单，保住既有口径。"""
        normal = snap(11.0, high=11.2, low=10.5, prev_close=10.0, asset_type="stock")
        assert normal.limit_move() == 0
        ok, _ = OrderGuard(TradingCostSettings()).can_buy(normal)
        assert ok

    def test_fund_exempt_from_price_limit(self) -> None:
        nav = snap(1.10, high=1.10, low=1.10, prev_close=1.0, asset_type="fund", code="009267")
        assert nav.limit_move() == 0


class TestSignalTagBreakdown:
    """F10-3：按 signal_tag 分组的盈亏/胜率报表。"""

    def test_groups_correctly_and_small_sample_annotated(self) -> None:
        rows: list[dict] = []
        for i in range(3):
            rows.append({"side": "sell", "pnl": 1.0 if i % 2 == 0 else -1.0, "reason": "突破 breakout"})
        for _ in range(2):
            rows.append({"side": "sell", "pnl": 2.0, "reason": "回调 pullback"})
        rows.append({"side": "buy", "pnl": None, "reason": "momentum 建仓"})

        out = signal_tag_breakdown(rows)
        by_tag = {r["signal_tag"]: r for r in out}
        assert set(by_tag) == {"breakout", "pullback", "momentum"}

        b = by_tag["breakout"]
        assert b["count"] == 3 and b["total_trades"] == 3
        assert b["win_rate"] == pytest.approx(2 / 3)
        assert b["avg_return"] == pytest.approx((1.0 - 1.0 + 1.0) / 3)
        assert b["profit_factor"] == pytest.approx(2.0 / 1.0)
        assert by_tag["momentum"]["count"] == 0, "买入行 pnl=None 不算样本"

        # 全部组样本 < 10，必须标注「样本不足，未计入结论」
        assert all(not r["sufficient"] for r in out)
        assert all("样本不足，未计入结论" in r["note"] for r in out)

    def test_explicit_signal_tag_field_takes_priority(self) -> None:
        rows = [{"side": "sell", "pnl": 1.0, "reason": "突破", "signal_tag": "mean_reversion"}]
        assert signal_tag_breakdown(rows)[0]["signal_tag"] == "mean_reversion"

    def test_unknown_tag_is_kept_and_annotated(self) -> None:
        rows = [{"side": "sell", "pnl": 1.0, "reason": "权重偏离死区触发减仓"}]
        out = signal_tag_breakdown(rows)
        assert out[0]["signal_tag"] == UNKNOWN_SIGNAL_TAG
        assert "标签未知" in out[0]["note"], "未知标签单列，不静默丢弃"

    def test_sufficient_group_has_no_insufficient_note(self) -> None:
        rows = [{"side": "sell", "pnl": 1.0, "reason": "momentum 动量"} for _ in range(MIN_SIGNAL_SAMPLES)]
        out = signal_tag_breakdown(rows)
        assert out[0]["count"] == MIN_SIGNAL_SAMPLES
        assert out[0]["sufficient"] is True
        assert "样本不足" not in out[0]["note"]

    def test_parse_signal_tag_and_empty_input(self) -> None:
        assert parse_signal_tag("回调 pullback 入场") == "pullback"
        assert parse_signal_tag("突破新高") == "breakout"
        assert parse_signal_tag("动量 momentum") == "momentum"
        assert parse_signal_tag("均值回归") == "mean_reversion"
        assert parse_signal_tag("无标签文本") == UNKNOWN_SIGNAL_TAG
        assert parse_signal_tag(None) == UNKNOWN_SIGNAL_TAG
        assert signal_tag_breakdown([]) == []
