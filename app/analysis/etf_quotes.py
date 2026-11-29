"""Read an optional timestamped market snapshot supplied by a data provider."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import text


class EtfQuote(BaseModel):
    source: str = Field(min_length=1)
    quoted_at: AwareDatetime
    bid: float = Field(gt=0, allow_inf_nan=False)
    ask: float = Field(gt=0, allow_inf_nan=False)
    iopv: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    iopv_at: AwareDatetime | None = None
    halted: bool | None = None
    creation_allowed: bool | None = None
    redemption_allowed: bool | None = None


class QuoteBatch(BaseModel):
    quotes: dict[str, EtfQuote] = Field(min_length=1, max_length=3000)


def save_quotes(conn, alias, quotes):
    from app.ledger.broker_review import MARKET_ZONE

    account = conn.execute(text("SELECT start_date FROM real_account WHERE account_alias=:a FOR UPDATE"),
                           {"a": alias}).mappings().first()
    if not account:
        raise LookupError("请先启用账本")
    now = datetime.now(MARKET_ZONE)
    inserted = 0
    for code, quote in quotes.items():
        if len(code) != 6 or not code.isascii() or not code.isdigit():
            raise ValueError("盘中报价须以六位标的代码索引")
        if (quote.quoted_at > now or quote.quoted_at.astimezone(MARKET_ZONE).date() < account["start_date"]
                or (quote.iopv_at is not None and quote.iopv_at > now) or quote.ask < quote.bid):
            raise ValueError(f"{code} 的盘口或估值时间无效")
        args = {"a": alias, "code": code, "at": quote.quoted_at, "payload": quote.model_dump_json()}
        new = conn.execute(text("""
            INSERT INTO closing_quote_snapshot (account_alias,code,quoted_at,payload)
            VALUES (:a,:code,:at,CAST(:payload AS jsonb)) ON CONFLICT DO NOTHING RETURNING 1
        """), args).scalar()
        if not new:
            previous = conn.execute(text("""
                SELECT payload FROM closing_quote_snapshot WHERE account_alias=:a AND code=:code AND quoted_at=:at
            """), args).scalar_one()
            if EtfQuote.model_validate(previous) != quote:
                raise ValueError(f"{code} 同一报价时间已有内容不同的记录")
        inserted += bool(new)
    return {"inserted": inserted, "total": len(quotes)}


def account_quotes(conn, alias, codes, now):
    if not codes:
        return {}
    return dict(conn.execute(text("""
        SELECT DISTINCT ON (code) code,payload FROM closing_quote_snapshot
        WHERE account_alias=:alias AND code=ANY(:codes) AND quoted_at<=:now
        ORDER BY code,quoted_at DESC
    """), {"alias": alias, "codes": sorted(set(codes)), "now": now}).all())


def review_quote(path: Path, code: str, now: datetime, max_age: int, *, require_iopv: bool = True,
                 uploaded=None) -> dict:
    upload = EtfQuote.model_validate(uploaded) if uploaded is not None else None
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(snapshot, dict):
            raise ValueError("expected an object keyed by ETF code")
        row = snapshot.get(code)
        quote = EtfQuote.model_validate(row) if row is not None else None
    except FileNotFoundError:
        quote = None
    except (OSError, ValueError):
        if not upload:
            return {"state": "invalid_snapshot", "issues": ["行情快照无法读取，请在券商复核"]}
        quote = None
    if upload and (quote is None or upload.quoted_at >= quote.quoted_at or quote.quoted_at > now):
        quote = upload
    if quote is None:
        return {"state": "manual", "issues": ["缺少盘中快照，请在券商核对价差、溢价、停牌及申赎状态"]}

    data = {"quoted_at": quote.quoted_at, "source": quote.source, "halted": quote.halted,
            "bid": quote.bid, "ask": quote.ask, "iopv": quote.iopv,
            "creation_allowed": quote.creation_allowed, "redemption_allowed": quote.redemption_allowed}
    deadline = quote.quoted_at + timedelta(seconds=max_age)
    if require_iopv and quote.iopv_at:
        deadline = min(deadline, quote.iopv_at + timedelta(seconds=max_age))
    data["expires_at"] = deadline
    age = (now - quote.quoted_at).total_seconds()
    if not 0 <= age <= max_age:
        return {**data, "state": "blocked", "issues": ["盘中行情已过期或时间异常"]}
    if quote.ask < quote.bid:
        return {**data, "state": "blocked", "issues": ["盘中买卖报价异常"]}
    midpoint = quote.bid + (quote.ask - quote.bid) / 2
    data["spread"] = (quote.ask - quote.bid) / midpoint
    data["iopv_at"] = quote.iopv_at
    issues = []
    if quote.halted:
        issues.append("行情快照显示停牌")
    if not require_iopv:
        if issues:
            return {**data, "state": "blocked", "issues": issues}
        if quote.halted is None:
            return {**data, "state": "manual", "issues": ["请在券商补查停复牌状态"]}
        return {**data, "state": "fresh", "issues": []}
    if quote.creation_allowed is False or quote.redemption_allowed is False:
        issues.append("行情快照显示基金申赎受限")
    if quote.iopv_at is not None and not 0 <= (now - quote.iopv_at).total_seconds() <= max_age:
        issues.append("IOPV 估值已过期或时间异常")
    if issues:
        return {**data, "state": "blocked", "issues": issues}
    if quote.iopv is None or quote.iopv_at is None:
        return {**data, "state": "manual", "issues": ["缺少有效 IOPV，请在券商核对溢价"]}
    premium = midpoint / quote.iopv - 1
    if not math.isfinite(premium):
        return {**data, "state": "blocked", "issues": ["IOPV 或盘中买卖报价异常"]}
    data["premium"] = premium
    if quote.halted is None or quote.creation_allowed is None or quote.redemption_allowed is None:
        return {**data, "state": "manual", "issues": ["请在券商补查停复牌或申赎状态"]}
    return {**data, "state": "fresh", "issues": []}


def ticket_quote_issues(quote, ticket, settings):
    """Apply direction-specific price controls to a verified quote."""
    if quote["state"] != "fresh":
        return list(quote.get("issues", []))
    if "spread" not in quote:
        return ["盘中报价缺少可核验的买卖价差"]
    etf = ticket["asset_type"] == "etf"
    cfg = settings.closing_report
    rule = cfg.quote_guard_overrides.get(ticket["code"], cfg.etf_quote_guard if etf else cfg.stock_quote_guard)
    safe_exit = ticket["side"] == "sell" and ticket["role"] in {"protection_stop", "exit"}
    issues = []
    if quote["spread"] > rule.max_spread:
        issues.append(f"买卖价差 {quote['spread']:.2%} 超过阈值 {rule.max_spread:.2%}")
    if ticket["side"] == "buy" and quote["ask"] > ticket["limit"]:
        issues.append("当前卖一高于买入限价，请等价格恢复或重新核对票据")
    if ticket["side"] == "sell" and ticket["role"] != "take_profit" and quote["bid"] < ticket["limit"]:
        issues.append("当前买一低于卖出限价，持仓仍有未覆盖风险")
    if etf and not safe_exit and quote.get("iopv"):
        if ticket["side"] == "buy":
            premium = max(quote["ask"], ticket["limit"]) / quote["iopv"] - 1
            if premium > rule.max_buy_premium:
                issues.append(f"卖一或委托限价相对 IOPV 的最高溢价 {premium:.2%} 超过阈值 {rule.max_buy_premium:.2%}")
        else:
            discount = 1 - min(quote["bid"], ticket["limit"]) / quote["iopv"]
            if discount > rule.max_sell_discount:
                issues.append(f"买一或委托限价相对 IOPV 的最大折价 {discount:.2%} 超过阈值 {rule.max_sell_discount:.2%}")
    return issues
