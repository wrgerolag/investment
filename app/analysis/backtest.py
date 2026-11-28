"""回测：双均线、定投、网格。

设计要点
--------
* **数据来源只有本地库**：回测快、可复现，不产生网络请求。
* 采用「T 日收盘算信号 -> T+1 日成交」的口径（F12-1），与 `SimEngine`
  的无未来函数撮合时序对齐：信号只用当日及之前的数据，成交用**次日**价格，
  绝不在信号当日用自己的信号成交。默认按次日收盘价成交（`fill_mode="close"`）；
  `fill_mode="next_open"` 为保守对照，按次日开盘价成交。
  代价是回测结果会比「当日收盘成交」难看，且没有盘中止损；
  因此本模块用于**策略比较与心态校准**，不是实盘收益承诺。
* 股票按 T+1 处理（当日买入不可当日卖出），基金按份额成交。
* 所有指标（年化、回撤、夏普、波动率、胜率）都在本模块统一实现，便于对比。

成本模型（L-15 修复）
-------------------
早先各策略各写一套费用：卖出缺印花税（2023-08 起 0.05%）与过户费、
定投缺赎回费、网格对基金套 5 元最低佣金——**回测结果系统性偏乐观**。
现在统一走 `app.sim.broker.compute_fees`（与模拟仓同一套成本模型：
佣金按资产类型分离、印花税仅卖出、基金按申购/赎回费且免五、基金无滑点）。
`fee_rate` 参数保留为**额外费用率**（默认 0），用于敏感性测试。

基金口径（H-6 修复）
-------------------
场外基金用**累计净值**（acc_nav，分红再投资）回测。早先用单位净值，
每一次分红都被记成一次暴跌——TWR/IRR/最大回撤全部被污染，
货币基金更严重（unit_nav 恒为 1.00，收益恒 ≈ 0）。
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Literal

import numpy as np
import pandas as pd
from loguru import logger

from app.analysis.prices import (
    RISK_FREE_RATE,
    TRADING_DAYS_PER_YEAR,
    compute_metrics,
    get_instrument_name,
    load_price_frame,
    resolve_asset_type,
)
from app.config import AppSettings, normalize_code
from app.schemas import BacktestResult, BacktestTrade
from app.sim.broker import (
    LOT_SIZE,
    MarketSnapshot,
    OrderGuard,
    TradingCostSettings,
    compute_fees,
)

# 数据加载（load_price_frame / get_instrument_name）与通用指标（compute_metrics）
# 统一放在 app/analysis/prices.py，此处直接复用，避免与 fund.py 循环依赖。


def _backtest_costs() -> TradingCostSettings:
    """回测用的成本模型（与模拟仓同一套参数）。"""
    return TradingCostSettings()


def _snapshot_for(
    data: pd.DataFrame, i: int, *, day: date, asset_type: str, code: str, name: str
) -> MarketSnapshot | None:
    """把第 i 根 K 线转成撮合用的行情快照。

    成交量为 0 视为停牌/无成交（与 `SimEngine` 的「当日无行情」一致）；
    场外基金与指数按净值申赎，不受停牌/涨跌停约束，也不要求成交量。
    """
    row = data.iloc[i]
    volume = row["volume"] if "volume" in data.columns else None
    volume = None if volume is None or pd.isna(volume) else float(volume)
    if asset_type not in ("fund", "index") and volume is not None and volume <= 0:
        return None

    def _num(column: str) -> float | None:
        value = row[column] if column in data.columns else None
        return None if value is None or pd.isna(value) else float(value)

    prev_close = float(data.iloc[i - 1]["close"]) if i > 0 else None
    return MarketSnapshot(
        code=code,
        trade_date=day,
        open=_num("open"),
        high=_num("high"),
        low=_num("low"),
        close=float(row["close"]),
        volume=volume,
        amount=_num("amount"),
        prev_close=prev_close,
        asset_type=asset_type,
        name=name,
    )


def _buyable_shares(
    cash: float, price: float, asset_type: str, costs: TradingCostSettings, extra_rate: float = 0.0
) -> float:
    """按现金与真实费率算可买份数（基金按 0.01 份，交易所标的按整手）。"""
    if price <= 0 or cash <= 0:
        return 0.0
    if asset_type == "fund":
        rate = extra_rate + costs.fund_purchase_rate
        return math.floor(cash / (price * (1.0 + rate)) * 100.0) / 100.0
    # 交易所标的：佣金之外还要留出滑点，否则低價标的按整手取整后
    # 常常刚好差几十块，`gross + total <= cash` 不成立 → 整笔买入被静默跳过。
    rate = extra_rate + costs.commission_rate(asset_type) + costs.slippage_rate
    raw = cash / (price * (1.0 + rate))
    return math.floor(raw / LOT_SIZE) * LOT_SIZE


# ---------------------------------------------------------------------------
# 买入持有（基准盘的"什么都不做"）
# ---------------------------------------------------------------------------


def backtest_buy_hold(
    frame: pd.DataFrame,
    *,
    initial_cash: float = 100000.0,
    fee_rate: float = 0.0,
    asset_type: str = "stock",
    code: str = "",
    name: str = "",
) -> BacktestResult:
    """买入持有：第一根 K 线收盘全仓买入，持有到最后一根，永不卖出。

    为什么需要它
    ------------
    公开战法（双均线、定投、网格）跑出来的年化/夏普/回撤，如果不和
    「什么都不做」比，就分不清收益是策略赚的还是标的涨的。基准盘把
    这个分母固定下来，`scripts/baseline_panel.py` 的每条战法都与它同区间、
    同成本模型、同净值估值口径对比。

    口径说明（与 `backtest_dual_ma` 一致，不是另一套）
    ------------------------------------------------
    * 成交用第一根 K 线**收盘价**（含滑点/佣金，走 `compute_fees`）；
    * 净值按每日收盘价估值，分红再投资由 `load_price_frame` 的复权口径决定；
    * **不产生卖出**，因此 `win_rate` 与「平仓次数」含义不同：
      这里 `win_rate=0.0`、`trade_count=1`，报告里必须按基准读，
      不能当成策略胜率与策略交易笔数（notes 里会写死这一点）。
    """
    if frame is None or frame.empty:
        return BacktestResult(
            code=code, name=name, strategy="buy-and-hold",
            start=date.today(), end=date.today(), initial_cash=initial_cash,
            notes=["数据不足：没有可用 K 线"],
        )

    data = frame.copy().reset_index(drop=True)
    close = data["close"].astype(float)
    costs = _backtest_costs()
    entry_price = float(close.iloc[0])
    cash = float(initial_cash)
    shares = _buyable_shares(cash, entry_price, asset_type, costs, fee_rate)
    trades: list[BacktestTrade] = []

    if shares > 0:
        fill_price, fee = compute_fees(
            side="buy", price=entry_price, shares=shares, asset_type=asset_type, costs=costs
        )
        if fee_rate:
            fee.commission += fee.gross * fee_rate
        if fee.gross + fee.total <= cash:
            cash -= fee.gross + fee.total
            shares = float(shares)
            first_day = data.iloc[0]["trade_date"]
            trades.append(
                BacktestTrade(
                    trade_date=first_day.date() if hasattr(first_day, "date") else first_day,
                    side="buy", price=fill_price, shares=shares,
                    amount=fee.gross, fee=fee.total, reason="基准：首日收盘全仓买入并持有",
                )
            )
        else:
            shares = 0.0
            logger.debug(f"[回测] {code} 买入持有建仓被费用挡下，保持空仓")

    equity_points: list[dict[str, Any]] = []
    for i in range(len(data)):
        row = data.iloc[i]
        day = row["trade_date"]
        close_price = float(row["close"])
        total = cash + shares * close_price
        equity_points.append(
            {
                "date": day.isoformat() if hasattr(day, "isoformat") else str(day),
                "equity": round(total, 2),
                "close": round(close_price, 4),
                "position": round(shares * close_price / total, 4) if total else 0.0,
            }
        )

    equity = pd.Series([p["equity"] for p in equity_points])
    metrics = compute_metrics(equity, initial_cash=initial_cash, trade_count=len(trades))
    benchmark = float(close.iloc[-1] / close.iloc[0] - 1.0) if entry_price > 0 else 0.0
    notes = [
        "买入持有基准：首日收盘价全仓买入，之后不交易、不止损、不调仓",
        "成本仍按 compute_fees 真实费率计一次（佣金/过户费/滑点），与其它战法同口径",
        "win_rate=0 / trade_count=1 是基准的占位值，不代表策略胜率与交易频率",
        "结果用于给公开战法提供分母，不代表未来收益",
    ]
    adjust_used = frame.attrs.get("adjust")
    if adjust_used:
        notes.append(f"价格口径：实际使用 {adjust_used}")

    return BacktestResult(
        code=code,
        name=name,
        strategy="buy-and-hold",
        start=data.iloc[0]["trade_date"].date(),
        end=data.iloc[-1]["trade_date"].date(),
        initial_cash=initial_cash,
        final_value=metrics["final_value"],
        total_return=metrics["total_return"],
        annual_return=metrics["annual_return"],
        max_drawdown=metrics["max_drawdown"],
        volatility=metrics["volatility"],
        sharpe=metrics["sharpe"],
        win_rate=0.0,
        trade_count=len(trades),
        benchmark_return=round(benchmark, 6),
        equity_curve=equity_points,
        trades=trades,
        params={"初始资金": initial_cash, "额外费用率": fee_rate, "成交口径": "首日收盘价"},
        notes=notes,
    )


# ---------------------------------------------------------------------------
# 趋势闸门（现价在 N 日前的价格之上才持有）
# ---------------------------------------------------------------------------


def backtest_trend_gate(
    frame: pd.DataFrame,
    *,
    lookback: int = 20,
    initial_cash: float = 100000.0,
    fee_rate: float = 0.0,
    asset_type: str = "stock",
    code: str = "",
    name: str = "",
    fill_mode: Literal["close", "next_open"] = "close",
    enforce_constraints: bool = True,
) -> BacktestResult:
    """趋势闸门：`close > close[lookback 天前]` 才持有，否则空仓。

    这是流传最广的「月度动量 / 20 日动量」战法的**单标的形式**：
    不做横截面排序、不换标的，只在「趋势还在不在」上二选一。
    公开资料里大量「战法测评」用的就是这一条，放进基准盘是为了给
    择时类战法的收益提供一个可比较的下限——如果某条复杂战法连
    「20 日动量闸门」都打不过，它就没有存在价值。

    信号时序与 `backtest_dual_ma` 完全一致（F12-1）：T 日收盘算信号，
    T+1 日成交，绝不在信号当日用自己的信号成交。
    """
    if frame is None or frame.empty or len(frame) < lookback + 5:
        return BacktestResult(
            code=code, name=name, strategy="trend-gate",
            start=date.today(), end=date.today(), initial_cash=initial_cash,
            notes=[f"数据不足：需要至少 {lookback + 5} 个交易日"],
        )

    data = frame.copy().reset_index(drop=True)
    close = data["close"].astype(float)
    data["trend_ref"] = close.shift(lookback)

    costs = _backtest_costs()
    cash = float(initial_cash)
    settled = 0.0
    pending = 0.0
    trades: list[BacktestTrade] = []
    equity_points: list[dict[str, Any]] = []
    wins = 0
    closes = 0
    entry_cost = 0.0
    pending_signal: str | None = None
    blocked_buys = 0
    blocked_sells = 0
    order_guard = OrderGuard(costs)
    open_fallbacks = 0

    for i in range(len(data)):
        row = data.iloc[i]
        close_price = float(row["close"])
        day = row["trade_date"].date() if hasattr(row["trade_date"], "date") else row["trade_date"]

        if fill_mode == "next_open":
            raw_open = row.get("open") if "open" in data.columns else None
            open_price = float(raw_open) if raw_open is not None and pd.notna(raw_open) else 0.0
            if open_price > 0:
                exec_price = open_price
            else:
                exec_price = close_price
                open_fallbacks += 1
        else:
            exec_price = close_price

        settled += pending
        pending = 0.0

        snapshot = (
            _snapshot_for(data, i, day=day, asset_type=asset_type, code=code, name=name)
            if enforce_constraints
            else None
        )

        if pending_signal == "buy" and settled == 0 and cash > exec_price:
            allowed, blocked_reason = (
                order_guard.can_buy(snapshot) if enforce_constraints else (True, "")
            )
            if not allowed:
                blocked_buys += 1
                logger.debug(f"[回测] {code} {day} 趋势闸门买入被拦截：{blocked_reason}")
            else:
                shares = _buyable_shares(cash, exec_price, asset_type, costs, fee_rate)
                if shares > 0:
                    fill_price, fee = compute_fees(
                        side="buy", price=exec_price, shares=shares, asset_type=asset_type, costs=costs
                    )
                    if fee.gross + fee.total <= cash:
                        cash -= fee.gross + fee.total
                        pending = float(shares)
                        entry_cost = fee.total
                        trades.append(
                            BacktestTrade(
                                trade_date=day, side="buy", price=fill_price, shares=float(shares),
                                amount=fee.gross, fee=fee.total,
                                reason=f"收盘价站上 {lookback} 日前价格",
                            )
                        )
        elif pending_signal == "sell" and (settled > 0 or pending > 0):
            allowed, blocked_reason = (
                order_guard.can_sell(snapshot, settled + pending)
                if enforce_constraints
                else (True, "")
            )
            if not allowed:
                blocked_sells += 1
                logger.debug(f"[回测] {code} {day} 趋势闸门卖出被拦截：{blocked_reason}")
            else:
                shares = settled + pending
                fill_price, fee = compute_fees(
                    side="sell", price=exec_price, shares=shares, asset_type=asset_type, costs=costs
                )
                if fee_rate:
                    fee.commission += fee.gross * fee_rate
                gross = fee.gross
                pnl = gross - fee.total - entry_cost
                cash += gross - fee.total
                closes += 1
                if pnl > 0:
                    wins += 1
                trades.append(
                    BacktestTrade(
                        trade_date=day, side="sell", price=fill_price, shares=shares,
                        amount=gross, fee=fee.total,
                        reason=(
                            f"收盘价跌破 {lookback} 日前价格"
                            f"（{'盈利' if pnl > 0 else '亏损'} {pnl:,.0f}）"
                        ),
                    )
                )
                settled = 0.0
                pending = 0.0
                entry_cost = 0.0

        total = cash + (settled + pending) * close_price
        equity_points.append(
            {
                "date": day.isoformat() if hasattr(day, "isoformat") else str(day),
                "equity": round(total, 2),
                "close": round(close_price, 4),
                "position": round((settled + pending) * close_price / total, 4) if total else 0.0,
            }
        )

        # ---- 用今日收盘生成信号，供明日成交（F12-1）----
        ref = row["trend_ref"]
        trend_ok = pd.notna(ref) and close_price > float(ref)
        holding = (settled + pending) > 0
        if trend_ok and not holding:
            pending_signal = "buy"
        elif (not trend_ok) and holding:
            pending_signal = "sell"
        else:
            pending_signal = None

    equity = pd.Series([p["equity"] for p in equity_points])
    metrics = compute_metrics(equity, initial_cash=initial_cash, trade_count=len(trades))
    first_tradable = int(data["trend_ref"].first_valid_index() or 0)
    benchmark = float(close.iloc[-1] / close.iloc[first_tradable] - 1.0)

    fill_label = "执行日收盘价" if fill_mode == "close" else "执行日开盘价"
    notes = [
        f"趋势闸门：T 日收盘价高于 {lookback} 日前收盘价则持有，T+1 按{fill_label}成交",
        "信号只做二选一（持有/空仓），不做横截面排序与换标的",
        f"买入持有基准从第 {first_tradable + 1} 根（闸门可判定）起算",
        "结果用于策略比较，不代表未来收益",
    ]
    if open_fallbacks:
        notes.append(f"next_open 模式：{open_fallbacks} 个交易日无有效开盘价，已回退收盘价")
    if enforce_constraints:
        notes.append(
            f"涨跌停/停牌约束与模拟仓同一套 OrderGuard：拦截买入 {blocked_buys} 次、卖出 {blocked_sells} 次"
        )

    return BacktestResult(
        code=code,
        name=name,
        strategy="trend-gate",
        start=data.iloc[0]["trade_date"].date(),
        end=data.iloc[-1]["trade_date"].date(),
        initial_cash=initial_cash,
        final_value=metrics["final_value"],
        total_return=metrics["total_return"],
        annual_return=metrics["annual_return"],
        max_drawdown=metrics["max_drawdown"],
        volatility=metrics["volatility"],
        sharpe=metrics["sharpe"],
        win_rate=round(wins / closes, 4) if closes else 0.0,
        trade_count=len(trades),
        benchmark_return=round(benchmark, 6),
        equity_curve=equity_points,
        trades=trades,
        params={
            "lookback": lookback,
            "额外费用率": fee_rate,
            "初始资金": initial_cash,
            "成交口径": fill_mode,
            "执行约束": "涨跌停/停牌" if enforce_constraints else "未启用（对照）",
            "拦截买入": blocked_buys,
            "拦截卖出": blocked_sells,
        },
        notes=notes,
    )


# ---------------------------------------------------------------------------
# 双均线
# ---------------------------------------------------------------------------


def backtest_dual_ma(
    frame: pd.DataFrame,
    *,
    fast: int = 20,
    slow: int = 60,
    initial_cash: float = 100000.0,
    fee_rate: float = 0.0,
    asset_type: str = "stock",
    code: str = "",
    name: str = "",
    fill_mode: Literal["close", "next_open"] = "close",
    enforce_constraints: bool = True,
) -> BacktestResult:
    """双均线策略回测（金叉全仓买入、死叉清仓，T+1）。

    成交口径（F12-1 / F12-2）
    ------------------------
    **信号延迟一根 K 线成交**：T 日收盘算出金叉/死叉信号，T+1 日才成交，
    绝不在信号当日用自己的信号成交——与 `SimEngine` 的「T 日决策 / T+1 成交」
    时序对齐。这是默认口径（`fill_mode="close"`），**会改变历史回测数字**：
    旧实现是「当日收盘算信号、当日收盘价成交」，属于前视口径。

    `fill_mode` 只决定「执行日」用哪个价格成交，两种都用**次日**价格：
      * ``"close"``（默认）：按执行日（T+1）**收盘价**成交，与 SimEngine 一致；
      * ``"next_open"``：按执行日（T+1）**开盘价**成交，作为保守对照。
    净值曲线一律按执行日收盘价估值，与成交价口径无关。新增参数是可选项，
    既有调用不传 `fill_mode` 时自动走新口径（收盘价），函数签名向后兼容。

    Args:
        asset_type: 资产类型（决定成本模型与整手规则；基金按 0.01 份）。
        fee_rate: **额外**费用率（默认 0）——基础成本已由 compute_fees 计入。
        fill_mode: 成交价口径，见上；默认 ``"close"``。
        enforce_constraints: 是否按模拟仓同一套 `OrderGuard` 拦截
            「涨停买入 / 跌停卖出 / 停牌成交」（默认 True）。
            传 False 只用于「修复前后差异」对照，不应作为生产口径。
    """
    if frame is None or frame.empty or len(frame) < slow + 5:
        return BacktestResult(
            code=code, name=name, strategy="dual-ma",
            start=date.today(), end=date.today(), initial_cash=initial_cash,
            notes=[f"数据不足：需要至少 {slow + 5} 个交易日"],
        )

    adjust_used = frame.attrs.get("adjust")
    adjust_requested = frame.attrs.get("adjust_requested")
    adjust_fallback = bool(frame.attrs.get("adjust_fallback"))
    data = frame.copy().reset_index(drop=True)
    close = data["close"].astype(float)
    data["ma_fast"] = close.rolling(fast).mean()
    data["ma_slow"] = close.rolling(slow).mean()

    costs = _backtest_costs()
    cash = float(initial_cash)
    settled = 0.0  # 可卖份额（T+1 之后）
    pending = 0.0  # 当日买入、尚不可卖的份额
    trades: list[BacktestTrade] = []
    equity_points: list[dict[str, Any]] = []
    wins = 0
    closes = 0
    entry_cost = 0.0
    #: 昨日（T 日）收盘产生的信号，今日（T+1）执行。取值 None / "buy" / "sell"。
    pending_signal: str | None = None
    #: next_open 模式下序列没有有效开盘价时回退收盘价的天数（用于诚实标注）。
    open_fallbacks = 0
    #: 被涨跌停/停牌拦下的委托数（与模拟仓 OrderGuard 同口径）。
    blocked_buys = 0
    blocked_sells = 0
    #: 因「单日成交额参与率上限」被截断的笔数。
    liquidity_capped = 0
    order_guard = OrderGuard(costs)

    for i in range(len(data)):
        row = data.iloc[i]
        close_price = float(row["close"])
        day = row["trade_date"].date() if hasattr(row["trade_date"], "date") else row["trade_date"]

        # 执行日价格：两种口径都用【今日】价格（即信号日的次日），不回看信号日。
        if fill_mode == "next_open":
            raw_open = row.get("open") if "open" in data.columns else None
            open_price = float(raw_open) if raw_open is not None and pd.notna(raw_open) else 0.0
            if open_price > 0:
                exec_price = open_price
            else:
                # 场外基金等序列只有净值、按未知价法成交，本就没有开盘价。
                exec_price = close_price
                open_fallbacks += 1
        else:
            exec_price = close_price

        # 昨日为 T 日，今日 T+1：昨日买入的份额今天可卖
        settled += pending
        pending = 0.0

        # ---- 执行【昨日收盘】产生的信号，用【今日】价格成交（F12-1）----
        # 与模拟仓同一套约束：涨停买不进、跌停卖不出、停牌不可成交。
        snapshot = (
            _snapshot_for(data, i, day=day, asset_type=asset_type, code=code, name=name)
            if enforce_constraints
            else None
        )
        if pending_signal == "buy" and settled == 0 and cash > exec_price:
            allowed, blocked_reason = (
                order_guard.can_buy(snapshot) if enforce_constraints else (True, "")
            )
            if not allowed:
                blocked_buys += 1
                logger.debug(f"[回测] {code} {day} 买入被拦截：{blocked_reason}")
            else:
                shares = _buyable_shares(cash, exec_price, asset_type, costs, fee_rate)
                # 流动性上限：最多吃掉当日成交额的固定比例，超出部分不成交。
                cap = (
                    snapshot.liquidity_cap(exec_price, costs.max_participation_rate)
                    if snapshot is not None
                    else None
                )
                if cap is not None and shares > cap:
                    shares = order_guard.round_lot(cap, side="buy", asset_type=asset_type)
                    liquidity_capped += 1
                if shares > 0:
                    fill_price, fee = compute_fees(
                        side="buy", price=exec_price, shares=shares, asset_type=asset_type, costs=costs
                    )
                    if fee.gross + fee.total <= cash:
                        cash -= fee.gross + fee.total
                        pending = float(shares)
                        entry_cost = fee.gross + fee.total
                        trades.append(
                            BacktestTrade(
                                trade_date=day, side="buy", price=fill_price, shares=float(shares),
                                amount=fee.gross, fee=fee.total, reason=f"MA{fast} 上穿 MA{slow}",
                            )
                        )
        elif pending_signal == "sell" and (settled > 0 or pending > 0):
            allowed, blocked_reason = (
                order_guard.can_sell(snapshot, settled + pending)
                if enforce_constraints
                else (True, "")
            )
            if not allowed:
                blocked_sells += 1
                logger.debug(f"[回测] {code} {day} 卖出被拦截：{blocked_reason}")
            else:
                shares = settled + pending
                cap = (
                    snapshot.liquidity_cap(exec_price, costs.max_participation_rate)
                    if snapshot is not None
                    else None
                )
                if cap is not None and shares > cap:
                    shares = order_guard.round_lot(
                        min(cap, shares), side="sell", sellable=shares, asset_type=asset_type
                    )
                    liquidity_capped += 1
                if shares <= 0:
                    logger.debug(f"[回测] {code} {day} 卖出被流动性上限压到 0，保持持仓")
                else:
                    fill_price, fee = compute_fees(
                        side="sell", price=exec_price, shares=shares, asset_type=asset_type, costs=costs
                    )
                    if fee_rate:
                        # 额外费用率双边生效（与历史语义一致：买时少买、卖时多扣）
                        fee.commission += fee.gross * fee_rate
                    gross = fee.gross
                    pnl = gross - fee.total - entry_cost
                    cash += gross - fee.total
                    closes += 1
                    if pnl > 0:
                        wins += 1
                    trades.append(
                        BacktestTrade(
                            trade_date=day, side="sell", price=fill_price, shares=shares,
                            amount=gross, fee=fee.total, reason=f"MA{fast} 下穿 MA{slow}（{'盈利' if pnl > 0 else '亏损'} {pnl:,.0f}）",
                        )
                    )
                    settled = 0.0
                    pending = 0.0
                    entry_cost = 0.0

        # ---- 用【今日收盘】的数据生成信号，供【明日】成交（F12-1）----
        ma_f, ma_s = row["ma_fast"], row["ma_slow"]
        prev_f, prev_s = (data.iloc[i - 1]["ma_fast"], data.iloc[i - 1]["ma_slow"]) if i > 0 else (np.nan, np.nan)
        ma_ready = pd.notna(prev_f) and pd.notna(prev_s) and pd.notna(ma_f) and pd.notna(ma_s)
        golden = ma_ready and prev_f <= prev_s and ma_f > ma_s
        dead = ma_ready and prev_f >= prev_s and ma_f < ma_s
        if golden:
            pending_signal = "buy"
        elif dead:
            pending_signal = "sell"
        else:
            pending_signal = None

        # 净值按【今日收盘价】估值（与成交价口径无关）
        total = cash + (settled + pending) * close_price
        equity_points.append(
            {
                "date": day.isoformat() if hasattr(day, "isoformat") else str(day),
                "equity": round(total, 2),
                "close": round(close_price, 4),
                "position": round((settled + pending) * close_price / total, 4) if total else 0.0,
            }
        )

    equity = pd.Series([p["equity"] for p in equity_points])
    metrics = compute_metrics(equity, initial_cash=initial_cash, trade_count=len(trades))
    # 基准必须与策略**同起点**（M-10）：策略前 slow 日空仓（均线未形成），
    # 基准却从第 0 根起算——等于用一段策略根本没参与的行情做对照，对比失真。
    first_tradable = int(data["ma_slow"].first_valid_index() or 0)
    benchmark = float(close.iloc[-1] / close.iloc[first_tradable] - 1.0)

    fill_label = "执行日收盘价" if fill_mode == "close" else "执行日开盘价"
    notes = [
        f"信号延迟一根 K 线成交：T 日收盘算信号、T+1 日按{fill_label}成交（与 SimEngine 口径对齐）",
        "成交价使用执行日价格（含滑点的真实成本，见 compute_fees）；净值按执行日收盘价估值",
        "成本含佣金/印花税（仅卖出）/过户费；基金按申购赎回费且免五、无滑点",
        f"买入持有基准从第 {first_tradable + 1} 根（均线形成、策略可行动）起算",
        "结果用于策略比较，不代表未来收益",
    ]
    if open_fallbacks:
        notes.append(
            f"next_open 模式：{open_fallbacks} 个交易日无有效开盘价（如场外基金按未知价法成交），"
            "已回退用当日收盘/净值价（诚实标注，非真实开盘价）"
        )
    if enforce_constraints:
        notes.append(
            f"涨跌停/停牌约束与模拟仓同一套 OrderGuard：拦截买入 {blocked_buys} 次、"
            f"卖出 {blocked_sells} 次（基于日线近似判定，不是真实盘口）"
        )
    else:
        notes.append("⚠️ 本次回测未启用涨跌停/停牌约束，仅用于修复前后对照，不代表可执行口径")
    if liquidity_capped:
        notes.append(
            f"流动性上限：{liquidity_capped} 笔委托按当日成交额的 "
            f"{costs.max_participation_rate:.0%} 截断（超出部分不成交）"
        )
    if adjust_used:
        message = f"价格口径：实际使用 {adjust_used}"
        if adjust_fallback:
            message += f"（请求 {adjust_requested}，但库里只有 {adjust_used}，已回退）"
        notes.append(message)

    return BacktestResult(
        code=code,
        name=name,
        strategy="dual-ma",
        start=data.iloc[0]["trade_date"].date(),
        end=data.iloc[-1]["trade_date"].date(),
        initial_cash=initial_cash,
        final_value=metrics["final_value"],
        total_return=metrics["total_return"],
        annual_return=metrics["annual_return"],
        max_drawdown=metrics["max_drawdown"],
        volatility=metrics["volatility"],
        sharpe=metrics["sharpe"],
        win_rate=round(wins / closes, 4) if closes else 0.0,
        trade_count=len(trades),
        benchmark_return=round(benchmark, 6),
        equity_curve=equity_points,
        trades=trades,
        params={
            "fast": fast,
            "slow": slow,
            "额外费用率": fee_rate,
            "初始资金": initial_cash,
            "成交口径": fill_mode,
            "执行约束": "涨跌停/停牌" if enforce_constraints else "未启用（对照）",
            "拦截买入": blocked_buys,
            "拦截卖出": blocked_sells,
            "流动性截断": liquidity_capped,
            "参与率上限": costs.max_participation_rate,
        },
        notes=notes,
    )


def compare_fill_modes(
    frame: pd.DataFrame,
    *,
    fast: int = 20,
    slow: int = 60,
    initial_cash: float = 100000.0,
    fee_rate: float = 0.0,
    asset_type: str = "stock",
    code: str = "",
    name: str = "",
) -> dict[str, BacktestResult]:
    """并列产出「执行日收盘价」与「执行日开盘价」两份回测结果（F12-2 保守对照）。

    返回 ``{"close": BacktestResult, "next_open": BacktestResult}``。两份结果都是
    「信号延迟一根 K 线」口径，差别**只在执行日取收盘还是开盘价**。默认口径
    仍是 ``close``，本函数只是把 ``next_open`` 作为对照并列输出，不替换默认，
    避免历史数字因对照模式而突变。无现成 CLI 入口时可直接调用本函数取两份结果。
    """
    common: dict[str, Any] = {
        "fast": fast,
        "slow": slow,
        "initial_cash": initial_cash,
        "fee_rate": fee_rate,
        "asset_type": asset_type,
        "code": code,
        "name": name,
    }
    return {
        "close": backtest_dual_ma(frame, fill_mode="close", **common),
        "next_open": backtest_dual_ma(frame, fill_mode="next_open", **common),
    }


# ---------------------------------------------------------------------------
# 定投（基金 / ETF）
# ---------------------------------------------------------------------------


def _xirr(flows: list[tuple[date, float]], *, guess: float = 0.1) -> float | None:
    """用二分法求 XIRR（金额加权收益率 / IRR），年化。

    Args:
        flows: (日期, 金额) 列表；**投入为负、收回为正**。

    Returns:
        年化收益率；无解或数据不足时返回 None。

    为什么用二分法而不是牛顿法：
        IRR 的方程 `sum(cf_i / (1+r)^t_i) = 0` 在现金流符号多次变化时
        （定投是"多次负 + 最后一次正"）**可能有多个根**。牛顿法会随初值
        跳到不同的根上，而二分法在已知的单调区间里稳定收敛。
        区间取 (-0.9999, 10.0)，即年化 -99.99% ~ +1000%，覆盖实际可能。

    这是**金融行业标准**的定投收益口径：它回答"我这笔钱的实际年化是多少"，
    与"期末市值/累计投入"这种简单除法完全不同（后者忽略资金时间价值，
    在定投上会**系统性高估或低估**）。
    """
    if not flows or len(flows) < 2:
        return None
    flows = sorted(flows, key=lambda x: x[0])
    day0 = flows[0][0]
    if not any(a < 0 for _, a in flows) or not any(a > 0 for _, a in flows):
        return None

    def npv(rate: float) -> float:
        total = 0.0
        for day, amount in flows:
            years = (day - day0).days / 365.0
            total += amount / ((1.0 + rate) ** years)
        return total

    low, high = -0.9999, 10.0
    f_low, f_high = npv(low), npv(high)

    # 上界 10（年化 1000%）对**短窗口**不够：两周赚 10%，即使年化到 1000%
    # 折现后仍为正，区间里没有根，会误判成「无解」。窗口只有几天时，要
    # 让符号翻转甚至需要年化到 1e8 量级（几天赚 10% 的年化本就荒谬）。
    # 这里把上界逐步放大到 1e9，只在原区间无根时才生效，不影响长窗口结果。
    while f_low * f_high > 0 and high < 1e9:
        high *= 10.0
        f_high = npv(high)

    if f_low * f_high > 0:
        # 区间内无根——通常意味着极端亏损或数据异常
        return None
    for _ in range(200):
        mid = (low + high) / 2
        f_mid = npv(mid)
        if abs(f_mid) < 1e-9:
            return mid
        if f_low * f_mid <= 0:
            high, f_high = mid, f_mid
        else:
            low, f_low = mid, f_mid
    return (low + high) / 2


def _annualize_twr(twr_total: float, days: int) -> float | None:
    """把区间 TWR 年化（按自然日 365 天，与 IRR 口径一致）。"""
    if days <= 0 or twr_total <= -1.0:
        return None
    years = days / 365.0
    if years <= 0:
        return None
    return float((1.0 + twr_total) ** (1.0 / years) - 1.0)


def backtest_dca(
    settings: AppSettings,
    code: str,
    *,
    monthly: float = 1000.0,
    start: date | None = None,
    end: date | None = None,
    fee_rate: float = 0.0015,
) -> BacktestResult | None:
    """定投回测：每月第一个交易日投入固定金额（场外基金申购费默认 0.15%）。

    指标口径（**这是被修过的地方，务必看清**）：

        annual_return  = **XIRR**（金额加权年化）——"我这套定投实际年化多少"
        twr_annual     = **TWR 年化**（时间加权）——"这只标的本身年化多少"
        volatility     = 基于 **TWR 日收益**算——标的的波动，不含申购买入造成的跳变
        total_return   = 期末市值 / 累计投入 - 1（简单口径，仍保留，最直观）

    早先的实现是错的：它对 `份额 × 价格` 这条曲线调用 `compute_metrics`。
    那条曲线**每期都在涨，因为我在不断投钱**，于是：
      * `volatility` 把"份额增长"当成波动，实测虚高 26 倍
        （009267 报 50.13%，真实 1.91%）；
      * `annual_return` 用 `(终值/首值)^(244/n)-1`，而首值是**第一个月的市值
        ≈ 1000 元**，所以结构性高估（000411 报 +10.71%，真实 IRR +19.56%）。
    两个方向都错：波动虚高会让人误以为风险大，年化虚低会让人误以为赚得少。

    价格口径（H-6）：场外基金用**累计净值**（acc_nav，分红再投资）。
    单位净值在除息日下跌但持有人的钱没少——用它回测会把每次分红记成
    一次暴跌，IRR/TWR/最大回撤全部被污染（实测 009267 10 次分红被当成
    亏损约 458 元）。货币基金更严重（unit_nav 恒为 1.00，收益恒 ≈ 0）。
    """
    code = normalize_code(code)
    asset_type = resolve_asset_type(settings, code)
    # 基金按累计净值口径（回测专用）；其它资产类型该参数无效
    nav_basis = "acc" if asset_type == "fund" else "unit"
    frame = load_price_frame(settings, code, start=start, end=end, nav=nav_basis)
    if frame.empty or len(frame) < 20:
        return None

    data = frame.copy().reset_index(drop=True)
    data["month"] = data["trade_date"].dt.to_period("M")
    # 每月第一个交易日
    first_days = set(data.groupby("month", as_index=False).first()["trade_date"].dt.date)

    shares = 0.0
    invested = 0.0
    trades: list[BacktestTrade] = []
    equity_points: list[dict[str, Any]] = []
    prices: list[float] = []
    flows: list[tuple[date, float]] = []
    #: 每期申购的 (日期, 份数)——期末按持有期分别算赎回费（L-15：
    #: 早先完全不计赎回费，定投收益被系统性高估）。
    installments: list[tuple[date, float]] = []

    for _idx, row in data.iterrows():
        day = row["trade_date"].date()
        price = float(row["close"])
        prices.append(price)
        if day in first_days:
            cost = monthly
            net = cost / (1 + fee_rate)
            buy_shares = net / price
            shares += buy_shares
            invested += cost
            installments.append((day, buy_shares))
            flows.append((day, -cost))  # 投入为负
            trades.append(
                BacktestTrade(
                    trade_date=day, side="buy", price=price, shares=round(buy_shares, 4),
                    amount=cost, fee=round(cost - net, 4), reason="月度定投",
                )
            )
        equity_points.append(
            {"date": day.isoformat(), "equity": round(shares * price, 2), "invested": round(invested, 2), "close": price}
        )

    if not trades:
        return None

    # TWR：标的本身的表现（时间加权，剔除申购现金流的干扰）
    unit = [1.0]
    for i in range(1, len(prices)):
        prev_price = prices[i - 1]
        if prev_price <= 0:
            unit.append(unit[-1])
            continue
        unit.append(unit[-1] * (1.0 + (prices[i] / prev_price - 1.0)))
    span_days = (data.iloc[-1]["trade_date"] - data.iloc[0]["trade_date"]).days
    twr_total = unit[-1] / unit[0] - 1.0
    twr_annual = _annualize_twr(twr_total, span_days)

    # 波动率与夏普用 **TWR 日收益**算——不能用"份额×价格"那条曲线
    unit_series = pd.Series(unit, dtype=float)
    unit_returns = unit_series.pct_change().dropna()
    if len(unit_returns) >= 30 and unit_returns.std(ddof=1) > 0:
        volatility = float(unit_returns.std(ddof=1) * math.sqrt(TRADING_DAYS_PER_YEAR))
        mean_daily = float(unit_returns.mean())
        sharpe = (
            (mean_daily * TRADING_DAYS_PER_YEAR - RISK_FREE_RATE) / volatility
            if volatility > 0
            else None
        )
    else:
        volatility = None
        sharpe = None

    last_day = data.iloc[-1]["trade_date"].date()
    last_price = float(data.iloc[-1]["close"])
    gross_value = float(shares * last_price)
    # 期末按持有期分别扣赎回费（持够久免费）——只对**基金**收取。
    redemption_fee = 0.0
    if asset_type == "fund":
        costs = _backtest_costs()
        for buy_day, buy_shares in installments:
            holding_days = (last_day - buy_day).days
            rate = costs.fund_redemption_rate_for(holding_days)
            redemption_fee += buy_shares * last_price * rate
    final_shares_value = gross_value - redemption_fee
    # 期末把持仓按市值"卖出"作为最后一笔正现金流，才能求 IRR
    flows.append((last_day, final_shares_value))
    irr = _xirr(flows)

    # 最大回撤基于 TWR（标的回撤），而不是投入驱动的市值曲线。
    # 统一用**负数**（与 dual-ma/grid、sim/metrics、screener 阈值一致）。
    running_max = unit_series.cummax()
    drawdown = (unit_series / running_max - 1.0).min()
    max_drawdown = float(drawdown) if pd.notna(drawdown) else None

    return BacktestResult(
        code=code,
        name=get_instrument_name(settings, code),
        strategy="dca",
        start=data.iloc[0]["trade_date"].date(),
        end=data.iloc[-1]["trade_date"].date(),
        initial_cash=round(invested, 2),
        final_value=round(final_shares_value, 2),
        total_return=round(final_shares_value / invested - 1, 6) if invested else 0.0,
        # annual_return 是 **IRR**（金额加权），不是那条市值曲线的几何年化
        annual_return=round(irr, 6) if irr is not None else None,
        max_drawdown=round(max_drawdown, 6) if max_drawdown is not None else None,
        volatility=round(volatility, 6) if volatility is not None else None,
        sharpe=round(sharpe, 4) if sharpe is not None else None,
        trade_count=len(trades),
        benchmark_return=round(float(data.iloc[-1]["close"] / data.iloc[0]["close"] - 1), 6),
        equity_curve=equity_points,
        trades=trades,
        params={
            "每期投入": monthly,
            "期数": len(trades),
            "累计投入": round(invested, 2),
            "期末份额": round(shares, 2),
            "申购费率": fee_rate,
            "期末赎回费": round(redemption_fee, 2),
            "periods": len(trades),
            "IRR年化": round(irr, 6) if irr is not None else None,
            "TWR年化": round(twr_annual, 6) if twr_annual is not None else None,
            "TWR区间": round(twr_total, 6),
            "净值口径": nav_basis,
        },
        notes=[
            "年化收益 = XIRR（金额加权），回答「我这套定投实际年化多少」",
            "params.TWR年化 = 时间加权年化，回答「这只标的本身表现如何」；两者必须分开看",
            "波动率/夏普/回撤均基于 TWR 单位净值，不含申购本金造成的跳变",
            "定投简单收益率 = 期末市值 / 累计投入 - 1（忽略资金时间价值，仅供参考）",
            "每月第一个交易日按当日净值买入，已计申购费",
            "期末市值已按持有期扣除赎回费（持够久免费）",
            "基金价格用累计净值口径（分红再投资）——单位净值会把除息日记成暴跌"
            if nav_basis == "acc"
            else "价格用日线收盘价口径",
        ],
    )


# ---------------------------------------------------------------------------
# 网格
# ---------------------------------------------------------------------------


def backtest_grid(
    settings: AppSettings,
    code: str,
    *,
    step: float = 0.05,
    initial_cash: float = 100000.0,
    start: date | None = None,
    end: date | None = None,
    fee_rate: float = 0.0,
    signal_lag_days: int = 1,
    enforce_constraints: bool = True,
) -> BacktestResult | None:
    """网格回测：以首个交易日价格为基准，每下跌 step 买入一份、每上涨 step 卖出一份。

    三个被修过的计算错误：
      * M-8：`int((price - base) / grid_size)` 向零截断——跌破 0.5 格不触发
        买入、跌 1.5 格少买 1 份。急跌时买入量系统性不足，**恰好在网格
        最该表现的时候轻仓**。改用 floor。
      * M-9：胜率原来记"最近一笔买入成本"，多档持仓只按最后一笔算盈亏，
        连续下跌后每笔反弹卖出都计盈利——胜率在最危险的场景虚高。
        改成 **FIFO 份额队列**（先进先出配对，与真实持仓成本一致）。
      * L-15：费用原来对基金也套 5 元最低佣金、且缺印花税/过户费，
        统一走 `compute_fees`。

    时序（F12-1 对齐）
    ------------------
    穿格信号用 **T 日收盘价** 计算，**T+1 日收盘价** 成交，不允许在同一天
    用当日收盘价既判信号又成交（那是前视）。`signal_lag_days=0` 只用于
    修复前后对照，生产口径保持 1。
    买入/卖出同样走模拟仓的 `OrderGuard`：涨停不买、跌停不卖、停牌不成交。
    """
    code = normalize_code(code)
    asset_type = resolve_asset_type(settings, code)
    nav_basis = "acc" if asset_type == "fund" else "unit"
    frame = load_price_frame(settings, code, start=start, end=end, nav=nav_basis)
    if frame.empty or len(frame) < 30:
        return None

    adjust_used = frame.attrs.get("adjust")
    adjust_requested = frame.attrs.get("adjust_requested")
    adjust_fallback = bool(frame.attrs.get("adjust_fallback"))
    data = frame.copy().reset_index(drop=True)
    base_price = float(data.iloc[0]["close"])
    grid_size = base_price * step
    if grid_size <= 0:
        return None

    # 每格投入金额：把初始资金分成 10 份
    lot_amount = initial_cash / 10
    costs = _backtest_costs()
    order_guard = OrderGuard(costs)
    cash = float(initial_cash)
    settled = 0.0
    pending = 0.0
    last_grid: int | None = None  # 已按信号处理到的网格层级
    blocked_buys = 0
    blocked_sells = 0
    liquidity_capped = 0
    trades: list[BacktestTrade] = []
    equity_points: list[dict[str, Any]] = []
    wins = 0
    closes = 0
    # FIFO 份额队列：[(份数, 含费成本), ...]，卖出时从最旧的开始配对
    cost_queue: list[tuple[float, float]] = []
    # 每日网格层级（floor 而不是 int：负区间要向负无穷取整，M-8）
    levels = [
        math.floor((float(price) - base_price) / grid_size) for price in data["close"]
    ]
    lag = max(0, int(signal_lag_days))
    instrument_name = get_instrument_name(settings, code)

    for i in range(len(data)):
        row = data.iloc[i]
        day = row["trade_date"].date()
        price = float(row["close"])
        settled += pending
        pending = 0.0

        # 执行【lag 天前收盘】产生的穿格信号，用【今日】收盘价成交
        level = levels[i - lag] if i >= lag else 0
        if i >= lag:
            if last_grid is None:
                last_grid = level
            elif level < last_grid:  # 下跌：买入
                snapshot = (
                    _snapshot_for(data, i, day=day, asset_type=asset_type, code=code,
                                  name=instrument_name)
                    if enforce_constraints and cash >= lot_amount * 0.5
                    else None
                )
                allowed, why = (
                    order_guard.can_buy(snapshot)
                    if enforce_constraints and cash >= lot_amount * 0.5
                    else (True, "")
                )
                if not allowed:
                    blocked_buys += 1
                    logger.debug(f"[网格] {code} {day} 买入被拦截：{why}")
                else:
                    levels_down = last_grid - level
                    for _ in range(min(levels_down, 3)):  # 单日最多补 3 格，防跳空重仓
                        if cash < lot_amount * 0.5:
                            break
                        shares = _buyable_shares(min(lot_amount, cash), price, asset_type, costs, fee_rate)
                        cap = (
                            snapshot.liquidity_cap(price, costs.max_participation_rate)
                            if snapshot is not None
                            else None
                        )
                        if cap is not None and shares > cap:
                            shares = order_guard.round_lot(cap, side="buy", asset_type=asset_type)
                            liquidity_capped += 1
                        if shares <= 0:
                            break
                        fill_price, fee = compute_fees(
                            side="buy", price=price, shares=shares, asset_type=asset_type, costs=costs
                        )
                        cost = fee.gross + fee.total
                        if cost > cash:
                            break
                        cash -= cost
                        pending += shares
                        cost_queue.append((shares, cost))
                        trades.append(
                            BacktestTrade(
                                trade_date=day, side="buy", price=fill_price, shares=round(shares, 4),
                                amount=round(fee.gross, 2), fee=round(fee.total, 4),
                                reason=f"下跌至第 {level} 格（T-{lag} 收盘触发），买入一份",
                            )
                        )
            elif level > last_grid:  # 上涨：卖出
                snapshot = (
                    _snapshot_for(data, i, day=day, asset_type=asset_type, code=code,
                                  name=instrument_name)
                    if enforce_constraints and settled > 0
                    else None
                )
                allowed, why = (
                    order_guard.can_sell(snapshot, settled)
                    if enforce_constraints and settled > 0
                    else (True, "")
                )
                if not allowed:
                    blocked_sells += 1
                    logger.debug(f"[网格] {code} {day} 卖出被拦截：{why}")
                else:
                    levels_up = level - last_grid
                    for _ in range(min(levels_up, 3)):
                        available = settled
                        if available <= 0:
                            break
                        sell_shares = order_guard.round_lot(
                            min(available, lot_amount / price),
                            side="sell",
                            sellable=available,
                            asset_type=asset_type,
                        )
                        cap = (
                            snapshot.liquidity_cap(price, costs.max_participation_rate)
                            if snapshot is not None
                            else None
                        )
                        if cap is not None and sell_shares > cap:
                            sell_shares = order_guard.round_lot(
                                min(cap, available),
                                side="sell",
                                sellable=available,
                                asset_type=asset_type,
                            )
                            liquidity_capped += 1
                        if sell_shares <= 0:
                            break
                        fill_price, fee = compute_fees(
                            side="sell", price=price, shares=sell_shares, asset_type=asset_type, costs=costs
                        )
                        if fee_rate:
                            fee.commission += fee.gross * fee_rate
                        gross = fee.gross
                        proceeds = gross - fee.total
                        cash += proceeds
                        settled -= sell_shares
                        # FIFO 配对：从最旧的批次开始结算盈亏（M-9）
                        remaining = sell_shares
                        pnl = -fee.total
                        while remaining > 1e-9 and cost_queue:
                            lot_shares, lot_cost = cost_queue[0]
                            take = min(remaining, lot_shares)
                            unit_cost = lot_cost / lot_shares if lot_shares > 0 else 0.0
                            pnl += take * (fill_price - unit_cost)
                            remaining -= take
                            if take >= lot_shares - 1e-9:
                                cost_queue.pop(0)
                            else:
                                cost_queue[0] = (lot_shares - take, lot_cost - take * unit_cost)
                        closes += 1
                        if pnl > 0:
                            wins += 1
                        trades.append(
                            BacktestTrade(
                                trade_date=day, side="sell", price=fill_price, shares=round(sell_shares, 4),
                                amount=round(gross, 2), fee=round(fee.total, 4),
                                reason=f"上涨至第 {level} 格（T-{lag} 收盘触发），卖出一份（{'盈利' if pnl > 0 else '亏损'} {pnl:,.0f}）",
                            )
                        )
            last_grid = level

        total = cash + (settled + pending) * price
        equity_points.append(
            {"date": day.isoformat(), "equity": round(total, 2), "close": price, "grid_level": level}
        )

    if not trades:
        return None

    equity = pd.Series([p["equity"] for p in equity_points])
    metrics = compute_metrics(equity, initial_cash=initial_cash)
    return BacktestResult(
        code=code,
        name=get_instrument_name(settings, code),
        strategy="grid",
        start=data.iloc[0]["trade_date"].date(),
        end=data.iloc[-1]["trade_date"].date(),
        initial_cash=initial_cash,
        final_value=metrics["final_value"],
        total_return=metrics["total_return"],
        annual_return=metrics["annual_return"],
        max_drawdown=metrics["max_drawdown"],
        volatility=metrics["volatility"],
        sharpe=metrics["sharpe"],
        win_rate=round(wins / closes, 4) if closes else 0.0,
        trade_count=len(trades),
        benchmark_return=round(float(data.iloc[-1]["close"] / base_price - 1), 6),
        equity_curve=equity_points,
        trades=trades,
        params={
            "步长": step,
            "网格价差": round(grid_size, 4),
            "每格金额": round(lot_amount, 2),
            "初始资金": initial_cash,
            "净值口径": nav_basis,
            "成交时点": f"T 日收盘信号、T+{lag} 日收盘成交" if lag else "同日收盘信号与成交（仅对照）",
            "执行约束": "涨跌停/停牌" if enforce_constraints else "未启用（对照）",
            "拦截买入": blocked_buys,
            "拦截卖出": blocked_sells,
            "流动性截断": liquidity_capped,
            "参与率上限": costs.max_participation_rate,
        },
        notes=[
            "网格策略依赖震荡行情：单边下跌会持续买入，单边上涨会过早卖光",
            "基准价取回测首日收盘价，单日跳空最多补 3 格",
            "层级用 floor 计算：跌 1.5 格就是 2 格（早先 int() 向零截断会少买）",
            "胜率按 FIFO 份额配对结算，不是'最近一笔买入成本'",
            "成本含佣金/印花税（仅卖出）/过户费；基金按申购赎回费且免五",
            "穿格信号用 T 日收盘价计算、T+1 日收盘价成交；卖出按整手规整（与模拟仓一致）",
            (
                f"流动性上限：{liquidity_capped} 笔委托按当日成交额的 "
                f"{costs.max_participation_rate:.0%} 截断（超出部分不成交）"
                if liquidity_capped
                else "流动性上限：本次无委托触发（当日成交额充足）"
            ),
            (
                f"价格口径：实际使用 {adjust_used}"
                + (
                    f"（请求 {adjust_requested}，但库里只有 {adjust_used}，已回退）"
                    if adjust_fallback
                    else ""
                )
                if adjust_used
                else "价格口径：未标注（调用方未提供 adjust 元数据）"
            ),
        ],
    )


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------


def run_backtest(
    settings: AppSettings,
    *,
    code: str,
    strategy: str = "dual-ma",
    start: date | None = None,
    end: date | None = None,
    initial_cash: float | None = None,
    fast: int | None = None,
    slow: int | None = None,
    fill_mode: Literal["close", "next_open"] = "close",
) -> BacktestResult | None:
    """按策略名回测（CLI / Web 的统一入口）。

    `fill_mode` 仅对双均线策略生效（F12-2）：默认 ``"close"``，
    传 ``"next_open"`` 可产出次日开盘价口径的保守对照。
    """
    code = normalize_code(code)
    strategy = (strategy or "dual-ma").lower()
    cash = float(initial_cash or settings.strategy.backtest_initial_cash)

    if strategy in ("dual-ma", "dual_ma", "ma"):
        asset_type = resolve_asset_type(settings, code)
        # 基金按累计净值口径回测（H-6）：单位净值会把除息日记成暴跌，
        # 双均线会因此在分红日附近产生假死叉。
        nav_basis = "acc" if asset_type == "fund" else "unit"
        frame = load_price_frame(settings, code, start=start, end=end, nav=nav_basis)
        if frame.empty:
            logger.warning(f"{code} 本地无历史数据，无法回测")
            return None
        return backtest_dual_ma(
            frame,
            fast=int(fast or settings.strategy.ma_fast),
            slow=int(slow or settings.strategy.ma_slow),
            initial_cash=cash,
            asset_type=asset_type,
            code=code,
            name=get_instrument_name(settings, code),
            fill_mode=fill_mode,
        )
    if strategy in ("buy-hold", "buy_hold", "hold", "买入持有"):
        asset_type = resolve_asset_type(settings, code)
        nav_basis = "acc" if asset_type == "fund" else "unit"
        frame = load_price_frame(settings, code, start=start, end=end, nav=nav_basis)
        if frame.empty:
            logger.warning(f"{code} 本地无历史数据，无法回测")
            return None
        return backtest_buy_hold(
            frame,
            initial_cash=cash,
            asset_type=asset_type,
            code=code,
            name=get_instrument_name(settings, code),
        )
    if strategy in ("trend-gate", "trend_gate", "momentum-gate", "mom20"):
        asset_type = resolve_asset_type(settings, code)
        nav_basis = "acc" if asset_type == "fund" else "unit"
        frame = load_price_frame(settings, code, start=start, end=end, nav=nav_basis)
        if frame.empty:
            logger.warning(f"{code} 本地无历史数据，无法回测")
            return None
        return backtest_trend_gate(
            frame,
            lookback=int(fast or 20),
            initial_cash=cash,
            asset_type=asset_type,
            code=code,
            name=get_instrument_name(settings, code),
            fill_mode=fill_mode,
        )
    if strategy in ("dca", "定投", "dip-buy", "dip_buy"):
        return backtest_dca(settings, code, monthly=cash / 100 if cash else 1000.0, start=start, end=end)
    if strategy in ("grid", "网格"):
        return backtest_grid(settings, code, initial_cash=cash, start=start, end=end)
    raise ValueError(
        f"未知策略 {strategy!r}，可用：dual-ma / dca / grid / buy-hold / trend-gate"
    )


def compare_strategies(
    settings: AppSettings,
    code: str,
    *,
    strategies: tuple[str, ...] = ("dual-ma", "dca", "grid"),
    start: date | None = None,
    end: date | None = None,
) -> list[dict[str, Any]]:
    """同一标的多策略横向对比（Web 页面用）。"""
    rows: list[dict[str, Any]] = []
    for strategy in strategies:
        try:
            result = run_backtest(settings, code=code, strategy=strategy, start=start, end=end)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"{code} {strategy} 回测失败：{exc}")
            continue
        if result is None:
            continue
        rows.append(
            {
                "策略": strategy,
                "总收益%": round(result.total_return * 100, 2),
                "年化%": round(result.annual_return * 100, 2) if result.annual_return is not None else None,
                "回撤%": round(result.max_drawdown * 100, 2),
                "夏普": result.sharpe,
                "交易数": result.trade_count,
                "买入持有%": round(result.benchmark_return * 100, 2),
            }
        )
    return rows


__all__ = [
    "RISK_FREE_RATE",
    "TRADING_DAYS_PER_YEAR",
    "load_price_frame",
    "get_instrument_name",
    "compute_metrics",
    "backtest_buy_hold",
    "backtest_trend_gate",
    "backtest_dual_ma",
    "compare_fill_modes",
    "backtest_dca",
    "backtest_grid",
    "run_backtest",
    "compare_strategies",
]
