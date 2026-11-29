from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.analysis import real_account as account
from app.analysis.etf_plan import EtfPlanReport, check_etf_coverage, save_etf_plan
from app.analysis.portfolio import delete_trade, record_trade
from app.db import ensure_database, get_engine, run_migrations
from app.web.api_account import _plan_execution

HEADER = "event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id\n"
DAY = date(2024, 2, 19)
NEXT = date(2024, 2, 20)


@pytest.mark.integration
def test_independent_books_and_split_import(conn):
    from app.ledger import investment, service, store
    from app.ledger.csvio import parse_text

    etf = investment.setup(conn, "etf", DAY, Decimal(2000))
    stock = investment.setup(conn, "stock", DAY, Decimal(4000))
    stmt = (HEADER + f"ETF1,{DAY},buy,510300,etf,100,4,0,,\n"
            f"ST1,{DAY},buy,600000,stock,100,8,5,,\nC1,{DAY},deposit,,,,,,300,\n")
    allocations = {"C1": {"etf": Decimal(100), "stock": Decimal(200)}}
    preview = investment.split_import(conn, stmt, allocations, True)
    assert preview["etf"]["cash_after"] == 1700
    assert preview["stock"]["cash_after"] == 3395
    assert not store.load_events(conn, etf["account_alias"])
    assert investment.split_import(conn, stmt, allocations, False)["stock"]["inserted"] == 2
    assert investment.split_import(conn, stmt, allocations, False)["etf"]["duplicate"] == 2
    wrong = service.import_events(conn, etf["account_alias"], parse_text(HEADER + f"X,{DAY},buy,600000,stock,100,8,0,,\n"))
    assert not wrong["committed"]
    assert {e.asset_type for e in store.load_events(conn, stock["account_alias"])} == {"stock"}


@pytest.mark.integration
def test_scoped_books_reject_fractional_units_before_lock(conn):
    from app.ledger import investment, service, store
    from app.ledger.csvio import parse_text

    for asset, code in (("etf", "510300"), ("stock", "600000")):
        alias = investment.setup(conn, asset, DAY, Decimal(1000))["account_alias"]
        fractional = parse_text(HEADER + f"fraction,{DAY},buy,{code},{asset},3.5,4,0,,\n")
        result = service.import_events(conn, alias, fractional)
        assert not result["committed"] and "整数" in str(result["issues"])
        assert not store.load_events(conn, alias)
        with pytest.raises(service.LedgerServiceError, match="整数"):
            service.reconcile_day(conn, alias, DAY, broker_cash=1000, broker_positions={(code, asset): 3.5})
        with pytest.raises(service.LedgerServiceError, match="整数"):
            service.reconcile_day(conn, alias, DAY, broker_cash=1000, broker_positions={(code, asset): 100},
                                  sellable={(code, asset): 99.5})
        assert not store.load_day_locks(conn, alias)


@pytest.mark.integration
def test_scoped_book_can_correct_legacy_fractional_holdings(conn):
    from app.ledger import investment, service, store
    from app.ledger.csvio import LedgerEvent, parse_text

    alias = investment.setup(conn, "stock", DAY, Decimal(1000))["account_alias"]
    store.insert_events(conn, alias, [LedgerEvent(f"old-{i}", DAY, "buy", "600000", "stock", qty, 2)
                                      for i, qty in enumerate((.01, 8.04))])
    correction = parse_text(HEADER + f"corrected,{NEXT},adjust,600000,stock,1.95,,,,\n")
    assert service.import_events(conn, alias, correction)["committed"]
    assert service.reconcile_day(conn, alias, NEXT, broker_cash=983.90,
                                 broker_positions={("600000", "stock"): 10})["passed"]


def test_csv_reports_non_ascii_security_codes():
    from app.ledger.csvio import parse_text

    parsed = parse_text(HEADER + f"fullwidth,{DAY},buy,６０００００,stock,100,4,5,,\n")
    assert not parsed.events and parsed.issues


@pytest.mark.integration
def test_split_cash_requires_explicit_reallocation_and_audits_legacy_repair(conn):
    from app.ledger import investment, service, store
    from app.ledger.csvio import LedgerEvent

    etf = investment.setup(conn, "etf", DAY, Decimal(1000))["account_alias"]
    stock = investment.setup(conn, "stock", DAY, Decimal(1000))["account_alias"]
    statement = HEADER + f"C1,{DAY},deposit,,,,,,300,\n"
    initial = {"C1": {"etf": Decimal(300)}}
    revised = {"C1": {"stock": Decimal(300)}}
    investment.split_import(conn, statement, initial, False)
    with pytest.raises(ValueError, match="已分账"):
        investment.split_import(conn, statement, revised, False)
    preview = investment.split_import(conn, statement, revised, True, reason="归属更正")
    assert preview["etf"]["cash_after"] == 1000 and preview["stock"]["cash_after"] == 1300
    assert store.load_events(conn, etf)[0].amount == 300 and not store.load_events(conn, stock)
    investment.split_import(conn, statement, revised, False, reason="归属更正")
    assert not store.load_events(conn, etf) and store.load_events(conn, stock)[0].amount == 300
    assert conn.execute(text("SELECT count(*) FROM investment_cash_allocation WHERE event_id='C1'")).scalar() == 2
    retry = investment.split_import(conn, statement, revised, False, reason="归属更正")
    assert retry["stock"]["duplicate"] == 1
    assert conn.execute(text("SELECT count(*) FROM investment_cash_allocation WHERE event_id='C1'")).scalar() == 2
    for asset, alias in (("etf", etf), ("stock", stock)):
        store.insert_events(conn, alias, [LedgerEvent("LEGACY", DAY, "deposit", asset_type=asset, amount=300)])
    legacy = statement.replace("C1", "LEGACY")
    with pytest.raises(ValueError, match="已分账"):
        investment.split_import(conn, legacy, {"LEGACY": initial["C1"]}, True)
    investment.split_import(conn, legacy, {"LEGACY": initial["C1"]}, False, reason="核对原单后修正重复入账")
    assert [e.event_id for e in store.load_events(conn, stock)] == ["C1"]
    assert service.reconcile_day(conn, stock, DAY, broker_cash=1300, broker_positions={})["passed"]
    with pytest.raises(ValueError, match="已对账"):
        investment.split_import(conn, legacy, {"LEGACY": revised["C1"]}, False, reason="归属调整")
    assert [e.event_id for e in store.load_events(conn, etf)] == ["LEGACY"]


@pytest.mark.integration
def test_broker_terminal_fill_survives_refresh_without_link(settings, conn, monkeypatch):
    from datetime import datetime, timedelta
    from app.analysis import closing_review
    from app.ledger import broker_review, investment

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2024, 2, 19, 12, tzinfo=tz)

    monkeypatch.setattr(investment, "datetime", Clock)
    book = investment.setup(conn, "etf", DAY, Decimal(2000))
    alias = book["account_alias"]
    plan = investment.create_campaign(conn, "etf", investment.CampaignSettings(requested_day=NEXT, budget=1000))
    row = {"key": "buy", "role": "entry", "code": "510300", "asset_type": "etf", "side": "buy",
           "shares": 100, "limit": 4.0, "trigger": 4.0, "valid_on": str(NEXT), "estimated_cost": 405}
    investment.limit_new_tickets(conn, plan, NEXT, DAY, [row], [], settings)
    clock = datetime.combine(NEXT, datetime.min.time(), broker_review.MARKET_ZONE) + timedelta(hours=10)
    order = {"order_id": "broker-one", "code": "510300", "side": "buy", "state": "filled",
             "shares": 100, "filled": 100, "mean_price": 4.0, "valid_on": str(NEXT)}

    def save(at, orders):
        broker_review.save_snapshot(conn, alias, broker_review.BrokerSnapshot(
            source="test", observed_at=at, available_cash=1000, sellable={}, orders=orders), now=clock)

    save(clock - timedelta(seconds=10), [order])
    save(clock, [])
    progress = investment.campaign_progress(conn, plan, NEXT, [], settings.trading, until=clock)
    assert progress["unresolved_fills"] == {"510300": ["broker-one"]}
    monkeypatch.setattr(closing_review, "datetime", type("LiveClock", (), {"now": staticmethod(lambda _: clock)}))
    monkeypatch.setattr(closing_review, "review_quote", lambda *args, **kwargs: {"state": "fresh"})
    report = {"day": str(DAY), "execution_day": str(NEXT), "account": alias, "tickets": [row],
              "campaign": {"id": plan["id"]}, "generated_at": datetime.combine(DAY, datetime.min.time()).isoformat()}
    live = closing_review.live_review(settings, conn, report)["buy"]
    assert not live["may_submit"] and any("同标的买入成交" in issue for issue in live["issues"])


@pytest.mark.integration
def test_broker_reused_undated_id_keeps_new_session_active(conn):
    from datetime import datetime, timedelta

    from app.ledger import broker_review, investment

    alias = investment.setup(conn, "etf", DAY, Decimal(2000))["account_alias"]
    prev = datetime.fromisoformat(f"{DAY}T15:00:00+08:00")
    session = datetime.fromisoformat(f"{NEXT}T10:00:00+08:00")
    order = {"order_id": "daily-serial", "code": "510300", "side": "sell", "shares": 100}

    def report(at, data):
        payload = broker_review.BrokerSnapshot(observed_at=at, available_cash=2000, sellable={}, source="fixture", orders=data)
        broker_review.save_snapshot(conn, alias, payload, now=session + timedelta(minutes=1))
        return broker_review.snapshot_for_day(conn, alias, at.date(), at)

    report(prev, [{**order, "state": "expired", "reason": "昨日到期"}])
    same_day = report(session, [{**order, "state": "submitted"}])
    working, missing = broker_review.working_orders(conn, alias, NEXT, same_day, session)
    assert not missing and [o["state"] for o in working] == ["submitted"]
    closed = report(session + timedelta(seconds=5), [{**order, "state": "cancelled", "reason": "今日撤单", "valid_on": str(NEXT)}])
    working, missing = broker_review.working_orders(conn, alias, NEXT, closed, closed["observed_at"])
    assert not missing and [o["state"] for o in working] == ["cancelled"]


@pytest.mark.integration
def test_fill_inherits_original_ticket_reference_and_session(conn):
    from datetime import datetime, timedelta

    from app.ledger import broker_review, closing_tickets, investment

    alias = investment.setup(conn, "etf", DAY, Decimal(2000))["account_alias"]
    later = NEXT + timedelta(days=1)
    start = datetime.fromisoformat(f"{NEXT}T13:00:00+08:00")
    end = datetime.fromisoformat(f"{later}T10:00:00+08:00")
    ticket = {"code": "510300", "asset_type": "etf", "shares": 100, "side": "sell", "role": "rebalance"}
    closing_tickets.archive(conn, alias, DAY, NEXT, [ticket])
    order = {"order_id": "term", "code": "510300", "side": "sell", "shares": 100,
             "submitted_at": start, "valid_on": str(NEXT)}
    first = {**order, "state": "submitted", "execution_ticket_id": ticket["execution_ticket_id"]}
    second = {**order, "state": "filled", "filled": 100, "mean_price": 4.0, "finished_at": end}
    for at, row in [(start + timedelta(seconds=1), first), (end, second)]:
        snapshot = broker_review.BrokerSnapshot(observed_at=at, source="fixture", available_cash=2000, sellable={}, orders=[row])
        broker_review.save_snapshot(conn, alias, snapshot, now=end)

    found = broker_review.observed_order_evidence(conn, alias, later, later, until=end, by_fill_date=True)
    [fill] = found.values()
    assert fill["execution_ticket_id"] == ticket["execution_ticket_id"] and fill["filled"] == 100


@pytest.mark.integration
def test_build_session_partial_fill_and_next_ticket(settings, conn, monkeypatch):
    from datetime import datetime, timedelta

    from app.ledger import investment, service
    from app.ledger.csvio import parse_text

    class FirstDay(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2024, 2, 19, 18, tzinfo=tz)

    monkeypatch.setattr(investment, "datetime", FirstDay)
    book = investment.setup(conn, "etf", DAY, Decimal(2500))
    plan = investment.create_campaign(conn, "etf", investment.CampaignSettings(requested_day=NEXT, budget=2000))
    sample = {"code": "510300", "asset_type": "etf", "side": "buy", "shares": 300,
              "trigger": 4.0, "limit": 4.01, "estimated_cost": 1203}
    with pytest.raises(ValueError, match="未到"):
        investment.limit_new_tickets(conn, plan, DAY, DAY, [dict(sample)], [], settings)
    first = dict(sample)
    investment.limit_new_tickets(conn, plan, NEXT, DAY, [first], [], settings)
    assert first["shares"] == 300 and first["campaign_ticket_id"].startswith("build-")
    again = dict(sample)
    investment.limit_new_tickets(conn, plan, NEXT, DAY, [again], [], settings)
    assert again["campaign_ticket_id"] == first["campaign_ticket_id"]
    csv = HEADER + f"A1,{NEXT},buy,510300,etf,100,4,1,,{first['campaign_ticket_id']}\n"
    assert service.import_events(conn, book["account_alias"], parse_text(csv))["inserted"] == 1
    broker_order = {"code": "510300", "asset_type": "etf", "side": "buy", "shares": 300, "filled": 100,
                    "state": "partial", "limit": 4.01, "order_id": "P1", "campaign_ticket_id": first["campaign_ticket_id"]}
    pending = dict(sample)
    progress = investment.limit_new_tickets(conn, plan, NEXT + timedelta(days=1), NEXT, [pending], [broker_order], settings)
    assert progress["spent"] == 401 and progress["reserved"] >= 802
    assert pending["blocked"] == "本账本已有该标的在途买单"
    next_ticket = dict(sample)
    investment.limit_new_tickets(conn, plan, NEXT + timedelta(days=1), NEXT, [next_ticket],
                                 [{**broker_order, "state": "cancelled"}], settings)
    assert next_ticket["shares"] == 200


@pytest.mark.integration
def test_campaign_merge_and_retirement_preserve_budget_and_audit(settings, conn, monkeypatch):
    from datetime import datetime, timedelta
    from app.ledger import broker_review, investment

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2024, 2, 19, 12, tzinfo=tz)

    monkeypatch.setattr(investment, "datetime", Clock)
    investment.setup(conn, "etf", DAY, Decimal(1000))
    plan = investment.create_campaign(conn, "etf", investment.CampaignSettings(
        requested_day=NEXT, budget=1000, tranches=2))
    row = {"code": "510300", "asset_type": "etf", "side": "buy", "shares": 100, "limit": 8, "trigger": 8}
    before = dict(row)
    progress = investment.limit_new_tickets(conn, plan, NEXT, DAY, [before], [], settings)
    assert progress["suggested_tranches"] == 1 and "首批额度不足" in before["blocked"]
    revised = investment.merge_tranches(conn, "etf", plan["id"], 2, 1, "预算仍可覆盖一手")
    assert revised["budget"] == 1000 and revised["parameters"]["tranches"] == 1
    assert revised["parameters"]["tranche_merges"][0]["from"] == 2
    after = dict(row)
    investment.limit_new_tickets(conn, plan, NEXT, DAY, [after], [], settings)
    assert after["campaign_ticket_id"] and 800 <= after["estimated_cost"] <= 1000
    with pytest.raises(ValueError, match="收盘后"):
        investment.retire_target(conn, "etf", plan["id"], "510300", "原目标失格")
    observed = datetime.combine(NEXT, datetime.min.time(), broker_review.MARKET_ZONE) + timedelta(hours=16)
    broker_review.save_snapshot(conn, plan["account_alias"], broker_review.BrokerSnapshot(
        source="test", observed_at=observed, available_cash=1000, sellable={}, orders=[]), now=observed)
    monkeypatch.setattr(Clock, "now", classmethod(lambda cls, tz=None: observed.astimezone(tz)))
    investment.retire_target(conn, "etf", plan["id"], "510300", "原目标失格")
    replacement = {**row, "code": "510500"}
    progress = investment.limit_new_tickets(conn, plan, NEXT + timedelta(days=1), NEXT, [replacement], [], settings,
                                            after_close_snapshot=True)
    assert replacement["campaign_ticket_id"] and progress["targets"] == {"510500": 100}
    assert progress["retired_targets"] == {"510300": "原目标失格"}


@pytest.mark.integration
def test_stock_campaign_cycle_cap_and_holding_origin(settings, conn, monkeypatch):
    from datetime import datetime, timedelta
    from app.analysis import closing_report
    from app.ledger import investment, service
    from app.ledger.csvio import parse_text

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2024, 2, 19, 12, tzinfo=tz)

    monkeypatch.setattr(investment, "datetime", Clock)
    alias = investment.setup(conn, "stock", DAY, Decimal(10000))["account_alias"]
    plan = investment.create_campaign(conn, "stock", investment.CampaignSettings(
        requested_day=NEXT, budget=10000, tranches=2, stock_weights={"short": .5, "medium": .5}))
    row = {"code": "600000", "asset_type": "stock", "side": "buy", "shares": 400,
           "limit": 12, "trigger": 12, "horizon": "short"}
    investment.limit_new_tickets(conn, plan, NEXT, DAY, [row], [], settings)
    csv = HEADER + f"S1,{NEXT},buy,600000,stock,200,12,5,,{row['campaign_ticket_id']}\n"
    assert service.import_events(conn, alias, parse_text(csv))["committed"]
    second = {"code": "600000", "asset_type": "stock", "side": "buy", "shares": 200,
              "limit": 14, "trigger": 14, "horizon": "short"}
    progress = investment.limit_new_tickets(conn, plan, NEXT + timedelta(days=1), NEXT, [second], [], settings)
    assert progress["horizons"]["short"]["remaining"] == 2595
    assert second["shares"] == 100 and second["estimated_cost"] < 2595
    conn.execute(text("""
        INSERT INTO daily_bars (code,asset_type,trade_date,adjust,close)
        VALUES ('600000','stock',:day,'none',12)
        ON CONFLICT (asset_type,code,trade_date,adjust) DO UPDATE SET close=12
    """), {"day": NEXT})
    assert service.reconcile_day(conn, alias, NEXT, broker_cash=7595, broker_available_cash=7595,
                                 broker_positions={("600000", "stock"): 200})["passed"]
    assert closing_report._account_state(conn, alias, NEXT)[2][0]["opening_horizon"] == "short"


@pytest.mark.integration
def test_scoped_daily_report_versions_after_reconciliation_and_market_change(settings, conn, tmp_path):
    from datetime import datetime, timedelta
    from app.analysis import closing_report, closing_review
    from app.ledger import investment, service

    alias = investment.setup(conn, "etf", DAY, Decimal(1000))["account_alias"]
    settings.closing_report.directory = tmp_path
    assert service.reconcile_day(conn, alias, DAY, broker_cash=1000, broker_available_cash=1000,
                                 broker_positions={})["passed"]
    payload = {"day": str(DAY), "execution_day": str(NEXT), "asset_scope": "etf", "account": alias,
               "status": "none", "messages": [], "tickets": []}
    payload["decision_versions"] = closing_review.decision_versions(settings, conn, alias, DAY, NEXT, "etf")
    first_time = datetime.fromisoformat("2024-02-19T18:30:00+08:00")
    old = closing_report._publish(settings, payload, first_time)
    assert closing_review.decision_issue(settings, conn, old) is None
    service.reopen_day(conn, alias, DAY, "验证重开")
    service.reconcile_day(conn, alias, DAY, broker_cash=1000, broker_available_cash=1000, broker_positions={})
    assert "对账已改变" in closing_review.decision_issue(settings, conn, old)
    payload["decision_versions"] = closing_review.decision_versions(settings, conn, alias, DAY, NEXT, "etf")
    new = closing_report._publish(settings, payload, first_time + timedelta(minutes=1))
    assert old["revision"] != new["revision"] and closing_review.decision_issue(settings, conn, new) is None
    conn.execute(text("INSERT INTO daily_bars (code,asset_type,trade_date,adjust,close) "
                      "VALUES ('510300','etf',:day,'none',4)"), {"day": DAY})
    assert "行情" in closing_review.decision_issue(settings, conn, new)


@pytest.mark.integration
def test_etf_live_exposure_rebases_after_booked_withdrawal(settings, conn, tmp_path, monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    from app.analysis import closing_review, etf_quotes
    from app.ledger import broker_review, closing_tickets, investment, service
    from app.ledger.csvio import parse_text

    alias = investment.setup(conn, "etf", DAY, Decimal(2000))["account_alias"]
    assert service.reconcile_day(conn, alias, DAY, broker_cash=2000, broker_available_cash=2000,
                                 broker_positions={})["passed"]
    settings.etf_plan.risk.max_symbol_weight = .30
    settings.etf_plan.quote_snapshots_path = tmp_path / "unused.json"
    now = datetime.fromisoformat(f"{NEXT}T10:00:00+08:00")
    monkeypatch.setattr(closing_review, "datetime", SimpleNamespace(now=lambda _: now))
    ticket = {"key": "buy", "code": "510300", "asset_type": "etf", "side": "buy", "role": "rebalance",
              "shares": 100, "trigger": 4.0, "limit": 4.0, "operator": ">=", "estimated_cost": 405,
              "valid_on": str(NEXT)}
    closing_tickets.archive(conn, alias, DAY, NEXT, [ticket])
    report = {"day": str(DAY), "execution_day": str(NEXT), "account": alias, "asset_scope": "etf", "tickets": [ticket],
              "decision_versions": closing_review.decision_versions(settings, conn, alias, DAY, NEXT, "etf")}
    etf_quotes.save_quotes(conn, alias, {"510300": etf_quotes.EtfQuote(source="fixture", quoted_at=now,
        bid=3.999, ask=4.0, iopv=4.0, iopv_at=now, halted=False, creation_allowed=True, redemption_allowed=True)})
    snapshot = broker_review.BrokerSnapshot(observed_at=now, source="fixture", available_cash=1200, sellable={}, orders=[])
    broker_review.save_snapshot(conn, alias, snapshot, now=now)
    assert closing_review.live_review(settings, conn, report)["buy"]["may_submit"]
    assert service.import_events(conn, alias, parse_text(HEADER + f"withdrawn,{NEXT},withdraw,,,,,,800,\n"))["committed"]
    after = closing_review.live_review(settings, conn, report)["buy"]
    assert not after["may_submit"] and "单只 ETF 权重" in str(after["issues"])


@pytest.mark.integration
def test_opening_holdings_and_scoped_sell_acceptance(settings, conn, tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    from app.analysis import closing_report, closing_review, etf_quotes
    from app.ledger import broker_review, closing_tickets, forward_review, investment, service, store
    from app.ledger.csvio import parse_text

    settings.closing_report.directory = tmp_path
    scoped = closing_report.scoped_settings(settings, "etf")
    opening = investment.OpeningHolding(code="510300", shares=200, total_cost="810", opened_on=date(2024, 1, 12))
    assert investment.setup(conn, "etf", DAY, Decimal(1000), [opening], True)["preview"]
    assert investment.book(conn, "etf") is None
    alias = investment.setup(conn, "etf", DAY, Decimal(1000), [opening])["account_alias"]
    assert investment.opening_holdings(conn, "etf", [opening], True)["duplicate"] == 1
    events = store.load_events(conn, alias)
    assert events[0].opening_date == opening.opened_on and events[0].cash_delta == 0
    settings.etf_plan.quote_snapshots_path = tmp_path / "missing.json"
    conn.execute(text("INSERT INTO daily_bars (code,asset_type,trade_date,adjust,close,volume) "
                      "VALUES ('510300','etf',:d,'none',4,20000),('510300','etf',:n,'none',4,20000)"),
                 {"d": DAY, "n": NEXT})
    held = {("510300", "etf"): 200}
    assert service.reconcile_day(conn, alias, DAY, broker_cash=1000, broker_available_cash=1000,
                                 broker_positions=held, sellable=held)["passed"]
    assert closing_report._account_state(conn, alias, DAY)[2][0]["entry_date"] == str(opening.opened_on)
    version = forward_review.start_window(conn, alias, NEXT, settings)["strategy_version"]
    issue = {"day": str(DAY), "execution_day": str(NEXT), "asset_scope": "etf", "account": alias,
             "status": "actions", "messages": [], "forward_version": version}
    issue["decision_versions"] = closing_review.decision_versions(settings, conn, alias, DAY, NEXT, "etf")
    sell = {"key": "sell", "code": "510300", "asset_type": "etf", "side": "sell", "role": "rebalance", "shares": 100,
            "limit": 3.99, "trigger": 4, "operator": ">=", "valid_on": str(NEXT), "operation": "new", "reason": "fixture"}
    skip = {**sell, "key": "stop", "role": "protection_stop", "limit": 3.8, "trigger": 3.81, "operator": "<="}
    issue["tickets"] = [sell, skip]
    closing_tickets.archive(conn, alias, DAY, NEXT, issue["tickets"])
    ref, skipped = [row["execution_ticket_id"] for row in issue["tickets"]]
    closing_tickets.archive(conn, alias, DAY, NEXT, [{k: v for k, v in sell.items() if k != "execution_ticket_id"}])
    assert conn.execute(text("SELECT count(*) FROM closing_execution_ticket WHERE account_alias=:a"), {"a": alias}).scalar() == 2
    issue = closing_report._publish(scoped, issue, datetime.fromisoformat("2024-02-19T18:30:00+08:00"))
    now = datetime.fromisoformat("2024-02-20T10:00:00+08:00")
    monkeypatch.setattr(closing_review, "datetime", type("Clock", (), {"now": staticmethod(lambda _: now)}))

    def save(at, orders, *, available=1000, sellable=200, **kwargs):
        broker_review.save_snapshot(conn, alias, broker_review.BrokerSnapshot(
            source="fixture", observed_at=at, available_cash=available, sellable={"510300": sellable}, orders=orders, **kwargs),
            now=max(now, at))

    def quote(at, bid, ask, iopv, iopv_at=None):
        etf_quotes.save_quotes(conn, alias, {"510300": etf_quotes.EtfQuote(
            source="fixture", quoted_at=at, bid=bid, ask=ask, iopv=iopv, iopv_at=iopv_at or at, halted=False,
            creation_allowed=True, redemption_allowed=True)})

    iopv_at = now - timedelta(seconds=75)
    quote(now - timedelta(seconds=15), 4, 4.002, 4, iopv_at=iopv_at)
    settings.closing_report.sell_oco_supported = True
    pair = [{**skip, "oco_group": "pair"}, {**sell, "key": "profit", "role": "take_profit",
                                          "limit": 4.18, "trigger": 4.19, "oco_group": "pair"}]
    for leg in pair:
        leg.pop("execution_ticket_id")
    closing_tickets.archive(conn, alias, DAY, NEXT, pair)
    paired = {**issue, "tickets": pair,
              "decision_versions": closing_review.decision_versions(settings, conn, alias, DAY, NEXT, "etf")}
    save(now - timedelta(seconds=14), [])
    checks = closing_review.live_review(settings, conn, paired)
    assert checks["stop"]["may_submit"] and not checks["profit"]["may_submit"]
    orphan = {"order_id": "orphan", "code": "510300", "side": "sell", "state": "submitted", "shares": 100,
              "valid_on": str(NEXT), "limit": 4.18, "trigger": 4.19, "role": "take_profit", "oco_group": "pair"}
    save(now - timedelta(seconds=13), [orphan], oco_supported=True)
    checks = closing_review.live_review(settings, conn, paired)
    assert not checks["stop"]["may_submit"] and not checks["profit"]["oco"]["may_submit_group"]
    save(now - timedelta(seconds=12), [{**orphan, "state": "cancelled", "reason": "已撤",
                                        "independent_reason": "独立手工委托演练"}], oco_supported=True)
    checks = closing_review.live_review(settings, conn, paired)
    assert all(check["oco"]["may_submit_group"] and not check["may_submit"] for check in checks.values())
    assert {check["valid_until"] for check in checks.values()} == {iopv_at + timedelta(seconds=settings.etf_plan.quote_max_age_seconds)}
    settings.closing_report.sell_oco_supported = False
    save(now - timedelta(seconds=10), [])
    check = closing_review.live_review(settings, conn, issue)["sell"]
    assert check["may_submit"] and check["valid_until"] > now and check["trace"]["remaining"] == 100
    working = {"order_id": "working", "execution_ticket_id": ref, "code": "510300", "side": "sell", "role": "rebalance",
               "state": "submitted", "shares": 100, "valid_on": str(NEXT), "trigger": 4, "limit": 3.99}
    save(now - timedelta(seconds=9), [working])
    save(now - timedelta(seconds=8), [], snapshot_kind="incremental")
    check = closing_review.live_review(settings, conn, issue)["sell"]
    assert not check["may_submit"] and check["trace"]["pending"] == 100 and not check["cancel_ids"]
    assert "最终状态" in str(check["issues"])
    save(now - timedelta(seconds=7), [{**working, "state": "cancelled", "reason": "已核对撤单"}])
    assert closing_review.live_review(settings, conn, issue)["sell"]["may_submit"]
    quote(now - timedelta(seconds=5), 4, 4.09, 4.10)
    check = closing_review.live_review(settings, conn, issue)["sell"]
    assert not check["may_submit"] and "价差" in str(check["issues"]) and "折价" in str(check["issues"])
    quote(now, 4, 4.002, 4)
    order = {"order_id": "f-1", "execution_ticket_id": ref, "code": "510300", "side": "sell",
             "state": "filled", "shares": 100, "filled": 100, "mean_price": 4, "valid_on": str(NEXT)}
    save(now - timedelta(seconds=2), [order])
    save(now, [])
    check = closing_review.live_review(settings, conn, issue)["sell"]
    assert not check["may_submit"] and "同标的卖出成交" in str(check["issues"])
    assert check["trace"]["broker_filled"] == 100 and check["trace"]["ledger_filled"] == 0

    result = service.import_events(conn, alias, parse_text(HEADER + f"fill,{NEXT},sell,510300,etf,100,4,5,,{ref}\n"))
    assert result["committed"]
    assert service.reconcile_day(conn, alias, NEXT, broker_cash=1395, broker_available_cash=1395,
                                 broker_positions={("510300", "etf"): 100})["passed"]
    close = now.replace(hour=18)
    closing_report._publish(scoped, {**issue, "day": str(NEXT), "execution_day": "2024-02-21",
                                     "tickets": [], "status": "none"}, close)
    save(close, [], available=1395, sellable=100, skipped_tickets={skipped: "未挂单"})
    row = forward_review.workflow(conn, alias, settings=settings)["days"][0]
    assert row["complete"] and row["fills"] == "verified", row
    save(close + timedelta(minutes=1), [], available=1395, sellable=100,
         skipped_tickets={ref: "与已成交记录矛盾", skipped: "未挂单"})
    row = forward_review.workflow(conn, alias, settings=settings)["days"][0]
    assert not row["complete"] and "同时有券商委托" in str(row["issues"])
    save(close + timedelta(minutes=2), [], available=1395, sellable=100, skipped_tickets={skipped: "未挂单"})
    service.reopen_day(conn, alias, NEXT, "迟到流水演练")
    assert service.reconcile_day(conn, alias, NEXT, broker_cash=1395, broker_available_cash=1395,
                                 broker_positions={("510300", "etf"): 100})["passed"]
    row = forward_review.workflow(conn, alias, settings=settings)["days"][0]
    assert not row["complete"] and row["historical_review_ready"] and row["archive"] == "reopened"
    forward_review.review_history(conn, alias, NEXT, NEXT, "确认重开后的成交及日终余额", settings)
    row = forward_review.workflow(conn, alias, settings=settings)["days"][0]
    assert row["complete"] and row["archive"] == "rechecked"
    unknown = {"order_id": "unlinked", "code": "510300", "side": "buy", "state": "submitted", "shares": 100}
    save(close + timedelta(minutes=3), [unknown], available=1395.01, sellable=200, skipped_tickets={skipped: "未挂单"})
    row = forward_review.workflow(conn, alias, settings=settings)["days"][0]
    assert not row["complete"] and all(reason in str(row["issues"]) for reason in ("可用资金", "可卖数量", "尚未终结"))


@pytest.mark.integration
def test_execution_api_marks_failed_decision_without_session(settings, conn, tmp_path, monkeypatch):
    import json
    from contextlib import nullcontext
    from datetime import datetime
    from types import SimpleNamespace

    from app.analysis import closing_report
    from app.web import api_closing

    settings.closing_report.directory = tmp_path
    scoped = closing_report.scoped_settings(settings, "stock")
    closing_report._publish(scoped, {"day": str(DAY), "execution_day": None, "account": None,
        "status": "failed", "messages": ["行情库读取失败"], "tickets": []},
        datetime.fromisoformat("2024-02-19T18:30:00+08:00"))
    monkeypatch.setattr(api_closing, "get_engine", lambda _: SimpleNamespace(connect=lambda: nullcontext(conn)))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)))
    data = json.loads(api_closing.get_closing_report(request, NEXT, "stock").body)["data"]
    assert data["execution"] is None and data["report"] is None
    assert data["execution_waiting"]["day"] == str(DAY)
    assert data["execution_waiting"]["messages"] == ["行情库读取失败"]


@pytest.mark.integration
def test_t_next_day_protection_survives_intraday_import(settings, conn, tmp_path, monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    import pandas as pd

    from app.analysis import closing_report, closing_review, etf_quotes
    from app.data.calendar import TradingCalendar
    from app.ledger import broker_review, investment, service
    from app.ledger.csvio import parse_text

    alias = investment.setup(conn, "stock", DAY, Decimal(4000))["account_alias"]
    settings.closing_report.directory = tmp_path
    settings.closing_report.stock_codes = ["600000"]
    scope = closing_report.scoped_settings(settings, "stock")
    conn.execute(text("INSERT INTO instruments (code,asset_type,name,tradable,list_date) "
                      "VALUES ('600000','stock','浦发银行',true,'1999-11-10') ON CONFLICT DO NOTHING"))
    conn.execute(text("INSERT INTO daily_bars(code,asset_type,trade_date,adjust,close,volume) "
                      "VALUES ('600000','stock',:d,'none',10,10000) ON CONFLICT DO NOTHING"), {"d": DAY})
    assert service.import_events(conn, alias, parse_text(HEADER + f"first,{DAY},buy,600000,stock,200,10,5,,\n"))["committed"]
    held = {("600000", "stock"): 200}
    assert service.reconcile_day(conn, alias, DAY, broker_cash=1995, broker_available_cash=1995,
                                 broker_positions=held, sellable={("600000", "stock"): 0})["passed"]
    frame = pd.DataFrame({"trade_date": pd.bdate_range(end=DAY, periods=90), "close": 10., "low": 9.98,
                          "high": 10.02, "volume": 6_000_000, "amount": 60_000_000})
    calendar = TradingCalendar([DAY, NEXT])
    bound = SimpleNamespace(connect=lambda: nullcontext(conn), begin=lambda: nullcontext(conn))
    monkeypatch.setattr(closing_report, "get_engine", lambda _: bound)
    monkeypatch.setattr(TradingCalendar, "from_database", lambda *a, **kw: calendar)
    latest = frame.tail(1)
    monkeypatch.setattr(closing_report, "_bars", lambda *a: (latest, latest, True))
    readiness = {}
    assert closing_report._stock_tickets(settings, bound, DAY, NEXT, 4000, 1995, [], ["600000"], [], {},
                                         readiness=readiness, known_sessions=[DAY]) == []
    assert readiness["missing_history"] == {"medium": ["600000"]}
    monkeypatch.setattr(closing_report, "_bars", lambda *a: (frame, frame, True))
    close = datetime.fromisoformat(f"{DAY}T18:30:00+08:00")
    report = closing_report.deliver(scope, DAY, close, asset="stock")
    base = next(t for t in report["tickets"] if t["role"] == "protection_stop")
    assert base["protection_ceiling"] == 200 and base["shares"] == 0 and report["protection_gaps"]
    now = datetime.fromisoformat(f"{NEXT}T10:00:00+08:00")
    clock = SimpleNamespace(now=lambda _: now)
    monkeypatch.setattr(closing_report, "datetime", clock)
    monkeypatch.setattr(closing_review, "datetime", clock)
    etf_quotes.save_quotes(conn, alias, {"600000": etf_quotes.EtfQuote(source="fixture", quoted_at=now,
                                                                      bid=10, ask=10.01, halted=False)})
    snapshot = broker_review.BrokerSnapshot(observed_at=now, source="fixture", available_cash=1995,
                                            sellable={"600000": 100}, orders=[])
    broker_review.save_snapshot(conn, alias, snapshot, now=now)
    closing_report.refresh_protection(settings, alias, snapshot)
    revised = closing_report.load_report(scope, DAY)
    stop = next(t for t in revised["tickets"] if t["role"] == "protection_stop")
    assert stop["shares"] == 100 and stop["execution_ticket_id"] and stop["sellable_observed_at"]
    assert closing_review.live_review(scope, conn, revised)[stop["key"]]["may_submit"]
    for qty in (200, 100, 0, 100):
        now += timedelta(seconds=5)
        snapshot = snapshot.model_copy(update={"observed_at": now, "sellable": {"600000": qty}})
        broker_review.save_snapshot(conn, alias, snapshot, now=now)
        closing_report.refresh_protection(settings, alias, snapshot)
        revised = closing_report.load_report(scope, DAY)
        stop = next(t for t in revised["tickets"] if t["role"] == "protection_stop")
        assert stop["shares"] == qty
    cid = stop["execution_ticket_id"]
    assert service.import_events(conn, alias, parse_text(HEADER + f"second,{NEXT},sell,600000,stock,100,10,5,,{cid}\n"))["committed"]
    now += timedelta(seconds=30)
    refreshed = closing_report.deliver(scope, DAY, now, recover=True, asset="stock")
    assert refreshed["revision"] == revised["revision"] and closing_report.reports_for_day(scope, NEXT)[1] == refreshed
    assert not closing_review.live_review(scope, conn, refreshed)[stop["key"]]["may_submit"]
    now += timedelta(minutes=4)
    assert closing_report.deliver(scope, DAY, now, recover=True, asset="stock")["revision"] == revised["revision"]
    assert closing_report.load_report(scope, DAY)["tickets"] == revised["tickets"]
    from scripts.account_backup import scoped_reports

    payload = {k: v for k, v in revised.items() if k not in {"revision", "generated_at"}}
    closing_report._publish(scope, {**payload, "tickets": [], "status": "none"}, now)
    report_files = scoped_reports(settings, conn.connection.driver_connection, tmp_path / "staging", [DAY])
    [receipt] = report_files.values()
    assert receipt["fills"][cid]["shares"] == 100
    assert receipt["previous_revisions"][cid] == revised["revision"]


@pytest.fixture
def conn(settings, db_enabled):
    if not db_enabled:
        pytest.skip("设置 RUN_DB_TESTS=1 以验证真实账本")
    ensure_database(settings.database)
    engine = get_engine(settings)
    run_migrations(engine, settings=settings)
    with engine.connect() as conn:
        transaction = conn.begin()
        assert account.lock_account(conn) is None, "请使用空白测试数据库"
        conn.execute(text("""DELETE FROM daily_bars
            WHERE code='510300' AND asset_type='etf' AND trade_date IN (:day,:next)"""),
            {"day": DAY, "next": NEXT})
        conn.execute(text("""INSERT INTO trade_calendar (trade_date,is_open) VALUES (:d,true),(:n,true)
            ON CONFLICT(trade_date) DO UPDATE SET is_open=true"""), {"d": DAY, "n": NEXT})
        yield conn
        transaction.rollback()


def test_actual_etf_coverage_requires_real_bars():
    with pytest.raises(ValueError, match="缺基准/持仓/目标行情"):
        check_etf_coverage(DAY, {"510300": float("nan")}, {"510300"}, {"510300"})
    with pytest.raises(ValueError, match="覆盖 1/2"):
        check_etf_coverage(DAY, {"510300": 4}, {"510300"}, {"510300", "510500"})
    assert check_etf_coverage(DAY, {"510300": 4}, {"510300"}, {"510300"})["ratio"] == 1


def test_broker_csv_rejects_malformed_or_duplicate_entries():
    valid = "B1,2024-02-19,buy,510300,etf,100,4,5,,\n"
    assert account.parse_csv(HEADER + valid)[0]["shares"] == 100
    with pytest.raises(ValueError, match="重复"):
        account.parse_csv(HEADER + valid + valid)
    with pytest.raises(ValueError, match="有限数值"):
        account.parse_csv(HEADER + valid.replace(",4,", ",NaN,"))


@pytest.mark.integration
def test_preview_idempotency_reconciliation_and_reversal(settings, conn):
    baseline = conn.execute(text("SELECT count(*) FROM portfolio")).scalar()
    assert baseline == 0
    account.cash_event(conn, day=DAY, kind="opening", amount="1000")
    rows = HEADER + "B1,2024-02-19,buy,510300,etf,100,4,5,,\nD1,2024-02-19,dividend,,,,,,3,\n"
    preview = account.import_csv(settings, conn, rows, preview=True)
    assert preview["cash_after"] == Decimal("598")
    assert account.account_status(conn)["positions"] == []
    assert account.import_csv(settings, conn, rows, preview=False)["inserted"] == 2
    assert account.import_csv(settings, conn, rows, preview=False)["duplicates"] == 2
    with pytest.raises(ValueError, match="内容不同"):
        account.import_csv(settings, conn, rows.replace(",4,5", ",4,6"), preview=False)
    first = conn.execute(text("SELECT trade_id FROM account_ledger WHERE external_id='B1'")).scalar_one()
    # 清仓后冲销卖出，原成本与原建仓日必须精确还原。
    sold = record_trade(settings, code="510300", side="sell", shares=100, price=4.1,
                        asset_type="etf", trade_date=DAY, fee=5, connection=conn)
    with pytest.raises(ValueError, match="后续成交"):
        delete_trade(settings, first, connection=conn)
    result = delete_trade(settings, sold["trade_id"], connection=conn, reversal_reason="券商撤销")
    assert not result["cost_estimated"]
    assert conn.execute(text("SELECT cost_price FROM portfolio")).scalar_one() == Decimal("4.05")
    assert account.account_status(conn)["cash"] == Decimal("598")
    before = account.reconcile(conn, DAY, "598", [{"code": "510300", "asset_type": "etf", "shares": "100"}])
    assert not before["reconciled"]
    assert before["missing_prices"]
    for day, close in [(DAY, 4), (NEXT, 5)]:
        conn.execute(text("""
            INSERT INTO daily_bars (code,asset_type,trade_date,adjust,close,volume)
            VALUES ('510300','etf',:day,'none',:price,1000)
            ON CONFLICT (code,asset_type,trade_date,adjust) DO UPDATE SET close=:price
        """), {"day": day, "price": close})
    assert not account.reconcile(conn, DAY, "0", [])["reconciled"]
    held = [{"code": "510300", "asset_type": "etf", "shares": "100", "sellable": "100"}]
    preview = account.reconcile(conn, DAY, "598", held, confirm=False)
    assert preview["preview"] and not preview["reconciled"]
    assert not account.account_status(conn)["last_day"]["reconciled"]
    assert account.reconcile(conn, DAY, "598", held)["reconciled"]
    with pytest.raises(ValueError, match="已完成日终对账"):
        delete_trade(settings, first, connection=conn)
    account.cash_event(conn, day=NEXT, kind="deposit", amount="200")
    assert account.reconcile(conn, NEXT, "798", held)["reconciled"]
    performance = account.performance(conn)
    assert performance["twr"] == pytest.approx(100 / 1198)
    assert performance["benchmark_return"] == pytest.approx(0.25)
    assert len(performance["points"]) == 2


@pytest.mark.integration
def test_plan_archival_and_actual_partial_fills(settings, conn, monkeypatch):
    monkeypatch.setattr(account, "today", lambda: NEXT)
    account.cash_event(conn, day=DAY, kind="opening", amount=2000)
    report = EtfPlanReport(as_of=DAY, policy="etf", equity=2000, cash=2000, gate="0", regime="cash",
                           gross=0, k_target=0, universe_size=1, actions=[], scope="real")
    assert save_etf_plan(settings, report, connection=conn) == 0
    assert save_etf_plan(settings, report, connection=conn) == 0
    assert conn.execute(text("SELECT count(*) FROM etf_plan_batch")).scalar_one() == 1
    plan_id = conn.execute(text("""
        INSERT INTO trade_plan (plan_date,kind,code,asset_type,action,shares,expires_on)
        VALUES (:day,'etf_real','510300','etf','buy',200,:next)
        RETURNING id
    """), {"day": DAY, "next": NEXT}).scalar_one()
    with pytest.raises(ValueError, match="有效期"):
        record_trade(settings, code="510300", side="buy", shares=100, price=4, asset_type="etf",
                     trade_date=DAY, plan_id=plan_id, connection=conn)
    record_trade(settings, code="510300", side="buy", shares=100, price=4, asset_type="etf",
                 trade_date=NEXT, plan_id=plan_id, connection=conn)
    assert _plan_execution(conn, plan_id)["state"] == "partial"
    assert _plan_execution(conn, plan_id)["remaining_shares"] == 100
    assert _plan_execution(conn, plan_id)["filled_shares"] == 100
    conn.execute(text("INSERT INTO plan_execution_event (plan_id,event,note) VALUES (:id,'skipped','关闭余量')"),
                 {"id": plan_id})
    assert _plan_execution(conn, plan_id)["state"] == "skipped"
    with pytest.raises(ValueError, match="已取消、跳过或拦截"):
        record_trade(settings, code="510300", side="buy", shares=100, price=4, asset_type="etf",
                     trade_date=NEXT, plan_id=plan_id, connection=conn)


@pytest.mark.integration
def test_named_cli_and_web_share_cash_snapshots_and_plan_fills(settings, conn, tmp_path, monkeypatch):
    from app.ledger import service, store
    from app.web import ledger_account

    monkeypatch.setattr(account, "today", lambda: NEXT)
    store.create_account(conn, alias="broker", start_date=DAY, initial_cash=2000)
    store.create_account(conn, alias="other", start_date=DAY, initial_cash=2000)
    assert ledger_account.summary(conn, "broker")["cash"] == 2000
    result = service.reconcile_day(conn, "broker", DAY, broker_cash=2000, broker_available_cash=1900,
                                   broker_positions={})
    assert result["passed"]
    state, sellable = ledger_account.plan_state(conn, "broker", DAY)
    assert state.cash == 1900 and not sellable
    plan_id = conn.execute(text("""
        INSERT INTO trade_plan (plan_date,kind,ledger_alias,code,asset_type,action,shares,expires_on)
        VALUES (:day,'etf_real','broker','510300','etf','buy',200,:next) RETURNING id
    """), {"day": DAY, "next": NEXT}).scalar_one()
    source = HEADER + f"B1,{NEXT},buy,510300,etf,100,4,5,,{plan_id}\n"
    statement = tmp_path / "statement.csv"
    statement.write_text(source)
    assert not service.import_csv(conn, "other", statement)["committed"]
    assert service.preview_import(conn, "broker", statement)["cash_after"] == 1595
    assert service.import_csv(conn, "broker", statement)["inserted"] == 1
    assert ledger_account.import_statement(conn, "broker", source, False)["duplicates"] == 1
    assert ledger_account.summary(conn, "broker")["positions"][0]["shares"] == 100
    assert _plan_execution(conn, plan_id)["state"] == "partial"
    snap = service.reconcile_day(conn, "broker", NEXT, broker_cash=1595, broker_available_cash=1590,
                                 broker_positions={("510300", "etf"): 100}, sellable={("510300", "etf"): 0})
    assert snap["passed"] and snap["missing_prices"] == ["510300"]
    with pytest.raises(ValueError, match="完整日终估值"):
        ledger_account.plan_state(conn, "broker", NEXT)
    with pytest.raises(service.LedgerServiceError, match="锁定"):
        service.reverse_event(conn, "broker", "B1")
    conn.execute(text("INSERT INTO trade_calendar(trade_date,is_open) VALUES (:d,true) "
                      "ON CONFLICT(trade_date) DO UPDATE SET is_open=true"), {"d": NEXT})
    conn.execute(text("""INSERT INTO daily_bars(code,asset_type,trade_date,adjust,close)
        VALUES ('510300','etf',:d,'none',4) ON CONFLICT (asset_type,code,trade_date,adjust)
        DO UPDATE SET close=4"""), {"d": NEXT})
    assert service.rebuild_snapshots(conn, "broker", NEXT, NEXT)[0]["total_equity"] == 1995
    state, sellable = ledger_account.plan_state(conn, "broker", NEXT)
    assert state.cash == 1590 and state.holdings["510300"].shares == 100 and sellable == {"510300": 0}
    assert ledger_account.summary(conn, "other")["positions"] == []


@pytest.mark.integration
def test_forward_review_and_broker_evidence(settings, conn):
    from datetime import datetime, timedelta

    from app.ledger import broker_review, forward_review, store

    store.create_account(conn, alias="forward", start_date=DAY, initial_cash=2000)
    version = forward_review.start_window(conn, "forward", DAY, settings)["strategy_version"]
    assert forward_review.start_window(conn, "forward", DAY, settings)["strategy_version"] == version
    with pytest.raises(ValueError, match="重叠"):
        forward_review.start_window(conn, "forward", NEXT, settings)
    plan_id = conn.execute(text("""
        INSERT INTO trade_plan(plan_date,kind,ledger_alias,code,asset_type,action,shares,expires_on)
        VALUES (:day,'etf_real','forward','510300','etf','buy',200,:next) RETURNING id
    """), {"day": DAY, "next": NEXT}).scalar_one()
    now = datetime.fromisoformat(f"{NEXT}T10:00:00+08:00")
    snapshot = broker_review.BrokerSnapshot(observed_at=now, source="fixture", available_cash=600, sellable={},
        orders=[{"plan_id": plan_id, "order_id": "mock-1", "code": "510300", "side": "buy",
                 "state": "submitted", "shares": 200}])
    assert broker_review.save_snapshot(conn, "forward", snapshot, now)["inserted"]
    assert not broker_review.save_snapshot(conn, "forward", snapshot, now)["inserted"]
    with pytest.raises(ValueError, match="内容不同"):
        broker_review.save_snapshot(conn, "forward", snapshot.model_copy(update={"available_cash": 800}), now)
    data = broker_review.snapshot_for_day(conn, "forward", NEXT, now)
    plan = {"id": plan_id, "action": "buy", "code": "510300", "execution_day": str(NEXT),
            "remaining_shares": 200, "entry_limit": 4, "filled_shares": 0}
    review = broker_review.review_ticket(plan, data, now + timedelta(seconds=121), 120, 2)
    assert review["state"] == "blocked"
    assert review["required_cash"] == 802
    assert len(review["issues"]) == 3
    no_sellable = broker_review.review_ticket({**plan, "action": "sell"}, data, now, 120, 0)
    assert "券商可卖份额不足或待提供" in no_sellable["issues"]
    forward_review.add_note(conn, "forward", DAY, NEXT, "open", "等待委托回报")
    forward_review.add_note(conn, "forward", DAY, NEXT, "open", "等待委托回报")
    result = forward_review.workflow(conn, "forward")
    assert result["window"]["strategy_version"] == version
    monitored = next(row for row in result["days"] if row["day"] == NEXT)
    assert [note["note"] for note in monitored["notes"]] == ["等待委托回报"]
    assert account.account_status(conn)["opened_on"] is None


@pytest.mark.integration
def test_named_ordering_and_review_after_close(conn, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.ledger import service, store
    from app.ledger.csvio import parse_text

    tz = ZoneInfo("Asia/Shanghai")
    store.create_account(conn, alias="review", start_date=DAY, initial_cash=1000)
    timed_csv = ("event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id,broker_time,broker_sequence\n"
                 f"last,{DAY},sell,518880,etf,100,4.1,0,,,10:10:00,2\n"
                 f"first,{DAY},buy,518880,etf,100,4,0,,,10:10:00,1\n")
    monkeypatch.setattr(service, "shanghai_now", lambda: datetime.combine(DAY, datetime.min.time(), tz).replace(hour=14))
    assert service.import_events(conn, "review", parse_text(timed_csv))["cash_after"] == pytest.approx(1010)
    assert service.reconcile_day(conn, "review", DAY, broker_cash=1010, broker_positions={}, confirm=False)["passed"]
    with pytest.raises(service.LedgerServiceError, match="收盘"):
        service.reconcile_day(conn, "review", DAY, broker_cash=1010, broker_positions={})
    assert not store.is_locked(conn, "review", DAY)
    monkeypatch.setattr(service, "shanghai_now", lambda: datetime.combine(DAY, datetime.min.time(), tz).replace(hour=16))
    assert service.reconcile_day(conn, "review", DAY, broker_cash=1010, broker_positions={})["passed"]
    service.reopen_day(conn, "review", DAY, "追加券商补发交割记录")
    assert not store.is_locked(conn, "review", DAY)
    assert conn.execute(text("SELECT count(*) FROM real_reconcile_history WHERE account_alias='review'")).scalar_one() == 1
