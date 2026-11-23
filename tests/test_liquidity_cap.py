"""流动性参与率上限（模拟仓 + 策略回测）与网格整手卖出。

口径：单日最多吃掉当日成交额的 `max_participation_rate`（默认 10%），
超出部分不成交；该上限对买卖双向生效。
"""

from __future__ import annotations

from datetime import date

import pandas as pd

from app.analysis import backtest as bt
from app.sim.broker import MarketSnapshot, OrderGuard, TradingCostSettings


def _snap(amount: float = 20_000.0, price: float = 10.0, asset_type: str = "stock") -> MarketSnapshot:
    return MarketSnapshot(
        code="600000",
        trade_date=date(2024, 1, 2),
        open=price,
        high=price,
        low=price,
        close=price,
        volume=1e9,
        amount=amount,
        asset_type=asset_type,
    )


def _frame(prices: list[float], amount: float = 1e9) -> pd.DataFrame:
    count = len(prices)
    return pd.DataFrame(
        {
            "trade_date": pd.date_range("2023-01-02", periods=count, freq="B"),
            "open": prices,
            "high": prices,
            "low": prices,
            "close": prices,
            "volume": [1e9] * count,
            "amount": [amount] * count,
        }
    )


# ---------------------------------------------------------------------------
# 模拟仓：OrderGuard 计划层截断
# ---------------------------------------------------------------------------


def test_plan_buy_capped_by_turnover() -> None:
    guard = OrderGuard(TradingCostSettings())
    plan = guard.plan_buy(
        code="600000", target_amount=100_000.0, snapshot=_snap(amount=20_000.0), cash=100_000.0
    )
    # 20000 × 10% / 10.005 ≈ 199.9 份 → 整手 100 份
    assert not plan.rejected_reason
    assert plan.shares == 100
    assert "流动性上限" in plan.reason


def test_plan_sell_capped_by_turnover() -> None:
    guard = OrderGuard(TradingCostSettings())
    plan = guard.plan_sell(
        code="600000", shares_wanted=1000.0, snapshot=_snap(amount=20_000.0), sellable=1000.0
    )
    # 20000 × 10% / 9.995（卖出滑点后）≈ 200.1 份 → 整手 200 份
    assert plan.shares == 200
    assert "流动性上限" in plan.reason


def test_snapshot_without_amount_is_not_capped() -> None:
    """成交额缺失时不做截断（fail-open 仅限该字段，其余约束照旧）。"""
    guard = OrderGuard(TradingCostSettings())
    plan = guard.plan_buy(
        code="600000", target_amount=50_000.0, snapshot=_snap(amount=0.0), cash=100_000.0
    )
    assert plan.shares > 1000
    assert "流动性上限" not in plan.reason


# ---------------------------------------------------------------------------
# 策略回测：dual-ma 同样受成交额约束
# ---------------------------------------------------------------------------


def test_dual_ma_blocks_buy_when_turnover_too_small() -> None:
    frame = _frame([10.0] * 20 + [11.0] * 20, amount=2_000.0)
    result = bt.backtest_dual_ma(frame, fast=2, slow=5, code="600000", name="测试")
    assert result.params["流动性截断"] >= 1
    assert not [trade for trade in result.trades if trade.side == "buy"]


def test_dual_ma_trades_normally_with_liquid_turnover() -> None:
    frame = _frame([10.0] * 20 + [11.0] * 20)
    result = bt.backtest_dual_ma(frame, fast=2, slow=5, code="600000", name="测试")
    assert [trade for trade in result.trades if trade.side == "buy"]


# ---------------------------------------------------------------------------
# 网格：卖出按整手，且单日可处理多格（此前缩进错误导致一天只卖一份）
# ---------------------------------------------------------------------------


def test_grid_sells_multiple_whole_lots_per_day(monkeypatch) -> None:
    prices = [10.0] * 6 + [9.0] * 5 + [11.0] * 19  # 先跌 2 格买入，再跳涨 4 格卖出
    frame = _frame(prices)
    frame.attrs.update(
        {"adjust": "qfq", "adjust_requested": "qfq", "adjust_fallback": False}
    )
    monkeypatch.setattr(bt, "resolve_asset_type", lambda *a, **k: "etf")
    monkeypatch.setattr(bt, "load_price_frame", lambda *a, **k: frame)
    if hasattr(bt, "get_instrument_name"):
        monkeypatch.setattr(bt, "get_instrument_name", lambda *a, **k: "测试ETF")

    result = bt.backtest_grid(None, "510300", start=date(2023, 1, 2), end=date(2024, 12, 31))
    assert result is not None
    sells = [trade for trade in result.trades if trade.side == "sell"]
    assert len(sells) >= 2, f"跳涨应逐格卖出多份，实际 {len(sells)} 笔"
    assert all(trade.shares % 100 == 0 for trade in sells), "卖出必须是整手"
