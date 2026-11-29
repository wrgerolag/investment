"""API for the two independent investment books."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.data.calendar import TradingCalendar
from app.ledger import investment, store
from app.ledger.broker_review import MARKET_ZONE
from app.web.api_account import _respond

router = APIRouter(prefix="/api/investment")
Money = Annotated[Decimal, Field(ge=0, max_digits=16, decimal_places=2)]


class Opening(BaseModel):
    day: date
    cash: Money
    holdings: list[investment.OpeningHolding] = Field(default_factory=list, max_length=1000)
    preview: bool = False


class OpeningHoldings(BaseModel):
    holdings: list[investment.OpeningHolding] = Field(min_length=1, max_length=1000)
    preview: bool = True


class SplitImport(BaseModel):
    csv: str = Field(min_length=1, max_length=512_000)
    allocations: dict[str, dict[investment.Asset, Money]] = Field(default_factory=dict, max_length=5000)
    preview: bool = True
    reason: str | None = Field(default=None, max_length=500, pattern=r"\S")


class Finish(BaseModel):
    campaign_id: int = Field(gt=0)
    outcome: Literal["completed", "cancelled"]
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")


class MergeTranches(BaseModel):
    campaign_id: int = Field(gt=0)
    expected_tranches: int = Field(ge=2, le=12)
    tranches: int = Field(ge=1, le=11)
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")


class RetireTarget(BaseModel):
    campaign_id: int = Field(gt=0)
    code: str = Field(pattern=r"^[0-9]{6}$")
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")


@router.post("/split-import")
def split_import(request: Request, payload: SplitImport):
    return _respond(request, investment.split_import, source=payload.csv, allocations=payload.allocations,
                    preview=payload.preview, reason=payload.reason,
                    operation=None if payload.preview else ("ledger_import", None))


@router.get("/{asset}")
def get_book(request: Request, asset: investment.Asset):
    now = datetime.now(MARKET_ZONE)
    today = now.date()

    def read(conn):
        info = investment.state_for_asset(conn, asset, today, trading=request.app.state.settings.trading)
        if info["book"]:
            calendar = TradingCalendar.from_database(conn.engine, today=today)
            campaign = info["campaign"]
            ledger = info["book"]
            earliest = today + timedelta(days=now.time() >= time(15))
            ledger_start = ledger["start_date"]
            if campaign:
                info["effective_start"] = investment.effective_start(
                    calendar, campaign["requested_day"], campaign["created_at"], ledger_start=ledger_start)
            requested = max(earliest, campaign["requested_day"]) if campaign and campaign["state"] == "open" else earliest
            session = investment.effective_start(calendar, requested, ledger_start=ledger_start)
            decision = calendar.prev_trading_day(session) if session else None
            if decision:
                locks = store.load_day_locks(conn, ledger["account_alias"], decision, decision)
                snapshots = store.load_snapshots(conn, ledger["account_alias"], decision, decision, reconciled_only=True)
                ready = bool(locks and locks[0]["broker_available_cash"] is not None
                             and snapshots and snapshots[0]["status"] == "complete")
                info["next_start"] = {"session": session, "decision_day": decision, "reconciled": ready}
        return info

    return _respond(request, read)


@router.post("/{asset}/book")
def start_book(request: Request, asset: investment.Asset, payload: Opening):
    return _respond(request, investment.setup, asset=asset, **payload.model_dump(exclude={"holdings"}),
                    holdings=payload.holdings)


@router.post("/{asset}/opening-holdings")
def record_opening_holdings(request: Request, asset: investment.Asset, payload: OpeningHoldings):
    return _respond(request, investment.opening_holdings, asset=asset, holdings=payload.holdings, preview=payload.preview)


@router.post("/{asset}/campaign")
def start_campaign(request: Request, asset: investment.Asset, payload: investment.CampaignSettings):
    return _respond(request, investment.create_campaign, asset=asset, config=payload)


@router.post("/{asset}/campaign/merge-tranches")
def merge_tranches(request: Request, asset: investment.Asset, payload: MergeTranches):
    return _respond(request, investment.merge_tranches, asset=asset, **payload.model_dump())


@router.post("/{asset}/campaign/review-target")
def review_target(request: Request, asset: investment.Asset, payload: RetireTarget):
    return _respond(request, investment.retire_target, asset=asset, **payload.model_dump())


@router.post("/{asset}/campaign/finish")
def close_campaign(request: Request, asset: investment.Asset, payload: Finish):
    return _respond(request, investment.finish_campaign, asset=asset, **payload.model_dump())
