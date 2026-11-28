"""真实账本编排层：把解析、回放、估值、对账、绩效串起来。

CLI 与测试都走这一层，保证「命令行做的」与「测试验的」是同一条路径。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from app.ledger import engine as ledger_engine
from app.ledger import store
from app.ledger.csvio import LedgerEvent, parse_csv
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


def preview_import(engine: Any, alias: str, path: Path) -> dict[str, Any]:
    """导入预演：不写库，返回将发生的变化。"""
    account = _require_account(engine, alias)
    parsed = parse_csv(path)
    existing = store.existing_event_ids(engine, alias, [e.event_id for e in parsed.events])
    fresh = [e for e in parsed.events if e.event_id not in existing]

    before = _book_at(engine, alias, account, date.max)
    after = _book_after(before, fresh)

    return {
        "account": alias,
        "file": str(path),
        "rows": len(parsed.events) + len(parsed.issues),
        "valid": len(parsed.events),
        "duplicate": len(parsed.events) - len(fresh),
        "new": len(fresh),
        "issues": [i.as_text() for i in parsed.issues],
        "cash_before": before.cash,
        "cash_after": after.cash,
        "positions_before": _positions_dict(before),
        "positions_after": _positions_dict(after),
        "period": _period(parsed.events),
    }


def import_csv(engine: Any, alias: str, path: Path, *, allow_partial: bool = False) -> dict[str, Any]:
    """导入交割单。默认整批拒绝（有 issue 就一条不导）。"""
    preview = preview_import(engine, alias, path)
    if preview["issues"] and not allow_partial:
        return {**preview, "committed": False, "reason": "存在不合格行，整批未导入"}

    parsed = parse_csv(path)
    existing = store.existing_event_ids(engine, alias, [e.event_id for e in parsed.events])
    fresh = [e for e in parsed.events if e.event_id not in existing]

    # 落库前先在内存里回放一遍：卖超、现金为负要在写库前炸掉
    account = _require_account(engine, alias)
    history = store.load_events(engine, alias)
    try:
        ledger_engine.replay(list(history) + fresh, float(account["initial_cash"]))
    except ledger_engine.LedgerError as exc:
        return {**preview, "committed": False, "reason": f"回放失败：{exc}"}

    inserted = store.insert_events(engine, alias, fresh)
    return {**preview, "committed": True, "inserted": inserted, "reason": ""}


def reverse_event(engine: Any, alias: str, event_id: str) -> dict[str, Any]:
    """冲销一条尚未日终锁定的成交。锁定后只能靠更正事件，不能删历史。"""
    event = next((e for e in store.load_events(engine, alias) if e.event_id == event_id), None)
    if event is None:
        raise LedgerServiceError(f"找不到事件 {event_id}")
    if store.is_locked(engine, alias, event.event_date):
        raise LedgerServiceError(
            f"{event.event_date} 已日终对账锁定，不能删除；请补一条更正事件（kind=adjust 或反向成交）"
        )
    removed = store.delete_event(engine, alias, event_id)
    return {"removed": removed, "event_id": event_id}


# ---------------------------------------------------------------------------
# 回放与估值
# ---------------------------------------------------------------------------


def _book_at(engine: Any, alias: str, account: Mapping[str, Any], day: date):  # noqa: ANN202
    events = store.load_events(engine, alias, until=None if day == date.max else day)
    series = ledger_engine.replay(events, float(account["initial_cash"]))
    return ledger_engine.book_on(series, day)


def _book_after(before, fresh: Sequence[LedgerEvent]):  # noqa: ANN001, ANN202
    book = before.copy()
    for event in sorted(fresh, key=lambda e: (e.event_date, e.event_id)):
        ledger_engine.apply_event(book, event)
    return book


def _positions_dict(book) -> dict[str, float]:  # noqa: ANN001
    return {f"{code}.{at}": round(pos.shares, 4) for (code, at), pos in sorted(book.held().items())}


def _period(events: Sequence[LedgerEvent]) -> dict[str, str | None]:
    if not events:
        return {"start": None, "end": None}
    return {
        "start": min(e.event_date for e in events).isoformat(),
        "end": max(e.event_date for e in events).isoformat(),
    }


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

    out: list[dict[str, Any]] = []
    for day in days:
        if day in locked:
            continue
        book = ledger_engine.book_on(series, day)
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
) -> dict[str, Any]:
    """日终对账：份额一致 + 现金差 <0.01 才通过；通过则锁定当日。"""
    account = _require_account(engine, alias)
    book = _book_at(engine, alias, account, day)
    result = ledger_engine.reconcile(
        book, broker_cash=broker_cash, broker_positions=broker_positions
    )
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

    # 通过后用券商现金覆盖当日快照的现金（券商是权威），并补记可卖数量
    if result.passed:
        existing = {s["trade_date"]: s for s in store.load_snapshots(engine, alias, day, day)}
        snap = existing.get(day)
        if snap is not None:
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
            complete = all(r["close"] is not None for r in rows)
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
    snapshots = store.load_snapshots(engine, alias, start, end)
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
