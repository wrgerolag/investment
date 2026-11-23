"""F12-1 / F12-2 回归：双均线回测「信号延迟一根 K 线」与成交口径对照。

背景（设计规格 §4 F12 / §6 验收矩阵）
------------------------------------
旧 `backtest_dual_ma` 是「T 日收盘算信号、T 日收盘价成交」——用当日
收盘价去成交当日收盘才产生的信号，属于前视口径，与 `SimEngine`
「T 日决策 / T+1 成交」不一致。F12-1 把它改成 **T 日收盘算信号 ->
T+1 日成交**（默认按执行日收盘价，与 SimEngine 对齐）；F12-2 增加
`next_open`（按执行日开盘价）作为保守对照，两者并列产出、不替换默认。

这里锁死：
    1. 成交日 = 信号日 + 1，且成交价用**次日**价（不是信号日价）；
    2. `fill_mode="close"` / `"next_open"` 两条结果可分别产出且不同；
    3. 默认 `close` 口径、缺 `open` 列时诚实回退并标注、notes 说明口径。
"""
from __future__ import annotations

import pandas as pd
import pytest

from app.analysis.backtest import backtest_dual_ma, compare_fill_modes
from app.sim.broker import TradingCostSettings, compute_fees

FAST = 2
SLOW = 3

#: 一段「先跌后升再缓升」的短序列（12 根）。`backtest_dual_ma` 有
#: `len(frame) >= slow+5` 的数据充足性守卫，slow=3 时至少要 8 根，
#: 故这里用 12 根短序列而非 3~5 根；首个金叉出现在第 5 根（0 起）。
CLOSES: list[float] = [10.0, 9.0, 8.0, 7.0, 7.5, 8.5, 9.5, 10.5, 11.0, 11.5, 12.0, 12.5]


def _frame(closes: list[float], *, with_open: bool = True, open_factor: float = 0.90) -> pd.DataFrame:
    """构造带真实 OHLC 的短行情；`open_factor` 让开盘价明显不同于收盘价。"""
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


def _golden_days(closes: list[float], fast: int = FAST, slow: int = SLOW) -> list[int]:
    """用与实现一致的 rolling 均线算出「金叉信号日」（0 起索引）。"""
    s = pd.Series(closes, dtype=float)
    ma_f = s.rolling(fast).mean()
    ma_s = s.rolling(slow).mean()
    out: list[int] = []
    for i in range(1, len(closes)):
        pf, ps, f, sl = ma_f.iloc[i - 1], ma_s.iloc[i - 1], ma_f.iloc[i], ma_s.iloc[i]
        if all(pd.notna(x) for x in (pf, ps, f, sl)) and pf <= ps and f > sl:
            out.append(i)
    return out


def _expected_buy_fill(price: float, asset_type: str = "stock") -> float:
    """实现里 `BacktestTrade.price` = compute_fees 返回的含滑点成交价。

    用 shares=1 复算：fill_price 与 shares 无关，只取决于 price 与滑点率。
    """
    fill, _ = compute_fees(
        side="buy", price=price, shares=1.0, asset_type=asset_type, costs=TradingCostSettings()
    )
    return fill


class TestSignalDelayedOneBar:
    """F12-1：成交日 = 信号日 + 1，成交价用次日价。"""

    def test_fill_day_is_signal_day_plus_one(self) -> None:
        frame = _frame(CLOSES)
        golden = _golden_days(CLOSES)
        assert golden, "构造序列必须出现金叉信号"
        g = golden[0]
        result = backtest_dual_ma(frame, fast=FAST, slow=SLOW, initial_cash=100000.0)
        buys = [t for t in result.trades if t.side == "buy"]
        assert buys, "金叉的**次日**应产生买入"
        expected_day = frame.iloc[g + 1]["trade_date"].date()
        assert buys[0].trade_date == expected_day, "成交日必须 = 信号日 + 1"
        # 反证：成交日绝不是信号日当天
        assert buys[0].trade_date != frame.iloc[g]["trade_date"].date()

    def test_fill_price_uses_next_day_close_not_signal_day(self) -> None:
        frame = _frame(CLOSES)
        g = _golden_days(CLOSES)[0]
        result = backtest_dual_ma(frame, fast=FAST, slow=SLOW, initial_cash=100000.0)
        buy = next(t for t in result.trades if t.side == "buy")
        next_close = float(frame.iloc[g + 1]["close"])
        signal_close = float(frame.iloc[g]["close"])
        assert signal_close != next_close, "信号日与次日收盘价必须可区分"
        assert buy.price == pytest.approx(_expected_buy_fill(next_close)), "成交价应基于次日收盘价"
        assert buy.price != pytest.approx(_expected_buy_fill(signal_close)), "不得用信号日价格成交"

    def test_next_open_uses_next_day_open(self) -> None:
        frame = _frame(CLOSES, open_factor=0.90)
        g = _golden_days(CLOSES)[0]
        result = backtest_dual_ma(
            frame, fast=FAST, slow=SLOW, initial_cash=100000.0, fill_mode="next_open"
        )
        buy = next(t for t in result.trades if t.side == "buy")
        next_open = float(frame.iloc[g + 1]["open"])
        next_close = float(frame.iloc[g + 1]["close"])
        assert next_open != next_close
        assert buy.price == pytest.approx(_expected_buy_fill(next_open)), "next_open 用次日开盘价"
        assert buy.trade_date == frame.iloc[g + 1]["trade_date"].date(), "next_open 同样次日成交"

    def test_notes_describe_delayed_fill(self) -> None:
        frame = _frame(CLOSES)
        result = backtest_dual_ma(frame, fast=FAST, slow=SLOW)
        assert any("延迟一根" in note for note in result.notes), "notes 必须写明延迟口径"


class TestCompareFillModes:
    """F12-2：收盘口径与 next_open 并列产出、默认不替换。"""

    def test_two_modes_produced_and_differ(self) -> None:
        frame = _frame(CLOSES, open_factor=0.93)
        cmp = compare_fill_modes(frame, fast=FAST, slow=SLOW, initial_cash=100000.0)
        assert set(cmp) == {"close", "next_open"}
        assert cmp["close"].trades, "收盘口径应有成交"
        assert cmp["next_open"].trades, "next_open 口径应有成交"
        assert cmp["close"].final_value != cmp["next_open"].final_value, "两条结果必须不同"
        assert cmp["close"].trades[0].price != cmp["next_open"].trades[0].price

    def test_direct_calls_produce_distinct_results(self) -> None:
        frame = _frame(CLOSES, open_factor=0.93)
        r_close = backtest_dual_ma(frame, fast=FAST, slow=SLOW, initial_cash=100000.0, fill_mode="close")
        r_open = backtest_dual_ma(frame, fast=FAST, slow=SLOW, initial_cash=100000.0, fill_mode="next_open")
        assert r_close.final_value != r_open.final_value
        assert r_close.params["成交口径"] == "close"
        assert r_open.params["成交口径"] == "next_open"

    def test_default_mode_is_close(self) -> None:
        """不传 fill_mode（既有调用方式）应等价于显式 close。"""
        frame = _frame(CLOSES)
        default = backtest_dual_ma(frame, fast=FAST, slow=SLOW, initial_cash=100000.0)
        explicit = backtest_dual_ma(frame, fast=FAST, slow=SLOW, initial_cash=100000.0, fill_mode="close")
        assert default.final_value == explicit.final_value
        assert [t.price for t in default.trades] == [t.price for t in explicit.trades]

    def test_next_open_without_open_column_falls_back_and_annotates(self) -> None:
        """场外基金等序列无开盘价：诚实回退收盘/净值价并标注，不冒充开盘价。"""
        frame = _frame(CLOSES, with_open=False)
        result = backtest_dual_ma(
            frame, fast=FAST, slow=SLOW, initial_cash=100000.0, fill_mode="next_open"
        )
        assert result.trades, "回退后仍应正常回测"
        assert any("回退" in note for note in result.notes), "回退必须显式标注"
