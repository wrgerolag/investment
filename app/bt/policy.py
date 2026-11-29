"""策略族：把"当天该持有什么"翻译成候选名单 + 预算。

统一契约
--------
每个策略实现三个方法：

* prepare(panel, universe, benchmark)  —— 一次性算完全区间特征（向量化）；
* is_rebalance_day(panel, i)           —— 第 i 天要不要调仓；
* plan(panel, universe, i, equity)     —— 返回 Plan（袖套 + 候选 + 预算）。

Plan 只表达"想持有多少比例"，**不决定成交价、不扣费用、不做整数手**——
那是 portfolio / execute 层的事。这样策略可以独立做参数扰动与 walk-forward。

三套策略（设计稿 §7）
----------------------
* etf_rotation    趋势轮动：周频，基准 510300 的 MA200 与 20 日动量做总仓位闸门；
* stock_momentum 个股横截面：月频，动量 + 低波 + 量能 + 距高点；
* mixed_risk_budget  ETF 60% / 股票 40% 风险预算，两套子策略的组合。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from app.bt import features as ft
from app.bt.panel import Panel
from app.bt.universe import UniverseMask

ETF = "etf"
STOCK = "stock"


@dataclass
class Candidate:
    """一个候选标的：分数越高越优先，sigma 用于风险预算。"""

    code: str
    score: float
    sigma: float
    asset_type: str


@dataclass
class Sleeve:
    """一个袖套：同一资产类型、同一预算与持仓数约束。"""

    name: str
    asset_types: set[str]
    candidates: list[Candidate]
    gross_budget: float
    max_names: int
    max_weight: float
    min_weight: float = 0.004


@dataclass
class Plan:
    """一次调仓的完整意图（可序列化进 bt_day.notes）。"""

    sleeves: list[Sleeve]
    regime: str
    notes: dict[str, Any] = field(default_factory=dict)
    rebalance: bool = True

    def empty(self) -> bool:
        return not any(sleeve.candidates for sleeve in self.sleeves)


def _clip(value: float, low: float, high: float) -> float:
    return float(min(max(value, low), high))


def _is_last_of_week(dates: Sequence[date], i: int) -> bool:
    if i + 1 >= len(dates):
        return True
    return dates[i].isocalendar()[:2] != dates[i + 1].isocalendar()[:2]


def _is_last_of_month(dates: Sequence[date], i: int) -> bool:
    if i + 1 >= len(dates):
        return True
    return (dates[i].year, dates[i].month) != (dates[i + 1].year, dates[i + 1].month)


class BasePolicy:
    """策略基类（参数全部来自 params 字典，便于网格与扰动）。"""

    name = "base"
    default_asset_types: tuple[str, ...] = (ETF, STOCK)

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        self.params = dict(params or {})

    # ---- 参数读取 ----

    def param(self, key: str, default: Any) -> Any:
        return self.params.get(key, default)

    # ---- 子类实现 ----

    def prepare(
        self,
        panel: Panel,
        universe: UniverseMask,
        benchmark_close: pd.Series | None = None,
        *,
        themes: dict[str, str] | None = None,
    ) -> None:
        raise NotImplementedError

    def is_rebalance_day(self, panel: Panel, i: int) -> bool:
        raise NotImplementedError

    def plan(
        self,
        panel: Panel,
        universe: UniverseMask,
        i: int,
        *,
        equity: float,
        positions: dict[str, Any] | None = None,
    ) -> Plan:
        raise NotImplementedError

    # ---- 公共工具 ----

    def _row_candidates(
        self,
        panel: Panel,
        universe: UniverseMask,
        i: int,
        *,
        score: pd.DataFrame,
        sigma: pd.DataFrame,
        asset_types: Iterable[str],
        limit: int,
        min_score: float | None = None,
    ) -> list[Candidate]:
        """取某日宇宙内、指定资产类型的候选，按分数降序截断。"""
        day = panel.dates[i]
        codes = universe.mask.columns
        row_mask = universe.mask.iloc[i].to_numpy(dtype=bool)
        wanted = set(asset_types)
        scores = score.iloc[i].to_numpy(dtype="float64")
        sigmas = sigma.iloc[i].to_numpy(dtype="float64")
        assets = np.array([panel.asset_types[c] for c in codes], dtype=object)
        valid = (
            row_mask
            & np.isin(assets, list(wanted))
            & np.isfinite(scores)
            & np.isfinite(sigmas)
            & (sigmas > 0)
        )
        if min_score is not None:
            valid &= scores >= min_score
        if not valid.any():
            return []
        idx = np.argsort(-scores[valid])[:limit]
        picked = np.flatnonzero(valid)[idx]
        out = [
            Candidate(
                code=str(codes[j]),
                score=float(scores[j]),
                sigma=_clip(float(sigmas[j]), 0.03, 1.5),
                asset_type=str(assets[j]),
            )
            for j in picked
        ]
        del day
        return out

    @staticmethod
    def _risk_gross(
        candidates: Sequence[Candidate],
        *,
        vol_target: float,
        max_names: int,
        gate: float = 1.0,
    ) -> tuple[float, float]:
        """按风险预算估算目标总仓位与单只上限。

        sigma_port ~ median(sigma) / sqrt(K)；gross = min(1, vol_target/sigma_port)。
        """
        if not candidates:
            return 0.0, 0.0
        k = min(max_names, len(candidates))
        sigma_med = float(np.median([c.sigma for c in candidates[:k]]))
        sigma_port = max(sigma_med / np.sqrt(k), 1e-6)
        gross = _clip(vol_target / sigma_port, 0.0, 1.0) * gate
        max_weight = _clip(1.2 / k, 0.05, 0.40)
        return gross, max_weight


class EtfRotationPolicy(BasePolicy):
    """ETF 趋势轮动（设计稿 §7.1）。

    参数：mom_long=120, mom_short=20, vol_window=60, vol_target=0.15,
    top_k=None（None 表示按风险预算推导）, ma=200, gate_weak=0.30, min_amount=0
    """

    name = "etf_rotation"
    default_asset_types = (ETF,)

    def prepare(self, panel, universe, benchmark_close=None, *, themes=None) -> None:
        close = panel.close
        self._mom_long = ft.momentum(close, int(self.param("mom_long", 120)))
        self._mom_short = ft.momentum(close, int(self.param("mom_short", 20)))
        self._sigma = ft.realized_vol(close, int(self.param("vol_window", 60)))
        self._score = ft.composite(
            [
                (ft.zscore(self._mom_long.where(universe.mask)), 0.5),
                (ft.zscore(self._mom_short.where(universe.mask)), 0.3),
                (ft.zscore(self._sigma.where(universe.mask)), -0.2),
            ]
        )
        self._etf_groups = themes or {}
        self._gate = self._build_gate(panel, universe, benchmark_close)

    def selection_factors(self, i: int, code: str) -> dict[str, float | int | None]:
        """展示实际参与排序的因子值，口径与策略准备阶段一致。"""
        def value(frame):
            number = float(frame.iloc[i].get(code, np.nan))
            return number if np.isfinite(number) else None

        return {
            "long_days": int(self.param("mom_long", 120)),
            "short_days": int(self.param("mom_short", 20)),
            "vol_days": int(self.param("vol_window", 60)),
            "long_momentum": value(self._mom_long),
            "short_momentum": value(self._mom_short),
            "annual_volatility": value(self._sigma),
        }

    def selection_evidence(self, panel, universe, i, actions, plan):
        from app.bt.rules import etf_classification

        day = panel.dates[i]
        sleeves = {candidate.code: sleeve.name for sleeve in plan.sleeves for candidate in sleeve.candidates}
        selected = {action.code for action in actions if action.weight > 0}
        raw_scores = self._score.iloc[i]
        available = universe.mask.iloc[i]
        result = {}
        for action in actions:
            group, _ = etf_classification(self._etf_groups, action.code, day)
            peers = []
            if group:
                for code in self._etf_groups:
                    if code == action.code or etf_classification(self._etf_groups, code, day)[0] != group:
                        continue
                    score = raw_scores.get(code, np.nan)
                    eligible = bool(available.get(code, False)) and np.isfinite(score)
                    threshold = float(self.param("score_floor", 0.0))
                    if code in selected:
                        reason = "已进入目标组合"
                    elif not eligible:
                        reason = "候选数据或流动性门槛未通过"
                    elif score < threshold:
                        reason = "综合分低于轮动门槛"
                    elif action.code in selected:
                        reason = "组内已有组合代表"
                    else:
                        reason = "未进入本次组合"
                    peers.append({"code": code, "score": float(score) if eligible else None, "reason": reason})
            peers.sort(key=lambda peer: (peer["score"] is None, -(peer["score"] or 0), peer["code"]))
            score = raw_scores.get(action.code, np.nan)
            result[action.code] = {**self.selection_factors(i, action.code), "group": group,
                                   "ranking_score": float(score) if np.isfinite(score) else None,
                                   "sleeve": sleeves.get(action.code) if action.code in selected else None,
                                   "peer_count": len(peers),
                                   "as_of": day.isoformat(), "peers": peers[:5]}
        return result

    def _build_gate(
        self,
        panel: Panel,
        universe: UniverseMask,
        benchmark_close: pd.Series | None,
    ) -> np.ndarray:
        """总仓位闸门（gate_mode）：

        * binary（默认）：1.0 正常 / gate_weak 破 MA / 0.0 破 MA 且 20 日动量为负；
        * smooth：按收盘相对 MA 的距离线性映射到 0~1，避免在均线附近来回切仓；
        * breadth：按当日站上 MA 的 ETF 比例映射（0.35 以下空仓、0.65 以上满仓），
          不用单一基准代表整个市场。
        * breadth_unscaled：仅保留宽度数据不足保护，用于历史消融。
        """
        mode = str(self.param("gate_mode", "binary")).lower()
        if mode == "smooth":
            return self._gate_smooth(panel, benchmark_close)
        if mode in {"breadth", "breadth_unscaled"}:
            gate = self._gate_breadth(panel, universe)
            if mode == "breadth_unscaled":
                return np.where(np.asarray(self._gate_reason) == "insufficient_data", gate, 1.0)
            return gate
        return self._gate_binary(panel, benchmark_close)

    def _gate_binary(self, panel: Panel, benchmark_close: pd.Series | None) -> np.ndarray:
        """原口径：破 MA 且 20 日动量为负才归零。"""
        n = len(panel.dates)
        gate = np.ones(n, dtype="float64")
        if benchmark_close is None or len(benchmark_close) == 0:
            self._gate_reason = ["no_benchmark"] * n
            return gate
        code = str(self.param("benchmark", "510300"))
        series = benchmark_close.copy()
        series.index = pd.to_datetime(series.index)
        series = series.reindex(panel.close.index).ffill()
        ma = series.rolling(int(self.param("ma", 200)), min_periods=60).mean()
        mom20 = series / series.shift(20) - 1.0
        weak = int(self.param("gate_weak_pct", 30)) / 100.0
        reasons: list[str] = []
        arr = gate
        below = (series < ma).to_numpy()
        negative = (mom20 < 0).to_numpy()
        for i in range(n):
            if not np.isfinite(series.iloc[i]) or not np.isfinite(ma.iloc[i]):
                arr[i] = weak
                reasons.append("no_ma")
                continue
            if below[i] and negative[i]:
                arr[i] = 0.0
                reasons.append("bear")
            elif below[i]:
                arr[i] = weak
                reasons.append("below_ma")
            else:
                arr[i] = 1.0
                reasons.append("bull")
        self._gate_reason = reasons
        self._benchmark_code = code
        return arr

    def _gate_smooth(self, panel: Panel, benchmark_close: pd.Series | None) -> np.ndarray:
        """连续闸门：收盘相对 MA 的距离 / (2*band) + 0.5，夹在 0~1。"""
        n = len(panel.dates)
        if benchmark_close is None or len(benchmark_close) == 0:
            self._gate_reason = ["no_benchmark"] * n
            return np.ones(n, dtype="float64")
        series = benchmark_close.copy()
        series.index = pd.to_datetime(series.index)
        series = series.reindex(panel.close.index).ffill()
        ma = series.rolling(int(self.param("ma", 200)), min_periods=60).mean()
        band = max(float(self.param("gate_smooth_band", 0.03)), 1e-4)
        ratio = (series / ma - 1.0).fillna(0.0)
        gate = np.clip((0.5 + ratio / (2.0 * band)).to_numpy(dtype="float64"), 0.0, 1.0)
        self._gate_reason = np.where(
            gate <= 0.05, "bear", np.where(gate >= 0.95, "bull", "smooth")
        ).tolist()
        self._benchmark_code = str(self.param("benchmark", "510300"))
        return gate

    def _gate_breadth(self, panel: Panel, universe: UniverseMask) -> np.ndarray:
        """按已知跟踪指数分组，未知分类单独显示。"""
        from app.bt.rules import etf_group_for

        window = int(self.param("ma", 200))
        close = panel.close
        valid = universe.mask.reindex_like(close).fillna(False).astype(bool) & close.notna()
        ma = close.rolling(window, min_periods=60).mean()
        valid &= ma.notna()
        above = close > ma
        grouped = getattr(self, "_etf_groups", {})
        num = (above & valid).sum(axis=1).to_numpy(dtype="float64")
        denom = valid.sum(axis=1).to_numpy(dtype="float64")
        if grouped:
            codes = sorted(set(grouped) & set(close.columns))
            if codes:
                known_valid = valid[codes].to_numpy()
                known_above = above[codes].to_numpy()
                for i, day in enumerate(panel.dates):
                    member_groups = {}
                    for code, is_valid, is_above in zip(codes, known_valid[i], known_above[i], strict=True):
                        if is_valid:
                            member_groups.setdefault(etf_group_for(grouped, code, day), []).append(is_above)
                    num[i] += sum(sum(members) / len(members) - sum(members) for members in member_groups.values())
                    denom[i] += len(member_groups) - int(known_valid[i].sum())
        ratio = np.divide(num, denom, out=np.full_like(num, np.nan), where=denom > 0)
        lo = float(self.param("breadth_lo", 0.35))
        hi = float(self.param("breadth_hi", 0.65))
        if not 0 <= lo < hi <= 1:
            raise ValueError("ETF 宽度阈值须满足 0 ≤ 下限 < 上限 ≤ 1")
        gate = np.clip((ratio - lo) / (hi - lo), 0.0, 1.0)
        self._gate_reason = np.where(~np.isfinite(gate), "insufficient_data",
                                     np.where(gate <= 0.05, "bear", np.where(gate >= 0.95, "bull", "breadth"))).tolist()
        self._breadth = ratio
        self._breadth_count = denom
        return np.nan_to_num(gate, nan=0.0)

    def selected_etf_groups(self, candidates, day, *, exclude_code=None):
        from app.bt.rules import etf_group_for

        rules = getattr(self, "_etf_groups", {})
        seen = {etf_group_for(rules, exclude_code, day)} if exclude_code else set()
        result = []
        for candidate in candidates:
            code = candidate.code if isinstance(candidate, Candidate) else candidate["code"]
            group = etf_group_for(rules, code, day)
            if group not in seen:
                seen.add(group)
                result.append(candidate)
        return result

    def is_rebalance_day(self, panel: Panel, i: int) -> bool:
        return _is_last_of_week(panel.dates, i)

    def plan(
        self,
        panel: Panel,
        universe: UniverseMask,
        i: int,
        *,
        equity: float,
        positions: dict[str, Any] | None = None,
    ) -> Plan:
        del positions
        gate = float(self._gate[i])
        candidates = self._row_candidates(
            panel,
            universe,
            i,
            score=self._score,
            sigma=self._sigma,
            asset_types=(ETF,),
            limit=40,
        )
        vol_target = float(self.param("vol_target", 0.15))
        top_k = self.param("top_k", None)
        if top_k is None:
            k = 1
            if candidates:
                sigma_med = float(np.median([c.sigma for c in candidates[:8]]))
                k = int(round(vol_target / max(sigma_med / np.sqrt(3), 1e-6)))
                k = int(_clip(k, 2, 8))
        else:
            k = int(top_k)
        gross, max_weight = self._risk_gross(candidates, vol_target=vol_target, max_names=k, gate=gate)
        sleeve = Sleeve(
            name="etf_core",
            asset_types={ETF},
            candidates=candidates[: max(1, k)],
            gross_budget=gross,
            max_names=k,
            max_weight=max_weight,
        )
        return Plan(
            sleeves=[sleeve],
            regime=self._gate_reason[i] if i < len(self._gate_reason) else "unknown",
            notes={"gate": gate, "k": k, "n_candidates": len(candidates)},
        )



def _corr_matrix(
    panel: Panel,
    codes: Sequence[str],
    i: int,
    *,
    window: int = 120,
    default: float = 0.6,
) -> np.ndarray:
    """候选两两相关系数矩阵（日收益，窗口默认 120 日）。"""
    k = len(codes)
    if k == 0:
        return np.zeros((0, 0))
    if k == 1:
        return np.ones((1, 1))
    start = max(1, i + 1 - window)
    sub = panel.close.iloc[start : i + 1]
    if all(code in sub.columns for code in codes) and len(sub) >= 30:
        rets = sub[list(codes)].pct_change(fill_method=None)
        corr = rets.corr().to_numpy(dtype="float64")
        corr = np.nan_to_num(corr, nan=default)
    else:
        corr = np.full((k, k), default, dtype="float64")
    corr = np.clip(corr, -0.4, 1.0)
    np.fill_diagonal(corr, 1.0)
    return corr


def _portfolio_sigma(sigmas: np.ndarray, corr: np.ndarray) -> float:
    """1/sigma 风险平价权重下的组合年化波动。"""
    if sigmas.size == 0:
        return 0.0
    w = 1.0 / np.maximum(sigmas, 0.02)
    w = w / w.sum()
    cov = corr * np.outer(sigmas, sigmas)
    var = float(w @ cov @ w)
    return float(np.sqrt(max(var, 1e-8)))

class EtfRotationDynamicPolicy(EtfRotationPolicy):
    """ETF 动态轮动：持有哪几只、持有几只、总仓位多少都由信号与风险决定。

    与 etf_rotation 的差别只在持仓集合的确定方式：

    * 候选池按合成分数取前 pool_top（默认 12）只，且分数需高于 score_floor；
    * K 在 [k_min, k_max] 内取使 gross(K) * mean_score(K) 最大的那个：
      多持一只带来的分散（gross 上升）与分数稀释（mean_score 下降）相抵即停；
    * 组合波动用候选 60 日波动 + 120 日相关矩阵估计，权重仍由 portfolio 层
      按 1/sigma 风险平价分配；
    * 已有持仓有排名缓冲（rank <= buffer_mult * K）与最短持有期，替换需要
      分数优势超过 swap_gap，借此压低换手——滑点是本策略的主要成本。
    """

    name = "etf_rotation_dynamic"

    def _sigma_for(self, panel: Panel, i: int, cands: Sequence[Candidate]) -> float:
        sigmas = np.array([max(c.sigma, 0.02) for c in cands], dtype="float64")
        if sigmas.size <= 1:
            return float(sigmas[0]) if sigmas.size else 0.0
        corr = _corr_matrix(
            panel,
            [c.code for c in cands],
            i,
            window=int(self.param("corr_window", 120)),
            default=float(self.param("corr_default", 0.6)),
        )
        return _portfolio_sigma(sigmas, corr)

    def _choose_k(
        self,
        panel: Panel,
        i: int,
        pool: Sequence[Candidate],
        k_min: int,
        k_max: int,
        vol_target: float,
    ) -> dict[str, float]:
        upper = min(k_max, len(pool))
        if upper < 1:
            return {"k": 0.0, "gross_unit": 0.0, "sigma_p": 0.0, "mean_score": 0.0}
        ks = range(max(1, k_min), upper + 1) if upper >= k_min else range(upper, upper + 1)
        best: dict[str, float] | None = None
        for k in ks:
            subset = pool[:k]
            sigma_p = self._sigma_for(panel, i, subset)
            gross = min(1.0, vol_target / sigma_p) if sigma_p > 0 else 1.0
            mean_score = float(np.mean([c.score for c in subset]))
            objective = gross * mean_score
            if best is None or objective > best["objective"] + 1e-12:
                best = {
                    "k": float(k),
                    "gross_unit": float(gross),
                    "sigma_p": float(sigma_p),
                    "mean_score": float(mean_score),
                    "objective": float(objective),
                }
        return best or {"k": 0.0, "gross_unit": 0.0, "sigma_p": 0.0, "mean_score": 0.0}

    def _rank_map(self, panel: Panel, universe: UniverseMask, i: int) -> dict[str, int]:
        """当日 ETF 候选的分数排名（1 = 最强）。"""
        codes = universe.mask.columns
        row_mask = universe.mask.iloc[i].to_numpy(dtype=bool)
        scores = self._score.iloc[i].to_numpy(dtype="float64")
        assets = np.array([panel.asset_types[c] for c in codes], dtype=object)
        valid = row_mask & np.isin(assets, [ETF]) & np.isfinite(scores)
        if not valid.any():
            return {}
        ranked = np.argsort(-np.where(valid, scores, -np.inf))
        out: dict[str, int] = {}
        for pos, j in enumerate(ranked):
            if not valid[j]:
                break
            out[str(codes[j])] = pos + 1
        return out

    def _held_candidates(
        self,
        panel: Panel,
        i: int,
        positions: dict[str, Any] | None,
        ranks: dict[str, int],
    ) -> list[dict[str, Any]]:
        row_score = self._score.iloc[i]
        row_sigma = self._sigma.iloc[i]
        out: list[dict[str, Any]] = []
        for code, pos in (positions or {}).items():
            if getattr(pos, "asset_type", ETF) != ETF:
                continue
            if code not in row_score.index:
                continue
            score = float(row_score.get(code, np.nan))
            sigma = float(row_sigma.get(code, np.nan))
            if not (np.isfinite(score) and np.isfinite(sigma) and sigma > 0):
                continue
            entry = getattr(pos, "entry_date", None)
            age = 0
            if entry is not None:
                try:
                    age = max(0, i - panel.day_index[entry])
                except (KeyError, TypeError):
                    age = 0
            out.append({
                "code": code,
                "score": score,
                "sigma": sigma,
                "rank": ranks.get(code, 10**6),
                "age": age,
            })
        out.sort(key=lambda h: h["rank"])
        return out

    def _apply_turnover_controls(
        self,
        held: list[dict[str, Any]],
        pool: Sequence[Candidate],
        k_star: int,
        k_max: int,
        ranks: dict[str, int],
        buffer_mult: float,
        min_hold: int,
        exit_floor: float,
        swap_gap: float,
        max_replace: int,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        keep: list[dict[str, Any]] = []
        dropped: list[dict[str, Any]] = []
        for h in held:
            if h["score"] <= exit_floor:
                dropped.append({**h, "why": "exit_floor"})
            elif h["rank"] <= buffer_mult * k_star or h["age"] < min_hold:
                keep.append(h)
            else:
                dropped.append({**h, "why": "rank"})
        keep.sort(key=lambda h: h["rank"])
        if len(keep) > k_max:
            dropped.extend({**h, "why": "k_max"} for h in keep[k_max:])
            keep = keep[:k_max]

        selected = list(keep)
        used = {h["code"] for h in selected}
        added: list[str] = []
        for cand in pool:
            if len(selected) >= k_star:
                break
            if cand.code in used:
                continue
            selected.append({
                "code": cand.code,
                "score": cand.score,
                "sigma": cand.sigma,
                "rank": ranks.get(cand.code, 10**6),
                "age": 0,
            })
            used.add(cand.code)
            added.append(cand.code)

        swaps: list[dict[str, Any]] = []
        if max_replace > 0 and len(selected) >= k_star:
            for cand in pool:
                if len(swaps) >= max_replace:
                    break
                if cand.code in used:
                    continue
                worst: dict[str, Any] | None = None
                for h in selected:
                    if h["age"] < min_hold or h["rank"] <= k_star:
                        continue
                    if worst is None or h["score"] < worst["score"]:
                        worst = h
                if worst is None:
                    break
                if cand.score < worst["score"] + swap_gap:
                    continue
                selected.remove(worst)
                used.discard(worst["code"])
                selected.append({
                    "code": cand.code,
                    "score": cand.score,
                    "sigma": cand.sigma,
                    "rank": ranks.get(cand.code, 10**6),
                    "age": 0,
                })
                used.add(cand.code)
                swaps.append({"in": cand.code, "out": worst["code"], "gap": cand.score - worst["score"]})

        selected.sort(key=lambda h: -h["score"])
        info = {
            "held": [h["code"] for h in held],
            "kept": [h["code"] for h in keep],
            "added": added,
            "dropped": [{"code": d["code"], "why": d["why"]} for d in dropped],
            "swaps": swaps,
        }
        return selected, info

    def plan(
        self,
        panel: Panel,
        universe: UniverseMask,
        i: int,
        *,
        equity: float,
        positions: dict[str, Any] | None = None,
    ) -> Plan:
        gate = float(self._gate[i])
        reason = self._gate_reason[i] if i < len(self._gate_reason) else "unknown"
        vol_target = float(self.param("vol_target", 0.15))
        pool_top = int(self.param("pool_top", 12))
        k_min = max(1, int(self.param("k_min", 2)))
        k_max = max(k_min, int(self.param("k_max", 8)))
        score_floor = float(self.param("score_floor", 0.0))
        buffer_mult = float(self.param("buffer_mult", 2.0))
        min_hold = max(0, int(self.param("min_hold_days", 10)))
        exit_floor = float(self.param("exit_floor", -0.5))
        swap_gap = float(self.param("swap_gap", 0.8))
        max_replace = max(0, int(self.param("max_replace", 4)))
        defensive_code = str(self.param("defensive_code", "") or "").strip()
        defensive_mode = str(self.param("defensive_mode", "bond"))
        defensive_weight = float(_clip(float(self.param("defensive_weight", 0.8)), 0.0, 1.0))
        alt_code = str(self.param("alt_code", "") or "").strip()
        alt_weight = float(_clip(float(self.param("alt_weight", 0.0)), 0.0, 1.0))

        pool = self._row_candidates(
            panel,
            universe,
            i,
            score=self._score,
            sigma=self._sigma,
            asset_types=(ETF,),
            limit=len(panel.codes),
            min_score=score_floor,
        )
        pool = self.selected_etf_groups(pool, panel.dates[i], exclude_code=alt_code)[:pool_top]
        if reason == "insufficient_data":
            return Plan(sleeves=[], regime=reason, notes={"reason": "insufficient_data"}, rebalance=False)
        notes: dict[str, Any] = {
            "gate": gate,
            "pool": len(pool),
            "k_min": k_min,
            "k_max": k_max,
            "defensive_code": defensive_code,
            "alt_code": alt_code,
            "alt_weight": alt_weight,
        }
        if gate <= 0.0 or not pool:
            notes["reason"] = "gate_zero" if gate <= 0.0 else "no_candidate"
            sleeves: list[Sleeve] = []
            if defensive_mode == "cash" and defensive_weight > 0:
                notes["defensive"] = "cash"
                notes["defensive_cash_weight"] = defensive_weight
            elif defensive_code and defensive_weight > 0:
                defense = self._static_sleeve(
                    panel, universe, i, defensive_code, weight=defensive_weight, name="defense"
                )
                if defense is not None:
                    sleeves.append(defense)
                    notes["defensive"] = defensive_code
            if alt_code and alt_weight > 0:
                alt = self._static_sleeve(
                    panel, universe, i, alt_code, weight=alt_weight, name="alt"
                )
                if alt is not None:
                    sleeves.append(alt)
                    notes["alt"] = alt_code
            if not sleeves:
                sleeves.append(
                    Sleeve(
                        name="etf_core",
                        asset_types={ETF},
                        candidates=[],
                        gross_budget=0.0,
                        max_names=0,
                        max_weight=0.0,
                    )
                )
            notes["gross"] = float(sum(s.gross_budget for s in sleeves))
            return Plan(sleeves=sleeves, regime=reason, notes=notes)

        choice = self._choose_k(panel, i, pool, k_min, k_max, vol_target)
        k_star = max(1, int(choice["k"]))
        ranks = self._rank_map(panel, universe, i)
        held = self.selected_etf_groups(self._held_candidates(panel, i, positions, ranks),
                                        panel.dates[i], exclude_code=alt_code)
        selected, info = self._apply_turnover_controls(
            held,
            pool,
            k_star,
            k_max,
            ranks,
            buffer_mult,
            min_hold,
            exit_floor,
            swap_gap,
            max_replace,
        )
        selected = self.selected_etf_groups(selected, panel.dates[i], exclude_code=alt_code)
        candidates = [
            Candidate(code=h["code"], score=float(h["score"]), sigma=float(h["sigma"]), asset_type=ETF)
            for h in selected
        ]
        sigma_p = self._sigma_for(panel, i, candidates) if candidates else 0.0
        gross = min(1.0, vol_target / sigma_p) * gate if sigma_p > 0 else 0.0
        rotation_gross = gross * (1.0 - alt_weight) if alt_weight > 0 else gross
        n = max(1, len(candidates))
        max_weight = float(_clip(1.2 / n, 0.12, 0.40))
        sleeves = [
            Sleeve(
                name="etf_core",
                asset_types={ETF},
                candidates=candidates,
                gross_budget=float(rotation_gross),
                max_names=len(candidates),
                max_weight=max_weight,
            )
        ]
        if alt_code and alt_weight > 0:
            alt = self._static_sleeve(panel, universe, i, alt_code, weight=alt_weight, name="alt")
            if alt is not None:
                sleeves.append(alt)
                notes["alt"] = alt_code
            else:
                notes["alt_skipped"] = alt_code
        notes.update(
            {
                "k_star": k_star,
                "k_selected": len(candidates),
                "gross": rotation_gross,
                "gross_total": float(sum(s.gross_budget for s in sleeves)),
                "sigma_p": sigma_p,
                "mean_score": choice["mean_score"],
                "objective": choice["objective"],
                "buffer_mult": buffer_mult,
                "min_hold_days": min_hold,
                "swap_gap": swap_gap,
                **info,
            }
        )
        return Plan(sleeves=sleeves, regime=reason, notes=notes)

    def _static_sleeve(
        self,
        panel: Panel,
        universe: UniverseMask,
        i: int,
        code: str,
        *,
        weight: float,
        name: str,
    ) -> Sleeve | None:
        """给单一标的（国债/黄金 ETF）的静态袖套；不在池内或当天无价则跳过。"""
        if weight <= 0 or code not in panel.close.columns:
            return None
        try:
            if not bool(universe.mask.iloc[i][code]):
                return None
        except KeyError:
            return None
        price = panel.close.iloc[i][code]
        if not np.isfinite(price) or price <= 0:
            return None
        sigma = float(self._sigma.iloc[i].get(code, np.nan))
        if not np.isfinite(sigma) or sigma <= 0:
            sigma = 0.05
        return Sleeve(
            name=name,
            asset_types={ETF},
            candidates=[Candidate(code=code, score=0.0, sigma=sigma, asset_type=ETF)],
            gross_budget=float(weight),
            max_names=1,
            max_weight=1.0,
            min_weight=0.0,
        )


class StockMomentumPolicy(BasePolicy):
    """个股横截面动量（设计稿 §7.2）。月频调仓，20-50 只，单只 <= 5%。"""

    name = "stock_momentum"
    default_asset_types = (STOCK,)

    def prepare(self, panel, universe, benchmark_close=None, *, themes=None) -> None:
        close = panel.close
        mom = ft.momentum(close, int(self.param("mom_window", 252)), skip=int(self.param("skip_days", 21)))
        sigma = ft.realized_vol(close, int(self.param("vol_window", 60)))
        turn = ft.turnover_proxy(panel.volume)
        high = ft.distance_to_high(close, int(self.param("high_window", 252)))
        self._sigma = sigma
        self._score = ft.composite(
            [
                (ft.zscore(mom), float(self.param("w_mom", 0.4))),
                (ft.zscore(-sigma), float(self.param("w_vol", 0.3))),
                (ft.zscore(turn), float(self.param("w_turn", 0.2))),
                (ft.zscore(high), float(self.param("w_high", 0.1))),
            ]
        )
        self._themes = themes or {}

    def is_rebalance_day(self, panel: Panel, i: int) -> bool:
        return _is_last_of_month(panel.dates, i)

    def plan(
        self,
        panel: Panel,
        universe: UniverseMask,
        i: int,
        *,
        equity: float,
        positions: dict[str, Any] | None = None,
    ) -> Plan:
        del positions
        top_k = int(self.param("top_k", 30))
        limit = int(top_k * 3)
        candidates = self._row_candidates(
            panel,
            universe,
            i,
            score=self._score,
            sigma=self._sigma,
            asset_types=(STOCK,),
            limit=limit,
        )
        # 同 theme 上限 ceil(0.3K)：没有 theme 的按代码首位兜底
        max_theme = int(np.ceil(0.3 * top_k))
        counts: dict[str, int] = {}
        filtered: list[Candidate] = []
        for cand in candidates:
            theme = self._themes.get(cand.code) or cand.code[0]
            if counts.get(theme, 0) >= max_theme:
                continue
            counts[theme] = counts.get(theme, 0) + 1
            filtered.append(cand)
            if len(filtered) >= top_k:
                break
        vol_target = float(self.param("vol_target", 0.15))
        gross, max_weight = self._risk_gross(
            filtered, vol_target=vol_target, max_names=max(1, top_k), gate=1.0
        )
        sleeve = Sleeve(
            name="stock_momentum",
            asset_types={STOCK},
            candidates=filtered,
            gross_budget=gross,
            max_names=top_k,
            max_weight=min(max_weight, float(self.param("max_weight", 0.05))),
        )
        return Plan(
            sleeves=[sleeve],
            regime="normal",
            notes={"k": top_k, "n_candidates": len(candidates), "n_selected": len(filtered)},
        )


class MixedRiskBudgetPolicy(BasePolicy):
    """ETF 核心 + 股票卫星：ETF 60% / 股票 40% 风险预算（设计稿 §7.3）。"""

    name = "mixed_risk_budget"
    default_asset_types = (ETF, STOCK)

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        etf_params = dict(self.param("etf_params", {}) or {})
        stock_params = dict(self.param("stock_params", {}) or {})
        self._etf = EtfRotationPolicy({**etf_params, "vol_target": 0.15})
        self._stock = StockMomentumPolicy({**stock_params, "vol_target": 0.20})
        self.etf_budget = float(self.param("etf_budget", 1.0))
        self.stock_budget = float(self.param("stock_budget", 0.4))
        # 个股动量 2023-2026 的 IC 为 -0.083（五档单调递减），方向是反的：
        # 默认关闭股票袖套，只留 ETF。要研究时显式传 enable_stock=True。
        self.enable_stock = bool(self.param("enable_stock", False))

    def prepare(self, panel, universe, benchmark_close=None, *, themes=None) -> None:
        self._etf.prepare(panel, universe, benchmark_close)
        self._stock.prepare(panel, universe, benchmark_close, themes=themes)

    def is_rebalance_day(self, panel: Panel, i: int) -> bool:
        return self._etf.is_rebalance_day(panel, i) or self._stock.is_rebalance_day(panel, i)

    def plan(
        self,
        panel: Panel,
        universe: UniverseMask,
        i: int,
        *,
        equity: float,
        positions: dict[str, Any] | None = None,
    ) -> Plan:
        sleeves: list[Sleeve] = []
        regimes: list[str] = []
        if self._etf.is_rebalance_day(panel, i):
            etf_plan = self._etf.plan(panel, universe, i, equity=equity, positions=positions)
            for sleeve in etf_plan.sleeves:
                sleeve.gross_budget = min(sleeve.gross_budget, self.etf_budget)
                sleeves.append(sleeve)
            regimes.append(etf_plan.regime)
        if self.enable_stock and self._stock.is_rebalance_day(panel, i):
            stock_plan = self._stock.plan(panel, universe, i, equity=equity, positions=positions)
            for sleeve in stock_plan.sleeves:
                sleeve.gross_budget = min(sleeve.gross_budget, self.stock_budget)
                sleeves.append(sleeve)
            regimes.append(stock_plan.regime)
        return Plan(
            sleeves=sleeves,
            regime="+".join(regimes) or "hold",
            notes={"etf_budget": self.etf_budget, "stock_budget": self.stock_budget, "enable_stock": self.enable_stock},
        )


POLICIES: dict[str, type[BasePolicy]] = {
    EtfRotationPolicy.name: EtfRotationPolicy,
    EtfRotationDynamicPolicy.name: EtfRotationDynamicPolicy,
    StockMomentumPolicy.name: StockMomentumPolicy,
    MixedRiskBudgetPolicy.name: MixedRiskBudgetPolicy,
}


def make_policy(name: str, params: dict[str, Any] | None = None) -> BasePolicy:
    """按名字构造策略；未知名字给出可读报错。"""
    try:
        cls = POLICIES[name]
    except KeyError as exc:
        raise ValueError(f"未知策略 {name!r}，可用：{sorted(POLICIES)}") from exc
    return cls(params)


__all__ = [
    "ETF",
    "STOCK",
    "BasePolicy",
    "Candidate",
    "EtfRotationDynamicPolicy",
    "EtfRotationPolicy",
    "MixedRiskBudgetPolicy",
    "Plan",
    "POLICIES",
    "Sleeve",
    "StockMomentumPolicy",
    "make_policy",
]
