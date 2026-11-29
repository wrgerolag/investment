"""单账户真实账本。券商快照作为对账证据，每日估值按当日有效行情。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.analysis.backtest import _xirr
from app.db import transaction

ACCOUNT_LOCK = 1474644838
CENT = Decimal("0.01")
UNIT = Decimal("0.000001")
CASH_SIGNS = {"opening": 1, "deposit": 1, "withdrawal": -1, "dividend": 1, "fee": -1}
PLAN_EVENTS = {"cancelled", "skipped"}
CSV_COLUMNS = {"event_id", "date", "kind", "code", "asset_type", "shares", "price", "fee", "amount", "plan_id"}


def today() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def number(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
        if not result.is_finite() or abs(result) >= 10**14 or result != result.quantize(UNIT):
            raise ValueError
        return result.quantize(UNIT)
    except (InvalidOperation, ValueError):
        raise ValueError("金额、价格和数量必须是有限数值，最多 6 位小数") from None


def lock_account(conn) -> date | None:
    if conn.dialect.name != "postgresql":
        return None
    conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": ACCOUNT_LOCK})
    return conn.execute(text("SELECT event_date FROM account_ledger WHERE kind='opening'")).scalar()


def for_update(conn) -> date:
    opening = lock_account(conn)
    if opening is None:
        raise ValueError("请先用期初现金开启真实账本")
    return opening


def require_open_date(conn, day: date, opening: date, *, invalidate_previews: bool = True) -> None:
    if not opening <= day <= today():
        raise ValueError("日期必须在真实账本启用日与今天之间")
    finalized = conn.execute(text("SELECT max(trade_date) FROM account_day WHERE reconciled")).scalar()
    if finalized and day <= finalized:
        raise ValueError(f"{finalized} 已完成日终对账，请在后续日期录入调整")
    if invalidate_previews:
        conn.execute(text("DELETE FROM account_day WHERE NOT reconciled AND trade_date >= :day"), {"day": day})


def _insert(conn, day: date, kind: str, amount: Decimal, *, trade_id=None, external_id=None,
            fingerprint=None, reverses=None, note=None, trade_snapshot=None) -> int:
    return conn.execute(text("""
        INSERT INTO account_ledger (event_date, kind, cash_delta, trade_id, external_id, fingerprint, reverses, note, trade_snapshot)
        VALUES (:day, :kind, :amount, :trade_id, :external_id, :fingerprint, :reverses, :note, CAST(:snapshot AS jsonb))
        RETURNING id
    """), {"day": day, "kind": kind, "amount": amount, "trade_id": trade_id, "external_id": external_id,
           "fingerprint": fingerprint, "reverses": reverses, "note": note,
           "snapshot": json.dumps(trade_snapshot, default=str) if trade_snapshot is not None else None}).scalar_one()


def cash_event(conn, *, day: date, kind: str, amount: Any, note: str = "", external_id=None,
               fingerprint=None) -> int:
    opening = lock_account(conn)
    value = number(amount)
    if kind not in CASH_SIGNS or value < 0 or (kind != "opening" and not value):
        raise ValueError("现金事件类型或金额无效")
    if kind == "opening":
        if opening is not None or day > today():
            raise ValueError("期初余额已录入，或启用日期在未来")
        latest_trade = conn.execute(text("SELECT max(trade_date) FROM trades")).scalar()
        if latest_trade and day < latest_trade:
            raise ValueError("启用日不能早于已有成交流水；期初持仓以当前持仓为准")
    else:
        if opening is None:
            raise ValueError("请先用期初现金开启真实账本")
        require_open_date(conn, day, opening)
    return _insert(conn, day, kind, value * CASH_SIGNS[kind], external_id=external_id,
                   fingerprint=fingerprint, note=note[:500])


def append_trade(conn, trade_id, day, side, code, kind, shares, price, fee, before) -> None:
    gross = (number(shares) * number(price)).quantize(UNIT)
    money = gross + number(fee) * (1 if side == "buy" else -1)
    _insert(conn, day, side, money * (-1 if side == "buy" else 1), trade_id=trade_id,
            note=f"{code} {shares} @ {price}；费用 {fee}",
            trade_snapshot={"code": code, "asset_type": kind, "shares": shares, "price": price, "fee": fee,
                            "before": dict(before) if before is not None else None})


def reverse_trade_entry(conn, trade, opening, reason: str = "") -> dict[str, Any]:
    original = conn.execute(text("""
        SELECT id, event_date, cash_delta, trade_snapshot FROM account_ledger WHERE trade_id=:trade_id
    """), {"trade_id": trade["id"]}).mappings().first()
    if original is None:
        raise ValueError("期初前的成交已纳入期初持仓，请使用持仓校准")
    require_open_date(conn, trade["trade_date"], opening)
    newer = conn.execute(text("""
        SELECT 1 FROM trades WHERE code=:code AND id>:id
        UNION ALL
        SELECT 1 FROM position_adjustment WHERE code=:code AND adjusted_at>=:created_at
        LIMIT 1
    """), {"code": trade["code"], "id": trade["id"], "created_at": trade["created_at"]}).scalar()
    if newer:
        raise ValueError("标的已有后续成交，请先冲销后续成交或按券商余额校准")
    snapshot = original["trade_snapshot"]
    if snapshot is None:
        raise ValueError("成交缺少期初持仓快照，请先按券商份额校准")
    conn.execute(text("DELETE FROM portfolio WHERE code=:code AND asset_type=:kind"),
                 {"code": snapshot["code"], "kind": snapshot["asset_type"]})
    before = snapshot["before"]
    if before is not None:
        conn.execute(text("INSERT INTO portfolio SELECT * FROM jsonb_populate_record(NULL::portfolio, CAST(:row AS jsonb))"),
                     {"row": json.dumps(before)})
    _insert(conn, original["event_date"], "reversal", -original["cash_delta"],
            reverses=original["id"], note=f"冲销成交 #{trade['id']} {reason}"[:500])
    conn.execute(text("DELETE FROM trades WHERE id=:id"), {"id": trade["id"]})
    summary = {key: float(trade[key]) if isinstance(trade[key], Decimal) else str(trade[key])
               if isinstance(trade[key], date) else trade[key]
               for key in ("id", "code", "trade_date", "side", "price", "shares", "fee", "amount")}
    position = {**before, "shares": float(before["shares"]), "cost_price": float(before["cost_price"])} if before else None
    return {"trade": summary, "position": position, "position_removed": before is None, "cost_estimated": False,
            "note": "已恢复成交前的现金与持仓，保留原流水及冲销记录"}


def reverse_cash(conn, entry_id: int, day: date, note: str) -> int:
    opening = for_update(conn)
    require_open_date(conn, day, opening)
    original = conn.execute(text("""
        SELECT l.*, EXISTS (SELECT 1 FROM account_ledger r WHERE r.reverses=l.id) AS reversed
        FROM account_ledger l WHERE l.id=:id
    """), {"id": entry_id}).mappings().first()
    if (original is None or original["kind"] not in {"deposit", "withdrawal", "dividend", "fee"}
            or original["reversed"] or day < original["event_date"] or not note.strip()):
        raise ValueError("该记录不可冲销，或缺少冲销原因")
    return _insert(conn, day, "reversal", -original["cash_delta"], reverses=entry_id, note=note[:500])


def parse_csv(source: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(source.lstrip("\ufeff")), strict=True)
    if not reader.fieldnames or set(reader.fieldnames) != CSV_COLUMNS or len(reader.fieldnames) != len(CSV_COLUMNS):
        raise ValueError("请使用账本页提供的 CSV 模板，保留原始券商流水编号")
    events = []
    seen = set()
    last_day = date.min
    for line, row in enumerate(reader, 2):
        if line > 2001:
            raise ValueError("每批最多导入 2,000 行")
        try:
            if None in row or None in row.values():
                raise ValueError("列数有误")
            row = {k: v.strip() for k, v in row.items()}
            event_id, kind = row["event_id"], row["kind"].lower()
            day = date.fromisoformat(row["date"])
            if not event_id or len(event_id) > 128 or event_id in seen:
                raise ValueError("流水编号为空、过长或在批内重复")
            if day < last_day:
                raise ValueError("请按交易日期从早到晚排列，同日按券商原始顺序")
            if kind in {"buy", "sell"}:
                if not re.fullmatch(r"[0-9]{6}", row["code"]) or row["asset_type"] not in {"stock", "etf"}:
                    raise ValueError("成交须提供六位证券代码及 stock/etf 类型")
                shares, price, fee = (number(row[key] or "0") for key in ("shares", "price", "fee"))
                if shares <= 0 or price <= 0 or fee < 0 or row["amount"]:
                    raise ValueError("数量和价格必须为正，费用非负，成交行 amount 留空")
                plan_id = int(row["plan_id"]) if row["plan_id"] else None
                if plan_id is not None and plan_id <= 0:
                    raise ValueError("关联计划编号必须为正")
                fields = dict(code=row["code"], asset_type=row["asset_type"], shares=shares,
                              price=price, fee=fee, plan_id=plan_id)
            elif kind in CASH_SIGNS and kind != "opening":
                amount = number(row["amount"])
                if amount <= 0 or any(row[key] for key in ("code", "asset_type", "shares", "price", "fee", "plan_id")):
                    raise ValueError("现金行只填写正数 amount，方向由 kind 决定")
                fields = {"amount": amount}
            else:
                raise ValueError("未知流水类型")
            event = dict(external_id=event_id, day=day, kind=kind, **fields)
            event["fingerprint"] = hashlib.sha256(json.dumps(event, sort_keys=True, default=str).encode()).hexdigest()
        except ValueError as exc:
            raise ValueError(f"CSV 第 {line} 行：{exc}") from None
        events.append(event)
        seen.add(event_id)
        last_day = day
    if not events:
        raise ValueError("CSV 没有流水")
    return events


def import_csv(settings, conn, source: str, *, preview: bool) -> dict[str, Any]:
    from app.analysis.portfolio import record_trade

    opening = for_update(conn)
    events = parse_csv(source)
    # 预览与应用使用同一路径，预览事务回滚全部账本与持仓改动。
    savepoint = conn.begin_nested() if preview else None
    inserted = duplicates = 0
    before = account_status(conn)["cash"]
    try:
        for event in events:
            key = event["external_id"]
            old = conn.execute(text("SELECT fingerprint FROM account_ledger WHERE external_id=:id"),
                               {"id": key}).scalar()
            if old is not None:
                if old != event["fingerprint"]:
                    raise ValueError(f"流水 {key} 已存在，但内容不同")
                duplicates += 1
                continue
            try:
                day, kind = event["day"], event["kind"]
                if kind in {"buy", "sell"}:
                    require_open_date(conn, day, opening)
                    fields = {k: event[k] for k in ("code", "asset_type", "plan_id")}
                    fields.update({k: float(event[k]) for k in ("shares", "price", "fee")})
                    result = record_trade(settings, side=kind, trade_date=day, connection=conn, **fields)
                    conn.execute(text("""
                        UPDATE account_ledger SET external_id=:key, fingerprint=:fingerprint WHERE trade_id=:trade
                    """), {"key": key, "fingerprint": event["fingerprint"], "trade": result["trade_id"]})
                else:
                    cash_event(conn, day=day, kind=kind, amount=event["amount"], external_id=key,
                               fingerprint=event["fingerprint"])
            except (ValueError, LookupError) as exc:
                raise ValueError(f"流水 {key}：{exc}") from None
            inserted += 1
        after = account_status(conn)
        return {"preview": preview, "inserted": inserted, "duplicates": duplicates,
                "cash_before": before, "cash_after": after["cash"], "positions_after": after["positions"]}
    finally:
        if savepoint is not None:
            savepoint.rollback()


def _positions(conn) -> list[dict[str, Any]]:
    return list(conn.execute(text("""
        SELECT p.code, p.asset_type, p.shares, GREATEST(p.shares-COALESCE((
          SELECT SUM(t.shares) FROM trades t
          WHERE t.code=p.code AND t.asset_type=p.asset_type AND t.side='buy' AND t.trade_date=:day
        ),0),0) AS estimated_sellable
        FROM portfolio p WHERE p.shares>0 ORDER BY p.code,p.asset_type
    """), {"day": today()}).mappings())


def account_status(conn) -> dict[str, Any]:
    summary = conn.execute(text("""
        SELECT min(event_date) FILTER (WHERE kind='opening') AS opened_on,
               sum(cash_delta) AS cash,
               count(*) FILTER (WHERE event_date > COALESCE(
                   (SELECT max(trade_date) FROM account_day WHERE reconciled),'0001-01-01')) AS unreconciled
        FROM account_ledger
    """)).mappings().one()
    last = conn.execute(text("SELECT * FROM account_day ORDER BY trade_date DESC LIMIT 1")).mappings().first()
    return {**summary, "positions": [dict(p) for p in _positions(conn)], "last_day": dict(last) if last else None}


def reconcile(conn, day: date, broker_cash: Any, broker_positions: list[dict[str, Any]],
              broker_available_cash: Any = None, *, confirm: bool = True) -> dict[str, Any]:
    opening = for_update(conn)
    market = datetime.now(ZoneInfo("Asia/Shanghai"))
    if confirm and (conn.execute(text(
        "SELECT is_open FROM trade_calendar WHERE trade_date=:day"
    ), {"day": day}).scalar() is not True or (day == market.date() and market.time() < time(15))):
        raise ValueError("只有已知交易日收盘后可确认日终对账")
    require_open_date(conn, day, opening, invalidate_previews=confirm)
    latest_event = conn.execute(text("SELECT max(event_date) FROM account_ledger")).scalar()
    if latest_event and day < latest_event:
        raise ValueError("日终对账日期不能早于当前账本最近流水")
    positions = _positions(conn)
    quantities = {(p["code"], p["asset_type"]): p["shares"] for p in positions}
    reported = {}
    sellable = {}
    for row in broker_positions:
        code, kind = str(row.get("code", "")), str(row.get("asset_type", ""))
        key = (code, kind)
        shares = number(row.get("shares"))
        available = number(row["sellable"]) if row.get("sellable") not in (None, "") else None
        if (not re.fullmatch(r"[0-9]{6}", code) or kind not in {"etf", "stock"} or shares < 0
                or key in reported or (available is not None and not 0 <= available <= shares)):
            raise ValueError("券商持仓含重复标的、非法类型或数量")
        reported[key] = shares
        if available is not None:
            sellable[f"{code}/{kind}"] = str(available)
    cash = account_status(conn)["cash"]
    reported_cash = number(broker_cash)
    available_cash = number(broker_available_cash) if broker_available_cash is not None else None
    if available_cash is not None and not 0 <= available_cash <= reported_cash:
        raise ValueError("券商可用资金须在零和券商现金余额之间")
    cash_diff = cash - reported_cash
    differences = [
        {"code": code, "asset_type": kind, "local": str(quantities.get((code, kind), 0)),
         "broker": str(reported.get((code, kind), 0))}
        for code, kind in sorted(quantities.keys() | reported.keys())
        if quantities.get((code, kind), 0) != reported.get((code, kind), 0)
    ]
    bars = conn.execute(text("""
        SELECT code,asset_type,close FROM daily_bars
        WHERE trade_date=:day AND adjust='none' AND close>0
          AND (code,asset_type) IN (SELECT code,asset_type FROM portfolio WHERE shares>0)
    """), {"day": day}).all()
    prices = {(code, kind): price for code, kind, price in bars if price.is_finite()}
    missing = sorted(f"{c}/{k}" for c, k in quantities if (c, k) not in prices)
    equity = cash + sum((shares * prices[key] for key, shares in quantities.items()), Decimal(0)) if not missing else None
    benchmark = conn.execute(text("""
        SELECT close FROM daily_bars WHERE trade_date=:day AND code='510300' AND asset_type='etf'
          AND adjust='none' AND close>0
    """), {"day": day}).scalar()
    if benchmark is not None and not benchmark.is_finite():
        benchmark = None
    if benchmark is None:
        missing.append("510300/etf（基准）")
        equity = None
    flow = conn.execute(text("""
        SELECT COALESCE(SUM(l.cash_delta),0) FROM account_ledger l
        LEFT JOIN account_ledger original ON l.reverses=original.id
        WHERE COALESCE(original.kind,l.kind) IN ('deposit','withdrawal')
          AND l.event_date > COALESCE((SELECT max(trade_date) FROM account_day WHERE reconciled),'0001-01-01')
          AND l.event_date <= :day
    """), {"day": day}).scalar()
    detail = {"broker_cash": str(reported_cash),
              "broker_available_cash": str(available_cash) if available_cash is not None else None,
              "cash_difference": str(cash_diff), "positions": differences, "missing_prices": missing,
              "broker_sellable": sellable}
    verified = abs(cash_diff) < CENT and not differences and not missing
    if not confirm:
        return {"day": day, "preview": True, "reconciled": False, "equity": equity, **detail}
    conn.execute(text("""
        INSERT INTO account_day (trade_date,cash,equity,external_flow,benchmark,reconciled,differences)
        VALUES (:day,:cash,:equity,:flow,:benchmark,:verified,CAST(:details AS jsonb))
        ON CONFLICT (trade_date) DO UPDATE SET cash=excluded.cash,equity=excluded.equity,
          external_flow=excluded.external_flow,benchmark=excluded.benchmark,reconciled=excluded.reconciled,
          differences=excluded.differences,created_at=now()
    """), {"day": day, "cash": cash, "equity": equity, "flow": flow, "benchmark": benchmark,
           "verified": verified, "details": json.dumps(detail)})
    return {"day": day, "reconciled": verified, "equity": equity, **detail}


def performance(conn) -> dict[str, Any]:
    rows = list(conn.execute(text("""
        SELECT trade_date,equity,external_flow,benchmark FROM account_day
        WHERE reconciled AND equity IS NOT NULL ORDER BY trade_date
    """)).mappings())
    if not rows:
        return {"points": [], "twr": None, "xirr": None, "benchmark_return": None}
    first, last = rows[0], rows[-1]
    level, peak = 1.0, 1.0
    points = []
    previous = None
    benchmark_base = float(first["benchmark"]) if first["benchmark"] is not None else None
    for row in rows:
        if previous is not None and level is not None:
            base = previous + float(row["external_flow"])
            level = level * float(row["equity"]) / base if base > 0 else None
        if level is not None:
            peak = max(level, peak)
        points.append({"date": row["trade_date"], "equity": row["equity"], "nav": level,
                       "drawdown": level / peak - 1 if level is not None else None,
                       "benchmark": float(row["benchmark"]) / benchmark_base
                       if benchmark_base and row["benchmark"] is not None else None})
        previous = float(row["equity"])
    irr = None
    if len(rows) > 1 and first["equity"] > 0 and last["equity"] > 0:
        flows = [(first["trade_date"], -float(first["equity"]))]
        flows.extend((r["trade_date"], -float(r["flow"])) for r in conn.execute(text("""
            SELECT l.event_date AS trade_date,sum(l.cash_delta) AS flow FROM account_ledger l
            LEFT JOIN account_ledger original ON l.reverses=original.id
            WHERE COALESCE(original.kind,l.kind) IN ('deposit','withdrawal')
              AND l.event_date>:first AND l.event_date<=:last
            GROUP BY l.event_date ORDER BY l.event_date
        """), {"first": first["trade_date"], "last": last["trade_date"]}).mappings())
        flows.append((last["trade_date"], float(last["equity"])))
        irr = _xirr(flows)
    return {"points": points, "twr": level - 1 if len(rows) > 1 and level is not None else None,
            "xirr": irr, "benchmark_return": points[-1]["benchmark"] - 1
            if len(rows) > 1 and points[-1]["benchmark"] is not None else None}


def run(settings, fn, /, **kwargs):
    with transaction(settings=settings) as conn:
        return fn(conn, **kwargs)
