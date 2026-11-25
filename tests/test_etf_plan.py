"""ETF 条件单计划：股数、现金/容量约束、止损与状态文件的单测。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date

import pytest

from app.analysis.etf_plan import (
    ETF_LOT,
    EtfPlanReport,
    ModelHolding,
    ModelState,
    build_actions,
    commit_state,
    render_report,
)

AS_OF = date(2026, 11, 25)


@dataclass
class _Target:
    code: str
    weight: float
    score: float = 0.0


def _actions(**overrides):
    kwargs = dict(
        as_of=AS_OF,
        targets=[_Target("510300", 0.5, 1.2), _Target("159915", 0.3, 0.8)],
        holdings={"510300": 1000, "512480": 500},
        prices={"510300": 2.0, "159915": 1.0, "512480": 1.5},
        prev_prices={"510300": 1.98, "159915": 0.99, "512480": 1.5},
        names={"510300": "沪深300ETF", "159915": "创业板ETF", "512480": "半导体ETF"},
        scores={"510300": 1.2, "159915": 0.8},
        atrs={"510300": 0.02, "159915": 0.015, "512480": 0.02},
        adv20={"510300": 5e8, "159915": 5e8, "512480": 5e8},
        equity=100_000.0,
        cash=100_000.0,
    )
    kwargs.update(overrides)
    return build_actions(**kwargs)


def test_lots_and_action_classification():
    actions = {a.code: a for a in _actions()}
    # 卖出排在买入前面：先回款再买
    assert [a.action for a in _actions()][0] == "exit"
    assert actions["510300"].action == "add"
    assert actions["510300"].target_shares % ETF_LOT == 0
    assert actions["510300"].target_shares == 25_000
    assert actions["510300"].delta_shares == 24_000
    assert actions["159915"].action == "buy"
    assert actions["159915"].target_shares == 30_000
    assert actions["512480"].action == "exit"
    assert actions["512480"].target_shares == 0
    assert actions["512480"].delta_shares == -500


def test_cash_constraint_blocks_tiny_buy():
    actions = {a.code: a for a in _actions(cash=500.0)}
    buy = actions["159915"]
    assert buy.action == "hold"
    assert buy.target_shares == 0
    assert "不足 1 手" in buy.blocked


def test_cash_constraint_reduces_buy():
    actions = {
        a.code: a
        for a in _actions(
            targets=[_Target("159915", 0.3, 0.8)],
            holdings={},
            cash=20_000.0,
        )
    }
    buy = actions["159915"]
    assert buy.action == "buy"
    assert 0 < buy.target_shares < 30_000
    assert buy.target_shares * buy.entry_limit * 1.002 <= 20_000
    assert any("现金约束" in r for r in buy.risks)


def test_liquidity_cap_reduces_target():
    actions = {a.code: a for a in _actions(adv20={"510300": 5e8, "159915": 200_000.0, "512480": 5e8})}
    buy = actions["159915"]
    assert buy.target_shares == 10_000
    assert any("容量上限" in r for r in buy.risks)


def test_stop_uses_atr_and_respects_limit_floor():
    actions = {a.code: a for a in _actions()}
    buy = actions["159915"]
    expected = round((buy.entry_limit - 1.5 * 0.015) * 1000) / 1000
    assert buy.stop_price == pytest.approx(expected, abs=0.002)
    assert buy.stop_price < buy.entry_limit
    assert "ATR" in buy.stop_basis


def test_render_report_contains_executable_lines():
    actions = _actions()
    report = EtfPlanReport(
        as_of=AS_OF,
        policy="etf_rotation_dynamic",
        equity=100_000.0,
        cash=50_000.0,
        gate="bull",
        regime="bull",
        gross=0.8,
        k_target=2,
        universe_size=700,
        actions=actions,
        notes=["决策日收盘信号"],
    )
    text = "\n".join(render_report(report))
    assert "ETF 轮动组合条件单" in text
    assert "条件单" in text
    assert "159915" in text
    assert "目标" in text
    assert "不自动下单" in text
    assert "T+1" in text


def test_state_roundtrip(tmp_path):
    path = tmp_path / "state.json"
    state = ModelState(
        equity=100_000.0,
        cash=20_000.0,
        as_of=AS_OF,
        holdings={"510300": ModelHolding("510300", 40_000, AS_OF, 2.0, 1.2)},
    )
    state.save(path)
    loaded = ModelState.load(path)
    assert loaded.equity == 100_000.0
    assert loaded.holdings["510300"].shares == 40_000
    assert loaded.holdings["510300"].entry_date == AS_OF
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["holdings"]["510300"]["entry_price"] == 2.0


def test_state_corrupt_raises(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        ModelState.load(path)


def test_commit_state_writes_targets_and_cash(tmp_path):
    path = tmp_path / "state.json"
    actions = _actions()
    report = EtfPlanReport(
        as_of=AS_OF,
        policy="etf_rotation_dynamic",
        equity=100_000.0,
        cash=50_000.0,
        gate="bull",
        regime="bull",
        gross=0.8,
        k_target=2,
        universe_size=700,
        actions=actions,
        state_path=str(path),
    )
    saved = commit_state(report, state_path=path)
    state = ModelState.load(saved)
    assert state.as_of == AS_OF
    assert set(state.holdings) == {"510300", "159915"}
    assert state.holdings["510300"].shares == 25_000
    assert state.cash >= 0
    assert state.equity == 100_000.0

