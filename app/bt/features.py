"""横截面特征（全部向量化，输入输出都是 日期 x 代码 的宽表）。

约定
----
* 行索引 = 交易日（升序），列 = 代码；
* 所有函数**返回对齐后的新表**，不修改入参；
* 缺失值保持 NaN —— 宇宙掩码负责把 NaN 排除，策略层不需要再判空。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

#: 一年交易日数（年化用）
TRADING_DAYS = 252


def momentum(close: pd.DataFrame, window: int, skip: int = 0) -> pd.DataFrame:
    """动量：(close[t-skip] / close[t-skip-window]) - 1。

    skip=21 即设计稿里的 mom12_1（剔除最近一个月）。
    """
    return close.shift(skip) / close.shift(window + skip) - 1.0


def returns(close: pd.DataFrame) -> pd.DataFrame:
    """日收益（简单收益）。"""
    return close.pct_change()


def realized_vol(close: pd.DataFrame, window: int = 60, *, periods: int = TRADING_DAYS) -> pd.DataFrame:
    """已实现波动率（年化）。"""
    # 停牌日沿用前收盘（等价于 0 收益），显式 ffill 以固定行为并去掉 pandas 的默认 pad 警告
    return close.ffill().pct_change(fill_method=None).rolling(
        window, min_periods=max(10, window // 2)
    ).std() * np.sqrt(periods)


def moving_average(close: pd.DataFrame, window: int) -> pd.DataFrame:
    """简单移动平均（min_periods 夹在 [1, window]，短窗口不能超过窗口本身）。"""
    return close.rolling(
        window, min_periods=max(1, min(window, max(5, window // 2)))
    ).mean()


def distance_to_high(close: pd.DataFrame, window: int = 252) -> pd.DataFrame:
    """距 N 日最高价的比例（0 表示正在新高，负数表示回撤）。"""
    high = close.rolling(window, min_periods=max(20, window // 4)).max()
    return close / high - 1.0


def turnover_proxy(volume: pd.DataFrame, short: int = 20, long: int = 250) -> pd.DataFrame:
    """换手代理：短均量 / 长均量。

    本地库没有流通股本（instruments 无 outstanding_share），无法算真实换手率；
    用"量能扩张"做代理：比值 > 1 表示近期放量。报告里要标注这一点。
    """
    return volume.rolling(short, min_periods=short // 2).mean() / volume.rolling(
        long, min_periods=long // 4
    ).mean()


def adv(amount: pd.DataFrame, window: int = 20) -> pd.DataFrame:
    """N 日成交额中位数（元），用于流动性闸门与容量上限。"""
    return amount.rolling(window, min_periods=max(5, window // 4)).median()


def zscore(frame: pd.DataFrame) -> pd.DataFrame:
    """横截面 z 分数（按行标准化，标准差为 0 时返回 0）。"""
    mean = frame.mean(axis=1)
    std = frame.std(axis=1, ddof=0)
    safe = std.replace(0.0, np.nan)
    out = frame.sub(mean, axis=0).div(safe, axis=0)
    return out.fillna(0.0)


def composite(parts: list[tuple[pd.DataFrame, float]]) -> pd.DataFrame:
    """按权重合成多个 z 分数（自动对齐索引与列）。"""
    if not parts:
        raise ValueError("composite 需要至少一个 (特征, 权重)")
    total = parts[0][0] * parts[0][1]
    for frame, weight in parts[1:]:
        total = total.add(frame * weight, fill_value=np.nan)
    return total


__all__ = [
    "TRADING_DAYS",
    "momentum",
    "returns",
    "realized_vol",
    "moving_average",
    "distance_to_high",
    "turnover_proxy",
    "adv",
    "zscore",
    "composite",
]
