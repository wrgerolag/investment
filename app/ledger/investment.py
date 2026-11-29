"""Independent ETF and stock books, initial allocation and manual-ticket accounting."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text

from app.bt.rules import board_of
from app.ledger import service
from app.ledger.broker_review import ACTIVE, MARKET_ZONE, observed_buy_fills, working_orders
from app.ledger.csvio import LedgerEvent, ParseResult, parse_text
from app.sim.broker import TradingCostSettings, compute_fees

Asset = Literal["etf", "stock"]
Horizon = Literal["short", "medium", "long"]
MONEY = Decimal(".01")


class CampaignSettings(BaseModel):
    requested_day: date
    budget: Decimal = Field(gt=0, max_digits=16, decimal_places=2)
    reserve_cash: Decimal = Field(default=Decimal(0), ge=0, max_digits=16, decimal_places=2)
    max_weight: float = Field(default=1, gt=0, le=1)
    max_index_weight: float = Field(default=1, gt=0, le=1)
    tranches: int = Field(default=1, ge=1, le=12)
    stock_codes: list[str] = Field(default_factory=list, max_length=500)
    stock_weights: dict[Horizon, Annotated[float, Field(gt=0, le=1)]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def limits(self):
        if self.reserve_cash >= self.budget:
            raise ValueError("保留现金须小于建仓预算")
        if sum(self.stock_weights.values()) > 1 + 1e-9:
            raise ValueError("股票各周期额度之和不能超过建仓预算")
        if any(len(c) != 6 or not c.isascii() or not c.isdigit() for c in self.stock_codes):
            raise ValueError("候选股代码须为六位数字")
        return self


class OpeningHolding(BaseModel):
    code: str = Field(pattern=r"^[0-9]{6}$")
    shares: int = Field(gt=0, le=10**12)
    total_cost: Decimal = Field(gt=0, max_digits=16, decimal_places=2)
    opened_on: date


def book(conn, asset: Asset):
    row = conn.execute(text("SELECT account_alias,start_date,initial_cash,asset_scope "
                            "FROM real_account WHERE asset_scope=:asset"), {"asset": asset}).mappings().first()
    return dict(row) if row else None


def _opening_events(asset, day, holdings):
    if len({row.code for row in holdings}) != len(holdings):
        raise ValueError("期初持仓含重复标的")
    if any(row.opened_on > day for row in holdings):
        raise ValueError("原建仓日期须早于或等于账本启用日")
    return [LedgerEvent(f"opening-position-{row.code}", day, "opening_position",
                        code=row.code, asset_type=asset, shares=row.shares,
                        amount=float(row.total_cost), opening_date=row.opened_on) for row in holdings]


def opening_holdings(conn, asset, holdings, preview):
    ledger = book(conn, asset)
    if not ledger:
        raise ValueError("请先启用对应账本")
    alias = ledger["account_alias"]
    _lock(conn, alias)
    day = ledger["start_date"]
    events = _opening_events(asset, day, holdings)
    old_adjustment = conn.execute(text("""
        SELECT code FROM real_event WHERE account_alias=:a AND event_date=:d AND kind='adjust'
          AND code=ANY(:codes) AND NOT EXISTS (
            SELECT 1 FROM real_event opening WHERE opening.account_alias=:a
              AND opening.code=real_event.code AND opening.kind='opening_position')
    """), {"a": alias, "d": day, "codes": [row.code for row in holdings]}).scalars().all() if holdings else []
    if old_adjustment:
        raise ValueError(f"{'、'.join(sorted(set(old_adjustment)))} 已有启用日的份额调整，请先核对并冲销旧记录")
    result = service.import_events(conn, alias, ParseResult(events=events), preview=preview)
    if result["issues"]:
        raise ValueError("；".join(result["issues"]))
    return {**result, "holdings": [row.model_dump(mode="json") for row in holdings]}


def setup(conn, asset: Asset, day: date, cash: Decimal, holdings=(), preview=False):
    if day > datetime.now(MARKET_ZONE).date():
        raise ValueError("账本启用日不能在未来")
    _opening_events(asset, day, holdings)
    # Each book's identity maps to its own accounting namespace.
    alias = f"investment-{asset}"
    if preview:
        existing = book(conn, asset)
        if existing and (existing["start_date"] != day or existing["initial_cash"] != cash):
            raise ValueError("账本已启用，余额变化请录入现金流水")
        if existing and holdings:
            return opening_holdings(conn, asset, holdings, True)
        return {"account_alias": alias, "start_date": day, "initial_cash": cash,
                "holdings": [row.model_dump(mode="json") for row in holdings], "preview": True}
    created = conn.execute(text("""
        INSERT INTO real_account(account_alias,start_date,initial_cash,asset_scope)
        VALUES (:a,:d,:c,:asset) ON CONFLICT DO NOTHING RETURNING account_alias
    """), {"a": alias, "d": day, "c": cash, "asset": asset}).scalar()
    current = book(conn, asset)
    if current is None:
        raise ValueError("账本名称已被旧账本占用")
    if not created and (current["start_date"] != day or current["initial_cash"] != cash):
        raise ValueError("账本已启用，余额变化请录入现金流水")
    if holdings:
        opening_holdings(conn, asset, holdings, False)
    return current


def _lock(conn, alias):
    return conn.execute(text("SELECT account_alias FROM real_account WHERE account_alias=:a FOR UPDATE"),
                        {"a": alias}).scalar_one_or_none()


def current_campaign(conn, alias):
    row = conn.execute(text("""
        SELECT * FROM investment_campaign WHERE account_alias=:a ORDER BY id DESC LIMIT 1
    """), {"a": alias}).mappings().first()
    return dict(row) if row else None


def create_campaign(conn, asset: Asset, config: CampaignSettings):
    ledger = book(conn, asset)
    if not ledger:
        raise ValueError("请先启用对应资产账本")
    alias = ledger["account_alias"]
    _lock(conn, alias)
    latest = current_campaign(conn, alias)
    params = config.model_dump(mode="json", exclude={"requested_day", "budget"})
    if latest and latest["state"] == "open":
        existing_params = {k: v for k, v in latest["parameters"].items() if k != "tranche_merges"}
        if latest["requested_day"] == config.requested_day and latest["budget"] == config.budget and existing_params == params:
            return latest
        raise ValueError("这套账本已有进行中的建仓计划")
    if config.requested_day < max(ledger["start_date"], datetime.now(MARKET_ZONE).date()):
        raise ValueError("最早建仓日须在账本启用日及今日之后或当天")
    if asset == "stock" and not config.stock_weights:
        raise ValueError("请填写至少一个股票周期的预算比例")
    return dict(conn.execute(text("""
        INSERT INTO investment_campaign(account_alias,requested_day,budget,parameters)
        VALUES (:a,:d,:b,CAST(:p AS jsonb)) RETURNING *
    """), {"a": alias, "d": config.requested_day, "b": config.budget, "p": json.dumps(params)}).mappings().one())


def effective_start(calendar, requested, created_at=None, *, ledger_start=None):
    if created_at is not None:
        created = created_at.astimezone(MARKET_ZONE)
        requested = max(requested, created.date() + timedelta(days=created.time() >= time(15)))
    for day in calendar.trading_days(requested, requested + timedelta(days=31)):
        if not calendar.is_known(day):
            continue
        if ledger_start is not None:
            decision = calendar.prev_trading_day(day)
            if decision is None or decision < ledger_start or not calendar.is_known(decision):
                continue
        return day
    return None


def validate_ticket(conn, alias, ticket_id, code, asset, side, day):
    row = conn.execute(text("""
        SELECT t.valid_on,t.code,c.account_alias,a.asset_scope
        FROM investment_ticket t JOIN investment_campaign c ON c.id=t.campaign_id
        JOIN real_account a ON a.account_alias=c.account_alias WHERE t.id=:id
    """), {"id": ticket_id}).mappings().first()
    if row is None or (row["account_alias"], row["code"], row["asset_scope"], row["valid_on"], "buy") != (alias, code, asset, day, side):
        return f"建仓票据 {ticket_id} 的账本、标的、方向或交易日不符"
    return None


def _buy_cost(price, shares, asset, costs):
    fee = compute_fees(side="buy", price=price, shares=shares, asset_type=asset, costs=costs)[1].total
    return round(price * shares + fee, 2)


def campaign_cash(campaign):
    return campaign["budget"] - Decimal(str(campaign["parameters"]["reserve_cash"]))


def campaign_targets(conn, campaign_id):
    rows = conn.execute(text("""
        SELECT code,shares,horizon,retired_at,retire_reason,replaces_code
        FROM investment_target WHERE campaign_id=:id ORDER BY code
    """), {"id": campaign_id}).mappings().all()
    active = {r["code"]: r for r in rows if r["retired_at"] is None}
    retired = {r["code"]: r for r in rows if r["retired_at"] is not None}
    replaced = {r["replaces_code"] for r in rows}
    slots = {code: row["horizon"] for code, row in retired.items() if code not in replaced}
    return active, retired, slots


def campaign_progress(conn, campaign, as_of, orders, trading=None, *, until=None):
    # Real book entries have precedence over broker fill claims until both are reconciled.
    details = conn.execute(text("""
        SELECT t.code,t.id,t.valid_on,g.horizon,COALESCE(sum(e.shares),0) AS shares,
               COALESCE(sum(e.price*e.shares+e.fee),0) AS cost
        FROM investment_ticket t JOIN investment_target g USING (campaign_id,code)
        LEFT JOIN real_event e
          ON e.plan_id=t.id AND e.plan_id LIKE 'build-%'
             AND e.account_alias=:a AND e.kind='buy' AND e.event_date<=:d
        WHERE t.campaign_id=:id GROUP BY t.id,g.horizon
    """), {"a": campaign["account_alias"], "id": campaign["id"], "d": as_of}).mappings().all()
    claimed = {r["id"]: int(r["shares"]) for r in details}
    filled = {}
    spent_by_horizon = {}
    for row in details:
        filled[row["code"]] = filled.get(row["code"], 0) + int(row["shares"])
        horizon = row["horizon"]
        spent_by_horizon[horizon] = spent_by_horizon.get(horizon, Decimal(0)) + row["cost"]
    spent = sum((r["cost"] for r in details), Decimal(0))
    outstanding = {}
    reserved = Decimal(0)
    reserved_by_horizon = {}
    target_rows = conn.execute(text("SELECT code,horizon,retire_reason FROM investment_target WHERE campaign_id=:id"),
                               {"id": campaign["id"]}).mappings().all()
    targets = {r["code"]: r["horizon"] for r in target_rows}
    retired = {r["code"]: r["retire_reason"] for r in target_rows if r["retire_reason"] is not None}
    unpriced = []
    broker_fills = {}
    unresolved = {}
    first = min((r["valid_on"] for r in details), default=None)
    known = {(r["valid_on"], r["code"]) for r in details}
    evidence = observed_buy_fills(conn, campaign["account_alias"], first, as_of, orders=orders, until=until)
    for (session, order_id), order in evidence.items():
        ticket_id, code = order.get("campaign_ticket_id"), order["code"]
        if ticket_id in claimed:
            broker_fills[ticket_id] = broker_fills.get(ticket_id, 0) + order["filled"]
        elif ((session, code) in known and not ticket_id and not order.get("plan_id")
              and not order.get("unrelated_campaign_reason")):
            unresolved.setdefault(code, []).append(order_id)
    rates = replace(trading.to_cost_settings() if trading else TradingCostSettings(), slippage_rate=0)
    for order in orders:
        if order["state"] in ACTIVE and order["side"] == "buy":
            code = order["code"]
            qty = order["shares"] - order["filled"]
            outstanding[code] = outstanding.get(code, 0) + qty
            if order.get("limit") is None:
                unpriced.append(order["order_id"])
            else:
                fee = compute_fees(side="buy", price=order["limit"], shares=qty,
                                   asset_type=order.get("asset_type", "etf"), costs=rates)[1].total
                cost = Decimal(str(order["limit"])) * qty + Decimal(str(round(fee, 2)))
                reserved += cost
                horizon = targets.get(code)
                reserved_by_horizon[horizon] = reserved_by_horizon.get(horizon, Decimal(0)) + cost
    differences = sorted(t for t, qty in broker_fills.items() if qty != claimed[t])
    ceiling = campaign_cash(campaign)
    unspent = max(Decimal(0), ceiling - spent - reserved)
    horizons = {}
    for name, weight in campaign["parameters"].get("stock_weights", {}).items():
        budget = (ceiling * Decimal(str(weight))).quantize(MONEY)
        used = spent_by_horizon.get(name, Decimal(0))
        held = reserved_by_horizon.get(name, Decimal(0))
        horizons[name] = {"budget": float(budget), "spent": float(used), "reserved": float(held),
                          "remaining": float(max(Decimal(0), budget - used - held))}
    return {"spent": float(spent), "reserved": float(reserved), "remaining": float(unspent), "filled": filled,
            "pending": outstanding, "ticket_fills": claimed, "unpriced": unpriced, "differences": differences,
            "unresolved_fills": unresolved, "horizons": horizons, "retired_targets": retired}


def limit_new_tickets(conn, campaign, session, day, tickets, orders, settings, *, after_close_snapshot=False, until=None):
    """Freeze the first intended quantities, then issue only affordable unmet shares."""
    alias = campaign["account_alias"]
    _lock(conn, alias)
    if campaign["id"] != (latest := current_campaign(conn, alias))["id"] or latest["state"] != "open":
        raise ValueError("建仓计划已变更，请刷新日报")
    campaign = latest
    if session < campaign["requested_day"]:
        raise ValueError("未到建仓日")
    progress = campaign_progress(conn, campaign, day, orders, settings.trading, until=until)
    progress["budget"] = float(campaign["budget"])
    active, retired, slots = campaign_targets(conn, campaign["id"])
    targets = {code: target["shares"] for code, target in active.items()}
    if (after_close_snapshot and targets and not slots
            and not any(progress[k] for k in ("pending", "unpriced", "differences", "unresolved_fills"))
            and all(progress["filled"].get(code, 0) >= qty for code, qty in targets.items())):
        conn.execute(text("""
            UPDATE investment_campaign SET state='completed',closed_at=now(),close_reason='初始目标已成交并完成日终核对'
            WHERE id=:id
        """), {"id": campaign["id"]})
        for row in tickets:
            if row["side"] == "buy":
                row["blocked"] = "初始目标已完成，后续按日常策略管理"
        return {**progress, "targets": targets, "id": campaign["id"], "completed": True}
    buys = [t for t in tickets if t["side"] == "buy" and t["shares"] > 0
            and not t.get("blocked") and not t.get("reference_only")]
    if (not targets or slots) and buys and not progress["unpriced"] and not progress["differences"]:
        for row in buys:
            code, horizon = row["code"], row.get("horizon")
            if code in targets or code in retired:
                continue
            replaces = next((old for old, old_horizon in slots.items() if old_horizon == horizon), None)
            if (active or retired) and not replaces:
                continue
            conn.execute(text("""
                INSERT INTO investment_target (campaign_id,code,shares,horizon,replaces_code)
                VALUES (:id,:c,:n,:h,:old)
            """), {"id": campaign["id"], "c": code, "n": row["shares"], "h": horizon, "old": replaces})
            targets[code] = row["shares"]
            if replaces:
                del slots[replaces]
    previous_sessions = conn.execute(text("""
        SELECT count(DISTINCT valid_on) FROM investment_ticket WHERE campaign_id=:id AND valid_on<:session
    """), {"id": campaign["id"], "session": session}).scalar_one()
    tranches = campaign["parameters"]["tranches"]
    ceiling = float(campaign_cash(campaign))
    allowance = max(0, min(progress["remaining"], ceiling * min(previous_sessions + 1, tranches) / tranches
                           - progress["spent"] - progress["reserved"]))
    progress["tranches"] = tranches
    progress["tranche_allowance"] = round(allowance, 2)
    cycle_allowance = {name: values["remaining"] for name, values in progress["horizons"].items()}
    existing = {r["code"]: r["payload"] for r in conn.execute(text("""
        SELECT code,payload FROM investment_ticket WHERE campaign_id=:id AND valid_on=:session
    """), {"id": campaign["id"], "session": session}).mappings()}
    costs = replace(settings.trading.to_cost_settings(), slippage_rate=0)
    for row in buys:
        code, asset = row["code"], row["asset_type"]
        horizon = row.get("horizon")
        limit = min(allowance, cycle_allowance.get(horizon, 0) if asset == "stock" else allowance)
        if ids := progress["unresolved_fills"].get(code):
            row["blocked"] = f"券商成交待关联建仓票据（{'、'.join(ids)}）"
            continue
        if progress["unpriced"] or progress["differences"]:
            row["blocked"] = "在途占用或券商成交待核对"
            continue
        wanted = targets.get(code, 0) - progress["filled"].get(code, 0)
        if code in existing and not progress["pending"].get(code):
            old = existing[code]
            if (old["shares"] <= min(wanted, row["shares"]) and old["estimated_cost"] <= limit and row["trigger"] == old["trigger"]
                    and row["limit"] == old["limit"] and old.get("horizon") == horizon):
                order_state = {"operation", "cancel_ids", "active_ids", "old_trigger", "old_limit"}
                row.update({key: value for key, value in old.items() if key not in order_state})
                allowance -= old["estimated_cost"]
                if asset == "stock":
                    cycle_allowance[horizon] -= old["estimated_cost"]
                continue
            row["blocked"] = "本执行日的票据已归档，请先核对原票据与实际成交"
            continue
        if progress["pending"].get(code):
            row["blocked"] = "本账本已有该标的在途买单"
            continue
        price = row["limit"]
        board = board_of(code, asset)
        step = 1 if board in {"star", "bse"} else 100
        minimum = 200 if board == "star" else 100
        affordable_wanted = min(row["shares"], wanted)
        wanted = min(affordable_wanted, int(limit / price))
        lo, hi = 0, wanted // step
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _buy_cost(price, mid * step, asset, costs) <= limit + 1e-8:
                lo = mid
            else:
                hi = mid - 1
        qty = lo * step
        if qty < minimum:
            minimum_cost = _buy_cost(price, minimum, asset, costs)
            if affordable_wanted < minimum:
                row["blocked"] = "剩余目标不足最低申报数量或标的不在原建仓目标"
            elif asset == "stock" and cycle_allowance.get(horizon, 0) < minimum_cost:
                row["blocked"] = "本周期剩余预算不足最低申报数量及费用"
            elif previous_sessions == 0 and tranches > 1 and progress["remaining"] >= minimum_cost:
                needed = max(1, min(tranches - 1, int(ceiling // (minimum_cost + progress["reserved"]))))
                progress["suggested_tranches"] = max(needed, progress.get("suggested_tranches", 0))
                row["blocked"] = f"首批额度不足，最低需 {minimum_cost:.2f} 元。可在账本确认合并批次"
            else:
                row["blocked"] = "本批剩余额度不足最低申报数量及费用"
            continue
        ticket_id = f"build-{campaign['id']}-{session:%Y%m%d}-{code}"
        reserve = _buy_cost(price, qty, asset, costs)
        for field in ("estimated_risk", "stress_risk"):
            if row.get(field) is not None:
                # Subtract the eliminated exposure; keep the fixed fee allowance.
                distance = max(0, row["limit"] - (row.get("stop_loss") or row["limit"]))
                if field == "stress_risk" and asset == "stock":
                    from app.analysis.closing_orders import stock_gap_loss

                    distance = max(distance, stock_gap_loss(code, row["limit"], 1, session))
                row[field] = round(max(0, row[field] - distance * (row["shares"] - qty)), 2)
        row.update(shares=qty, estimated_cost=reserve, campaign_ticket_id=ticket_id)
        allowance -= reserve
        if asset == "stock":
            cycle_allowance[horizon] -= reserve
        conn.execute(text("""
            INSERT INTO investment_ticket(id,campaign_id,valid_on,code,shares,payload)
            VALUES (:key,:c,:d,:s,:n,CAST(:p AS jsonb))
        """), {"key": ticket_id, "c": campaign["id"], "d": session, "s": code, "n": qty,
               "p": json.dumps(row, ensure_ascii=False, allow_nan=False)})
    progress.update(targets=targets, id=campaign["id"])
    if existing or any(row.get("campaign_ticket_id") and not row.get("blocked") for row in buys):
        progress.pop("suggested_tranches", None)
    return progress


def state_for_asset(conn, asset, today, orders=None, *, trading=None):
    ledger = book(conn, asset)
    if not ledger:
        return {"book": None, "campaign": None, "progress": None}
    alias = ledger["account_alias"]
    campaign = current_campaign(conn, alias)
    if not campaign:
        return {"book": ledger, "campaign": None, "progress": None}
    timestamp = None
    if orders is None:
        now = datetime.now(MARKET_ZONE)
        observed = conn.execute(text("""
            SELECT observed_at,payload FROM broker_execution_snapshot
            WHERE account_alias=:a AND observed_at<=:now ORDER BY observed_at DESC LIMIT 1
        """), {"a": alias, "now": now}).mappings().first()
        orders, _ = working_orders(conn, alias, today, observed, now)
        timestamp = observed["observed_at"] if observed else None
    progress = campaign_progress(conn, campaign, today, orders, trading)
    active, _, _ = campaign_targets(conn, campaign["id"])
    progress["targets"] = {code: row["shares"] for code, row in active.items()}
    progress["observed_at"] = timestamp
    return {"book": ledger, "campaign": campaign, "progress": progress}


def merge_tranches(conn, asset, campaign_id, expected_tranches, tranches, reason):
    ledger = book(conn, asset)
    if not ledger:
        raise ValueError("账本不存在")
    alias = ledger["account_alias"]
    _lock(conn, alias)
    campaign = current_campaign(conn, alias)
    if not campaign or campaign["id"] != campaign_id or campaign["state"] != "open":
        raise ValueError("建仓计划已变更或关闭")
    params = campaign["parameters"]
    if params["tranches"] == tranches < expected_tranches:
        return campaign
    if params["tranches"] != expected_tranches or not 1 <= tranches < expected_tranches:
        raise ValueError("当前批次数已变更，或合并后的批次数无效")
    changes = [*params.get("tranche_merges", []),
               {"from": expected_tranches, "to": tranches, "reason": reason, "at": datetime.now(MARKET_ZONE).isoformat()}]
    return dict(conn.execute(text("""
        UPDATE investment_campaign SET parameters=CAST(:params AS jsonb) WHERE id=:id RETURNING *
    """), {"id": campaign_id, "params": json.dumps({**params, "tranches": tranches, "tranche_merges": changes},
                                                  ensure_ascii=False)}).mappings().one())


def retire_target(conn, asset, campaign_id, code, reason):
    ledger = book(conn, asset)
    if not ledger:
        raise ValueError("账本不存在")
    alias = ledger["account_alias"]
    _lock(conn, alias)
    now = datetime.now(MARKET_ZONE)
    info = state_for_asset(conn, asset, now.date())
    campaign, progress = info["campaign"], info["progress"]
    if not campaign or campaign["id"] != campaign_id or campaign["state"] != "open":
        raise ValueError("建仓计划已变更或关闭")
    if code in progress["retired_targets"]:
        return {"code": code, "retired": True}
    target = progress["targets"].get(code)
    if not target or progress["filled"].get(code, 0) >= target:
        raise ValueError("仅可复评仍有未成交数量的目标")
    last = conn.execute(text("SELECT max(valid_on) FROM investment_ticket WHERE campaign_id=:id AND code=:code"),
                        {"id": campaign_id, "code": code}).scalar()
    observed = progress["observed_at"]
    if last and (not observed or observed < datetime.combine(last, time(15), MARKET_ZONE)):
        raise ValueError("请先上传该目标最后执行日收盘后的券商快照")
    if progress["pending"].get(code) or progress["unresolved_fills"].get(code) or progress["differences"]:
        raise ValueError("请先核对或撤销原目标委托，并关联实际成交")
    conn.execute(text("""
        UPDATE investment_target SET retired_at=clock_timestamp(),retire_reason=:reason
        WHERE campaign_id=:id AND code=:code
    """), {"id": campaign_id, "code": code, "reason": reason})
    return {"code": code, "retired": True}


def finish_campaign(conn, asset, campaign_id, outcome, reason):
    ledger = book(conn, asset)
    if not ledger:
        raise ValueError("账本不存在")
    alias = ledger["account_alias"]
    _lock(conn, alias)
    info = state_for_asset(conn, asset, datetime.now(MARKET_ZONE).date())
    campaign, progress = info["campaign"], info["progress"]
    if not campaign or campaign_id != campaign["id"]:
        raise ValueError("建仓计划已变更")
    if campaign["state"] == outcome:
        return campaign
    if campaign["state"] != "open":
        raise ValueError("建仓计划已关闭")
    last = conn.execute(text("SELECT max(valid_on) FROM investment_ticket WHERE campaign_id=:id"),
                        {"id": campaign_id}).scalar()
    observed_at = progress["observed_at"]
    if last and (not observed_at or observed_at.astimezone(MARKET_ZONE).date() < last
                 or any(progress[k] for k in ("pending", "unpriced", "differences", "unresolved_fills"))):
        raise ValueError("请先核对最后执行日的券商委托、实际成交和在途余量")
    return dict(conn.execute(text("""
        UPDATE investment_campaign SET state=:state,closed_at=now(),close_reason=:reason
        WHERE id=:id RETURNING *
    """), {"id": campaign_id, "state": outcome, "reason": reason}).mappings().one())


def _cash_source(event):
    return {
        "date": str(event.event_date), "kind": event.kind, "code": event.code,
        "fee": str(Decimal(str(event.fee)).quantize(MONEY)), "plan_id": event.plan_id,
        "broker_time": str(event.broker_time) if event.broker_time else None,
        "broker_sequence": event.broker_sequence,
    }


def split_import(conn, source, allocations, preview, reason=None):
    parsed = parse_text(source)
    if parsed.issues:
        raise ValueError("；".join(issue.as_text() for issue in parsed.issues))
    routed = {"etf": [], "stock": []}
    edits = {"etf": {}, "stock": {}}
    cash_ids = [e.event_id for e in parsed.events if e.kind not in {"buy", "sell", "adjust"}]
    if allocations.keys() - set(cash_ids):
        raise ValueError("现金分配包含文件中不存在的流水")
    prior = {}
    receipts = {}
    audit = []
    if cash_ids:
        # Serialize both books, including cash assigned entirely to just one of them.
        conn.execute(text("SELECT account_alias FROM real_account WHERE asset_scope IS NOT NULL "
                          "ORDER BY account_alias FOR UPDATE")).all()
        rows = conn.execute(text("""
            SELECT a.asset_scope,e.* FROM real_event e JOIN real_account a USING (account_alias)
            WHERE a.asset_scope IS NOT NULL AND e.event_id=ANY(:ids)
        """), {"ids": cash_ids}).mappings()
        for row in rows:
            prior.setdefault(row["event_id"], {})[row["asset_scope"]] = row
        receipts = {row["event_id"]: row for row in conn.execute(text("""
            SELECT DISTINCT ON (event_id) * FROM investment_cash_allocation
            WHERE event_id=ANY(:ids) ORDER BY event_id,revision DESC
        """), {"ids": cash_ids}).mappings()}
    for event in parsed.events:
        if event.kind in {"buy", "sell", "adjust"}:
            routed[event.asset_type].append(event)
            continue
        portions = allocations.get(event.event_id)
        total = Decimal(str(event.amount))
        if (not portions or set(portions) - routed.keys() or any(amount < 0 for amount in portions.values())
                or sum(portions.values(), Decimal(0)) != total or event.shares or event.price
                or event.fee >= 10**16 or Decimal(str(event.fee)).quantize(MONEY) != Decimal(str(event.fee))
                or total != total.quantize(MONEY)):
            raise ValueError(f"现金流水 {event.event_id} 需要指定 ETF／股票归属，合计须等于原金额")
        identity = _cash_source(event)
        origin = {**identity, "amount": str(total.quantize(MONEY))}
        existing = prior.get(event.event_id, {})
        for row in existing.values():
            if (row["kind"] != event.kind or str(row["event_date"]) != identity["date"]
                    or row["code"] != event.code or row["plan_id"] != event.plan_id
                    or row["broker_time"] != event.broker_time or row["broker_sequence"] != event.broker_sequence
                    or row["fee"] != Decimal(str(event.fee))):
                raise ValueError(f"现金流水 {event.event_id} 与已导入的原始流水不一致")
        previous = {asset: row["amount"] for asset, row in existing.items()}
        desired = {asset: amount for asset, amount in portions.items() if amount}
        old = receipts.get(event.event_id)
        if old and old["source"] != origin:
            raise ValueError(f"现金流水 {event.event_id} 与已登记的原始流水不一致")
        consistent = not old or previous == {asset: Decimal(value) for asset, value in old["allocation"].items()}
        if (existing or old) and (not consistent or previous != desired) and not reason:
            raise ValueError(f"现金流水 {event.event_id} 已分账，请预览并确认重新分配")
        for asset in routed:
            amount = desired.get(asset)
            prior_amount = previous.get(asset)
            if prior_amount is not None and prior_amount != amount:
                edits[asset][event.event_id] = (replace(event, amount=float(amount), asset_type=asset) if amount else None)
            elif amount is not None:
                recorded_asset = existing[asset]["asset_type"] if prior_amount is not None else asset
                routed[asset].append(replace(event, amount=float(amount), asset_type=recorded_asset))
        if not old or previous != desired or not consistent:
            audit.append({
                "id": event.event_id, "revision": old["revision"] + 1 if old else 1,
                "source": json.dumps(origin, ensure_ascii=False),
                "previous": json.dumps({k: str(v) for k, v in previous.items()}),
                "allocation": json.dumps({k: str(v.quantize(MONEY)) for k, v in desired.items()}),
                "reason": reason,
            })
    result = {}
    with conn.begin_nested():
        for asset, events in routed.items():
            if not events and not edits[asset]:
                continue
            ledger = book(conn, asset)
            if not ledger:
                raise ValueError(f"请先启用 {asset} 账本")
            attempt = service.import_events(conn, ledger["account_alias"], ParseResult(events=events), preview=preview,
                                            split_changes=edits[asset])
            if attempt["issues"] or (not preview and not attempt["committed"]):
                raise ValueError("；".join(attempt["issues"]) or attempt["reason"])
            result[asset] = attempt
        if audit and not preview:
            conn.execute(text("""
                INSERT INTO investment_cash_allocation (event_id,revision,source,previous,allocation,reason)
                VALUES (:id,:revision,CAST(:source AS jsonb),CAST(:previous AS jsonb),CAST(:allocation AS jsonb),:reason)
            """), audit)
    return result
