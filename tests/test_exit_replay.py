"""出场规则 A/B 回放纯函数测试（离线，合成 OHLC）。

重点验证撮合口径与项目文档一致：止损盘中触发、跳空按开盘价、
止盈阶梯按原始仓位比例、一档止盈后保本位移、死叉共同出场。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.analysis.exit_replay import (
    ExitPolicy,
    entry_signals,
    make_cost_fn,
    paired_diff,
    run_policy,
    summarize,
)


def _frame(
    closes: list[float],
    *,
    opens: list[float | None] | None = None,
    highs: list[float | None] | None = None,
    lows: list[float | None] | None = None,
) -> pd.DataFrame:
    """None 元素表示该位置用默认值（open=close、影线包住开收）。"""
    n = len(closes)
    ops = list(opens) if opens is not None else [None] * n
    his = list(highs) if highs is not None else [None] * n
    los = list(lows) if lows is not None else [None] * n
    out_o, out_h, out_l = [], [], []
    for c, o, hi, lo in zip(closes, ops, his, los, strict=True):
        o = c if o is None else o
        hi = max(o, c) * 1.0005 if hi is None else hi
        lo = min(o, c) * 0.9995 if lo is None else lo
        out_o.append(o)
        out_h.append(hi)
        out_l.append(lo)
    return pd.DataFrame(
        {
            "trade_date": pd.bdate_range("2024-01-01", periods=n),
            "open": out_o,
            "high": out_h,
            "low": out_l,
            "close": closes,
        }
    )


def _cost_fn(asset_type: str = "etf"):
    return make_cost_fn(
        asset_type=asset_type,
        commission_rate=1e-4,
        min_commission=0.0,
        stamp_tax_rate=5e-4,
        transfer_fee_rate=1e-5,
        slippage_rate=5e-4,
    )


def _entry_path(n_pre: int = 80, n_rise: int = 12) -> list[float]:
    """先横盘再抬升：构造一个可确认的金叉（confirm=2 的第 2 天触发）。"""
    base = [100.0] * n_pre
    rise = [100.0 + i * 1.5 for i in range(1, n_rise + 1)]
    return base + rise


def test_entry_signals_confirm_and_trend_filter():
    """confirm=2：快线上方第 2 天才发买入；价格没站上慢线不发买入。"""
    closes = pd.Series(_entry_path())
    buy, _ = entry_signals(closes, fast=20, slow=60, confirm=2)
    fast_ma = closes.rolling(20).mean()
    slow_ma = closes.rolling(60).mean()
    above = (fast_ma > slow_ma).fillna(False)
    # 全序列买入信号只在「above 第 2 天」出现，且当日 close > slow_ma
    idx = np.where(buy)[0]
    assert len(idx) >= 1
    for i in idx:
        assert bool(above.iloc[i]) and bool(above.iloc[i - 1]) and not bool(above.iloc[i - 2])
        assert closes.iloc[i] > slow_ma.iloc[i]


def test_stop_triggers_intraday_at_stop_price():
    """盘中跌破止损价 → 按止损价成交；亏损幅度与止损距离一致（费前）。"""
    closes = _entry_path()
    # 找到买入信号日，紧接其后制造一根插针跌破止损价的 K 线
    sig = pd.Series(closes)
    buy, _ = entry_signals(sig, fast=20, slow=60, confirm=2)
    i = int(np.where(buy)[0][0])
    entry_i = i + 1
    entry = closes[entry_i]
    stop = entry * 0.98  # min_stop_pct=2% 主导（横盘期 ATR 很小）
    # 在 entry_i+1 放一根：收盘小幅回升但 low 触到止损
    crash = entry * 0.985
    closes = closes[: entry_i + 1] + [crash] + closes[entry_i + 1 :]
    lows = [None] * (entry_i + 1) + [stop * 0.99] + [None] * (len(closes) - entry_i - 2)
    frame = _frame(closes, lows=lows)
    policy = ExitPolicy(use_stops=True, min_stop_pct=0.02)
    trades, total = run_policy("X", frame, policy, _cost_fn())
    assert len(trades) == 1
    t = trades[0]
    assert t.closed and t.exit_reason == "stop" and t.stop_used
    sell_fill = [f for f in t.fills if f.side == "sell"][0]
    assert sell_fill.price == pytest.approx(stop, rel=1e-2), "止损价成交（含滑点，量级一致）"
    assert t.realized_return < 0
    assert total < 1.0


def test_gap_down_fills_at_open():
    """跳空低开穿止损 → 按开盘价成交（M-7 口径），不按止损价假装成交。"""
    closes = _entry_path()
    sig = pd.Series(closes)
    buy, _ = entry_signals(sig, fast=20, slow=60, confirm=2)
    i = int(np.where(buy)[0][0])
    entry_i = i + 1
    entry = closes[entry_i]
    gap_open = entry * 0.94  # 开盘直接跳空跌破止损（止损价 = entry*0.98 由策略推出）
    closes = closes[: entry_i + 1] + [gap_open * 1.002] + closes[entry_i + 1 :]
    opens = [None] * (entry_i + 1) + [gap_open] + [None] * (len(closes) - entry_i - 2)
    frame = _frame(closes, opens=opens)
    policy = ExitPolicy(use_stops=True, min_stop_pct=0.02)
    trades, _ = run_policy("X", frame, policy, _cost_fn())
    t = trades[0]
    sell_fill = [f for f in t.fills if f.side == "sell"][0]
    assert t.exit_reason == "stop_gap"
    assert sell_fill.price == pytest.approx(gap_open, rel=1e-2), "跳空按开盘价成交（含滑点）"
    assert t.realized_return < -0.05, "跳空 6% 的亏损应如实落在收益里"


def test_tp_ladder_and_breakeven():
    """止盈一档卖 1/3、保本位移后回踩按入场价出剩余——先盈后保本。"""
    closes = _entry_path()
    sig = pd.Series(closes)
    buy, _ = entry_signals(sig, fast=20, slow=60, confirm=2)
    i = int(np.where(buy)[0][0])
    entry_i = i + 1
    entry = closes[entry_i]
    # 涨 6%（触发 5% 档位）→ 回落到入场价附近（触发保本止损）
    up = entry * 1.06
    back = entry * 1.002
    closes = closes[: entry_i + 1] + [up, back] + closes[entry_i + 1 :]
    lows = (
        [None] * (entry_i + 1)
        + [None, back * 0.999]
        + [None] * (len(closes) - entry_i - 3)
    )
    frame = _frame(closes, lows=lows)
    policy = ExitPolicy(
        use_stops=True,
        min_stop_pct=0.02,
        tp_ladder=((0.05, 0.5),),
        stop_atr=0.0,  # 初始止损距离被 min_stop_pct 主导（2%）
        trailing_atr=0.0,  # 吊灯不参与，隔离保本位移的效果
    )
    trades, total = run_policy("X", frame, policy, _cost_fn())
    t = trades[0]
    assert t.tp_used, "6% 的上涨必须触发 5% 止盈档"
    sells = [f for f in t.fills if f.side == "sell"]
    assert abs(sum(f.fraction for f in sells) - 1.0) < 1e-9, "卖出比例合计必须为 1"
    assert t.realized_return > 0, "一档 +5% 落袋、剩余保本出场 → 整笔应为正"
    assert total > 1.0


def test_baseline_exits_on_death_cross():
    """基线臂：只有死叉出场，不碰止损/止盈。"""
    closes = _entry_path()
    sig = pd.Series(closes)
    buy, _ = entry_signals(sig, fast=20, slow=60, confirm=2)
    i = int(np.where(buy)[0][0])
    entry_i = i + 1
    # 快线下穿需要 ~20 根持续下跌
    fall = [closes[entry_i] * (1.0 - 0.004 * k) for k in range(1, 40)]
    closes = closes[: entry_i + 1] + fall
    frame = _frame(closes)
    policy = ExitPolicy(use_stops=False)
    trades, _ = run_policy("X", frame, policy, _cost_fn())
    assert len(trades) >= 1
    t = trades[0]
    assert not t.stop_used and not t.tp_used
    assert any(f.reason == "death_cross" for f in t.fills), "基线只能死于死叉"
    assert t.realized_return < 0


def test_summarize_and_paired_diff():
    """汇总口径：胜率/盈亏因子/使用率；配对差值的 t 与单侧 p。"""
    from app.analysis.exit_replay import Fill, TradeResult

    def _trade(ret: float, *, stop: bool = False, tp: bool = False, open_: bool = False) -> TradeResult:
        return TradeResult(
            code="X",
            entry_date=pd.Timestamp("2024-01-02"),
            entry_price=10.0,
            fills=[Fill(pd.Timestamp("2024-01-02"), "buy", 10.0, 1.0, "golden_cross")],
            closed=not open_,
            realized_return=ret,
            exit_reason="open" if open_ else "stop",
            stop_used=stop,
            tp_used=tp,
        )

    trades = [_trade(0.02, tp=True), _trade(-0.01, stop=True), _trade(0.03), _trade(0.01, open_=True)]
    summary = summarize(trades, total_return=1.05)
    assert summary["n_trades"] == 4
    assert summary["open_at_end"] == 1
    assert summary["stop_exit_share"] == 0.25
    assert summary["n_closed"] == 3
    assert summary["win_rate"] == 0.5 * 4 / 3, "open 盯市不计入胜率"

    diff = paired_diff([0.0, 0.01, 0.02, -0.01, 0.005], [0.01, 0.02, 0.01, 0.005, 0.02])
    assert diff["n_pairs"] == 5
    assert diff["mean_diff"] > 0
    assert 0.0 <= diff["p_one_sided"] <= 1.0
