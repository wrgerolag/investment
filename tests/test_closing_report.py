from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd

from app.analysis import closing_report
from app.analysis.closing_orders import financial_check, protect_position, stock_entries
from app.analysis.closing_review import _stock_live_risk, order_changes
from app.analysis.etf_quotes import ticket_quote_issues
from app.bt.closing_stock import _replay_portfolio, _replay_symbol, opening_fill
from app.data.calendar import TradingCalendar
from app.ledger.investment import effective_start

DAY = date(2026, 11, 27)
NOW = datetime.fromisoformat("2026-11-27T18:30:00+08:00")


def test_reports_are_delivered_before_inputs_and_revised(settings, tmp_path, monkeypatch):
    settings.closing_report.directory = tmp_path
    settings.closing_report.catchup_days = 2

    def unavailable(settings, day, now, payload):
        assert closing_report.load_report(settings, day)["status"] == "market"
        raise TimeoutError

    monkeypatch.setattr(closing_report, "_make_report", unavailable)
    first = closing_report.tick(settings, NOW)
    assert first["status"] == "failed"
    assert closing_report.load_report(settings, DAY - timedelta(days=1))["status"] == "missed"
    monkeypatch.setattr(closing_report, "_make_report", lambda s, d, n, p: p.update(status="account"))
    second = closing_report.tick(settings, NOW + timedelta(minutes=15))
    assert second["status"] == "account"
    assert first["revision"] != second["revision"]
    assert (tmp_path / str(DAY) / f"{first['revision']}.json").is_file()
    assert closing_report.deliver(settings, DAY, NOW + timedelta(minutes=30)) == second


def test_execution_context_preserves_previous_unreconciled_report(settings, tmp_path):
    settings.closing_report.directory = tmp_path
    session = date(2026, 11, 30)
    waiting = closing_report._publish(settings, {"day": str(DAY), "next_session": str(session),
        "execution_day": None, "account": "investment-etf", "messages": ["等待日终对账"],
        "status": "account", "tickets": []}, NOW)
    assert closing_report.reports_for_day(settings, session) == (None, None)
    assert closing_report.reports_for_day(settings, session, include_blocked=True) == (None, waiting)


def test_stock_history_and_long_value_need_their_own_dates(tmp_path):
    from app.analysis.closing_orders import fundamentals, stock_history

    dates = pd.bdate_range(end=DAY, periods=70)
    raw = pd.DataFrame({"trade_date": dates, "close": 10., "low": 9., "high": 11.,
                        "volume": 1_000_000, "amount": 10_000_000})
    calendar = list(dates.date)
    single = stock_history(raw.tail(1), raw.tail(1))
    assert not single.ready("medium", DAY, calendar)
    complete = stock_history(raw, raw)
    assert complete.ready("medium", DAY, calendar) and not complete.ready("long", DAY, calendar)
    gap = raw.drop(index=raw.index[-2])
    assert not stock_history(gap, gap).ready("medium", DAY, calendar)
    path = tmp_path / "stock.csv"
    path.write_text("code,published_date,pe_ttm,profit_yoy,source,valuation_date,valuation_source\n"
                    "600000,2026-10-01,14,0.1,财报,2026-11-20,历史估值\n"
                    "600000,2026-10-01,55,0.1,财报,2026-11-30,后续估值\n", encoding="utf-8")
    records = fundamentals(path)
    assert financial_check(records, "600000", DAY)["pe_ttm"] == 14
    assert financial_check(records, "600000", date(2026, 10, 10)) is None


def test_etf_current_index_exposure_and_forward_order_contract(settings, tmp_path):
    from app.analysis.etf_risk import live_purchase_issues
    from app.bt.rules import load_etf_rules
    from app.ledger import broker_review, forward_review

    path = tmp_path / "rules.csv"
    path.write_text("code,start,end,limit_pct,t0,group,source\n"
                    "510300,2024-01-01,,0.1,0,MATCH,fixture\n510330,2024-01-01,,0.1,0,MATCH,fixture\n")
    rules = load_etf_rules(path)
    limits = settings.etf_plan.risk.model_copy(update={"max_index_weight": .3})
    candidate = {"key": "new", "code": "510300", "shares": 100, "limit": 4, "estimated_cost": 405}
    working = {"code": "510330", "state": "submitted", "side": "buy", "shares": 100, "filled": 0, "limit": 4}
    assert any("同指数" in issue for issue in live_purchase_issues(limits, rules, DAY, 2000, 1595, [], [working], {}, [candidate])["new"])
    ticket = {**candidate, "asset_type": "etf", "execution_ticket_id": "x", "side": "sell", "role": "protection_stop",
              "operator": "<=", "trigger": 4.1}
    actual = {**ticket, "state": "cancelled", "filled": 0, "trigger": 4.0}
    fills, differences = forward_review._scoped_fills({"tickets": [ticket]}, {}, [actual], [], broker_review.ACTIVE)
    assert fills == "review" and "参数不一致" in str(differences)
    stop = {**ticket, "oco_group": "pair"}
    profit = {**stop, "execution_ticket_id": "y", "role": "take_profit", "trigger": 4.2, "limit": 4.2, "operator": ">="}
    orders = [{**leg, "state": "cancelled", "filled": 0, "oco_group": "broker-pair"} for leg in (stop, profit)]
    grouped = {"tickets": [stop, profit], "strict_execution_contract": True}
    assert forward_review._scoped_fills(grouped, {}, orders, [], broker_review.ACTIVE) == ("verified", [])
    orders[1]["oco_group"] = None
    fills, differences = forward_review._scoped_fills(grouped, {}, orders, [], broker_review.ACTIVE)
    assert fills == "review" and "同一券商互斥组" in str(differences)
    one = forward_review.strategy_version(settings, "etf", {"tranches": 1, "reserve_cash": "10"}, budget=1500)
    assert one != forward_review.strategy_version(settings, "etf", {"tranches": 2, "reserve_cash": "10"}, budget=1500)


def test_overlapping_backup_revisions_do_not_depend_on_archive_order(tmp_path, settings):
    from app.ledger.csvio import LedgerEvent
    from scripts.account_backup import _executed_previous_tickets

    settings.closing_report.directory = tmp_path
    session = DAY + timedelta(days=3)
    refs = ["day-" + c * 32 for c in ("a", "b")]
    contracts = [{"code": "510300", "asset_type": "etf", "side": "sell", "role": "rebalance", "shares": 100,
                  "trigger": 4.0, "limit": 4.0, "operator": ">=", "execution_ticket_id": ref,
                  "reason": "测试", "operation": "new"} for ref in refs]
    payload = {"day": str(DAY), "execution_day": str(session), "asset_scope": "etf", "account": "investment-etf",
               "messages": [], "status": "actions"}
    older = closing_report._publish(settings, {**payload, "tickets": contracts}, NOW)
    newer = closing_report._publish(settings, {**payload, "tickets": contracts[:1]}, NOW + timedelta(minutes=1))
    events = [LedgerEvent(f"fill-{i}", session, "sell", code="510300", asset_type="etf", shares=100,
                          price=4, plan_id=ref) for i, ref in enumerate(refs)]
    latest = {**payload, "tickets": []}
    left = _executed_previous_tickets(latest, events, session, [older, newer])[1]
    right = _executed_previous_tickets(latest, events, session, [newer, older])[1]
    assert left == right == {refs[0]: newer["revision"], refs[1]: older["revision"]}


def test_protection_ratchet_and_manual_oco():
    position = {"code": "510300", "asset_type": "etf", "shares": 200, "sellable": 200,
                "cost": 4, "entry_date": "2026-11-20"}
    orders = protect_position(position, {"price": 4.07, "atr": .12}, DAY, 4,
                              {"stop_loss": 3.95, "take_profit": 4.35})
    stop, target = orders
    assert stop["trigger"] == 3.95
    assert stop["operator"] == "<=" and stop["limit"] < 3.95
    assert target["reference_only"] and target["trigger"] == 4.35
    broker = [{"order_id": "protect", "code": "510300", "asset_type": "etf", "state": "submitted",
               "side": "sell", "role": "protection_stop", "filled": 0, "shares": 200,
               "trigger": stop["trigger"], "limit": stop["limit"], "valid_on": str(DAY)}]
    assert order_changes({**target, "valid_on": str(DAY)}, broker)["cancel_ids"] == []
    assert order_changes({**stop, "valid_on": str(DAY)}, broker)["operation"] == "keep"
    assert order_changes({**stop, "trigger": 4.0, "valid_on": str(DAY)}, broker)["cancel_ids"] == ["protect"]
    buy = {**stop, "side": "buy", "role": "entry", "valid_on": str(DAY)}
    assert order_changes(buy, broker)["operation"] == "review_protection"
    assert order_changes(buy, broker)["cancel_ids"] == []
    assert order_changes({**stop, "role": "rebalance", "valid_on": str(DAY)}, broker)["cancel_ids"] == []
    updated = protect_position(position, {"price": 4.20, "atr": .11}, DAY, 5,
                               {"stop_loss": 3.82, "take_profit": 4.60})[1]
    assert updated["trigger"] == 4.44
    assert "更新止盈" in updated["reason"]


def test_expired_ticket_never_suggests_cancelling_current_orders():
    from app.analysis.closing_review import order_changes

    ticket = {"asset_type": "stock", "code": "600000", "role": "cancel_only", "side": "sell",
              "shares": 0, "trigger": None, "limit": None, "valid_on": str(DAY)}
    old_day = str(DAY - timedelta(days=1))
    order = {"code": "600000", "asset_type": "stock", "side": "sell", "state": "submitted", "role": "protection_stop",
             "shares": 100, "filled": 0, "valid_on": old_day, "order_id": "expired"}
    current = {**order, "order_id": "current", "valid_on": str(DAY)}
    unknown = {**order, "order_id": "unknown", "valid_on": None}
    assert order_changes(ticket, [order, current, unknown])["cancel_ids"] == ["expired"]
    assert order_changes(ticket, [current, unknown])["operation"] == "reference"


def test_stock_conservative_opening_and_financial_cutoff(settings):
    ticket = {"code": "600000", "operator": ">=", "trigger": 10.0, "limit": 10.02, "shares": 100, "side": "buy"}
    costs = settings.trading.to_cost_settings()
    bar = SimpleNamespace(open=10.03, high=10.05, low=10.0, volume=100000)
    assert opening_fill(ticket, bar, 10, DAY, costs) == (None, "跳空越过限价")
    bar.open = 9.99
    assert opening_fill(ticket, bar, 10, DAY, costs) == (None, "日内顺序未知")
    bar.open = 10
    result, outcome = opening_fill(ticket, bar, 10, DAY, costs)
    assert outcome == "成交" and 10 <= result[0] <= 10.02
    ledger = {"600000": {DAY: (15.0, .1, "公开财报")}}
    assert financial_check(ledger, "600000", DAY) is None
    assert financial_check(ledger, "600000", DAY + timedelta(days=1))["qualified"]


def test_three_stock_profiles_replay_against_the_same_increasing_fixture(settings):
    index = pd.bdate_range("2024-01-02", periods=212)
    prices = [10 + i / 100 for i in range(len(index))]
    frames = pd.DataFrame({"trade_date": index, "close": prices, "open": prices,
                           "high": [p + .03 for p in prices], "low": [p - .03 for p in prices],
                           "volume": [2_000_000] * len(index), "amount": [80_000_000] * len(index)})
    days = [d.date() for d in index[-30:]]
    financials = {"600000": {(days[0] - timedelta(days=60), days[0] - timedelta(days=1)):
                              (15, .12, "构造财报", "构造历史估值")}}
    for horizon in ("short", "medium", "long"):
        result = _replay_symbol("600000", horizon, frames, frames, days, {}, financials, 20_000,
                                settings, date(2000, 1, 1))
        assert result["observed_bars"] == 30
        assert result["attempts"].get("成交", 0) > 0, result
    settings.closing_report.stock_budgets = {"medium": .5, "short": .5}
    different = frames.copy()
    different.loc[:, "close"] -= .01
    market = {"600000": (frames, frames, date(2000, 1, 1), None),
              "600001": (different, different, date(2000, 1, 1), None)}
    result = _replay_portfolio(market, days, {}, financials, 20_000, settings, settings.closing_report.stock_budgets)
    assert result["horizons"]["medium"]["buys"] > 0 and result["horizons"]["short"]["buys"] > 0
    assert all(h["closing_cash"] >= 0 for h in result["horizons"].values())


def test_single_stock_replay_respects_known_gap_in_warmup(settings):
    from app.analysis.closing_orders import stock_history

    index = pd.bdate_range("2024-01-02", periods=110)
    closes = [10 + i * .01 for i in range(len(index))]
    raw = pd.DataFrame({"trade_date": index, "open": closes, "close": closes, "low": [p - .02 for p in closes],
                        "high": [p + .02 for p in closes], "volume": 2_000_000, "amount": 80_000_000})
    missing = raw.drop(index=len(index) - 22)
    calendar = list(index.date)
    days = calendar[-17:]
    result = _replay_symbol("600000", "medium", missing, missing, days, {}, {}, 20000, settings, date(1999, 1, 1),
                            history=stock_history(missing, missing), known_sessions=calendar)
    assert not result["attempts"].get("成交") and result["attempts"]["候选行情或复权不足"] > 0


def test_stock_candidate_skips_another_horizons_pick_and_allows_top_up(settings, monkeypatch):
    from app.analysis import closing_orders

    settings.closing_report.stock_budgets = {"medium": .5, "short": .5}
    settings.risk_budget.max_positions = 2
    feature = {"eligible": True, "price": 10, "atr": .1, "fast": 9.9, "slow": 9, "amount": 100_000_000}
    monkeypatch.setattr(closing_orders, "stock_features", lambda raw, _adj, _horizon: {**feature, "momentum": raw})
    universe = {"600000": ("浦发", .2, None), "600001": ("候选", .1, None)}
    rows = stock_entries(settings, DAY, DAY + timedelta(days=3), 100_000, 100_000, set(), universe, {},
                         live_horizons={"short", "medium"})
    assert [(r["horizon"], r["code"]) for r in rows if not r.get("blocked")] == [
        ("medium", "600000"), ("short", "600001")]
    rows = stock_entries(settings, DAY, DAY + timedelta(days=3), 100_000, 100_000, set(universe), universe, {},
                         live_horizons={"short"}, initial_targets={"600001": "short"})
    assert len(rows) == 1 and not rows[0].get("blocked") and rows[0]["code"] == "600001"
    rows = stock_entries(settings, DAY, DAY + timedelta(days=3), 100_000, 100_000, {"600001"}, universe, {},
                         live_horizons={"short"}, initial_targets={"600001": "short"},
                         exposures={"600001": 100_000 * settings.risk_budget.max_weight_per_position - 500})
    assert len(rows) == 1 and rows[0]["shares"] == 0 and "单只权重" in rows[0]["blocked"]


def test_etf_buy_rejects_excessive_premium_and_bad_limit(settings):
    ticket = {"asset_type": "etf", "code": "510300", "side": "buy", "role": "rebalance", "limit": 4.02}
    assert ticket_quote_issues({"state": "fresh", "ask": 4.0, "iopv": 4, "spread": .001}, ticket, settings) == []
    reasons = ticket_quote_issues({"state": "fresh", "ask": 4.05, "iopv": 3.95, "spread": .001}, ticket, settings)
    assert any("买入限价" in reason for reason in reasons) and any("溢价" in reason for reason in reasons)


def test_live_stock_risk_counts_all_proposed_and_on_book_buys():
    risk = {"held_loss": 250, "portfolio_cap": 600, "name_cap": 1900, "max_positions": 2,
            "holdings": {"600000": {"shares": 100, "price": 10}}}
    main = {"key": "topup", "code": "600000", "shares": 100, "limit": 10, "stress_risk": 105}
    second = {**main, "key": "new", "code": "600002", "shares": 300, "stress_risk": 305}
    filled = {"asset_type": "stock", "code": "600001", "side": "buy", "filled": 100, "mean_price": 10}
    issues = _stock_live_risk(risk, [], [filled], [], [main, second], DAY)
    assert all("组合压力损失" in str(failures) and "持仓数量" in str(failures) for failures in issues.values())
    assert "单只股票权重" in str(issues["topup"])


def test_weekend_book_start_uses_first_available_decision_day():
    friday, monday, tuesday = DAY, DAY + timedelta(days=3), DAY + timedelta(days=4)
    saturday = DAY + timedelta(days=1)
    calendar = TradingCalendar([friday, monday, tuesday], closed_known=[saturday, DAY + timedelta(days=2)])
    assert effective_start(calendar, monday, ledger_start=friday) == monday
    assert effective_start(calendar, monday, ledger_start=saturday) == tuesday
