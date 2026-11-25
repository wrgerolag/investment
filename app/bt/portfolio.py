"""组合构建：从 Plan 到目标权重（设计稿 §8）。

输入：策略给的候选（分数、波动）+ 总预算。
输出：code -> 目标权重（占组合权益），保证

1. 每只权重 <= 策略上限，且 <= 0.05 * ADV20 / equity（容量）；
2. 袖套预算之和 <= gross_budget；
3. 低于 min_weight 的碎仓直接丢弃（交易成本不划算）。

这一层不碰价格与股数：成交价、整数手、现金约束在 execute 层。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from app.bt.panel import Panel
from app.bt.policy import Plan, Sleeve


@dataclass(frozen=True)
class Target:
    code: str
    weight: float
    score: float
    sigma: float
    asset_type: str


def _cap_and_redistribute(weights: list[float], caps: list[float], budget: float) -> list[float]:
    """把权重按 caps 裁剪后，把剩余预算按原比例分给未触顶的标的。

    迭代直到收敛（最多 20 轮）。返回的权重和 <= budget。
    """
    n = len(weights)
    out = [0.0] * n
    active = [i for i in range(n) if weights[i] > 0 and caps[i] > 0]
    remaining = budget
    for _ in range(20):
        if not active or remaining <= 1e-12:
            break
        total = sum(weights[i] for i in active)
        if total <= 0:
            break
        changed = False
        for i in list(active):
            proposed = remaining * weights[i] / total
            if proposed > caps[i]:
                out[i] = caps[i]
                remaining -= caps[i]
                active.remove(i)
                changed = True
        if not changed:
            for i in active:
                out[i] = remaining * weights[i] / total
            remaining = 0.0
            break
    return out[:n]


def _sleeve_targets(
    sleeve: Sleeve,
    panel: Panel,
    i: int,
    equity: float,
    *,
    liquidity_participation: float,
) -> list[Target]:
    if not sleeve.candidates or sleeve.gross_budget <= 0:
        return []
    picked = sleeve.candidates[: max(1, sleeve.max_names)]
    if not picked:
        return []

    sigmas = np.array([max(c.sigma, 0.02) for c in picked], dtype="float64")
    raw = 1.0 / sigmas
    raw = raw / raw.sum()

    adv = panel.adv20.iloc[i]
    caps: list[float] = []
    for cand in picked:
        cap = sleeve.max_weight
        liquidity = _liquidity_cap(adv, cand.code, equity, liquidity_participation)
        if liquidity is not None:
            cap = min(cap, liquidity)
        caps.append(max(cap, 0.0))

    weights = _cap_and_redistribute(raw.tolist(), caps, sleeve.gross_budget)
    out: list[Target] = []
    for cand, weight in zip(picked, weights, strict=True):
        if weight < sleeve.min_weight:
            continue
        out.append(
            Target(
                code=cand.code,
                weight=float(weight),
                score=cand.score,
                sigma=cand.sigma,
                asset_type=cand.asset_type,
            )
        )
    return out


def _liquidity_cap(
    adv: pd.Series,
    code: str,
    equity: float,
    participation: float,
) -> float | None:
    """容量上限：单只持仓市值 <= participation * ADV20（占权益权重）。

    做的是"这个仓位能不能在不冲击市场的前提下建起来"的判断：参与率 5%
    意味着建仓量不超过该标的 20 日均成交额的 5%。成交额缺失时返回 None，
    由策略上限兜底（缺口在报告里标注，不偷偷放宽）。
    """
    if equity <= 0 or participation <= 0:
        return None
    try:
        amount = float(adv.get(code))
    except (AttributeError, TypeError, ValueError):
        return None
    if not np.isfinite(amount) or amount <= 0:
        return None
    return participation * amount / equity


def build_targets(
    plan: Plan,
    panel: Panel,
    i: int,
    equity: float,
    *,
    liquidity_participation: float = 0.05,
) -> list[Target]:
    """把 Plan 翻译成目标权重列表（同一代码取最大权重）。"""
    merged: dict[str, Target] = {}
    for sleeve in plan.sleeves:
        for target in _sleeve_targets(
            sleeve,
            panel,
            i,
            equity,
            liquidity_participation=liquidity_participation,
        ):
            existing = merged.get(target.code)
            if existing is None or target.weight > existing.weight:
                merged[target.code] = target
    targets = sorted(merged.values(), key=lambda t: t.weight, reverse=True)
    total = sum(t.weight for t in targets)
    if total > 1.0:
        targets = [Target(t.code, t.weight / total, t.score, t.sigma, t.asset_type) for t in targets]
    return targets


__all__ = ["Target", "build_targets"]
