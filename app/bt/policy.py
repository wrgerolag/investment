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

    def plan(self, panel: Panel, universe: UniverseMask, i: int, *, equity: float) -> Plan:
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
                (ft.zscore(self._mom_long), 0.5),
                (ft.zscore(self._mom_short), 0.3),
                (ft.zscore(self._sigma), -0.2),
            ]
        )
        self._gate = self._build_gate(panel, benchmark_close)

    def _build_gate(self, panel: Panel, benchmark_close: pd.Series | None) -> np.ndarray:
        """总仓位闸门：1.0 正常 / gate_weak 破 MA / 0.0 破 MA 且 20 日动量为负。"""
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

    def is_rebalance_day(self, panel: Panel, i: int) -> bool:
        return _is_last_of_week(panel.dates, i)

    def plan(self, panel: Panel, universe: UniverseMask, i: int, *, equity: float) -> Plan:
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

    def plan(self, panel: Panel, universe: UniverseMask, i: int, *, equity: float) -> Plan:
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
        self.etf_budget = float(self.param("etf_budget", 0.6))
        self.stock_budget = float(self.param("stock_budget", 0.4))

    def prepare(self, panel, universe, benchmark_close=None, *, themes=None) -> None:
        self._etf.prepare(panel, universe, benchmark_close)
        self._stock.prepare(panel, universe, benchmark_close, themes=themes)

    def is_rebalance_day(self, panel: Panel, i: int) -> bool:
        return self._etf.is_rebalance_day(panel, i) or self._stock.is_rebalance_day(panel, i)

    def plan(self, panel: Panel, universe: UniverseMask, i: int, *, equity: float) -> Plan:
        sleeves: list[Sleeve] = []
        regimes: list[str] = []
        if self._etf.is_rebalance_day(panel, i):
            etf_plan = self._etf.plan(panel, universe, i, equity=equity)
            for sleeve in etf_plan.sleeves:
                sleeve.gross_budget = min(sleeve.gross_budget, self.etf_budget)
                sleeves.append(sleeve)
            regimes.append(etf_plan.regime)
        if self._stock.is_rebalance_day(panel, i):
            stock_plan = self._stock.plan(panel, universe, i, equity=equity)
            for sleeve in stock_plan.sleeves:
                sleeve.gross_budget = min(sleeve.gross_budget, self.stock_budget)
                sleeves.append(sleeve)
            regimes.append(stock_plan.regime)
        return Plan(
            sleeves=sleeves,
            regime="+".join(regimes) or "hold",
            notes={"etf_budget": self.etf_budget, "stock_budget": self.stock_budget},
        )


POLICIES: dict[str, type[BasePolicy]] = {
    EtfRotationPolicy.name: EtfRotationPolicy,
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
    "EtfRotationPolicy",
    "MixedRiskBudgetPolicy",
    "Plan",
    "POLICIES",
    "Sleeve",
    "StockMomentumPolicy",
    "make_policy",
]
