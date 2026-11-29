"""真实账本编排层：把解析、回放、估值、对账、绩效串起来。

CLI 与测试都走这一层，保证「命令行做的」与「测试验的」是同一条路径。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time
from functools import wraps
from math import isfinite
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.ledger import engine as ledger_engine
from app.ledger import store
from app.ledger.csvio import LedgerEvent, ParseResult, parse_csv
from app.ledger.metrics import Attribution, Performance, attribute, performance

BENCHMARK_CODE = "510300"


class LedgerServiceError(RuntimeError):
    """编排层的可预期错误（账户不存在、文件不合格等）。"""


def _require_account(engine: Any, alias: str) -> dict[str, Any]:
    account = store.get_account(engine, alias)
    if account is None:
        raise LedgerServiceError(
            f"账户 {alias!r} 不存在，先执行 `afc ledger init --alias {alias} --start YYYY-MM-DD --cash N`"
        )
    return account


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------


def account_transaction(fn):
    @wraps(fn)
    def run(engine, alias, *args, **kwargs):
        with store.connection(engine, write=True) as conn:
            conn.execute(text("SELECT account_alias FROM real_account WHERE account_alias=:alias FOR UPDATE"),
                         {"alias": alias})
            return fn(conn, alias, *args, **kwargs)
    return run


def preview_import(engine: Any, alias: str, path: Path) -> dict[str, Any]:
    return import_events(engine, alias, parse_csv(path), source=str(path), preview=True)


def import_csv(engine: Any, alias: str, path: Path, *, allow_partial: bool = False) -> dict[str, Any]:
    return import_events(engine, alias, parse_csv(path), source=str(path), allow_partial=allow_partial)


def _plan_issue(conn, alias: str, event: LedgerEvent) -> str | None:
    if event.plan_id and event.plan_id.startswith(("build-", "day-")):
        from app.ledger.closing_tickets import validate

        return validate(conn, alias, event.plan_id, event.code, event.asset_type, event.kind, event.event_date)
    if not event.plan_id or not event.plan_id.isascii() or not event.plan_id.isdigit() or len(event.plan_id) > 18:
        return None
    plan = conn.execute(text("""
        SELECT p.*
        FROM trade_plan p WHERE p.id=:id FOR UPDATE OF p
    """), {"id": int(event.plan_id)}).mappings().first()
    if plan is None or plan["kind"] != "etf_real":
        return None  # 外部计划编号仍可作为券商备注保存
    if (plan["ledger_alias"] != alias or event.code != plan["code"] or event.asset_type != plan["asset_type"]
            or event.kind != {"buy": "buy", "add": "buy", "reduce": "sell", "exit": "sell"}.get(plan["action"])
            or plan["blocked"] or plan["status"] == "rejected"
            or event.event_date <= plan["plan_date"]
            or (plan["expires_on"] and event.event_date > plan["expires_on"])):
        return f"流水 {event.event_id} 的账户、标的、方向、日期或状态与计划 #{event.plan_id} 不符"
    if event.plan_id != str(plan["id"]):
        return f"请使用归档计划编号 {plan['id']}"
    return None


@account_transaction
def import_events(engine, alias: str, parsed: ParseResult, *, source: str = "CSV",
                  preview: bool = False, allow_partial: bool = False,
                  split_changes: Mapping[str, LedgerEvent | None] | None = None) -> dict[str, Any]:
    account = _require_account(engine, alias)
    history = store.load_events(engine, alias)
    existing = {e.event_id: e for e in history}
    locked = max((r["trade_date"] for r in store.load_day_locks(engine, alias)
                  if r["status"] == "reconciled"), default=date.min)
    issues = [i.as_text() for i in parsed.issues]
    fresh = []
    edits = {}
    split_ids = set()
    if account["asset_scope"] and split_changes is None:
        cash_ids = [e.event_id for e in parsed.events if e.kind not in {"buy", "sell", "adjust", "opening_position"}]
        if cash_ids:
            split_ids = set(engine.execute(text("SELECT event_id FROM investment_cash_allocation "
                                               "WHERE event_id=ANY(:ids)"), {"ids": cash_ids}).scalars())
    for event_id, replacement in (split_changes or {}).items():
        old = existing[event_id]
        if old.event_date <= locked:
            issues.append(f"现金流水 {event_id} 属于已对账区间，请先重开受影响的对账")
        else:
            edits[event_id] = replacement
    current_day = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    duplicates = 0
    for event in parsed.events:
        old = existing.get(event.event_id)
        if old is not None:
            if old != event:
                issues.append(f"流水 {event.event_id} 已存在且内容不同")
            else:
                duplicates += 1
        elif event.event_id in split_ids:
            issues.append(f"现金流水 {event.event_id} 已登记分账，请从混合交割单入口处理")
        elif event.event_date < account["start_date"] or event.event_date <= locked:
            issues.append(f"流水 {event.event_id} 早于启用日或属于已对账的区间")
        elif event.event_date > current_day:
            issues.append(f"流水 {event.event_id} 的日期在未来")
        elif account["asset_scope"] and event.asset_type and event.asset_type != account["asset_scope"]:
            issues.append(f"流水 {event.event_id} 的资产类型与账本不一致")
        elif account["asset_scope"] and event.kind in {"buy", "sell"} and event.shares % 1:
            issues.append(f"流水 {event.event_id} 的成交份额须为整数")
        elif issue := _plan_issue(engine, alias, event):
            issues.append(issue)
        else:
            fresh.append(event)

    cash = float(account["initial_cash"])
    before = ledger_engine.book_on(ledger_engine.replay(history, cash), date.max, cash)
    reason = ""
    try:
        revised = [edits.get(e.event_id, e) for e in history]
        timeline = ledger_engine.replay([e for e in revised if e is not None] + fresh, cash)
        after = ledger_engine.book_on(timeline, date.max, cash)
        if account["asset_scope"]:
            at_close = {day: book for day, book in timeline}
            for event in fresh:
                if event.kind == "adjust":
                    shares = round(at_close[event.event_date].shares_of((event.code, event.asset_type)), 8)
                    if shares % 1:
                        raise ledger_engine.LedgerError(f"流水 {event.event_id} 调整后的收盘份额须为整数")
    except ledger_engine.LedgerError as exc:
        after = before
        reason = str(exc)
        issues.append(reason)
    if issues and not allow_partial:
        reason = reason or "存在不合格行，整批未导入"
    committed = not preview and not reason
    inserted = store.insert_events(engine, alias, fresh) if committed else 0
    if committed:
        for event_id, replacement in edits.items():
            if replacement is None:
                store.delete_event(engine, alias, event_id)
            else:
                engine.execute(text("UPDATE real_event SET amount=:amount,asset_type=:asset "
                                    "WHERE account_alias=:alias AND event_id=:id"),
                               {"amount": replacement.amount, "asset": replacement.asset_type,
                                "alias": alias, "id": event_id})
        affected = [e.event_date for e in fresh] + [existing[event_id].event_date for event_id in edits]
        if affected:
            _invalidate_computed(engine, alias, min(affected))
    return {"account": alias, "file": source, "rows": len(parsed.events) + len(parsed.issues),
            "valid": len(parsed.events), "duplicate": duplicates, "new": len(fresh), "issues": issues,
            "cash_before": before.cash, "cash_after": after.cash, "positions_before": _positions_dict(before),
            "positions_after": _positions_dict(after), "period": _period(parsed.events),
            "committed": committed, "inserted": inserted, "changed": len(edits), "reason": reason}


def _invalidate_computed(conn, alias: str, since: date) -> None:
    params = {"a": alias, "d": since}
    conn.execute(text("""DELETE FROM real_position_snapshot p USING real_snapshot s
        WHERE p.account_alias=s.account_alias AND p.trade_date=s.trade_date
          AND s.account_alias=:a AND s.trade_date>=:d AND s.source='computed'"""), params)
    conn.execute(text("""DELETE FROM real_snapshot
        WHERE account_alias=:a AND trade_date>=:d AND source='computed'"""), params)
    conn.execute(text("""DELETE FROM real_day_lock
        WHERE account_alias=:a AND trade_date>=:d AND status='mismatch'"""), params)


@account_transaction
def reverse_event(engine: Any, alias: str, event_id: str) -> dict[str, Any]:
    """冲销一条尚未日终锁定的成交。锁定后只能靠更正事件，不能删历史。"""
    event = next((e for e in store.load_events(engine, alias) if e.event_id == event_id), None)
    if event is None:
        raise LedgerServiceError(f"找不到事件 {event_id}")
    if any(row["status"] == "reconciled" for row in store.load_day_locks(engine, alias, event.event_date)):
        raise LedgerServiceError(
            f"{event.event_date} 已日终对账锁定，不能删除；请补一条更正事件（kind=adjust 或反向成交）"
        )
    account = _require_account(engine, alias)
    if account["asset_scope"] and engine.execute(text("SELECT 1 FROM investment_cash_allocation "
                                                       "WHERE event_id=:id LIMIT 1"), {"id": event_id}).scalar():
        raise LedgerServiceError("该现金流水已登记分账，请在混合交割单中确认重新分配")
    remaining = [e for e in store.load_events(engine, alias) if e.event_id != event_id]
    ledger_engine.replay(remaining, float(account["initial_cash"]))
    removed = store.delete_event(engine, alias, event_id)
    _invalidate_computed(engine, alias, event.event_date)
    return {"removed": removed, "event_id": event_id}


# ---------------------------------------------------------------------------
# 回放与估值
# ---------------------------------------------------------------------------


def _book_at(engine: Any, alias: str, account: Mapping[str, Any], day: date):  # noqa: ANN202
    events = store.load_events(engine, alias, until=None if day == date.max else day)
    series = ledger_engine.replay(events, float(account["initial_cash"]))
    return ledger_engine.book_on(series, day, float(account["initial_cash"]))


def _positions_dict(book) -> dict[str, float]:  # noqa: ANN001
    return {f"{code}.{at}": round(pos.shares, 4) for (code, at), pos in sorted(book.held().items())}


def _period(events: Sequence[LedgerEvent]) -> dict[str, str | None]:
    if not events:
        return {"start": None, "end": None}
    return {
        "start": min(e.event_date for e in events).isoformat(),
        "end": max(e.event_date for e in events).isoformat(),
    }


@account_transaction
def rebuild_snapshots(engine: Any, alias: str, start: date, end: date) -> list[dict[str, Any]]:
    """回放 + 估值，写入 real_snapshot / real_position_snapshot。"""
    account = _require_account(engine, alias)
    events = store.load_events(engine, alias, until=end)
    series = ledger_engine.replay(events, float(account["initial_cash"]))

    days = store.trading_days(engine, max(start, account["start_date"]), end)
    keys = {(e.code, e.asset_type) for e in events if e.code and e.asset_type}
    prices = store.load_prices(engine, keys, max(start, account["start_date"]), end)

    # 已对账通过的日期不覆盖：那天的现金/持仓以券商为准，
    # 重算出来的只是「我以为的」，覆盖会把权威数字冲掉。
    locked = {
        row["trade_date"]
        for row in store.load_day_locks(engine, alias, max(start, account["start_date"]), end)
        if row["status"] == "reconciled"
    }

    complete = {s["trade_date"] for s in store.load_snapshots(engine, alias, start, end)
                if s["status"] == "complete"}
    out: list[dict[str, Any]] = []
    for day in days:
        if day in locked:
            if day not in complete:
                # 只重估券商已核对的持仓，保留现金、锁定状态和可卖数量。
                rows = engine.execute(text("""SELECT code,asset_type,shares,broker_shares,sellable_shares,cost_price
                    FROM real_position_snapshot WHERE account_alias=:a AND trade_date=:d"""),
                    {"a": alias, "d": day}).mappings().all()
                book = ledger_engine.book_on(series, day, float(account["initial_cash"]))
                expected = {key: pos.shares for key, pos in book.held().items()}
                observed = {(r["code"], r["asset_type"]): float(r["shares"]) for r in rows if r["shares"]}
                if observed != expected:
                    continue  # 旧库缺少明细时无法恢复券商快照
                marked = []
                for row in rows:
                    px = prices.get((day, row["code"], row["asset_type"]))
                    if px is None and row["shares"]:
                        break
                    marked.append({**row, "close": px, "market_value": float(row["shares"]) * (px or 0)})
                else:
                    lock = store.load_day_locks(engine, alias, day, day)[0]
                    cash = float(lock["broker_cash"])
                    mv = sum(r["market_value"] for r in marked)
                    store.upsert_snapshot(engine, alias=alias, trade_date=day, cash=cash, market_value=mv,
                                          total_equity=cash + mv, position_count=len(marked), status="complete",
                                          source="statement", note=None, positions=marked)
                    out.append({"trade_date": day, "cash": cash, "market_value": mv, "total_equity": cash + mv,
                                "status": "complete", "positions": len(marked), "missing": []})
            continue
        book = ledger_engine.book_on(series, day, float(account["initial_cash"]))
        day_prices = {(c, at): px for (d, c, at), px in prices.items() if d == day}
        valuation = ledger_engine.value_day(book, day_prices, day)
        store.upsert_snapshot(
            engine,
            alias=alias,
            trade_date=day,
            cash=valuation.cash,
            market_value=valuation.market_value,
            total_equity=valuation.total_equity,
            position_count=valuation.position_count,
            status=valuation.status,
            source="computed",
            note=("缺价：" + "、".join(f"{c}.{at}" for c, at in valuation.missing)) if valuation.missing else None,
            positions=valuation.positions,
        )
        out.append(
            {
                "trade_date": day,
                "cash": valuation.cash,
                "market_value": valuation.market_value,
                "total_equity": valuation.total_equity,
                "status": valuation.status,
                "positions": valuation.position_count,
                "missing": [f"{c}.{at}" for c, at in valuation.missing],
            }
        )
    return out


def shanghai_now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Shanghai"))


@account_transaction
def reopen_day(engine, alias: str, day: date, reason: str) -> None:
    """重开该日及之后的锁定日，保留原始券商快照与原因。"""
    _require_account(engine, alias)
    reason = reason.strip()
    if not reason or len(reason) > 500 or not store.is_locked(engine, alias, day):
        raise LedgerServiceError("请提供重开原因并选择已锁定的对账日")
    args = {"a": alias, "d": day, "reason": reason}
    engine.execute(text("""INSERT INTO real_reconcile_history
        (account_alias,trade_date,reason,day_lock,snapshot,positions)
        SELECT d.account_alias,d.trade_date,:reason,to_jsonb(d),to_jsonb(s),
               COALESCE((SELECT jsonb_agg(to_jsonb(p)) FROM real_position_snapshot p
                        WHERE p.account_alias=d.account_alias AND p.trade_date=d.trade_date),'[]'::jsonb)
        FROM real_day_lock d LEFT JOIN real_snapshot s USING (account_alias, trade_date)
        WHERE d.account_alias=:a AND d.trade_date>=:d"""), args)
    engine.execute(text("DELETE FROM real_day_lock WHERE account_alias=:a AND trade_date>=:d"), args)
    engine.execute(text("DELETE FROM real_position_snapshot WHERE account_alias=:a AND trade_date>=:d"), args)
    engine.execute(text("DELETE FROM real_snapshot WHERE account_alias=:a AND trade_date>=:d"), args)
    engine.execute(text("""UPDATE trade_plan SET status='cancelled'
        WHERE ledger_alias=:a AND plan_date>=:d AND status='pending'"""), args)


@account_transaction
def reconcile_day(
    engine: Any,
    alias: str,
    day: date,
    *,
    broker_cash: float,
    broker_positions: Mapping[tuple[str, str], float],
    broker_available_cash: float | None = None,
    sellable: Mapping[tuple[str, str], float] | None = None,
    note: str | None = None,
    confirm: bool = True,
) -> dict[str, Any]:
    """日终对账：份额一致 + 现金差 <0.01 才通过；通过则锁定当日。"""
    account = _require_account(engine, alias)
    if any(not code.isascii() or not code.isdigit() or len(code) != 6 for code, _ in broker_positions):
        raise LedgerServiceError("持仓代码须为六位数字")
    if account["asset_scope"] and any(asset != account["asset_scope"] for _, asset in broker_positions):
        raise LedgerServiceError("券商持仓属于另一套资产账本")
    now = shanghai_now()
    if not account["start_date"] <= day <= now.date() or not isfinite(broker_cash) or broker_cash < 0:
        raise LedgerServiceError("日期或券商余额无效")
    if broker_available_cash is not None and not 0 <= broker_available_cash <= broker_cash:
        raise LedgerServiceError("可用资金须在零与券商现金之间")
    if any(not isfinite(qty) or qty < 0 for qty in broker_positions.values()) or any(
        key not in broker_positions or not 0 <= qty <= broker_positions[key] for key, qty in (sellable or {}).items()
    ):
        raise LedgerServiceError("持仓或可卖数量无效")
    if account["asset_scope"] and any(qty % 1 for qty in (*broker_positions.values(), *(sellable or {}).values())):
        raise LedgerServiceError("独立账本的持仓与可卖数量须为整数")
    if confirm and (day not in store.trading_days(engine, day, day)
                    or (day == now.date() and now.time() < time(15))):
        raise LedgerServiceError("只有交易日收盘后可锁定，请先预检并等待券商日终快照")
    if confirm and store.is_locked(engine, alias, day):
        raise LedgerServiceError(f"{day} 已对账锁定")
    book = _book_at(engine, alias, account, day)
    result = ledger_engine.reconcile(
        book, broker_cash=broker_cash, broker_positions=broker_positions
    )
    if not confirm:
        return {"trade_date": day, "passed": result.passed, "status": "preview",
                "cash_diff": round(result.cash_diff, 2), "detail": result.detail, "missing_prices": []}
    status = "reconciled" if result.passed else "mismatch"
    store.save_day_lock(
        engine,
        alias=alias,
        trade_date=day,
        broker_cash=broker_cash,
        broker_available_cash=broker_available_cash,
        cash_diff=result.cash_diff,
        shares_diff=result.shares_diff,
        status=status,
        note=note or ("；".join(result.detail) if result.detail else None),
    )

    missing = []
    # 通过后用券商现金覆盖当日快照的现金（券商是权威），并补记可卖数量
    if result.passed:
        prices = store.load_prices(engine, [(c, at) for c, at in broker_positions], day, day)
        rows = []
        for (code, at), shares in sorted(broker_positions.items()):
            px = prices.get((day, code, at))
            rows.append(
                {
                    "code": code,
                    "asset_type": at,
                    "shares": shares,
                    "broker_shares": shares,
                    "sellable_shares": (sellable or {}).get((code, at)),
                    "close": px,
                    "market_value": None if px is None else shares * px,
                    "cost_price": book.positions.get((code, at)).cost_price
                    if book.positions.get((code, at))
                    else None,
                }
            )
        market_value = sum(r["market_value"] or 0.0 for r in rows)
        missing = [r["code"] for r in rows if r["close"] is None and r["shares"] > 0]
        complete = not missing
        store.upsert_snapshot(
            engine,
            alias=alias,
            trade_date=day,
            cash=broker_cash,
            market_value=market_value if complete else None,
            total_equity=(broker_cash + market_value) if complete else None,
            position_count=len(rows),
            status="complete" if complete else "incomplete",
            source="statement",
            note=None if complete else "对账输入缺价，当日不计入净值",
            positions=rows,
        )

    return {
        "trade_date": day,
        "passed": result.passed,
        "missing_prices": missing,
        "cash_diff": round(result.cash_diff, 2),
        "shares_diff": result.shares_diff,
        "detail": result.detail,
        "status": status,
    }


# ---------------------------------------------------------------------------
# 绩效
# ---------------------------------------------------------------------------


def report(engine: Any, alias: str, start: date, end: date) -> dict[str, Any]:
    _require_account(engine, alias)
    snapshots = store.load_snapshots(engine, alias, start, end, reconciled_only=True)
    events = store.load_events(engine, alias, until=end)
    keys = {(e.code, e.asset_type) for e in events if e.code and e.asset_type}
    keys.add((BENCHMARK_CODE, "etf"))
    prices = store.load_prices(engine, keys, start, end)

    perf: Performance = performance(
        snapshots=snapshots, events=events, prices=prices, benchmark_code=BENCHMARK_CODE
    )
    attr: Attribution = attribute(
        snapshots=snapshots, events=events, prices=prices,
        benchmark_code=BENCHMARK_CODE, total_return=perf.twr,
    )
    locks = store.load_day_locks(engine, alias, start, end)
    return {
        "account": alias,
        "performance": perf,
        "attribution": attr,
        "reconciled_days": sum(1 for r in locks if r["status"] == "reconciled"),
        "mismatch_days": sum(1 for r in locks if r["status"] == "mismatch"),
        "snapshots": len(snapshots),
    }
