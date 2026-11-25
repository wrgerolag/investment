"""过拟合概率（PBO）与组合对称交叉验证（CSCV）。

DSR 回答"这个夏普能不能被多重试验解释"，PBO 回答另一个问题：
"我这次选参的流程本身，是不是在拟合噪声"。做法（Bailey, Borwein,
Lopez de Prado & Zhu 2014）：把同一批候选策略的日收益切成 S 段，
反复用一半段做样本内选最优、另一半段看它的样本外排名；
样本内最优在样本外落到中位数以下的比例就是 PBO。

PBO 不依赖夏普的绝对水平，也不受族规模口径影响，适合和 DSR 并列展示。
"""

from __future__ import annotations

import itertools
import math
from typing import Any

import numpy as np
import pandas as pd

TRADING_DAYS = 252


def _sharpe_columns(frame: pd.DataFrame) -> np.ndarray:
    """按列计算年化夏普；标准差为 0 或样本不足时给 NaN。"""
    if len(frame) < 3:
        return np.full(frame.shape[1], np.nan)
    mean = frame.mean(axis=0).to_numpy(dtype="float64")
    std = frame.std(axis=0, ddof=1).to_numpy(dtype="float64")
    out = np.full(mean.shape, np.nan)
    ok = np.isfinite(std) & (std > 0)
    out[ok] = mean[ok] / std[ok] * math.sqrt(TRADING_DAYS)
    return out


def cscv_pbo(
    returns: pd.DataFrame,
    *,
    n_blocks: int = 10,
    max_combos: int = 2000,
) -> dict[str, Any]:
    """组合对称交叉验证，返回 PBO 与退化幅度。

    Args:
        returns: 行=日期、列=候选策略（或参数组合）的日收益。
        n_blocks: 切分段数，必须为偶数且 >= 4；段数越多组合越多。
        max_combos: 组合数上限，超过时等间隔抽样（确定性，可复现）。
    """
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks 必须是 >=4 的偶数")
    frame = returns.apply(pd.to_numeric, errors="coerce")
    frame = frame.dropna(axis=1, how="all").dropna(axis=0, how="all")
    if frame.shape[1] < 2:
        raise ValueError("至少需要 2 个候选策略的收益序列")
    frame = frame.ffill().fillna(0.0)
    n_periods, n_variants = frame.shape
    if n_periods < n_blocks * 2:
        raise ValueError(f"样本 {n_periods} 天不足以切成 {n_blocks} 段（每段至少 2 天）")

    blocks = [np.asarray(b) for b in np.array_split(np.arange(n_periods), n_blocks)]
    combos = list(itertools.combinations(range(n_blocks), n_blocks // 2))
    if len(combos) > max_combos:
        picks = np.linspace(0, len(combos) - 1, max_combos).round().astype(int)
        combos = [combos[i] for i in sorted(set(picks.tolist()))]

    underperform = 0
    logits: list[float] = []
    is_sharpes: list[float] = []
    oos_sharpes: list[float] = []
    ranks: list[int] = []
    for chosen in combos:
        is_idx = np.concatenate([blocks[b] for b in chosen])
        oos_idx = np.concatenate([blocks[b] for b in range(n_blocks) if b not in chosen])
        sr_is = _sharpe_columns(frame.iloc[is_idx])
        sr_oos = _sharpe_columns(frame.iloc[oos_idx])
        if not np.isfinite(sr_is).any() or not np.isfinite(sr_oos).any():
            continue
        best = int(np.nanargmax(sr_is))
        if not np.isfinite(sr_oos[best]):
            continue
        rank = 1 + int((sr_oos > sr_oos[best]).sum())
        pct = (n_variants + 1 - rank) / (n_variants + 1)
        logit = math.log(pct / (1.0 - pct)) if 0.0 < pct < 1.0 else 0.0
        ranks.append(rank)
        logits.append(logit)
        is_sharpes.append(float(sr_is[best]))
        oos_sharpes.append(float(sr_oos[best]))
        if rank > n_variants / 2:
            underperform += 1

    n_used = len(ranks)
    if n_used == 0:
        raise ValueError("没有可用的交叉验证组合（收益序列全为常数？）")
    pbo = underperform / n_used
    return {
        "pbo": round(pbo, 4),
        "pbo_label": _pbo_label(pbo),
        "n_combos": n_used,
        "n_variants": int(n_variants),
        "n_periods": int(n_periods),
        "n_blocks": int(n_blocks),
        "median_oos_rank": round(float(np.median(ranks)), 2),
        "top_quartile_share": round(sum(1 for r in ranks if r <= n_variants / 4) / n_used, 4),
        "mean_is_sharpe": round(float(np.mean(is_sharpes)), 4),
        "mean_oos_sharpe": round(float(np.mean(oos_sharpes)), 4),
        "sharpe_degradation": round(float(np.mean(is_sharpes) - np.mean(oos_sharpes)), 4),
        "logit_mean": round(float(np.mean(logits)), 4),
        "variants": [str(c) for c in frame.columns],
    }


def _pbo_label(pbo: float) -> str:
    if pbo < 0.2:
        return "低：选参流程多数情况下能挑出样本外仍靠前的候选"
    if pbo < 0.5:
        return "中：样本内最优有一定概率只是噪声"
    return "高：样本内最优不比随机挑选更好"


__all__ = ["cscv_pbo"]
