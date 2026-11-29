"""Immutable IDs and settlement evidence for independent-book orders."""

import hashlib
import json

from sqlalchemy import text

FIELDS = ("asset_type", "code", "side", "role", "horizon", "operator", "trigger", "limit",
          "shares", "oco_group", "estimated_cost")
TICKET_PATTERN = r"^(?:build-[0-9]+-[0-9]{8}-[0-9]{6}|day-[a-f0-9]{32})$"


def link(row):
    return row.get("campaign_ticket_id") or row.get("execution_ticket_id")


def archive(conn, alias, day, session, rows):
    records = []
    for row in rows:
        if link(row) or row.get("blocked") or row.get("reference_only") or row["shares"] <= 0:
            continue
        contract = {key: row.get(key) for key in FIELDS}
        payload = json.dumps(contract, ensure_ascii=False, sort_keys=True, allow_nan=False)
        digest = hashlib.sha256(f"{alias}/{day}/{session}/{payload}".encode()).hexdigest()
        row["execution_ticket_id"] = f"day-{digest[:32]}"
        records.append({**contract, "id": row["execution_ticket_id"], "a": alias, "day": day,
                        "session": session, "payload": payload})
    if records:
        conn.execute(text("""
            INSERT INTO closing_execution_ticket
                (id,account_alias,decision_day,valid_on,code,asset_type,side,shares,payload)
            VALUES (:id,:a,:day,:session,:code,:asset_type,:side,:shares,CAST(:payload AS jsonb))
            ON CONFLICT (id) DO NOTHING
        """), records)


def validate(conn, alias, ticket_id, code, asset, side, day):
    if ticket_id.startswith("build-"):
        from app.ledger.investment import validate_ticket

        return validate_ticket(conn, alias, ticket_id, code, asset, side, day)
    match = conn.execute(text("""
        SELECT 1 FROM closing_execution_ticket WHERE id=:id AND account_alias=:a AND valid_on=:d
          AND code=:code AND asset_type=:asset AND side=:side
    """), {"id": ticket_id, "a": alias, "d": day, "code": code, "asset": asset, "side": side}).scalar()
    if not match:
        return f"日报票据 {ticket_id} 的账本、标的、方向或交易日不符"
    return None


def session_fills(conn, alias, day):
    return conn.execute(text("""
        SELECT asset_type,code,kind AS side,plan_id,sum(shares) AS shares,
               sum(shares*price) AS turnover
        FROM real_event WHERE account_alias=:a AND event_date=:d AND kind IN ('buy','sell')
        GROUP BY asset_type,code,kind,plan_id
    """), {"a": alias, "d": day}).mappings().all()
