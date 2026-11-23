"""出场规则 A/B 回放：止损/止盈纪律到底有没有用（纯函数，可单测）。

要回答的问题
------------
审查结论「单笔止损（1.5×ATR）从未被独立检验」需要一个可复现的对照实验：

* **基线（A）**：只按双均线死叉离场——系统层面原本就有的出场；
* **处理（B）**：A 的死叉离场 **加上** `config.yaml execution` 的单笔纪律——
  初始止损（max(1.5×ATR, 2%)）、止盈阶梯（+3ATR 卖 1/3、+6ATR 卖 1/3）、
  一档止盈后保本位移、3×ATR 吊灯追踪。

两个臂共用**同一套入场信号**（双均线金叉 + 趋势过滤 + 2 天确认，T+1 收盘成交），
差异只在出场，因此逐标的配对差值（B−A）能干净地归因到出场规则。

撮合口径（与项目既有语义一致）：
* 信号 T 日收盘算，T+1 收盘成交（无未来函数）；
* 止损按**盘中触发**：开盘低于止损价按开盘价记成交（跳空，M-7 口径），
  否则最低价触及止损价按止损价成交；
* 止盈按盘中触及：开盘已高于档位按开盘价（更有利），否则按档位价；
* 费用按 `config.yaml trading`：佣金/印花税（仅卖、仅股票）/过户费/滑点；
  最低佣金按每笔 5 元摊到股数（近似，量级正确）。

已知近似（必须如实标注）：
* ATR 用入场日的值固定，吊灯止损以「入场后最高价 − 3×入场ATR」滚动，
  不做逐日重算（确定性优先，量级与逐日版差异很小）；
* 净值曲线按「逐笔实现收益复利」逐步累加，回撤是阶梯近似；
* 场外基金无 OHLC，不进本实验（停止条件需要盘中价）。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class ExitPolicy:
    """出场策略参数（默认值 = config.yaml execution 的当前生产值）。"""

    use_stops: bool = False
    fast: int = 20
    slow: int = 60
    confirm: int = 2
    stop_atr: float = 1.5
    min_stop_pct: float = 0.02
    tp_ladder: tuple[tuple[float, float], ...] = ((3.0, 0.33), (6.0, 0.33))
    trailing_atr: float = 3.0
    breakeven_after_tier1: bool = True

    @property
    def name(self) -> str:
        return "with_stops" if self.use_stops else "death_cross_only"


@dataclass
class Fill:
    """一笔部分成交（占**原始仓位**的比例）。"""

    date: pd.Timestamp
    side: str  # buy / sell
    price: float
    fraction: float  # 相对原始仓位的比例（买入=1.0，卖出=卖出比例）
    reason: str


@dataclass
class TradeResult:
    """一次完整出入场的记录（含未平仓的盯市尾巴）。"""

    code: str
    entry_date: pd.Timestamp
    entry_price: float
    fills: list[Fill] = field(default_factory=list)
    closed: bool = False
    realized_return: float = 0.0  # 净收益（费后，占原始仓位 1.0 的加权）
    exit_reason: str = ""
    stop_used: bool = False
    tp_used: bool = False


def make_cost_fn(
    *,
    asset_type: str,
    commission_rate: float,
    min_commission: float,
    stamp_tax_rate: float,
    transfer_fee_rate: float,
    slippage_rate: float,
) -> Callable[[float, str], tuple[float, float]]:
    """构建 ``(price, side) -> (含滑点的成交价, 每股净费用)`` 的成本函数。

    股票：佣金 + 印花税（仅卖出）+ 过户费；ETF：佣金（免五）。
    ``min_commission`` 摊到股数需要股数——这里按 100 股一手近似（量级正确）。
    """
    is_stock = asset_type == "stock"
    lot = 100.0

    def cost(price: float, side: str) -> tuple[float, float]:
        slipped = price * (1.0 + slippage_rate) if side == "buy" else price * (1.0 - slippage_rate)
        fee = commission_rate * price
        if is_stock:
            fee += transfer_fee_rate * price
            if side == "sell":
                fee += stamp_tax_rate * price
        # 最低佣金按一手近似摊薄（ETF 免五时不生效）
        if min_commission > 0 and is_stock:
            fee = max(fee, min_commission / lot)
        return slipped, fee

    return cost


def wilder_atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder ATR（与项目 indicators.py 同口径：递归平滑）。"""
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False).mean()


def entry_signals(
    close: pd.Series, *, fast: int, slow: int, confirm: int
) -> tuple[np.ndarray, np.ndarray]:
    """双均线买入/卖出信号（T 日收盘判定，调用方负责 T+1 成交）。

    与 `app/analysis/signals.py` 同口径：
    * 买入 = 快线在慢线上方连续 ``confirm`` 天 + 前一天尚未在上 + 价格站上慢线；
    * 卖出 = 快线在慢线下方连续 ``confirm`` 天 + 前一天尚未在下（出场同样要确认，
      生产配置 `signal_confirm_days: 2` 对买卖两侧行为一致）。
    """
    confirm = max(1, int(confirm))
    fast_ma = close.rolling(fast).mean()
    slow_ma = close.rolling(slow).mean()
    above = (fast_ma > slow_ma).fillna(False)
    buy = above.copy()
    sell = (~above).copy()
    for k in range(1, confirm):
        buy &= above.shift(k, fill_value=False)
        sell &= (~above).shift(k, fill_value=False)
    buy &= (~above).shift(confirm, fill_value=False)
    sell &= above.shift(confirm, fill_value=False)
    buy &= (close > slow_ma).fillna(False)
    return buy.to_numpy(), sell.to_numpy()


def run_policy(
    code: str,
    frame: pd.DataFrame,
    policy: ExitPolicy,
    cost_fn: Callable[[float, str], tuple[float, float]],
) -> tuple[list[TradeResult], float]:
    """在单只标的上按给定出场策略回放，返回 ``(逐笔记录, 复利总收益)``。

    ``frame`` 需含列：trade_date(index 不要求)、open/high/low/close，
    按 trade_date 升序、无重复。信号 T 日判定、T+1 收盘成交；B 臂的
    止损/止盈从入场次日开始按盘中口径监控。
    """
    dates = frame["trade_date"].reset_index(drop=True)
    open_ = frame["open"].to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    n = len(frame)
    if n < policy.slow + policy.confirm + 2:
        return [], 1.0

    close_series = pd.Series(close)
    buy_sig, sell_sig = entry_signals(
        close_series, fast=policy.fast, slow=policy.slow, confirm=policy.confirm
    )
    atr_series = wilder_atr(
        pd.Series(high), pd.Series(low), close_series
    ).to_numpy()

    trades: list[TradeResult] = []
    equity = 1.0
    i = 0
    while i < n - 1:
        if buy_sig[i] and np.isfinite(close[i]) and np.isfinite(atr_series[i]):
            entry_i = i + 1
            entry_price, entry_fee = cost_fn(close[entry_i], "buy")
            trade = TradeResult(
                code=code,
                entry_date=dates.iloc[entry_i],
                entry_price=entry_price,
            )
            trade.fills.append(
                Fill(dates.iloc[entry_i], "buy", entry_price, 1.0, "golden_cross")
            )
            cost_per_unit = entry_price + entry_fee
            remaining = 1.0
            realized = 0.0

            # 初始止损距离 = max(stop_atr×ATR, min_stop_pct×price)
            atr_entry = float(atr_series[i])
            stop_dist = max(
                policy.stop_atr * atr_entry, policy.min_stop_pct * entry_price
            ) if policy.use_stops else np.inf
            stop_price = entry_price - stop_dist if policy.use_stops else -np.inf
            tier_taken = 0
            tier_prices = [
                (entry_price + k * atr_entry, frac) for k, frac in policy.tp_ladder
            ] if policy.use_stops else []
            highest_high = entry_price

            j = entry_i + 1
            while j < n and remaining > 1e-9:
                # ---- 出场监控（B 臂）：先判止损/止盈（盘中口径），再看死叉 ----
                if policy.use_stops:
                    # 止损：跳空低开按开盘价，否则盘中触及按止损价
                    if open_[j] <= stop_price:
                        px, fee = cost_fn(open_[j], "sell")
                        realized += remaining * (px - fee) / cost_per_unit - remaining
                        trade.fills.append(Fill(dates.iloc[j], "sell", px, remaining, "stop_gap"))
                        trade.stop_used = True
                        remaining = 0.0
                        trade.closed = True
                        trade.exit_reason = "stop_gap"
                    elif low[j] <= stop_price:
                        px, fee = cost_fn(stop_price, "sell")
                        realized += remaining * (px - fee) / cost_per_unit - remaining
                        trade.fills.append(Fill(dates.iloc[j], "sell", px, remaining, "stop"))
                        trade.stop_used = True
                        remaining = 0.0
                        trade.closed = True
                        trade.exit_reason = "stop"
                    else:
                        # 止盈阶梯：开盘已高于档位按开盘价（更有利），否则按档位价
                        while tier_taken < len(tier_prices) and high[j] >= tier_prices[tier_taken][0]:
                            tier_price, frac = tier_prices[tier_taken]
                            exec_px = max(open_[j], tier_price) if open_[j] >= tier_price else tier_price
                            sold = min(frac, remaining)
                            px, fee = cost_fn(exec_px, "sell")
                            realized += sold * (px - fee) / cost_per_unit - sold
                            trade.fills.append(
                                Fill(dates.iloc[j], "sell", px, sold, f"take_profit_tier{tier_taken + 1}")
                            )
                            trade.tp_used = True
                            remaining -= sold
                            tier_taken += 1
                            if remaining <= 1e-9:
                                trade.closed = True
                                trade.exit_reason = f"take_profit_tier{tier_taken}"
                                break
                        # 一档止盈后保本位移 + 吊灯追踪（按当日最高价更新）
                        if remaining > 1e-9 and policy.use_stops:
                            if tier_taken >= 1:
                                if policy.breakeven_after_tier1:
                                    stop_price = max(stop_price, entry_price)
                                highest_high = max(highest_high, float(high[j]))
                                chandelier = highest_high - policy.trailing_atr * atr_entry
                                stop_price = max(stop_price, chandelier)
                            else:
                                highest_high = max(highest_high, float(high[j]))
                    if remaining <= 1e-9:
                        break

                # ---- 共同出场：死叉 → T+1 收盘全清 ----
                if sell_sig[j - 1]:
                    px, fee = cost_fn(close[j], "sell")
                    realized += remaining * (px - fee) / cost_per_unit - remaining
                    trade.fills.append(Fill(dates.iloc[j], "sell", px, remaining, "death_cross"))
                    remaining = 0.0
                    trade.closed = True
                    trade.exit_reason = "death_cross"
                    break

                j += 1

            # 数据结束仍未平仓：按最后一根收盘盯市（未实现，标注 open）
            if remaining > 1e-9:
                px, fee = cost_fn(close[n - 1], "sell")
                realized += remaining * (px - fee) / cost_per_unit - remaining
                trade.fills.append(Fill(dates.iloc[n - 1], "sell", px, remaining, "mark_to_market"))
                trade.exit_reason = "open"
            trade.realized_return = realized
            trades.append(trade)
            equity *= 1.0 + realized
            # 从该笔入场之后继续找下一笔（避免同根 K 线重复入场）
            i = max(entry_i + 1, j)
        else:
            i += 1
    return trades, equity


def summarize(trades: list[TradeResult], *, total_return: float) -> dict[str, Any]:
    """逐臂汇总：笔数、胜率、盈亏因子、平均笔收益、止损/止盈使用率。"""
    closed = [t for t in trades if t.closed and t.exit_reason != "mark_to_market"]
    returns = [t.realized_return for t in trades if t.exit_reason != "open"]
    wins = [r for r in returns if r > 0]
    losses = [r for r in returns if r <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    return {
        "n_trades": len(trades),
        "n_closed": len(closed),
        "total_return": float(total_return),
        "win_rate": float(len(wins) / len(returns)) if returns else None,
        "profit_factor": float(gross_win / gross_loss) if gross_loss > 0 else None,
        "avg_trade_return": float(np.mean(returns)) if returns else None,
        "median_trade_return": float(np.median(returns)) if returns else None,
        "stop_exit_share": (
            float(sum(1 for t in trades if t.stop_used) / len(trades)) if trades else None
        ),
        "tp_exit_share": (
            float(sum(1 for t in trades if t.tp_used) / len(trades)) if trades else None
        ),
        "open_at_end": sum(1 for t in trades if t.exit_reason == "open"),
    }


def paired_diff(
    returns_a: list[float], returns_b: list[float]
) -> dict[str, Any]:
    """逐标的配对差值（B−A）的 t 检验（H₁：均值 > 0，正态近似大样本 p 值）。"""
    diffs = np.array(returns_b, dtype=float) - np.array(returns_a, dtype=float)
    n = len(diffs)
    if n < 5:
        return {"n_pairs": n, "note": "样本不足，不做检验"}
    mean = float(diffs.mean())
    sd = float(diffs.std(ddof=1))
    if sd <= 0:
        return {"n_pairs": n, "mean_diff": mean, "t": None, "p_one_sided": None}
    t_stat = mean / (sd / np.sqrt(n))
    # 大样本下 t ≈ z；单侧 p = P(Z >= t)
    p_one = 0.5 * (1.0 - math.erf(t_stat / np.sqrt(2.0)))
    return {
        "n_pairs": n,
        "mean_diff": mean,
        "median_diff": float(np.median(diffs)),
        "t": float(t_stat),
        "p_one_sided": p_one,
        "note": "大样本 t≈z 正态近似；H₁ = 止损臂（B）均值更高",
    }
