"""真实账本的数据库读写。

只做 I/O，不含业务口径——口径在 `engine.py` / `metrics.py` 里，纯函数可测。
所有写操作都显式给冲突键，不用 `models.daily_bars` 那套（本模块的表不在
`models.metadata` 里，见 042 迁移注释）。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from contextlib import nullcontext
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.ledger.csvio import LedgerEvent

Key = tuple[str, str]


# ---------------------------------------------------------------------------
# 账户
# ---------------------------------------------------------------------------


def connection(engine, *, write: bool = False):
    if isinstance(engine, Connection):
        return nullcontext(engine)
    return engine.begin() if write else engine.connect()


def get_account(engine: Any, alias: str) -> dict[str, Any] | None:
    with connection(engine) as conn:
        row = conn.execute(
            text(
                "SELECT account_alias, broker, start_date, initial_cash, acct_fingerprint, note, asset_scope "
                "FROM real_account WHERE account_alias = :a"
            ),
            {"a": alias},
        ).mappings().first()
    return dict(row) if row else None


def list_accounts(engine: Any) -> list[dict[str, Any]]:
    with connection(engine) as conn:
        rows = conn.execute(
            text(
                "SELECT a.account_alias, a.broker, a.start_date, a.initial_cash, a.asset_scope, "
                "       (SELECT count(*) FROM real_event e WHERE e.account_alias = a.account_alias) AS events, "
                "       (SELECT max(trade_date) FROM real_day_lock l "
                "         WHERE l.account_alias = a.account_alias AND l.status = 'reconciled') AS last_reconciled "
                "FROM real_account a ORDER BY a.account_alias"
            )
        ).mappings().all()
    return [dict(r) for r in rows]


def create_account(
    engine: Any,
    *,
    alias: str,
    start_date: date,
    initial_cash: float,
    broker: str | None = None,
    acct_fingerprint: str | None = None,
    note: str | None = None,
) -> None:
    with connection(engine, write=True) as conn:
        conn.execute(
            text(
                "INSERT INTO real_account (account_alias, broker, start_date, initial_cash, "
                "acct_fingerprint, note) VALUES (:a, :b, :s, :c, :f, :n) "
                "ON CONFLICT (account_alias) DO UPDATE SET "
                "  broker = COALESCE(EXCLUDED.broker, real_account.broker), "
                "  start_date = EXCLUDED.start_date, "
                "  initial_cash = EXCLUDED.initial_cash, "
                "  acct_fingerprint = COALESCE(EXCLUDED.acct_fingerprint, real_account.acct_fingerprint), "
                "  note = COALESCE(EXCLUDED.note, real_account.note) "
                "WHERE real_account.asset_scope IS NULL"
            ),
            {"a": alias, "b": broker, "s": start_date, "c": initial_cash, "f": acct_fingerprint, "n": note},
        )


# ---------------------------------------------------------------------------
# 事件
# ---------------------------------------------------------------------------


def existing_event_ids(engine: Any, alias: str, event_ids: Sequence[str]) -> set[str]:
    if not event_ids:
        return set()
    with connection(engine) as conn:
        rows = conn.execute(
            text(
                "SELECT event_id FROM real_event WHERE account_alias = :a AND event_id = ANY(:ids)"
            ),
            {"a": alias, "ids": list(event_ids)},
        ).scalars().all()
    return set(rows)


def load_events(engine: Any, alias: str, *, until: date | None = None) -> list[LedgerEvent]:
    sql = (
        "SELECT event_id, event_date, kind, code, asset_type, shares, price, fee, amount, plan_id, broker_time, broker_sequence, opening_date "
        "FROM real_event WHERE account_alias = :a"
    )
    params: dict[str, Any] = {"a": alias}
    if until is not None:
        sql += " AND event_date <= :d"
        params["d"] = until
    sql += " ORDER BY event_date, id"
    with connection(engine) as conn:
        rows = conn.execute(text(sql), params).mappings().all()
    return [
        LedgerEvent(
            event_id=r["event_id"],
            event_date=r["event_date"],
            kind=r["kind"],
            code=r["code"],
            asset_type=r["asset_type"],
            shares=float(r["shares"] or 0),
            price=float(r["price"] or 0),
            fee=float(r["fee"] or 0),
            amount=float(r["amount"] or 0),
            plan_id=r["plan_id"],
            broker_time=r["broker_time"], broker_sequence=r["broker_sequence"],
            opening_date=r["opening_date"],
        )
        for r in rows
    ]


def insert_events(engine: Any, alias: str, events: Iterable[LedgerEvent]) -> int:
    """写入事件，已存在的 (alias, event_id) 跳过。返回实际新增条数。"""
    payload = [
        {
            "a": alias,
            "eid": e.event_id,
            "d": e.event_date,
            "k": e.kind,
            "c": e.code,
            "at": e.asset_type,
            "sh": e.shares if e.kind in ("buy", "sell", "adjust", "opening_position") else None,
            "p": e.price if e.kind in ("buy", "sell") else None,
            "f": e.fee,
            "am": e.amount if e.kind not in ("buy", "sell", "adjust") else None,
            "pid": e.plan_id,
            "bt": e.broker_time, "bs": e.broker_sequence, "opened": e.opening_date,
        }
        for e in events
    ]
    if not payload:
        return 0
    with connection(engine, write=True) as conn:
        result = conn.execute(
            text(
                "INSERT INTO real_event (account_alias, event_id, event_date, kind, code, "
                "asset_type, shares, price, fee, amount, plan_id, broker_time, broker_sequence, opening_date) VALUES "
                "(:a, :eid, :d, :k, :c, :at, :sh, :p, :f, :am, :pid, :bt, :bs, :opened) "
                "ON CONFLICT (account_alias, event_id) DO NOTHING"
            ),
            payload,
        )
        return len(payload) if result.rowcount < 0 else result.rowcount


def delete_event(engine: Any, alias: str, event_id: str) -> int:
    """冲销：只在当日尚未日终锁定时允许（锁定后只能靠更正事件）。"""
    with connection(engine, write=True) as conn:
        result = conn.execute(
            text("DELETE FROM real_event WHERE account_alias = :a AND event_id = :e"),
            {"a": alias, "e": event_id},
        )
        return int(result.rowcount or 0)


# ---------------------------------------------------------------------------
# 行情
# ---------------------------------------------------------------------------


def load_prices(
    engine: Any,
    keys: Iterable[Key],
    start: date,
    end: date,
) -> dict[tuple[date, str, str], float]:
    """批量取不复权收盘价。估值口径固定 `adjust='none'`。"""
    pairs = list(dict.fromkeys(keys))
    if not pairs:
        return {}
    codes = sorted({k[0] for k in pairs})
    types = sorted({k[1] for k in pairs})
    with connection(engine) as conn:
        rows = conn.execute(
            text(
                "SELECT trade_date, code, asset_type, close FROM daily_bars "
                "WHERE adjust = 'none' AND code = ANY(:codes) AND asset_type = ANY(:types) "
                "  AND trade_date BETWEEN :s AND :e"
            ),
            {"codes": codes, "types": types, "s": start, "e": end},
        ).all()
    out: dict[tuple[date, str, str], float] = {}
    for trade_date, code, asset_type, close in rows:
        if close is None or not close.is_finite() or close <= 0:
            continue
        out[(trade_date, code, asset_type)] = float(close)
    return out


def trading_days(engine: Any, start: date, end: date) -> list[date]:
    with connection(engine) as conn:
        rows = conn.execute(
            text(
                "SELECT trade_date FROM trade_calendar "
                "WHERE is_open AND trade_date BETWEEN :s AND :e ORDER BY trade_date"
            ),
            {"s": start, "e": end},
        ).scalars().all()
    return list(rows)


# ---------------------------------------------------------------------------
# 快照
# ---------------------------------------------------------------------------


def upsert_snapshot(
    engine: Any,
    *,
    alias: str,
    trade_date: date,
    cash: float,
    market_value: float | None,
    total_equity: float | None,
    position_count: int,
    status: str,
    source: str = "computed",
    note: str | None = None,
    positions: Sequence[dict[str, Any]] = (),
) -> None:
    with connection(engine, write=True) as conn:
        conn.execute(
            text(
                "INSERT INTO real_snapshot (account_alias, trade_date, cash, market_value, "
                "total_equity, position_count, status, source, note) "
                "VALUES (:a, :d, :c, :mv, :eq, :n, :st, :src, :note) "
                "ON CONFLICT (account_alias, trade_date) DO UPDATE SET "
                "  cash = EXCLUDED.cash, market_value = EXCLUDED.market_value, "
                "  total_equity = EXCLUDED.total_equity, position_count = EXCLUDED.position_count, "
                "  status = EXCLUDED.status, source = EXCLUDED.source, note = EXCLUDED.note"
            ),
            {
                "a": alias, "d": trade_date, "c": round(cash, 2),
                "mv": None if market_value is None else round(market_value, 2),
                "eq": None if total_equity is None else round(total_equity, 2),
                "n": position_count, "st": status, "src": source, "note": note,
            },
        )
        # 持仓明细整天替换：避免「昨天有、今天清仓」的残影留在表里
        conn.execute(
            text("DELETE FROM real_position_snapshot WHERE account_alias = :a AND trade_date = :d"),
            {"a": alias, "d": trade_date},
        )
        if positions:
            conn.execute(
                text(
                    "INSERT INTO real_position_snapshot (account_alias, trade_date, code, asset_type, "
                    "shares, broker_shares, sellable_shares, close, market_value, cost_price) VALUES "
                    "(:a, :d, :code, :at, :sh, :bsh, :ssh, :close, :mv, :cp)"
                ),
                [
                    {
                        "a": alias, "d": trade_date, "code": p["code"], "at": p["asset_type"],
                        "sh": round(float(p["shares"]), 4),
                        "bsh": None if p.get("broker_shares") is None else round(float(p["broker_shares"]), 4),
                        "ssh": None if p.get("sellable_shares") is None else round(float(p["sellable_shares"]), 4),
                        "close": p.get("close"),
                        "mv": None if p.get("market_value") is None else round(float(p["market_value"]), 2),
                        "cp": None if p.get("cost_price") is None else round(float(p["cost_price"]), 6),
                    }
                    for p in positions
                ],
            )


def load_snapshots(engine: Any, alias: str, start: date, end: date, *, reconciled_only: bool = False) -> list[dict[str, Any]]:
    verified = (" AND source = 'statement' AND EXISTS (SELECT 1 FROM real_day_lock d"
                " WHERE d.account_alias = real_snapshot.account_alias AND d.trade_date = real_snapshot.trade_date"
                " AND d.status = 'reconciled')") if reconciled_only else ""
    with connection(engine) as conn:
        rows = conn.execute(
            text(
                "SELECT trade_date, cash, market_value, total_equity, position_count, status "
                "FROM real_snapshot WHERE account_alias = :a AND trade_date BETWEEN :s AND :e"
                + verified + " ORDER BY trade_date"
            ),
            {"a": alias, "s": start, "e": end},
        ).mappings().all()
    return [dict(r) for r in rows]


def save_day_lock(
    engine: Any,
    *,
    alias: str,
    trade_date: date,
    broker_cash: float,
    broker_available_cash: float | None,
    cash_diff: float,
    shares_diff: int,
    status: str,
    note: str | None = None,
) -> None:
    with connection(engine, write=True) as conn:
        conn.execute(
            text(
                "INSERT INTO real_day_lock (account_alias, trade_date, broker_cash, "
                "broker_available_cash, cash_diff, shares_diff, status, note) "
                "VALUES (:a, :d, :bc, :ba, :cd, :sd, :st, :note) "
                "ON CONFLICT (account_alias, trade_date) DO UPDATE SET "
                "  broker_cash = EXCLUDED.broker_cash, "
                "  broker_available_cash = EXCLUDED.broker_available_cash, "
                "  cash_diff = EXCLUDED.cash_diff, shares_diff = EXCLUDED.shares_diff, "
                "  status = EXCLUDED.status, note = EXCLUDED.note, locked_at = now()"
            ),
            {
                "a": alias, "d": trade_date, "bc": round(broker_cash, 2),
                "ba": None if broker_available_cash is None else round(broker_available_cash, 2),
                "cd": round(cash_diff, 2), "sd": shares_diff, "st": status, "note": note,
            },
        )


def load_day_locks(engine: Any, alias: str, start: date | None = None, end: date | None = None) -> list[dict[str, Any]]:
    sql = (
        "SELECT trade_date, broker_cash, broker_available_cash, cash_diff, shares_diff, status, note, locked_at "
        "FROM real_day_lock WHERE account_alias = :a"
    )
    params: dict[str, Any] = {"a": alias}
    if start is not None:
        sql += " AND trade_date >= :s"
        params["s"] = start
    if end is not None:
        sql += " AND trade_date <= :e"
        params["e"] = end
    sql += " ORDER BY trade_date"
    with connection(engine) as conn:
        rows = conn.execute(text(sql), params).mappings().all()
    return [dict(r) for r in rows]


def is_locked(engine: Any, alias: str, trade_date: date) -> bool:
    with connection(engine) as conn:
        row = conn.execute(
            text(
                "SELECT 1 FROM real_day_lock WHERE account_alias = :a AND trade_date = :d "
                "AND status = 'reconciled'"
            ),
            {"a": alias, "d": trade_date},
        ).first()
    return row is not None
