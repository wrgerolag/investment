"""B1 基准战法引擎回归：买入持有（分母）与趋势闸门（择时下限）。

为什么这两条值得专门的测试
------------------------
它们不是"又一个策略"，而是**比较基线**：

* `backtest_buy_hold` 提供"什么都不做"的分母。它如果偷偷调仓、或者成本口径
  与其它战法不一致，所有"某战法跑赢基准多少"的结论都会失真。
* `backtest_trend_gate` 是最常见的公开战法（20 日动量闸门的单标的形式）。
  它必须是**无前视**的：T 日收盘算信号、T+1 成交，绝不能拿当天的信号
  用当天的价格成交——那是回测虚高最常见的来源。

这里锁死四件事：
    1. 买入持有净值 = 现金余额 + 股数 × 收盘价（纯线性，无隐藏调仓）；
    2. 买入持有只在首日成交一次，`trade_count=1`、`win_rate=0.0`（基准占位）；
    3. 趋势闸门首个成交日 = 首个可判定信号日 + 1 个交易日；
    4. 单边下跌时趋势闸门保持空仓、净值不动（不亏手续费）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from app.analysis import backtest as bt

INITIAL_CASH = 100000.0


def _frame(
    closes: list[float], *, with_open: bool = False, open_factor: float = 0.98
) -> pd.DataFrame:
    """构造短行情：真实 OHLC 列 + 非零成交量（成交量为 0 会被当成停牌）。"""
    n = len(closes)
    data: dict[str, object] = {
        "trade_date": pd.date_range("2022-01-03", periods=n, freq="B"),
        "high": [c * 1.01 for c in closes],
        "low": [c * 0.99 for c in closes],
        "close": list(closes),
        "volume": [1000.0] * n,
    }
    if with_open:
        data["open"] = [c * open_factor for c in closes]
    return pd.DataFrame(data)


# ---------------------------------------------------------------------------
# 买入持有
# ---------------------------------------------------------------------------


def test_buy_hold_equity_is_linear_in_close():
    """净值必须严格等于「剩余现金 + 股数 × 收盘价」，否则基准被污染过。"""
    closes = [10.0, 10.5, 9.8, 11.2, 12.0]
    result = bt.backtest_buy_hold(_frame(closes), code="510300", asset_type="etf")

    assert len(result.equity_curve) == len(closes)
    points = result.equity_curve
    # 用前两点反解出「股数」与「剩余现金」，再验证每一根 K 线都落在同一直线上
    shares = (points[0]["equity"] - points[1]["equity"]) / (points[0]["close"] - points[1]["close"])
    cash = points[0]["equity"] - shares * points[0]["close"]
    assert shares > 0
    assert 0.0 <= cash < INITIAL_CASH  # 建仓成本花掉了一部分现金
    for point in points:
        expected = cash + shares * point["close"]
        assert abs(point["equity"] - expected) <= 0.02


def test_buy_hold_trades_once_and_marks_baseline_fields():
    result = bt.backtest_buy_hold(_frame([10.0, 11.0, 12.0]), code="510300", asset_type="etf")
    assert result.trade_count == 1
    assert result.win_rate == 0.0
    assert result.trades[0].side == "buy"
    assert "基准" in result.trades[0].reason
    assert result.strategy == "buy-and-hold"
    # notes 必须写清楚 win_rate/trade_count 是基准占位值，避免被当成策略指标
    assert any("占位值" in note for note in result.notes)


def test_buy_hold_flat_price_only_loses_cost():
    """横盘时买入持有的亏损只应该来自一次买入成本（费率约千分之一量级）。"""
    result = bt.backtest_buy_hold(_frame([10.0] * 6), code="510300", asset_type="etf")
    assert result.total_return < 0
    assert result.total_return > -0.02
    # 价格不动 → 基准收益正好是 0（这里是"标的收益"，与净值口径分开算）
    assert abs(result.benchmark_return) < 1e-9


def test_buy_hold_empty_frame_is_reported_not_crashed():
    result = bt.backtest_buy_hold(pd.DataFrame(), code="510300", asset_type="etf")
    assert result.trade_count == 0
    assert any("数据不足" in note for note in result.notes)


# ---------------------------------------------------------------------------
# 趋势闸门
# ---------------------------------------------------------------------------


def test_trend_gate_first_fill_is_the_day_after_the_first_signal():
    """无前视的核心断言：信号日与成交日必须相差一个交易日。"""
    lookback = 3
    closes = [10.0, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8]
    frame = _frame(closes)
    result = bt.backtest_trend_gate(frame, lookback=lookback, code="510300", asset_type="etf")

    assert result.trades, "单调上涨行情必须至少建仓一次"
    first = result.trades[0]
    assert first.side == "buy"
    # shift(lookback) 之后第一个可判定日为 lookback；成交应在它的下一个交易日
    signal_day = frame["trade_date"].iloc[lookback].date()
    expected_day = frame["trade_date"].iloc[lookback + 1].date()
    assert first.trade_date == expected_day
    assert first.trade_date > signal_day


def test_trend_gate_stays_flat_when_price_below_reference():
    """单边下跌：趋势闸门不应开仓，净值原封不动（空仓不产生任何成本）。"""
    closes = [10.0 - 0.1 * i for i in range(12)]
    result = bt.backtest_trend_gate(_frame(closes), lookback=3, code="510300", asset_type="etf")

    assert result.trade_count == 0
    assert abs(result.total_return) < 1e-9
    for point in result.equity_curve:
        assert abs(point["equity"] - INITIAL_CASH) < 0.01


def test_trend_gate_insufficient_data_is_reported():
    result = bt.backtest_trend_gate(_frame([10.0, 10.1]), lookback=20, code="510300")
    assert result.trade_count == 0
    assert any("数据不足" in note for note in result.notes)


def test_trend_gate_next_open_is_cheaper_when_open_below_close():
    """保守对照口径：开盘价低于收盘价时，用开盘价成交应买到更多份额。"""
    closes = [10.0, 10.2, 10.4, 10.6, 10.8, 11.0, 11.2, 11.4, 11.6]
    frame = _frame(closes, with_open=True, open_factor=0.98)

    close_mode = bt.backtest_trend_gate(
        frame, lookback=3, code="510300", asset_type="etf", fill_mode="close"
    )
    open_mode = bt.backtest_trend_gate(
        frame, lookback=3, code="510300", asset_type="etf", fill_mode="next_open"
    )

    assert close_mode.trades and open_mode.trades
    assert open_mode.params["成交口径"] == "next_open"
    assert open_mode.final_value > close_mode.final_value


# ---------------------------------------------------------------------------
# run_backtest 分发
# ---------------------------------------------------------------------------


def test_run_backtest_dispatches_new_strategies(monkeypatch):
    """CLI/Web 统一入口必须能调到两个新引擎，且未知策略报错里要列出它们。"""
    frame = _frame([10.0, 10.2, 10.4, 10.6, 10.8, 11.0, 11.2, 11.4])
    monkeypatch.setattr(bt, "load_price_frame", lambda *a, **k: frame)
    monkeypatch.setattr(bt, "resolve_asset_type", lambda settings, code: "etf")
    monkeypatch.setattr(bt, "get_instrument_name", lambda settings, code: "测试ETF")
    settings = SimpleNamespace(strategy=SimpleNamespace(backtest_initial_cash=INITIAL_CASH))

    hold = bt.run_backtest(settings, code="510300", strategy="buy-hold")
    gate = bt.run_backtest(settings, code="510300", strategy="trend-gate", fast=3)

    assert hold is not None and hold.strategy == "buy-and-hold"
    assert gate is not None and gate.strategy == "trend-gate"
    assert gate.params["lookback"] == 3
    assert gate.name == "测试ETF"

    with pytest.raises(ValueError, match="buy-hold"):
        bt.run_backtest(settings, code="510300", strategy="no-such-strategy")
