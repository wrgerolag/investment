"""The closing report stays readable even if the market database is unavailable."""

from datetime import date, datetime, time

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from loguru import logger
from sqlalchemy import text

from app.analysis.closing_report import deliver, load_report, reports_for_day, scoped_settings
from app.analysis.closing_review import live_review
from app.db import get_engine
from app.ledger.broker_review import MARKET_ZONE
from app.ledger.investment import Asset
from app.web.api import fail, ok

router = APIRouter(prefix="/api/closing-report")


@router.get("")
def get_closing_report(request: Request, day: date | None = None, asset: Asset | None = None):
    settings = scoped_settings(request.app.state.settings, asset)
    now = datetime.now(MARKET_ZONE)
    today = now.date()
    session = day or today
    report, context = reports_for_day(settings, session, include_blocked=True)
    execution = context if context and context["status"] in {"actions", "none"} else None
    waiting = context if context and execution is None else None
    phase = ("historical" if session < today else "upcoming" if session > today
             else "settlement" if now.time() >= time(15) else "live")
    live, issue = {}, None
    if (execution and phase == "live") or not context:
        try:
            with get_engine(settings).connect() as conn:
                if execution:
                    live = live_review(settings, conn, execution)
                else:
                    previous = conn.execute(text("""
                        SELECT (SELECT max(trade_date) FROM trade_calendar WHERE is_open AND trade_date<:day)
                        FROM trade_calendar WHERE trade_date=:day AND is_open
                    """), {"day": session}).scalar()
                    if previous:
                        prior = load_report(settings, previous)
                        blocked = prior and prior["status"] in {"account", "market", "failed", "missed"}
                        waiting = {**(prior or {}), "day": previous, "execution_day": session,
                                   "status": prior["status"] if blocked else "market",
                                   "messages": (prior["messages"] if blocked
                                                else ["缺少与本执行日匹配的归档日报，请核对决策日"])}
        except Exception as exc:
            logger.warning("执行日复核失败，日报仍可读取 {}", type(exc).__name__)
            if execution:
                issue = "执行日复核暂不可用"
    scheduler = getattr(request.app.state, "closing_scheduler", None)
    return ok(jsonable_encoder({"day": session, "report": report, "execution": execution, "live": live,
                                "execution_waiting": waiting, "execution_phase": phase,
                                "live_issue": issue, "delivery_time": settings.closing_report.delivery_time,
                                "web_delivery_running": bool(scheduler and scheduler.running
                                                             and scheduler.get_job("closing_delivery"))}))


@router.post("")
def refresh_closing_report(request: Request, day: date | None = None, asset: Asset | None = None):
    settings = scoped_settings(request.app.state.settings, asset)
    try:
        return ok(jsonable_encoder(deliver(settings, day, recover=bool(asset), asset=asset)))
    except ValueError as exc:
        return fail(400, "invalid_report_date", str(exc))
    except OSError as exc:
        logger.warning("收盘日报写入失败 {}", type(exc).__name__)
        return fail(503, "report_storage_unavailable", "日报目录暂不可写")
