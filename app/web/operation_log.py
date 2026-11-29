"""Durable attempts for retryable market, ledger and plan operations."""

from loguru import logger
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.db import DatabaseUnavailable, get_engine


def begin(settings, operation, alias=None, first=None, last=None):
    try:
        with get_engine(settings).begin() as conn:
            return conn.execute(text("""
                INSERT INTO operation_attempt(operation,account_alias,first_day,last_day)
                VALUES (:op,:alias,:first,:last) RETURNING id
            """), {"op": operation, "alias": alias, "first": first, "last": last}).scalar_one()
    except (DatabaseUnavailable, SQLAlchemyError) as exc:
        logger.warning("运维记录启动失败 {} {}", operation, type(exc).__name__)
        return None


def finish(settings, job_id, status, reason=None, first=None, last=None):
    if job_id is None:
        return
    try:
        with get_engine(settings).begin() as conn:
            conn.execute(text("""
                UPDATE operation_attempt SET finished_at=now(),status=:status,reason=:reason,
                  first_day=COALESCE(:first,first_day),last_day=COALESCE(:last,last_day) WHERE id=:id
            """), {"id": job_id, "status": status, "reason": str(reason)[:600] if reason else None,
                   "first": first, "last": last})
    except (DatabaseUnavailable, SQLAlchemyError) as exc:
        logger.warning("运维记录结束失败 {} {}", job_id, type(exc).__name__)


def recent(conn):
    return [dict(row) for row in conn.execute(text("""
        SELECT id,operation,account_alias,first_day,last_day,status,reason,started_at,finished_at
        FROM operation_attempt ORDER BY started_at DESC,id DESC LIMIT 50
    """)).mappings()]
