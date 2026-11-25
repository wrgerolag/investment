"""每日补数（`app/data/daily_fill.py`）的离线测试。

不打网络：只测纯函数（时点守卫、快照行转换、交易所推断）。
"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytest

from app.data import daily_fill


class TestResolveDay:
    def test_rejects_history(self) -> None:
        """历史缺口没有历史快照可补，必须明确拒绝而不是静默返回空。"""
        with pytest.raises(ValueError, match="快照只覆盖当天"):
            daily_fill.resolve_day(date(2026, 11, 20), datetime(2026, 11, 25, 16, 0))

    def test_rejects_before_close(self) -> None:
        """15:05 之前快照是盘中价，默认拒绝落库。"""
        with pytest.raises(ValueError, match="收盘"):
            daily_fill.resolve_day(None, datetime(2026, 11, 25, 14, 0))

    def test_force_allows_intraday(self) -> None:
        assert daily_fill.resolve_day(None, datetime(2026, 11, 25, 14, 0), force=True) == date(2026, 11, 25)

    def test_defaults_to_today_after_close(self) -> None:
        assert daily_fill.resolve_day(None, datetime(2026, 11, 25, 15, 30)) == date(2026, 11, 25)
        # 恰好等于 CLOSE_READY 也应放行（边界不挡）。
        assert daily_fill.resolve_day(None, datetime(2026, 11, 25, 15, 5)) == date(2026, 11, 25)


class TestSpotRows:
    @staticmethod
    def _frame() -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "code": "sz000001",
                    "name": "平安银行",
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.9,
                    "close": 10.2,
                    "volume": 1_000_000.0,
                    "amount": 10_000_000.0,
                    "pct_chg": 1.2,
                },
                {  # 停牌：快照里还在，但成交量为 0
                    "code": "000002",
                    "open": 8.0,
                    "high": 8.0,
                    "low": 8.0,
                    "close": 8.0,
                    "volume": 0.0,
                    "amount": 0.0,
                    "pct_chg": 0.0,
                },
                {  # B 股
                    "code": "200002",
                    "open": 5.0,
                    "high": 5.0,
                    "low": 5.0,
                    "close": 5.0,
                    "volume": 100.0,
                    "amount": 500.0,
                    "pct_chg": 0.0,
                },
                {  # 场内基金
                    "code": "510300",
                    "open": 4.0,
                    "high": 4.0,
                    "low": 4.0,
                    "close": 4.0,
                    "volume": 100.0,
                    "amount": 400.0,
                    "pct_chg": 0.0,
                },
                {  # 北交所（920 开头，不能被当成沪市 B 股）
                    "code": "bj920001",
                    "open": 9.0,
                    "high": 9.0,
                    "low": 9.0,
                    "close": 9.0,
                    "volume": 100.0,
                    "amount": 900.0,
                    "pct_chg": 0.0,
                },
                {  # 非法代码
                    "code": "BAD",
                    "open": 1.0,
                    "high": 1.0,
                    "low": 1.0,
                    "close": 1.0,
                    "volume": 1.0,
                    "amount": 1.0,
                    "pct_chg": 0.0,
                },
            ]
        )

    def test_normalizes_and_filters(self) -> None:
        rows = daily_fill.spot_rows(self._frame(), date(2026, 11, 25))
        assert [row["code"] for row in rows] == ["000001", "920001"]
        row = rows[0]
        assert row["asset_type"] == "stock"
        assert row["trade_date"] == date(2026, 11, 25)
        assert row["adjust"] == "none"
        assert row["source"] == daily_fill.SPOT_SOURCE
        assert row["open"] == pytest.approx(10.0)
        assert row["close"] == pytest.approx(10.2)
        assert row["high"] >= row["close"]
        assert row["low"] <= row["close"]
        assert row["amount"] == pytest.approx(10_000_000.0)

    def test_empty_frame_returns_empty(self) -> None:
        assert daily_fill.spot_rows(pd.DataFrame(), date(2026, 11, 25)) == []

    def test_missing_price_parts_fall_back_to_close(self) -> None:
        """新股/尾盘停牌可能没有开高低，缺失字段用收盘价兜底而不是 NaN 入库。"""
        frame = pd.DataFrame(
            [{"code": "600519", "close": 100.0, "volume": 10.0, "open": None, "high": None, "low": None, "amount": None}]
        )
        rows = daily_fill.spot_rows(frame, date(2026, 11, 25))
        assert rows[0]["open"] == rows[0]["high"] == rows[0]["low"] == pytest.approx(100.0)
        assert rows[0]["amount"] == pytest.approx(0.0)


class TestMarketOf:
    def test_exchange_prefixes(self) -> None:
        assert daily_fill.market_of("600519") == "SH"
        assert daily_fill.market_of("000001") == "SZ"
        assert daily_fill.market_of("300750") == "SZ"
        assert daily_fill.market_of("430047") == "BJ"
        assert daily_fill.market_of("830799") == "BJ"
        # 920 开头是北交所，不是沪市 B 股（900 开头才是）。
        assert daily_fill.market_of("920001") == "BJ"
        assert daily_fill.market_of("900901") == "SH"
        assert daily_fill.market_of("abcdef") is None


# ---------------------------------------------------------------------------
# fill_day 集成（sqlite，不联网）
# ---------------------------------------------------------------------------


class _Calendar:
    def __init__(self, trading: bool = True) -> None:
        self.trading = trading

    def is_trading_day(self, day: date) -> bool:
        return self.trading


def _sqlite_engine():
    from sqlalchemy import create_engine

    from app.models import (
        adj_factor_build,
        adj_factor_step,
        daily_bars,
        instrument_delistings,
        instruments,
        metadata,
        sync_state,
        universe,
    )

    engine = create_engine("sqlite://")
    metadata.create_all(
        engine,
        tables=[
            daily_bars,
            instruments,
            sync_state,
            adj_factor_step,
            adj_factor_build,
            universe,
            instrument_delistings,
        ],
    )
    return engine


def _spot_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"code": "sh600000", "close": 10.6, "open": 10.7, "high": 10.7, "low": 10.5, "volume": 100.0, "amount": 1000.0, "pct_chg": -0.8},
            {"code": "sz000001", "close": 11.2, "open": 11.0, "high": 11.3, "low": 10.9, "volume": 200.0, "amount": 2200.0, "pct_chg": 1.5},
        ]
    )


class TestFillDay:
    def _patch(self, monkeypatch, *, trading: bool = True, spot=None) -> list[int]:
        from app.config import AppSettings

        calls: list[int] = []
        monkeypatch.setattr(daily_fill, "_write_audit", lambda summary: None)
        monkeypatch.setattr("app.data.calendar.get_calendar", lambda engine=None: _Calendar(trading))
        frame = _spot_frame() if spot is None else spot

        def fake_spot():
            calls.append(1)
            if isinstance(frame, Exception):
                raise frame
            return frame

        monkeypatch.setattr(daily_fill, "fetch_stock_spot", fake_spot)
        # 生命周期段默认联网抓交易所退市名录；测试里固定为空表（走库内数据）
        monkeypatch.setattr(
            "app.data.lifecycle.fetch_delistings",
            lambda: pd.DataFrame(columns=["code", "name", "exchange", "list_date", "delist_date"]),
        )
        self.settings = AppSettings()
        return calls

    def test_skips_non_trading_day(self, monkeypatch) -> None:
        engine = _sqlite_engine()
        calls = self._patch(monkeypatch, trading=False)
        out = daily_fill.fill_day(self.settings, date(2026, 11, 25), now=datetime(2026, 11, 25, 16, 0), engine=engine)
        assert out["status"] == "skipped"
        assert calls == [], "非交易日不该去抓快照"

    def test_writes_rows_and_is_idempotent(self, monkeypatch) -> None:
        from sqlalchemy import text

        engine = _sqlite_engine()
        self._patch(monkeypatch)
        kwargs = dict(now=datetime(2026, 11, 25, 16, 0), etf=False, index=False, factors=False, engine=engine)
        first = daily_fill.fill_day(self.settings, date(2026, 11, 25), **kwargs)
        assert first["status"] == "ok", first
        assert first["spot"]["rows"] == 2
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM daily_bars")).scalar() == 2
            assert conn.execute(text("SELECT count(*) FROM instruments")).scalar() == 2
            state = conn.execute(text("SELECT last_date FROM sync_state WHERE code = '__snapshot__'")).scalar()
        assert str(state)[:10] == "2026-11-25"
        # 同日重跑：upsert 覆盖，不新增行。
        second = daily_fill.fill_day(self.settings, date(2026, 11, 25), **kwargs)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM daily_bars")).scalar() == 2
        assert second["status"] == "ok"

    def test_spot_failure_is_partial_not_fatal(self, monkeypatch) -> None:
        engine = _sqlite_engine()
        self._patch(monkeypatch, spot=RuntimeError("新浪不通"))
        out = daily_fill.fill_day(
            self.settings,
            date(2026, 11, 25),
            now=datetime(2026, 11, 25, 16, 0),
            etf=False,
            index=False,
            factors=False,
            engine=engine,
        )
        assert out["status"] == "partial"
        assert any("新浪不通" in item for item in out["errors"])

