"""B2 前向赛马榜回归：按 Wilson 下界排序、三态晋级判定、落盘。

为什么是 Wilson 下界而不是命中率
----------------------------
命中率是原始比例，样本 3 笔 3 中（100%）会排在 200 笔 130 中（65%）前面。
这个项目已经因为"小样本看起来很美"吃过一次亏（oos_eval_count=3、
12 折 WF 均值 -1.05%），所以榜单的排序键必须是同时惩罚"样本少"的
Wilson 95% **下界**。

榜单只是预筛：下界站上 0.5 只说明"可能比随机好"，晋级仍必须走
`app.analysis.admission`（ACCEPT_DSR=0.95）。这里锁死：
    1. 排序按 wilson_lower 降序，与 hit_rate 排序结果不同；
    2. 样本 < 30 → 「不建议晋级」（不给排名话语权）；
    3. 下界 < 0.5 → 「不建议晋级」；前向期望 ≤ 0 → 「不建议晋级」；
    4. 三条都不触发才给「可提交 admission 评审」；
    5. 卖出信号的前向收益要取负再算期望（卖对方向 = 跌）。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.analysis import paper_tracking as pt

HORIZON = 5


def _order(
    account_id: str,
    judgement: str,
    *,
    side: str = "buy",
    forward_return: float | None = 0.01,
    horizon: int = HORIZON,
    trade_date: str = "2026-11-18",
) -> dict:
    return {
        "account_id": account_id,
        "trade_date": trade_date,
        "horizon": horizon,
        "kind": "order",
        "code": "510300",
        "asset_type": "etf",
        "side": side,
        "forward_return": forward_return,
        "judgement": judgement,
        "backfilled": False,
    }


def _recon(details: list[dict], *, horizon: int = HORIZON) -> dict:
    return {
        "schema_version": pt.SCHEMA_VERSION,
        "generated_at": "2026-11-23T12:00:00",
        "paper_start": pt.PAPER_START.isoformat(),
        "n_dates": 4,
        "n_records": len(details),
        "summary": {
            str(horizon): {
                "orders": {"right": 0, "wrong": 0, "pending": 0, "hit_rate": None},
                "accounts": {},
                "backfilled_records": 0,
                "trading_day_basis": True,
            }
        },
        "details": details,
        "note": "测试用假对账结果",
    }


def _settings(accounts: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        simulation=SimpleNamespace(
            accounts=[SimpleNamespace(id=aid, strategy=strategy) for aid, strategy in accounts.items()]
        )
    )


def _run(details: list[dict], accounts: dict[str, str], tmp_path, **kwargs) -> dict:
    return pt.leaderboard(
        _settings(accounts),
        horizon=HORIZON,
        recon=_recon(details),
        path=tmp_path / "leaderboard.json",
        **kwargs,
    )


def test_ranks_by_wilson_lower_not_by_hit_rate(tmp_path):
    """A：40/40 全对；B：10/10 全对但样本太小。命中率相同，下界/结论必须不同。"""
    details = [_order("A", "right") for _ in range(40)]
    details += [_order("B", "right") for _ in range(10)]
    result = _run(details, {"A": "DualMomentumTop", "B": "RiskOverlay"}, tmp_path)

    rows = {row["account_id"]: row for row in result["rows"]}
    assert rows["A"]["hit_rate"] == rows["B"]["hit_rate"] == 1.0
    assert rows["A"]["wilson_lower"] > rows["B"]["wilson_lower"]
    assert [row["account_id"] for row in result["rows"]] == ["A", "B"]

    assert rows["A"]["verdict"] == "可提交 admission 评审"
    assert rows["B"]["verdict"] == "不建议晋级"
    assert any("样本不足" in reason for reason in rows["B"]["reasons"])
    assert rows["A"]["strategy"] == "DualMomentumTop"
    assert result["n_ranked"] == 1


def test_low_wilson_bound_blocks_upgrade_even_with_enough_samples(tmp_path):
    """C：40 笔刚好一半命中 —— 样本够了，但下界 < 0.5，不能声称优于随机。"""
    details = [_order("C", "right") for _ in range(20)]
    details += [_order("C", "wrong") for _ in range(20)]
    result = _run(details, {"C": "TrendFollowGuard"}, tmp_path)

    row = result["rows"][0]
    assert row["n_judged"] == 40
    assert row["hit_rate"] == pytest.approx(0.5)
    assert row["wilson_lower"] < pt.MIN_WILSON_LOWER
    assert row["verdict"] == "不建议晋级"
    assert any("Wilson95 下界" in reason for reason in row["reasons"])


def test_negative_expectancy_blocks_upgrade(tmp_path):
    """D：命中率很高但前向收益为负 —— 命中判定与赚钱是两件事。"""
    details = [_order("D", "right", forward_return=-0.002) for _ in range(35)]
    result = _run(details, {"D": "NewsEventTilt"}, tmp_path)

    row = result["rows"][0]
    assert row["wilson_lower"] >= pt.MIN_WILSON_LOWER
    assert row["expectancy"] < 0
    assert row["verdict"] == "不建议晋级"
    assert any("前向期望" in reason for reason in row["reasons"])


def test_sell_side_forward_return_is_signed(tmp_path):
    """E：卖出信号 + 前向下跌 = 做对了方向，期望应为正。"""
    details = [_order("E", "right", side="sell", forward_return=-0.01) for _ in range(35)]
    result = _run(details, {"E": "RiskOverlay"}, tmp_path)

    row = result["rows"][0]
    assert row["expectancy"] == pytest.approx(0.01, abs=1e-6)
    assert row["verdict"] == "可提交 admission 评审"


def test_pending_and_no_data_counted_but_not_judged(tmp_path):
    """未到观察期（pending）与缺价（no_data）不能算进命中率分母。"""
    details = [_order("F", "right") for _ in range(30)]
    details += [_order("F", "pending", forward_return=None) for _ in range(2)]
    details += [_order("F", "no_data", forward_return=None) for _ in range(3)]
    result = _run(details, {"F": "AdviceFollowStrategy"}, tmp_path)

    row = result["rows"][0]
    assert row["n_orders"] == 35
    assert row["n_judged"] == 30
    assert row["n_pending"] == 2
    assert row["n_no_data"] == 3
    assert row["hit_rate"] == 1.0


def test_other_horizon_rows_are_ignored(tmp_path):
    """只统计请求的 horizon，别的观察期行不应混进分母。"""
    details = [_order("G", "right") for _ in range(30)]
    details += [_order("G", "wrong", horizon=20) for _ in range(10)]
    result = _run(details, {"G": "InvVolAllocation"}, tmp_path)

    row = result["rows"][0]
    assert row["n_orders"] == 30
    assert row["n_right"] == 30
    assert result["horizon"] == HORIZON


def test_writes_leaderboard_file(tmp_path):
    details = [_order("A", "right") for _ in range(30)]
    path = tmp_path / "nested" / "leaderboard.json"
    result = pt.leaderboard(
        _settings({"A": "DualMomentumTop"}), horizon=HORIZON, recon=_recon(details), path=path
    )
    assert path.is_file()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["n_accounts"] == 1
    assert payload["note"] == result["note"]
    assert payload["wilson_lower_bar"] == pt.MIN_WILSON_LOWER


def test_empty_reconciliation_yields_empty_board(tmp_path):
    result = _run([], {}, tmp_path)
    assert result["rows"] == []
    assert result["n_ranked"] == 0
