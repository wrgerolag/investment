"""数据体检用例（SQLite 内存库）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import create_engine, text

from app.data.health import collect, write_report
from app.models import (
    adj_factor_build,
    adj_factor_step,
    daily_bars,
    instrument_delistings,
    instruments,
    metadata,
    sync_state,
    trade_calendar,
)

TRADING_DAYS = (
    "2026-11-02",
    "2026-11-03",
    "2026-11-04",
    "2026-11-05",
    "2026-11-06",
    "2026-11-09",
    "2026-11-10",
    "2026-11-11",
    "2026-11-12",
    "2026-11-13",
    "2026-11-16",
    "2026-11-17",
    "2026-11-18",
    "2026-11-19",
    "2026-11-20",
    "2026-11-23",
    "2026-11-24",
    "2026-11-25",
)


def _engine():
    engine = create_engine("sqlite://")
    metadata.create_all(
        tables=[
            instruments,
            daily_bars,
            trade_calendar,
            adj_factor_step,
            adj_factor_build,
            sync_state,
            instrument_delistings,
        ],
        bind=engine,
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into instruments (code, asset_type, status, lifecycle_status) "
                "values ('600000', 'stock', 'active', 'active')"
            )
        )
        for day in TRADING_DAYS:
            conn.execute(
                text("insert into trade_calendar (trade_date, is_open) values (:d, 1)"),
                {"d": day},
            )
        conn.execute(
            text(
                "insert into daily_bars (code, asset_type, trade_date, adjust, close) values "
                "('600000', 'stock', '2026-11-24', 'none', 10.0), "
                "('600000', 'stock', '2026-11-25', 'none', 10.2)"
            )
        )
    return engine


def _collect(engine):
    return collect(engine=engine, now=datetime(2026, 11, 25, 16, 0), since_days=10)


def test_clean_day_is_ok():
    summary = _collect(_engine())
    assert summary["verdict"] == "ok", summary["issues"]
    assert summary["coverage"]["stock"]["ratio"] == 1.0
    assert summary["anomalies"]["count"] == 0


def test_price_jump_without_factor_step_is_warn():
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(
            text(
                "update daily_bars set close = 20.0 "
                "where code = '600000' and trade_date = '2026-11-25'"
            )
        )
    summary = _collect(engine)
    assert summary["verdict"] == "warn"
    assert summary["anomalies"]["unresolved_count"] == 1
    assert any("没有因子阶梯" in issue for issue in summary["issues"])


def test_factor_step_resolves_anomaly():
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(
            text(
                "update daily_bars set close = 20.0 "
                "where code = '600000' and trade_date = '2026-11-25'"
            )
        )
        conn.execute(
            text(
                "insert into adj_factor_step (code, asset_type, trade_date, hfq_factor) "
                "values ('600000', 'stock', '2026-11-25', 2.0)"
            )
        )
    summary = _collect(engine)
    assert summary["anomalies"]["count"] == 1
    assert summary["anomalies"]["unresolved_count"] == 0
    assert summary["verdict"] == "ok"


def test_stale_code_is_reported():
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into instruments (code, asset_type, status, lifecycle_status) "
                "values ('600001', 'stock', 'active', 'active')"
            )
        )
        conn.execute(
            text(
                "insert into daily_bars (code, asset_type, trade_date, adjust, close) "
                "values ('600001', 'stock', '2026-11-10', 'none', 5.0)"
            )
        )
    summary = _collect(engine)
    stale = [item for item in summary["stale"] if item.get("lag")]
    assert [item["code"] for item in stale] == ["600001"]
    assert stale[0]["lag"] == 11
    assert any("落后" in issue for issue in summary["issues"])


def test_bse_stock_excluded_from_coverage():
    """北交所标的不参与交易，也不该把覆盖率拖到 98% 以下。"""
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into instruments (code, asset_type, status, lifecycle_status) "
                "values ('920001', 'stock', 'active', 'active')"
            )
        )
    summary = _collect(engine)
    assert summary["coverage"]["stock"]["active"] == 1
    assert summary["coverage"]["stock"]["excluded_bse"] == 1
    assert summary["coverage"]["stock"]["ratio"] == 1.0
    assert summary["stale"] == []
    assert summary["verdict"] == "ok"


def test_b_share_excluded_from_delisted_coverage():
    """B 股是外币计价，退市后没有人民币日线也不算「退市覆盖缺口」。"""
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into instruments (code, asset_type, status, lifecycle_status, delist_date) "
                "values ('900951', 'stock', 'delisted', 'delisted', '2020-08-28')"
            )
        )
    summary = _collect(engine)
    assert summary["delisted"]["excluded_b_share"] == 1
    assert summary["delisted"]["missing_count"] == 0
    assert summary["verdict"] == "ok"


def test_delisted_coverage_counts_codes_outside_instrument_master_once():
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO instrument_delistings (code, delist_date, source) VALUES "
                          "('600001', '2025-06-06', 'test'), ('600002', '2025-06-06', 'test')"))
        conn.execute(text("INSERT INTO instruments (code, asset_type, status, lifecycle_status) VALUES "
                          "('600001', 'stock', 'delisted', 'delisted')"))
    result = _collect(engine)["delisted"]
    assert result["total"] == result["missing_count"] == 2
    assert {row["code"] for row in result["missing"]} == {"600001", "600002"}


def test_write_report_creates_markdown_and_json(tmp_path):
    summary = _collect(_engine())
    md_path, json_path = write_report(summary, out_dir=tmp_path, now=datetime(2026, 11, 25, 16, 0))
    assert md_path.exists() and json_path.exists()
    text_body = md_path.read_text(encoding="utf-8")
    assert "数据体检 2026-11-25T16:00:00" in text_body
    assert "覆盖率" in text_body
