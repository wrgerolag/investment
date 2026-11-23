"""daily_bars.asset_type（031-034）：回填映射、000905 双序列、写入路径。

为什么这些断言必须存在
----------------------
`asset_type` 不能从 `adjust` 反推：000905 的 `none` 是指数、`qfq` 是厦门港务
股票。任何"只按 code 取行情"的路径都会把两套序列（收盘 6,000 量级 vs 个位数）
混在一起，而且不会报错——只会悄悄算错收益、市值和情绪因子。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.config import AppSettings
from app.models import daily_bars


def test_model_asset_type_is_fail_closed() -> None:
    """模型列必须 NOT NULL、且**没有**数据库默认值（034 的语义）。

    有默认值的话，写入路径漏带 asset_type 会静默落成 stock；
    没有默认值时 PostgreSQL 直接报 NOT NULL，问题在第一次写入就暴露。
    """
    column = daily_bars.c.asset_type
    assert column.nullable is False
    assert column.server_default is None
    names = {c.name for c in daily_bars.constraints}
    assert "ck_daily_bars_asset_type" in names
    assert "ck_daily_bars_asset_type_not_null" in names


def test_bar_rows_carry_asset_type() -> None:
    """同步写入的每一行都必须显式带 asset_type。"""
    from app.data.sources.base import DailyBar
    from app.data.sync import DataSynchronizer

    bars = [
        DailyBar(code="159915", trade_date=date(2026, 11, 19), close=3.2, adjust="qfq"),
        DailyBar(code="000905", trade_date=date(2026, 11, 19), close=7.73, adjust="qfq"),
    ]
    rows = DataSynchronizer._bar_rows(bars, "qfq", "etf")
    assert [row["asset_type"] for row in rows] == ["etf", "etf"]


def _frame(close: float) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "trade_date": [date(2026, 11, 18), date(2026, 11, 19)],
            "open": [close, close],
            "high": [close, close],
            "low": [close, close],
            "close": [close, close],
            "volume": [1.0, 1.0],
            "amount": [1.0, 1.0],
        }
    )


class TestDualSeries000905:
    """同一 code 的两套序列必须按 asset_type 分别取到。"""

    def test_load_price_frame_uses_asset_type(self, settings: AppSettings, monkeypatch) -> None:
        from app.analysis import prices

        seen: list[dict] = []

        def fake_read_df(stmt, params=None, engine=None):
            seen.append(dict(params or {}))
            # 指数收盘六千量级，股票个位数
            return _frame(6251.9578 if params["asset_type"] == "index" else 7.73)

        monkeypatch.setattr(prices, "read_df", fake_read_df)

        index_frame = prices.load_price_frame(
            settings, "000905", adjust="none", asset_type="index"
        )
        stock_frame = prices.load_price_frame(
            settings, "000905", adjust="qfq", asset_type="stock"
        )

        assert seen[0]["asset_type"] == "index"
        assert seen[1]["asset_type"] == "stock"
        assert float(index_frame["close"].iloc[-1]) > 1000
        assert float(stock_frame["close"].iloc[-1]) < 100


@pytest.mark.integration
class TestBackfillMapping:
    """在真实 PostgreSQL 上复算 032 的映射断言（需 RUN_DB_TESTS=1）。"""

    @pytest.fixture
    def pg_engine(self, settings: AppSettings, db_enabled: bool):
        if not db_enabled:
            pytest.skip("未开启数据库测试（设置 RUN_DB_TESTS=1）")
        from app.db import dispose, ensure_database, get_engine, run_migrations

        ensure_database(settings.database)
        engine = get_engine(settings, fresh=True)
        run_migrations(engine, settings=settings)
        yield engine
        dispose()

    @staticmethod
    def _mismatches(engine) -> int:
        from sqlalchemy import text

        sql = text(
            """
            WITH reg AS (
                SELECT code, asset_type FROM instruments
                UNION
                SELECT code, asset_type FROM universe
            ), core AS (
                SELECT code,
                       array_agg(DISTINCT asset_type ORDER BY asset_type)
                           FILTER (WHERE asset_type <> 'fund') AS types
                FROM reg GROUP BY code
            ), m AS (
                SELECT code, types[1]::varchar AS asset_type, NULL::varchar AS adjust
                FROM core WHERE array_length(types, 1) = 1
                UNION ALL
                SELECT * FROM (VALUES
                    ('T000905', 'index', 'none'),
                    ('T000905', 'stock', 'qfq')
                ) AS e(code, asset_type, adjust)
            )
            SELECT count(*)
            FROM daily_bars b LEFT JOIN m
              ON m.code = b.code AND (m.adjust IS NULL OR m.adjust = b.adjust)
            WHERE b.code LIKE 'T%'
              AND (m.code IS NULL OR b.asset_type IS DISTINCT FROM m.asset_type)
            """
        )
        with engine.connect() as conn:
            return int(conn.execute(sql).scalar() or 0)

    def test_mapping_matches_and_detects_drift(self, pg_engine) -> None:
        from sqlalchemy import text

        with pg_engine.begin() as conn:
            conn.execute(
                text("DELETE FROM daily_bars WHERE code LIKE 'T%'")
            )
            conn.execute(text("DELETE FROM instruments WHERE code LIKE 'T%'"))
            conn.execute(text("DELETE FROM universe WHERE code LIKE 'T%'"))
            conn.execute(
                text(
                    "INSERT INTO instruments (code, asset_type, name, tradable) VALUES "
                    "('T000001','stock','测试股票',TRUE),"
                    "('T510300','etf','测试ETF',TRUE),"
                    "('T000905','stock','厦门港务',TRUE)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO universe (code, asset_type) VALUES "
                    "('T000905','index'), ('T399001','index')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO daily_bars "
                    "(code, trade_date, close, adjust, asset_type) VALUES "
                    "('T000001', DATE '2026-11-19', 10.0, 'qfq', 'stock'),"
                    "('T510300', DATE '2026-11-19', 4.0, 'qfq', 'etf'),"
                    "('T000905', DATE '2026-11-19', 6251.95, 'none', 'index'),"
                    "('T000905', DATE '2026-11-18', 7.73, 'qfq', 'stock'),"
                    "('T399001', DATE '2026-11-19', 10000.0, 'none', 'index')"
                )
            )

        assert self._mismatches(pg_engine) == 0

        # 把 000905 的指数行改成 stock：映射断言必须能发现
        with pg_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE daily_bars SET asset_type='stock' "
                    "WHERE code='T000905' AND adjust='none'"
                )
            )
        assert self._mismatches(pg_engine) == 1

        with pg_engine.begin() as conn:
            conn.execute(text("DELETE FROM daily_bars WHERE code LIKE 'T%'"))
            conn.execute(text("DELETE FROM instruments WHERE code LIKE 'T%'"))
            conn.execute(text("DELETE FROM universe WHERE code LIKE 'T%'"))
