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
    build_hold_actions,
    cash_parking_summary,
    commit_state,
    render_report,
    resolve_daily_mode,
    write_daily_report,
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


class _Panel:
    def __init__(self, dates):
        self.dates = dates


class _WeeklyPolicy:
    """每周最后一个交易日调仓（测试里简化为周五）。"""

    def is_rebalance_day(self, panel, i):
        return panel.dates[i].weekday() == 4


def test_resolve_daily_mode_reports_next_rebalance():
    dates = [
        date(2026, 11, 24),
        date(2026, 11, 25),
        date(2026, 11, 26),
        date(2026, 11, 27),
        date(2026, 11, 30),
        date(2026, 12, 1),
        date(2026, 12, 4),
    ]
    is_reb, nxt = resolve_daily_mode(_WeeklyPolicy(), _Panel(dates), 1)
    assert is_reb is False
    assert nxt == date(2026, 11, 27)
    is_reb2, nxt2 = resolve_daily_mode(_WeeklyPolicy(), _Panel(dates), 3)
    assert is_reb2 is True
    assert nxt2 == date(2026, 12, 4)

    # 面板常截止到决策日：周三不能因为“没有下一天”被误判成调仓日
    truncated = dates[:2]
    is_reb3, nxt3 = resolve_daily_mode(
        _WeeklyPolicy(),
        _Panel(truncated),
        1,
        upcoming=[date(2026, 11, 26), date(2026, 11, 27)],
    )
    assert is_reb3 is False
    assert nxt3 == date(2026, 11, 27)


def test_build_hold_actions_never_trades():
    rows = build_hold_actions(
        as_of=AS_OF,
        holdings={"510300": 1000},
        prices={"510300": 4.0},
        prev_prices={"510300": 3.98},
        names={"510300": "沪深300ETF"},
        scores={"510300": 1.5},
        atrs={"510300": 0.05},
        equity=100_000.0,
    )
    assert len(rows) == 1
    action = rows[0]
    assert action.action == "hold"
    assert action.current_shares == action.target_shares == 1000
    assert action.delta_shares == 0
    assert action.stop_price < 4.0
    assert "保护止损" in action.stop_basis
    assert abs(action.weight - 0.04) < 1e-9


def test_hold_stop_respects_limit_down():
    # ATR 给得很大时，止损也不能低于当日跌停价（否则条件单永远不触发）
    rows = build_hold_actions(
        as_of=AS_OF,
        holdings={"510300": 1000},
        prices={"510300": 4.0},
        prev_prices={"510300": 4.0},
        names={"510300": "沪深300ETF"},
        scores={},
        atrs={"510300": 1.0},
        equity=100_000.0,
    )
    assert rows[0].stop_price >= 4.0 * 0.9


def test_daily_report_says_no_action_when_flat(tmp_path):
    report = EtfPlanReport(
        as_of=AS_OF,
        policy="etf_rotation_dynamic",
        equity=100_000.0,
        cash=100_000.0,
        gate="0.0",
        regime="bear",
        gross=0.0,
        k_target=0,
        universe_size=100,
        actions=[],
        daily=True,
        rebalance_day=False,
        next_rebalance=date(2026, 11, 27),
    )
    text = "\n".join(render_report(report))
    assert "今日无操作" in text
    assert "2026-11-27" in text
    payload = report.to_dict()
    assert payload["daily"] is True
    assert payload["rebalance_day"] is False
    assert payload["headline"] == "今日无操作"
    path = write_daily_report(report, out_dir=tmp_path)
    assert path.exists()
    content = path.read_text(encoding="utf-8")
    assert "今日无操作" in content
    assert "不自动下单" in content


def test_daily_report_non_rebalance_keeps_holdings():
    report = EtfPlanReport(
        as_of=AS_OF,
        policy="etf_rotation_dynamic",
        equity=100_000.0,
        cash=0.0,
        gate="0.0",
        regime="bear",
        gross=0.04,
        k_target=1,
        universe_size=100,
        actions=build_hold_actions(
            as_of=AS_OF,
            holdings={"510300": 1000},
            prices={"510300": 4.0},
            prev_prices={"510300": 4.0},
            names={"510300": "沪深300ETF"},
            scores={},
            atrs={"510300": 0.05},
            equity=100_000.0,
        ),
        daily=True,
        rebalance_day=False,
        next_rebalance=date(2026, 11, 27),
    )
    text = "\n".join(render_report(report))
    assert "今日无操作" in text
    assert "非调仓日" in text
    assert "510300" in text
    assert "保护止损" in text


def test_defensive_leg_parks_cash_when_lot_too_large():
    actions = build_actions(
        as_of=AS_OF,
        targets=[_Target("511010", 0.8)],
        holdings={},
        prices={"511010": 141.416},
        prev_prices={"511010": 141.0},
        names={"511010": "国债ETF国泰"},
        scores={"511010": 0.0},
        atrs={"511010": 0.05},
        adv20={"511010": 5e7},
        equity=10_000.0,
        cash=10_000.0,
    )
    row = actions[0]
    assert row.action == "hold"
    assert "不足 1 手" in row.blocked
    assert "余额宝" in row.blocked
    assert row.fallback is None
    parking = cash_parking_summary(10_000.0, actions, 0.015)
    assert parking is not None
    assert parking["amount"] == pytest.approx(10_000.0)
    assert parking["blocked_defensive"] == ["511010"]

    assert parking["daily_income"] == pytest.approx(round(10_000.0 * 0.015 / 365.0, 2))
    report = EtfPlanReport(
        as_of=AS_OF,
        policy="etf_rotation_dynamic",
        equity=10_000.0,
        cash=10_000.0,
        gate="0.0",
        regime="bear",
        gross=0.8,
        k_target=1,
        universe_size=100,
        actions=actions,
        cash_parking=parking,
    )
    text = "\n".join(render_report(report))
    assert "闲置现金" in text
    assert "余额宝" in text
    assert report.headline.startswith("今日无操作")


def test_real_risk_blocks_buy_that_depends_on_same_group_sell(settings):
    from app.analysis.etf_plan import _finish_execution

    actions = _actions(targets=[_Target("159915", .3)], holdings={"510300": 20000}, cash=60000)
    report = EtfPlanReport(AS_OF, "etf", 100000, 60000, "1", "bull", .3, 1, 2, actions, scope="real")
    settings.etf_plan.risk.max_index_weight = .5
    rules = {code: [(AS_OF, None, .1, False, "same-index", "test", "equity")]
             for code in ("510300", "159915")}
    result = _finish_execution(report, settings, rules)
    risk = result["risk"]
    assert "159915" in risk["blocked"]
    assert [row["side"] for row in result["rows"] if row["side"]] == ["sell"]
    assert risk["scenarios"]["buys_only"]["cash"] < 60000
    assert risk["scenarios"]["gap_no_sales"]["loss"] == 4000
    assert risk["accepted_scenarios"]["buys_only"]["cash"] == 60000

def test_otc_fallback_kept_for_gold_when_lot_too_large():
    actions = build_actions(
        as_of=AS_OF,
        targets=[_Target("518880", 0.2)],
        holdings={},
        prices={"518880": 7.169},
        prev_prices={"518880": 7.17},
        names={"518880": "黄金ETF"},
        scores={"518880": 0.0},
        atrs={"518880": 0.08},
        adv20={"518880": 2e8},
        equity=3_000.0,
        cash=3_000.0,
    )
    row = actions[0]
    assert row.action == "hold"
    assert row.fallback is not None
    assert row.fallback["code"] == "000216"
    assert row.fallback["amount"] == pytest.approx(600.0)
    report = EtfPlanReport(
        as_of=AS_OF,
        policy="etf_rotation_dynamic",
        equity=3_000.0,
        cash=3_000.0,
        gate="0.0",
        regime="bear",
        gross=0.2,
        k_target=1,
        universe_size=100,
        actions=actions,
    )
    assert "场外替代 1 笔" in report.headline
    assert "600" in report.headline
    text = "\n".join(render_report(report))
    assert "场外替代" in text
    assert "000216" in text
    assert "10 元起" in text


def test_defensive_mode_defaults_to_cash():
    """2026-11-27 起：防御腿默认现金（余额宝），不再买 511010。

    2 万账户买 1 手国债 ETF 就占 70%，配不平 80% 目标；现金腿 1 元起、
    没有整手约束，也不需要估值与止损。
    """
    from app.analysis.etf_plan import DEFAULT_PARAMS

    assert DEFAULT_PARAMS["defensive_mode"] == "cash"


def test_cash_parking_note_for_defensive_cash():
    cp = cash_parking_summary(20_000.0, [], 0.015, defensive_cash=True)
    assert cp is not None
    assert cp["amount"] == pytest.approx(20_000.0)
    assert "防御腿" in cp["note"]
    assert "保留现金" in cp["note"]
    assert "实际收益以到账流水为准" in cp["note"]


def test_intraday_quote_marks_stale_iopv_and_restricted_creation(tmp_path):
    import json
    from datetime import datetime, timedelta

    from app.analysis.etf_quotes import review_quote

    now = datetime.fromisoformat("2026-11-27T10:30:00+08:00")
    path = tmp_path / "quotes.json"
    assert review_quote(path, "510300", now, 120)["state"] == "manual"
    quote = {"source": "test broker", "quoted_at": now.isoformat(), "bid": 4.0,
             "ask": 4.02, "iopv": 4.0, "iopv_at": now.isoformat(),
             "halted": False, "creation_allowed": True, "redemption_allowed": True}
    path.write_text(json.dumps({"510300": quote}), encoding="utf-8")
    result = review_quote(path, "510300", now, 120)
    assert result["state"] == "fresh"
    assert result["premium"] == pytest.approx(.0025)

    quote["iopv_at"] = (now - timedelta(minutes=3)).isoformat()
    quote["creation_allowed"] = False
    path.write_text(json.dumps({"510300": quote}), encoding="utf-8")
    result = review_quote(path, "510300", now, 120)
    assert result["state"] == "blocked"
    assert result["issues"] == ["行情快照显示基金申赎受限", "IOPV 估值已过期或时间异常"]


def test_render_report_shows_defensive_cash_leg():
    report = EtfPlanReport(
        as_of=AS_OF,
        policy="etf_rotation_dynamic",
        equity=20_000.0,
        cash=1_683.92,
        gate="0.0",
        regime="bear",
        gross=0.2,
        k_target=1,
        universe_size=100,
        actions=[],
        defensive_cash_weight=0.8,
        cash_parking=cash_parking_summary(
            20_000.0, [], 0.015, defensive_cash=True
        ),
    )
    text = "\n".join(render_report(report))
    assert "防御腿 80%" in text
    assert "余额宝" in text
    assert "情景日收益" in text
    assert "实际收益以到账流水为准" in text


def test_real_buy_does_not_spend_expected_sell_proceeds(settings):
    from app.analysis.etf_plan import execution_preview

    args = dict(
        targets=[_Target("510300", 0.5, 1.2)], holdings={"512480": 500},
        prices={"510300": 2.0, "512480": 1.5}, adv20={"510300": 5e8, "512480": 5e8},
        equity=1000, cash=180, costs=settings.trading.to_cost_settings(),
        sellable_shares={"512480": 500},
    )
    assert {row.code: row.action for row in _actions(**args)}["510300"] == "buy"
    actual = _actions(**args, use_projected_sale_cash=False)
    assert {row.code: row.action for row in actual} == {"512480": "exit", "510300": "hold"}
    assert actual[1].blocked
    report = EtfPlanReport(as_of=AS_OF, policy="etf_rotation", equity=1000, cash=180,
                           gate="1", regime="normal", gross=.5, k_target=1, universe_size=1,
                           actions=actual, scope="real")
    summary = execution_preview(report, settings)
    assert summary["cash_after_buys"] == 180
    assert summary["sale_proceeds"] > 0
    assert summary["rows"][0]["trigger"] == actual[0].entry_limit
    assert summary["rows"][0]["trigger_operator"] == ">="
    assert summary["rows"][1]["side"] is None


def test_real_order_valid_for_next_session_and_rejects_stale_close(settings):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.analysis.etf_plan import next_order_session
    from app.data.calendar import TradingCalendar

    friday = date(2026, 11, 27)
    monday = date(2026, 11, 30)
    tuesday = date(2026, 12, 1)
    calendar = TradingCalendar([AS_OF, friday, monday, tuesday], source="test")
    shanghai = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 11, 28, 14, 0, tzinfo=shanghai)
    assert next_order_session(settings, calendar, friday, [monday], real=True, now=now) == monday
    with pytest.raises(ValueError, match="需要最新"):
        next_order_session(settings, calendar, AS_OF, [friday], real=True, now=now)
    at_close = datetime(2026, 11, 30, 15, 5, tzinfo=shanghai)
    with pytest.raises(ValueError, match="已结束"):
        next_order_session(settings, calendar, friday, [monday], real=True, now=at_close)
