"""Timestamped broker evidence for named accounts and their ETF tickets."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from app.analysis.real_account import lock_account
from app.ledger import closing_tickets

MARKET_ZONE = ZoneInfo("Asia/Shanghai")
ACTIVE = {"submitted", "triggered", "partial"}
OrderState = Literal["submitted", "triggered", "partial", "filled", "cancelled", "rejected", "expired", "not_triggered"]


def _order_day(order, observed_day, *, by_fill_date=False):
    """Prefer the original session when reconciling the identity of a broker order."""
    keys = ("valid_on", "submitted_at", "triggered_at", "finished_at")
    if by_fill_date and order["state"] == "filled":
        keys = ("finished_at", *keys[:-1])
    when = next((order[key] for key in keys if order.get(key)), None)
    if isinstance(when, str):
        when = date.fromisoformat(when) if len(when) == 10 else datetime.fromisoformat(when)
    return when.astimezone(MARKET_ZONE).date() if isinstance(when, datetime) else when or observed_day


class BrokerOrder(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    order_id: str = Field(min_length=1, max_length=80)
    plan_id: int | None = Field(default=None, gt=0)
    campaign_ticket_id: str | None = Field(default=None, pattern=r"^build-[0-9]+-[0-9]{8}-[0-9]{6}$", max_length=64)
    execution_ticket_id: str | None = Field(default=None, pattern=r"^day-[a-f0-9]{32}$")
    unrelated_campaign_reason: str | None = Field(default=None, max_length=300, pattern=r"\S")
    code: str = Field(pattern=r"^[0-9]{6}$")
    asset_type: Literal["etf", "stock"] = "etf"
    side: Literal["buy", "sell"]
    role: Literal["entry", "rebalance", "protection_stop", "take_profit", "exit"] | None = None
    operator: Literal[">=", "<="] | None = None
    trigger: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    limit: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    valid_on: date | None = None
    oco_group: str | None = Field(default=None, max_length=100)
    state: OrderState
    shares: int = Field(gt=0)
    filled: int = Field(default=0, ge=0)
    mean_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    submitted_at: AwareDatetime | None = None
    triggered_at: AwareDatetime | None = None
    finished_at: AwareDatetime | None = None
    reason: str = Field(default="", max_length=300)
    independent_reason: str | None = Field(default=None, max_length=300, pattern=r"\S")

    @model_validator(mode="after")
    def validate_execution(self):
        if sum(x is not None for x in (self.plan_id, self.campaign_ticket_id, self.execution_ticket_id)) > 1:
            raise ValueError("券商委托只关联一个计划编号")
        if self.independent_reason and (self.plan_id or self.campaign_ticket_id or self.execution_ticket_id):
            raise ValueError("独立手工委托的说明只适用于未关联票据的委托")
        if self.unrelated_campaign_reason and (self.campaign_ticket_id or self.execution_ticket_id
                                               or self.side != "buy" or not self.filled):
            raise ValueError("仅未关联建仓票据的已成交买单可说明与建仓无关")
        if self.filled > self.shares or (self.filled > 0) != (self.mean_price is not None):
            raise ValueError("成交份数或均价无效")
        if ((self.state == "filled") != (self.filled == self.shares)
                or (self.state == "partial" and self.filled == 0)
                or (self.state in {"submitted", "triggered", "rejected", "not_triggered"} and self.filled)):
            raise ValueError("成交数量与委托状态不一致")
        if self.state not in ACTIVE | {"filled"} and not self.reason:
            raise ValueError("已终止的委托需填写券商原因")
        times = [t for t in (self.submitted_at, self.triggered_at, self.finished_at) if t is not None]
        if times != sorted(times):
            raise ValueError("委托时间顺序无效")
        return self


class BrokerSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    observed_at: AwareDatetime
    source: str = Field(min_length=1, max_length=120)
    available_cash: float = Field(ge=0, allow_inf_nan=False)
    sellable: dict[str, int] = Field(max_length=3000)
    orders: list[BrokerOrder] = Field(max_length=5000)
    snapshot_kind: Literal["full", "incremental"] = "full"
    oco_supported: bool | None = None
    skipped_tickets: dict[str, str] = Field(default_factory=dict, max_length=3000)

    @model_validator(mode="after")
    def validate_snapshot(self):
        if any(len(code) != 6 or not code.isascii() or not code.isdigit() or n < 0
               for code, n in self.sellable.items()):
            raise ValueError("可卖份额需使用六位证券代码和非负整数")
        day = self.observed_at.astimezone(MARKET_ZONE).date()
        keys = {(_order_day(o.model_dump(), day), o.order_id) for o in self.orders}
        if len(keys) != len(self.orders):
            raise ValueError("快照含同一交易日的重复券商委托编号")
        if any(not re.fullmatch(closing_tickets.TICKET_PATTERN, key) or not why.strip() or len(why) > 300
               for key, why in self.skipped_tickets.items()):
            raise ValueError("未提交票据须提供有效的归档编号及原因")
        if any(t is not None and t > self.observed_at for o in self.orders
               for t in (o.submitted_at, o.triggered_at, o.finished_at)):
            raise ValueError("委托时间晚于快照")
        return self


def save_snapshot(conn, alias: str, snapshot: BrokerSnapshot, now: datetime | None = None) -> dict:
    lock_account(conn)
    ledger = conn.execute(text("SELECT start_date,asset_scope FROM real_account WHERE account_alias=:a FOR UPDATE"),
                         {"a": alias}).mappings().first()
    if ledger is None:
        raise LookupError("请先启用命名券商账本")
    now = now or datetime.now(MARKET_ZONE)
    if snapshot.observed_at > now:
        raise ValueError("券商快照来自未来")
    linked = {o.plan_id for o in snapshot.orders if o.plan_id is not None}
    plans = {p["id"]: p for p in conn.execute(text("""
        SELECT id,code,action,expires_on FROM trade_plan
        WHERE ledger_alias=:a AND kind='etf_real' AND id=ANY(:ids)
    """), {"a": alias, "ids": sorted(linked)}).mappings()} if linked else {}
    day = snapshot.observed_at.astimezone(MARKET_ZONE).date()
    if day < ledger["start_date"]:
        raise ValueError("券商快照早于账户启用日")
    # An order ID can repeat on a different execution day. Within one session it identifies one order.
    starts = [_order_day(order.model_dump(), day) for order in snapshot.orders]
    history = observed_order_evidence(conn, alias, min(starts), max(starts), until=now,
                                      filled_only=False, order_ids=[o.order_id for o in snapshot.orders]) if starts else {}
    for order, original_day in zip(snapshot.orders, starts, strict=True):
        old = history.get((original_day, order.order_id))
        if old:
            old_ref = closing_tickets.link(old) or old.get("plan_id")
            ref = order.campaign_ticket_id or order.execution_ticket_id or order.plan_id
            if (old["code"], old.get("asset_type", "etf"), old["side"], old["shares"]) != (
                order.code, order.asset_type, order.side, order.shares
            ) or (old_ref and ref and old_ref != ref):
                raise ValueError(f"委托 {order.order_id} 的标的、方向、数量或计划编号与历史快照不符")
        if ledger["asset_scope"] and order.asset_type != ledger["asset_scope"]:
            raise ValueError(f"委托 {order.order_id} 的资产类型与账本不一致")
        if ticket_id := order.campaign_ticket_id or order.execution_ticket_id:
            if ticket_id in snapshot.skipped_tickets:
                raise ValueError(f"已报告券商委托的票据 {ticket_id} 不能同时标为未提交")
            if error := closing_tickets.validate(conn, alias, ticket_id, order.code, order.asset_type, order.side,
                                                 original_day):
                raise ValueError(error)
        if order.plan_id is None:
            continue
        plan = plans.get(order.plan_id)
        if (plan is None or order.asset_type != "etf" or plan["code"] != order.code
                or plan["action"] not in ({"buy", "add"} if order.side == "buy" else {"reduce", "exit"})
                or plan["expires_on"] != original_day):
            raise ValueError(f"委托 {order.order_id} 的计划、账户、标的、方向或执行日不一致")
    if snapshot.skipped_tickets:
        if snapshot.observed_at.astimezone(MARKET_ZONE).time() < time(15):
            raise ValueError("选择不挂单的票据在收盘后随最终快照登记")
        valid_ids = set(conn.execute(text("""
            SELECT t.id FROM closing_execution_ticket t WHERE t.account_alias=:a AND t.valid_on=:d AND t.id=ANY(:ids)
            UNION ALL
            SELECT t.id FROM investment_ticket t JOIN investment_campaign c ON c.id=t.campaign_id
              WHERE c.account_alias=:a AND t.valid_on=:d AND t.id=ANY(:ids)
        """), {"a": alias, "d": day, "ids": list(snapshot.skipped_tickets)}).scalars())
        if valid_ids != set(snapshot.skipped_tickets):
            raise ValueError("未提交票据与账本或执行日不符")
    payload = snapshot.model_dump(mode="json", exclude={"observed_at"})
    params = {"a": alias, "ts": snapshot.observed_at, "payload": json.dumps(payload)}
    inserted = conn.execute(text("""
        INSERT INTO broker_execution_snapshot VALUES (:a,:ts,CAST(:payload AS jsonb))
        ON CONFLICT DO NOTHING RETURNING 1
    """), params).scalar()
    if not inserted:
        old = conn.execute(text("""
            SELECT payload FROM broker_execution_snapshot WHERE account_alias=:a AND observed_at=:ts
        """), params).scalar_one()
        # Canonicalize older snapshots that predate asset type and price fields.
        canonical = BrokerSnapshot.model_validate({**old, "observed_at": snapshot.observed_at})
        if canonical.model_dump(mode="json", exclude={"observed_at"}) != payload:
            raise ValueError("同一时刻已有内容不同的券商快照")
    return {"inserted": bool(inserted), "orders": len(snapshot.orders), "observed_at": snapshot.observed_at}


def review_ticket(plan: dict, snapshot: dict | None, now: datetime, max_age: int, fees: float,
                  *, filled_evidence=()) -> dict:
    if snapshot is None:
        return {"state": "missing", "issues": ["缺少券商盘中资金与委托快照"], "orders": []}
    payload = snapshot["payload"]
    observed = snapshot["observed_at"].astimezone(MARKET_ZONE)
    side = "buy" if plan["action"] in {"buy", "add"} else "sell"
    orders = [o for o in payload["orders"] if o["code"] == plan["code"]
              and o.get("asset_type", "etf") == "etf" and o["side"] == side]
    evidence = {o["order_id"]: o for o in orders}
    evidence.update((o["order_id"], o) for o in filled_evidence
                    if o["code"] == plan["code"] and o.get("asset_type", "etf") == "etf" and o["side"] == side)
    linked = [o for o in evidence.values() if o["plan_id"] == plan["id"]]
    shares = int(plan["remaining_shares"])
    limit = float(plan["entry_limit"] or 0)
    cash = payload["available_cash"]
    sellable = payload["sellable"].get(plan["code"])
    required = round(shares * limit + fees, 2) if side == "buy" else None
    issues = []
    market_now = now.astimezone(MARKET_ZONE)
    live = market_now.date().isoformat() == plan["execution_day"] and market_now.time() < time(15)
    if live and not 0 <= (now - observed).total_seconds() <= max_age:
        issues.append("券商资金与委托快照已过期")
    if any(o["state"] in ACTIVE for o in orders):
        issues.append("有同标的同方向未结束委托，请核对后再提交")
    if linked and sum(o["filled"] for o in linked) != (plan["filled_shares"] or 0):
        issues.append("券商累计成交与账本流水有差异")
    if live and any(o["filled"] and o["plan_id"] != plan["id"] for o in evidence.values()):
        issues.append("同标的成交待关联原委托，暂停再次提交")
    if required is not None and required > cash + 1e-8:
        issues.append("剩余买单含费金额超过券商可用资金")
    if side == "sell" and shares and (sellable is None or shares > sellable):
        issues.append("券商可卖份额不足或待提供")
    total_filled = sum(o["filled"] for o in linked)
    average = (sum(o["filled"] * o["mean_price"] for o in linked if o["filled"]) / total_filled
               if total_filled else None)
    return {"state": "blocked" if issues else "fresh", "issues": issues, "observed_at": observed,
            "source": payload["source"], "available_cash": cash, "sellable": sellable,
            "required_cash": required, "orders": orders, "average_price": average,
            "price_difference": average - limit if average is not None else None}


def snapshot_for_day(conn, alias, day, now):
    return conn.execute(text("""
        SELECT observed_at,payload FROM broker_execution_snapshot
        WHERE account_alias=:a AND observed_at<=:now
          AND observed_at >= (CAST(:day AS date)::timestamp AT TIME ZONE 'Asia/Shanghai')
          AND observed_at < ((CAST(:day AS date)+1)::timestamp AT TIME ZONE 'Asia/Shanghai')
        ORDER BY observed_at DESC LIMIT 1
    """), {"a": alias, "day": day, "now": now}).mappings().first()


def working_orders(conn, alias, day, snapshot, now):
    """An omitted working order is still an exposure until its terminal state is reported."""
    latest = snapshot["payload"]["orders"] if snapshot else []
    start = conn.execute(text("SELECT start_date FROM real_account WHERE account_alias=:a"), {"a": alias}).scalar()
    history = observed_order_evidence(conn, alias, start, day, until=now, filled_only=False, include_preexisting=True)
    observed_day = snapshot["observed_at"].astimezone(MARKET_ZONE).date() if snapshot else day
    reported = {(_order_day(o, observed_day), o["order_id"]): o for o in latest}
    orders = dict(reported)
    missing = set()
    for key, order in history.items():
        if order["state"] not in ACTIVE:
            if key in reported:
                orders[key] = order
        elif key not in reported:
            orders[key] = order
            missing.add(order["order_id"])
        elif reported[key]["state"] in ACTIVE:
            orders[key] = order
    return [{**order, "order_session": str(key[0])} for key, order in orders.items()], missing


def observed_order_evidence(conn, alias, start, end, *, orders=(), until=None, side=None, filled_only=True,
                            order_ids=None, by_fill_date=False, include_preexisting=False):
    """Keep positive broker evidence when a newer snapshot lists only active orders."""
    link_fields = ("campaign_ticket_id", "execution_ticket_id", "plan_id")

    def collect(result, orders, observed_day):
        for order in orders:
            if side and order["side"] != side:
                continue
            order_day = _order_day(order, observed_day)
            if order_day > end or (order_day < start and not (include_preexisting or by_fill_date)):
                continue
            key = (order_day, order["order_id"])
            old = result.get(key, {})
            row = dict(order)
            if (old and (old["state"] not in ACTIVE and order["state"] in ACTIVE
                         or old["filled"] > order["filled"])):
                row.update(state=old["state"], filled=old["filled"], mean_price=old.get("mean_price"))
            if linked := next((field for field in link_fields if old.get(field) is not None), None):
                row.update({field: old[linked] if field == linked else None for field in link_fields})
            for field in ("role", "operator", "trigger", "limit", "valid_on", "oco_group", "submitted_at", "triggered_at",
                          "independent_reason"):
                if row.get(field) is None and old.get(field) is not None:
                    row[field] = old[field]
            if not closing_tickets.link(row) and not row.get("unrelated_campaign_reason"):
                row["unrelated_campaign_reason"] = old.get("unrelated_campaign_reason")
            result[key] = row

    if start is None:
        return {}
    first_observation = start
    if by_fill_date:
        opened = conn.execute(text("SELECT start_date FROM real_account WHERE account_alias=:a"), {"a": alias}).scalar()
        first_observation = min(start, opened or start)
    lower = datetime.combine(first_observation, time.min, MARKET_ZONE)
    upper = until or datetime.combine(end, time.max, MARKET_ZONE)
    rows = conn.execute(text("""
        SELECT s.observed_at, o.value FROM broker_execution_snapshot s
        CROSS JOIN LATERAL jsonb_array_elements(s.payload->'orders') o(value)
        WHERE s.account_alias=:a AND s.observed_at BETWEEN :start AND :end
          AND (CAST(:side AS text) IS NULL OR o.value->>'side'=:side)
          AND (NOT :filter_ids OR o.value->>'order_id'=ANY(:ids))
        ORDER BY s.observed_at
    """), {"a": alias, "start": lower, "end": upper, "side": side,
              "filter_ids": order_ids is not None, "ids": order_ids or []})
    result = {}
    for observed_at, order in rows:
        collect(result, [order], observed_at.astimezone(MARKET_ZONE).date())
    collect(result, orders, end)
    return {key: order for key, order in result.items() if (not filled_only or order["filled"])
            and (not by_fill_date or start <= _order_day(order, key[0], by_fill_date=True) <= end)}


def observed_buy_fills(conn, alias, start, end, *, orders=(), until=None):
    return observed_order_evidence(conn, alias, start, end, orders=orders, until=until, side="buy")
