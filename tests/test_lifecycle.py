"""生命周期刷新用例（SQLite 内存库 + 纯函数判定）。"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
from sqlalchemy import create_engine, text

from app.data.lifecycle import classify, is_due, refresh_lifecycle, save_delistings
from app.models import daily_bars, instrument_delistings, instruments, metadata, universe


def _engine():
    engine = create_engine("sqlite://")
    metadata.create_all(
        tables=[instruments, daily_bars, universe, instrument_delistings], bind=engine
    )
    return engine


def _instrument(engine, code: str, asset_type: str = "stock") -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into instruments (code, asset_type, status) "
                "values (:code, :asset_type, 'active')"
            ),
            {"code": code, "asset_type": asset_type},
        )


def _bar(engine, code: str, trade_date: date, asset_type: str = "stock") -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into daily_bars (code, asset_type, trade_date, adjust, close) "
                "values (:code, :asset_type, :trade_date, 'none', 1.0)"
            ),
            {"code": code, "asset_type": asset_type, "trade_date": trade_date},
        )


class TestClassify:
    def test_exchange_delist_wins(self):
        status, source, delist = classify(
            asset_type="stock",
            listing_delist_date=date(2009, 12, 29),
            last_bar=date(2020, 1, 2),
            market_last=date(2026, 11, 25),
        )
        assert (status, source, delist) == ("delisted", "exchange_delist_list", date(2009, 12, 29))

    def test_etf_unlisted_before_recency(self):
        assert classify(
            asset_type="etf", is_unlisted=True, last_bar=None, market_last=date(2026, 11, 25)
        )[0] == "unlisted"

    def test_etf_liquidated_after_120_days(self):
        status, source, delist = classify(
            asset_type="etf",
            last_bar=date(2026, 1, 2),
            market_last=date(2026, 11, 25),
        )
        assert (status, source, delist) == ("liquidated", "last_bar_inference", date(2026, 1, 2))

    def test_recent_bar_is_active(self):
        assert classify(
            asset_type="stock", last_bar=date(2026, 11, 20), market_last=date(2026, 11, 25)
        )[:2] == ("active", "bar_recency")

    def test_no_bar_is_unknown(self):
        assert classify(asset_type="stock", market_last=date(2026, 11, 25))[:2] == (
            "unknown",
            "no_recent_bar",
        )

    def test_string_dates_are_accepted(self):
        assert classify(
            asset_type="stock",
            listing_delist_date="2009-12-29",
            market_last="2026-11-25",
        )[0] == "delisted"


class TestRefresh:
    def test_refresh_uses_raw_bars_per_asset_type(self):
        engine = _engine()
        _instrument(engine, "000001", "stock")
        _instrument(engine, "000001", "index")
        _instrument(engine, "000300", "index")
        _instrument(engine, "600001", "stock")
        _bar(engine, "000001", date(2026, 11, 25), "stock")
        _bar(engine, "000001", date(2020, 1, 2), "index")
        _bar(engine, "000300", date(2026, 11, 24), "index")
        save_delistings(
            engine,
            pd.DataFrame(
                [
                    {
                        "code": "600001",
                        "name": "邯郸钢铁",
                        "exchange": "SH",
                        "list_date": date(1998, 1, 22),
                        "delist_date": date(2009, 12, 29),
                    }
                ]
            ),
        )

        summary = refresh_lifecycle(engine, offline=True, force=True)

        with engine.connect() as conn:
            rows = {
                (r[0], r[1]): (r[2], str(r[3]) if r[3] else None)
                for r in conn.execute(
                    text(
                        "select code, asset_type, lifecycle_status, delist_date from instruments"
                    )
                )
            }
        assert rows[("000001", "stock")][0] == "active"
        # 同一代码的指数行只有 2020 年的日线：不能借用股票（或别的指数）的最近日期
        assert rows[("000001", "index")][0] == "unknown"
        assert rows[("000300", "index")][0] == "active"
        assert rows[("600001", "stock")] == ("delisted", "2009-12-29")
        assert summary["counts"]["delisted"] == 1

    def test_second_run_within_week_is_skipped(self):
        engine = _engine()
        _instrument(engine, "600000", "stock")
        _bar(engine, "600000", date(2026, 11, 25))
        refresh_lifecycle(engine, offline=True, force=True, now=datetime(2026, 11, 25, 16, 0))

        due, checked = is_due(engine, today=date(2026, 11, 27))
        assert due is False and checked is not None

        summary = refresh_lifecycle(engine, offline=True)
        assert summary["status"] == "skipped"

        due_later, _ = is_due(engine, today=date(2026, 12, 5))
        assert due_later is True
