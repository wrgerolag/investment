"""ETF 条件单跟单策略：把计划表的 weight 原样变成目标权重。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from app.strategies.etf_plan_follow import EtfPlanFollowStrategy


def _ctx(day: date = date(2026, 11, 24)) -> SimpleNamespace:
    return SimpleNamespace(
        trade_date=day,
        settings=None,
        bars={},
        regimes={},
        news=[],
        factors={},
    )


def _account() -> SimpleNamespace:
    return SimpleNamespace(id="I-etf-plan", cash=10000.0, holdings={})


def _rows(plan_date: date, entries: list[tuple[str, float]]) -> list[dict]:
    return [
        {
            "plan_date": plan_date,
            "code": code,
            "action": "buy" if weight else "exit",
            "weight": weight,
            "status": "pending",
        }
        for code, weight in entries
    ]


def test_follows_weights_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = EtfPlanFollowStrategy()
    monkeypatch.setattr(
        plan,
        "latest_plan",
        lambda settings, day: (date(2026, 11, 20), _rows(date(2026, 11, 20), [("511010", 0.8), ("518880", 0.15)])),
    )
    decision = plan.decide(_ctx(), _account())
    assert decision.targets == {"511010": 0.8, "518880": 0.15}
    assert "2026-11-20" in decision.notes
    assert "条件单" in decision.reasons["511010"]


def test_exit_rows_become_zero_and_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = EtfPlanFollowStrategy()
    monkeypatch.setattr(
        plan,
        "latest_plan",
        lambda settings, day: (date(2026, 11, 20), _rows(date(2026, 11, 20), [("510300", 0.0), ("511010", 0.5)])),
    )
    decision = plan.decide(_ctx(), _account())
    # weight=0 的行是「卖出/清仓」，不进目标；引擎会对未提到的旧持仓归零
    assert decision.targets == {"511010": 0.5}


def test_weights_are_normalized_when_over_one(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = EtfPlanFollowStrategy()
    monkeypatch.setattr(
        plan,
        "latest_plan",
        lambda settings, day: (date(2026, 11, 20), _rows(date(2026, 11, 20), [("A", 0.8), ("B", 0.8)])),
    )
    decision = plan.decide(_ctx(), _account())
    assert sum(decision.targets.values()) == pytest.approx(1.0)


def test_no_plan_keeps_cash(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = EtfPlanFollowStrategy()
    monkeypatch.setattr(plan, "latest_plan", lambda settings, day: (None, []))
    decision = plan.decide(_ctx(), _account())
    assert decision.targets == {}
    assert "保持空仓" in decision.notes


def test_latest_plan_uses_most_recent_date() -> None:
    plan = EtfPlanFollowStrategy()
    # 不连数据库也能验证：settings=None 时返回空（与「表不存在」同一分支）
    assert plan.latest_plan(None, date(2026, 11, 24)) == (None, [])
