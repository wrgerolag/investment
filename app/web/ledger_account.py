"""将命名券商账本映射到工作台，所有成交和对账走 ledger 与 CLI 的共用事务。"""

from __future__ import annotations

from datetime import date, timedelta
from uuid import uuid4

from sqlalchemy import text

from app.analysis.real_account import today
from app.ledger import service, store
from app.ledger.csvio import LedgerEvent, ParseResult, parse_text
from app.ledger.engine import book_on, replay


def _require(conn, alias):
    account = store.get_account(conn, alias)
    if account is None:
        raise LookupError(f"券商账本 {alias} 不存在")
    return account


def summary(conn, alias):
    account = _require(conn, alias)
    start, end = account["start_date"], today()
    initial = float(account["initial_cash"])
    events = store.load_events(conn, alias)
    book = book_on(replay(events, initial), date.max, initial)
    ids = dict(conn.execute(text("SELECT event_id,id FROM real_event WHERE account_alias=:a"),
                            {"a": alias}).all())
    locks = store.load_day_locks(conn, alias)
    last = locks[-1] if locks else None
    last_good = max((row["trade_date"] for row in locks if row["status"] == "reconciled"), default=date.min)
    report = service.report(conn, alias, start, end)
    perf = report["performance"]
    snaps = store.load_snapshots(conn, alias, start, end, reconciled_only=True)
    from app.ledger.metrics import daily_returns, external_flows

    returns, _ = daily_returns(snaps, external_flows(events))
    ret = {d: r for d, r, _ in returns}
    prices = store.load_prices(conn, [("510300", "etf")], start, end)
    points, level, baseline = [], 1.0, None
    for snap in snaps:
        if snap["status"] != "complete":
            continue
        d = snap["trade_date"]
        px = prices.get((d, "510300", "etf"))
        if not points:
            baseline = px
        level *= 1 + ret.get(d, 0)
        points.append({"date": d, "nav": level, "benchmark": px / baseline if px and baseline else None})
    days = store.trading_days(conn, max(start, end - timedelta(days=28)), end - timedelta(days=1))
    bought = {}
    for event in events:
        if event.event_date == end and event.kind == "buy":
            key = (event.code, event.asset_type)
            bought[key] = bought.get(key, 0) + event.shares
    return {
        "opened_on": start, "cash": book.cash, "unreconciled": sum(e.event_date > last_good for e in events),
        "positions": [{"code": c, "asset_type": k, "shares": p.shares,
                       "estimated_sellable": max(0, p.shares - bought.get((c, k), 0))}
                      for (c, k), p in book.held().items()],
        "events": [{"id": ids[e.event_id], "event_date": e.event_date, "kind": e.kind,
                    "cash_delta": e.cash_delta, "external_id": e.event_id, "reversed": False,
                    "note": f"{e.code} · {e.shares:g} 份" if e.code else None, "plan_id": e.plan_id}
                   for e in reversed(events[-100:])],
        "last_day": {"trade_date": last["trade_date"], "reconciled": last["status"] == "reconciled",
                     "differences": {"broker_available_cash": last["broker_available_cash"]}} if last else None,
        "performance": {"twr": perf.twr, "xirr": perf.xirr, "benchmark_return": perf.benchmark, "points": points},
        "attribution": report["attribution"],
        "trial": {"start": days[0], "end": days[-1], "trading_days": len(days),
                  "reconciled_days": sum(r["status"] == "reconciled" and r["trade_date"] in days for r in locks)}
                 if days else None,
    }


def import_statement(conn, alias, source, preview):
    parsed = parse_text(source) if isinstance(source, str) else source
    result = service.import_events(conn, alias, parsed, preview=preview)
    if result["issues"]:
        raise ValueError("；".join(result["issues"][:10]))
    return {"preview": preview, "inserted": result["new"] if preview else result["inserted"],
            "duplicates": result["duplicate"], "cash_before": result["cash_before"],
            "cash_after": result["cash_after"], "positions_after": result["positions_after"]}


def cash_event(conn, alias, day, kind, amount, note):
    if day > today():
        raise ValueError("日期不可晚于今天")
    if kind == "opening":
        if not amount.is_finite() or amount < 0 or not alias.strip() or len(alias) > 32:
            raise ValueError("期初现金或账户别名无效")
        inserted = conn.execute(text("""INSERT INTO real_account(account_alias,start_date,initial_cash,note)
            VALUES (:a,:d,:c,:n) ON CONFLICT DO NOTHING RETURNING account_alias"""),
            {"a": alias, "d": day, "c": amount, "n": note}).scalar()
        if not inserted:
            raise ValueError("账户已启用")
        return inserted
    kind = "withdraw" if kind == "withdrawal" else kind
    if kind not in {"deposit", "withdraw", "interest", "dividend", "fee"} or not amount.is_finite() or amount <= 0:
        raise ValueError("现金事件类型或金额无效")
    event = LedgerEvent(event_id=uuid4().hex, event_date=day, kind=kind, amount=float(amount))
    result = service.import_events(conn, alias, ParseResult(events=[event]))
    if not result["committed"]:
        raise ValueError("；".join(result["issues"]))
    conn.execute(text("UPDATE real_event SET note=:n WHERE account_alias=:a AND event_id=:e"),
                 {"n": note, "a": alias, "e": event.event_id})
    return event.event_id


def reconcile(conn, alias, payload):
    positions, sellable = {}, {}
    for row in payload.positions:
        key = (row.code, row.asset_type)
        if key in positions or not row.code.isdigit() or len(row.code) != 6 or row.asset_type not in {"etf", "stock"}:
            raise ValueError("持仓含重复或无效标的")
        positions[key] = float(row.shares)
        if row.sellable is not None:
            sellable[key] = float(row.sellable)
    result = service.reconcile_day(conn, alias, payload.day, broker_cash=float(payload.broker_cash),
                                   broker_positions=positions, sellable=sellable, confirm=payload.confirm,
                                   broker_available_cash=float(payload.broker_available_cash)
                                   if payload.broker_available_cash is not None else None)
    return {"day": payload.day, "reconciled": result["passed"] and payload.confirm, "preview": not payload.confirm, "cash_difference": result["cash_diff"],
            "positions": [], "missing_prices": result["missing_prices"], "detail": result["detail"]}


def plan_state(conn, alias, day):
    from app.analysis.etf_plan import ModelHolding, ModelState

    _require(conn, alias)
    conn.execute(text("SELECT account_alias FROM real_account WHERE account_alias=:a FOR UPDATE"), {"a": alias})
    locks = store.load_day_locks(conn, alias)
    if not locks or locks[-1]["trade_date"] != day or locks[-1]["status"] != "reconciled":
        raise ValueError("请先完成同一决策日的券商账户对账")
    events = store.load_events(conn, alias)
    if any(e.event_date > day for e in events):
        raise ValueError("存在后续流水，请先完成最新决策日的对账")
    available = locks[-1]["broker_available_cash"]
    snap = store.load_snapshots(conn, alias, day, day)
    if available is None or not snap or snap[0]["status"] != "complete" or snap[0]["total_equity"] <= 0:
        raise ValueError("生成计划需要已核对的可用资金和完整日终估值")
    account = store.get_account(conn, alias)
    entry_dates = {}
    for event_day, book in replay(events, float(account["initial_cash"])):
        entry_dates = {key: entry_dates.get(key, event_day) for key in book.held()}
    holdings, sellable = {}, {}
    rows = conn.execute(text("""SELECT code,asset_type,shares,sellable_shares,cost_price
        FROM real_position_snapshot WHERE account_alias=:a AND trade_date=:d AND shares>0"""),
        {"a": alias, "d": day}).mappings()
    for row in rows:
        c = row["code"]
        if row["asset_type"] != "etf" or int(row["shares"]) != row["shares"] or not row["cost_price"]:
            raise ValueError("真实 ETF 计划需要整份场内 ETF 和有效持仓成本")
        holdings[c] = ModelHolding(code=c, shares=int(row["shares"]), entry_date=entry_dates[(c, "etf")],
                                   entry_price=float(row["cost_price"]), score=0)
        sellable[c] = int(row["sellable_shares"] or 0)
    return ModelState(equity=float(snap[0]["total_equity"]), cash=float(available), holdings=holdings), sellable
