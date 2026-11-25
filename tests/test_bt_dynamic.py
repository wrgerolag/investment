"""ETF 动态轮动策略的单元测试（不连数据库）。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd

from app.bt.panel import Panel
from app.bt.policy import Candidate, EtfRotationDynamicPolicy
from app.bt.universe import UniverseMask, UniverseSpec


def _panel(drifts: dict[str, float], *, days: int = 320, vol: float = 0.012, seed: int = 7) -> Panel:
    rng = np.random.default_rng(seed)
    dates = [d.date() for d in pd.bdate_range("2024-01-02", periods=days)]
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in dates])
    closes = {}
    for code, drift in drifts.items():
        steps = rng.normal(drift, vol, days)
        closes[code] = 10.0 * np.exp(np.cumsum(steps))
    frame = pd.DataFrame(closes, index=idx)
    amount = pd.DataFrame(1e8, index=idx, columns=frame.columns)
    volume = pd.DataFrame(1e6, index=idx, columns=frame.columns)
    return Panel(
        dates=dates,
        codes=list(frame.columns),
        asset_types={c: "etf" for c in frame.columns},
        close=frame.astype("float32"),
        open=frame.astype("float32"),
        raw_close=frame.astype("float32"),
        raw_open=frame.astype("float32"),
        volume=volume.astype("float32"),
        amount=amount.astype("float32"),
    )


def _mask(panel: Panel) -> UniverseMask:
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in panel.dates])
    mask = pd.DataFrame(True, index=idx, columns=panel.codes)
    return UniverseMask(mask=mask, spec=UniverseSpec(), stats={})


def _policy(panel: Panel) -> tuple[EtfRotationDynamicPolicy, UniverseMask]:
    policy = EtfRotationDynamicPolicy({"vol_target": 0.15, "min_hold_days": 10, "buffer_mult": 2.0})
    mask = _mask(panel)
    policy.prepare(panel, mask, benchmark_close=panel.close["510300"])
    return policy, mask


def test_dynamic_k_grows_when_scores_are_flat() -> None:
    codes = ["510300"] + [f"51{i:04d}" for i in range(8)]
    panel = _panel({c: 0.001 for c in codes}, vol=0.40)
    policy, _ = _policy(panel)
    i = len(panel.dates) - 1
    flat = [Candidate(code=codes[j + 1], score=2.0 - 0.1 * j, sigma=0.40, asset_type="etf") for j in range(8)]
    steep = [Candidate(code=codes[j + 1], score=max(0.0, 2.0 - 1.0 * j), sigma=0.40, asset_type="etf") for j in range(8)]
    flat_k = int(policy._choose_k(panel, i, flat, 2, 8, 0.15)["k"])
    steep_k = int(policy._choose_k(panel, i, steep, 2, 8, 0.15)["k"])
    assert flat_k > steep_k
    assert steep_k == 2


def test_gate_zero_means_no_holding() -> None:
    drifts = {"510300": -0.004}
    drifts.update({f"51{i:04d}": -0.002 for i in range(5)})
    panel = _panel(drifts)
    policy, mask = _policy(panel)
    i = len(panel.dates) - 1
    plan = policy.plan(panel, mask, i, equity=1_000_000.0, positions={})
    assert float(policy._gate[i]) == 0.0
    assert plan.sleeves[0].candidates == []
    assert plan.sleeves[0].gross_budget == 0.0


def test_buffer_keeps_recent_holding_despite_rank() -> None:
    codes = ["510300"] + [f"51{i:04d}" for i in range(8)]
    drifts = {c: 0.001 for c in codes}
    panel = _panel(drifts)
    policy, mask = _policy(panel)
    i = len(panel.dates) - 1
    weak = codes[-1]
    positions = {weak: SimpleNamespace(asset_type="etf", entry_date=panel.dates[i - 2], shares=100, entry_price=1.0)}
    plan = policy.plan(panel, mask, i, equity=1_000_000.0, positions=positions)
    held = [c.code for c in plan.sleeves[0].candidates]
    assert weak in held, "最短持有期内不应因为排名靠后被卖出"


def test_swap_requires_score_advantage() -> None:
    codes = ["510300"] + [f"51{i:04d}" for i in range(8)]
    panel = _panel({c: 0.0 for c in codes})
    policy, _ = _policy(panel)
    ranks = {c: 10 + j for j, c in enumerate(codes[1:])}
    held = [
        {"code": "51OLD1", "score": 0.5, "sigma": 0.2, "rank": 3, "age": 40},
        {"code": "51OLD2", "score": 0.4, "sigma": 0.2, "rank": 4, "age": 40},
    ]
    near = [Candidate(code="51NEW1", score=1.1, sigma=0.2, asset_type="etf")]
    selected, info = policy._apply_turnover_controls(
        held, near, 2, 8, {**ranks, "51NEW1": 1}, 2.0, 10, -0.5, 0.8, 4
    )
    assert [h["code"] for h in selected] == ["51OLD1", "51OLD2"]
    assert info["swaps"] == []
    far = [Candidate(code="51NEW2", score=1.6, sigma=0.2, asset_type="etf")]
    selected2, info2 = policy._apply_turnover_controls(
        held, far, 2, 8, {**ranks, "51NEW2": 1}, 2.0, 10, -0.5, 0.8, 4
    )
    assert info2["swaps"], "分数优势超过 swap_gap 时应替换最差持仓"
    assert "51NEW2" in [h["code"] for h in selected2]


def test_min_hold_blocks_rank_drop() -> None:
    codes = ["510300"] + [f"51{i:04d}" for i in range(8)]
    panel = _panel({c: 0.0 for c in codes})
    policy, _ = _policy(panel)
    held = [{"code": "51WEAK", "score": 0.1, "sigma": 0.2, "rank": 300, "age": 3}]
    selected, info = policy._apply_turnover_controls(
        held, [], 2, 8, {}, 2.0, 10, -0.5, 0.8, 4
    )
    assert [h["code"] for h in selected] == ["51WEAK"]
    assert info["dropped"] == []


def test_panel_day_index_uses_date() -> None:
    # 防御：entry_date 为 date 时年龄计算可命中 day_index（曾被 Timestamp 键坑过）
    panel = _panel({"510300": 0.001, "510001": 0.001})
    assert isinstance(panel.dates[-1], date)
    assert panel.day_index[panel.dates[-1]] == len(panel.dates) - 1
