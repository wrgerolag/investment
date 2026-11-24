"""037「切读」前的双读比对（设计 docs/design/data-package-import.md §8 第 2 步）。

设计要求的双读比对不是比较两列收盘价，而是比较**同一段历史算出来的指标**：

- A 旧口径：`daily_bars(adjust='qfq')` 里现成的前复权收盘价（口径来源不明）；
- B 新口径：`daily_bars(adjust='none')` 原始价 × `adj_factor.hfq_factor` 归一化，
  即 `qfq_t = raw_t * f_t / f_last`（设计 §3.2 的单点计算）。

只比收盘价会得到「差 21%」这种无法解释的数字；比较 20 日动量、60 日波动、
MACD 才能看出差异会不会改变策略结论——动量、波动、MACD 在收益率空间上对
「整体缩放」不敏感，剩下来的差异才是复权口径本身的差异。

三条硬规则（设计 §3.2 / §8）：

1. 因子缺失的日子**直接丢弃**，不填 1.0——裸 1.0 兜底会把除息日变成假跌；
2. 归一化锚点是该票最后一个**非空**因子，等价于「以最新价为基准的前复权」；
3. 本模块只做计算，不写库、不改读路径（切读是 §8 第 3 步，需单独决策）。

MACD 在价格空间里带量纲，两个 qfq 序列的绝对水平本来就不同，所以这里比的是
`MACD / 最新收盘价`（无量纲），否则差异会被整体缩放吞掉。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

import pandas as pd

#: 三个比对窗口（设计 §8 原文：20 日动量、60 日波动、MACD）
MOMENTUM_WINDOW = 20
VOL_WINDOW = 60
TRADING_DAYS = 252
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9

#: 比对指标键（顺序稳定，报告与测试都依赖）
METRIC_KEYS: tuple[str, ...] = ("momentum_20", "vol_60", "macd")

#: 样本内最少点数：少于它就算「无法比对」，不硬凑结论
MIN_POINTS = 30


def _as_float_series(values: Any) -> pd.Series:
    """转成 float Series，丢弃非数值与 NaN（保留原索引）。"""
    if isinstance(values, pd.Series):
        series = pd.to_numeric(values, errors="coerce")
    else:
        series = pd.to_numeric(pd.Series(list(values)), errors="coerce")
    return series.dropna()


def rebuild_qfq(raw_close: Any, factor: Any) -> pd.Series:
    """按设计 §3.2 重算前复权价：`raw_t * f_t / f_last`。

    - 只在两边都有值的日子上算（因子缺失 = 该日不参与，不填 1.0）；
    - 非正价格或非正因子也丢弃；
    - `f_last` 是索引最后一天的有效因子，因此最后一天的前复权价 == 原始价。
    """
    raw = _as_float_series(raw_close)
    fac = _as_float_series(factor)
    frame = pd.concat({"raw": raw, "factor": fac}, axis=1, join="inner").dropna()
    if frame.empty:
        return pd.Series(dtype="float64")
    try:
        frame = frame.sort_index()
    except TypeError:  # 索引不可比较时保持原序
        pass
    frame = frame[(frame["raw"] > 0) & (frame["factor"] > 0)]
    if frame.empty:
        return pd.Series(dtype="float64")
    last = float(frame["factor"].iloc[-1])
    return frame["raw"] * frame["factor"] / last


def momentum(close: Any, window: int = MOMENTUM_WINDOW) -> float | None:
    """区间动量：`close[-1] / close[-1-window] - 1`。"""
    series = _as_float_series(close)
    if len(series) <= window:
        return None
    first = float(series.iloc[-1 - window])
    last = float(series.iloc[-1])
    if first <= 0 or not math.isfinite(last):
        return None
    return last / first - 1.0


def volatility(close: Any, window: int = VOL_WINDOW) -> float | None:
    """年化波动率：最近 `window` 个日收益率的标准差 × sqrt(252)。"""
    series = _as_float_series(close)
    returns = series.pct_change().dropna()
    if len(returns) < window:
        return None
    value = float(returns.tail(window).std(ddof=1))
    if not math.isfinite(value):
        return None
    return value * math.sqrt(TRADING_DAYS)


def macd(close: Any) -> float | None:
    """`MACD / 最新收盘价`：MACD(12,26,9) 的 DIF 线除以收盘价（无量纲）。"""
    series = _as_float_series(close)
    if len(series) < MACD_SLOW + MACD_SIGNAL:
        return None
    ema_fast = series.ewm(span=MACD_FAST, adjust=False).mean()
    ema_slow = series.ewm(span=MACD_SLOW, adjust=False).mean()
    line = ema_fast - ema_slow
    last = float(line.iloc[-1])
    price = float(series.iloc[-1])
    if not math.isfinite(last) or price <= 0:
        return None
    return last / price


def metric_values(close: Any) -> dict[str, float | None]:
    """一次算齐三个指标；序列太短时对应项为 None（不伪造）。"""
    return {
        "momentum_20": momentum(close),
        "vol_60": volatility(close),
        "macd": macd(close),
    }


def rel_diff(old: float | None, new: float | None) -> float | None:
    """相对差异 `(new-old)/|old|`；任一端缺失或 old≈0 时返回 None。"""
    if old is None or new is None:
        return None
    if abs(old) < 1e-12:
        return None
    return (new - old) / abs(old)


def compare_series(old_close: Any, raw_close: Any, factor: Any) -> dict[str, Any]:
    """一条标的的双读比对：旧 qfq 指标 vs 重算 qfq 指标。

    两边先对齐到共同交易日再算指标：旧 qfq 可能比因子晚几天更新，
    窗口末端错位会被误算成口径差异。
    """
    old = _as_float_series(old_close)
    rebuilt = rebuild_qfq(raw_close, factor)
    n_old, n_new = int(len(old)), int(len(rebuilt))
    common = old.index.intersection(rebuilt.index)
    if len(common):
        old = old.reindex(common)
        rebuilt = rebuilt.reindex(common)
    old_metrics = metric_values(old)
    new_metrics = metric_values(rebuilt)
    row: dict[str, Any] = {"n_old": n_old, "n_new": n_new, "n_common": int(len(common))}
    for key in METRIC_KEYS:
        row[f"{key}_old"] = old_metrics.get(key)
        row[f"{key}_new"] = new_metrics.get(key)
        row[f"{key}_rel"] = rel_diff(old_metrics.get(key), new_metrics.get(key))
    return row


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    return float(pd.Series(values).quantile(q))


def summarize(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """把逐票比对结果压成「每个指标的差异分布」。

    只统计两边都能算出来的样本（None 表示该票历史不够长或因子缺失，
    这本身是要报告的覆盖问题，计入 `missing`）。
    """
    rows = list(rows)
    summary: dict[str, Any] = {"codes": len(rows), "metrics": {}}
    for key in METRIC_KEYS:
        diffs = [
            float(row[f"{key}_rel"])
            for row in rows
            if row.get(f"{key}_rel") is not None
        ]
        abs_diffs = [abs(value) for value in diffs]
        summary["metrics"][key] = {
            "n": len(diffs),
            "missing": len(rows) - len(diffs),
            "mean": (sum(diffs) / len(diffs)) if diffs else None,
            "mean_abs": (sum(abs_diffs) / len(abs_diffs)) if abs_diffs else None,
            "median_abs": _quantile(abs_diffs, 0.5),
            "p90_abs": _quantile(abs_diffs, 0.9),
            "max_abs": max(abs_diffs) if abs_diffs else None,
            "n_over_1pct": sum(1 for value in abs_diffs if value > 0.01),
            "n_over_10pct": sum(1 for value in abs_diffs if value > 0.10),
        }
    return summary
