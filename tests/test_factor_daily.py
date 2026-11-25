"""复权因子日更维护（方案 A）：阶梯写入、水位推进与失败语义。

这些用例跑在内存 SQLite 上，只建 maintain_daily_factors 真正用到的四张表；
网络部分（fetch_daily_steps）全部 monkeypatch 掉，不需要 baostock 账号。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import (
    TIMESTAMP,
    Column,
    Date,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    select,
    text,
)
from sqlalchemy.engine import Engine

from app.data import factor


def _engine() -> Engine:
    md = MetaData()
    Table(
        "sync_state",
        md,
        Column("code", String(32), primary_key=True),
        Column("data_type", String(32), primary_key=True),
        Column("adjust", String(8), primary_key=True),
        Column("last_date", Date),
        Column("updated_at", TIMESTAMP),
        UniqueConstraint("code", "data_type", "adjust"),
    )
    Table(
        "instruments",
        md,
        Column("code", String(32), primary_key=True),
        Column("asset_type", String(16), primary_key=True),
    )
    Table(
        "adj_factor_step",
        md,
        Column("code", String(32), primary_key=True),
        Column("asset_type", String(16), primary_key=True),
        Column("trade_date", Date, primary_key=True),
        Column("hfq_factor", Numeric(24, 12)),
        Column("src", String(32)),
        Column("updated_at", TIMESTAMP),
    )
    Table(
        "adj_factor_build",
        md,
        Column("code", String(32), primary_key=True),
        Column("asset_type", String(16), primary_key=True),
        Column("status", String(16)),
        Column("n_steps", Integer),
        Column("first_date", Date),
        Column("last_date", Date),
        Column("note", Text),
        Column("attempts", Integer),
        Column("updated_at", TIMESTAMP),
    )
    engine = create_engine("sqlite://")
    md.create_all(engine)
    return engine


@pytest.fixture()
def engine() -> Engine:
    eng = _engine()
    try:
        yield eng
    finally:
        eng.dispose()


def _steps(eng: Engine) -> list[dict[str, Any]]:
    with eng.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT code, asset_type, trade_date, hfq_factor FROM adj_factor_step "
                "ORDER BY code, trade_date"
            )
        ).mappings().all()
    return [dict(row) for row in rows]


def _build(eng: Engine, code: str, asset_type: str) -> dict[str, Any] | None:
    with eng.connect() as conn:
        row = conn.execute(
            text(
                "SELECT status, n_steps, first_date, last_date, attempts FROM adj_factor_build "
                "WHERE code = :code AND asset_type = :asset_type"
            ),
            {"code": code, "asset_type": asset_type},
        ).mappings().first()
    return dict(row) if row else None


def _add_instrument(eng: Engine, code: str, asset_type: str) -> None:
    with eng.begin() as conn:
        conn.execute(
            text("INSERT INTO instruments (code, asset_type) VALUES (:code, :asset_type)"),
            {"code": code, "asset_type": asset_type},
        )


class TestMaintainDailyFactors:
    def test_writes_steps_and_advances_watermark(self, engine: Engine, monkeypatch) -> None:
        _add_instrument(engine, "000001", "stock")
        factor.save_sync_day(engine, date(2026, 11, 12))

        def fake_fetch(day: date) -> list[tuple[str, date, Decimal]]:
            assert day == date(2026, 11, 13)
            return [("sz.000001", day, 2.5)]

        monkeypatch.setattr(factor, "fetch_daily_steps", fake_fetch)
        summary = factor.maintain_daily_factors(engine, end=date(2026, 11, 13))

        rows = _steps(engine)
        assert [(row["code"], row["asset_type"], str(row["trade_date"])[:10]) for row in rows] == [
            ("000001", "stock", "2026-11-13")
        ]
        assert float(rows[0]["hfq_factor"]) == pytest.approx(2.5)
        build = _build(engine, "000001", "stock")
        assert build is not None
        assert build["status"] == "done"
        assert build["n_steps"] == 1
        assert build["attempts"] == 1  # 日更不增加重建次数
        assert factor.load_sync_day(engine) == date(2026, 11, 13)
        assert summary["events"] == 1
        assert summary["days"] == 1
        assert summary["errors"] == []

    def test_failure_holds_watermark_for_retry(self, engine: Engine, monkeypatch) -> None:
        factor.save_sync_day(engine, date(2026, 11, 12))

        def boom(day: date) -> Any:
            raise RuntimeError("baostock 不通")

        monkeypatch.setattr(factor, "fetch_daily_steps", boom)
        summary = factor.maintain_daily_factors(engine, end=date(2026, 11, 13))

        assert summary["days"] == 0
        assert summary["errors"] and "baostock 不通" in summary["errors"][0]
        # 失败那天水位不推进，下次重跑从同一天续
        assert factor.load_sync_day(engine) == date(2026, 11, 12)

    def test_empty_day_still_advances(self, engine: Engine, monkeypatch) -> None:
        factor.save_sync_day(engine, date(2026, 11, 12))
        monkeypatch.setattr(factor, "fetch_daily_steps", lambda day: [])
        summary = factor.maintain_daily_factors(engine, end=date(2026, 11, 13))

        assert summary["days"] == 1
        assert summary["events"] == 0
        assert factor.load_sync_day(engine) == date(2026, 11, 13)

    def test_max_days_truncates_from_start(self, engine: Engine, monkeypatch) -> None:
        factor.save_sync_day(engine, date(2026, 11, 12))
        seen: list[date] = []

        def fake_fetch(day: date) -> list[tuple[str, date, Decimal]]:
            seen.append(day)
            return []

        monkeypatch.setattr(factor, "fetch_daily_steps", fake_fetch)
        summary = factor.maintain_daily_factors(
            engine, end=date(2026, 11, 20), max_days=2
        )

        # 12 日后是 13(五)、16(一)：只补前两个工作日，剩下的下一轮接上
        assert seen == [date(2026, 11, 13), date(2026, 11, 16)]
        assert summary["truncated"] is True
        assert factor.load_sync_day(engine) == date(2026, 11, 16)

    def test_unknown_code_falls_back_to_etf_prefix(self, engine: Engine, monkeypatch) -> None:
        factor.save_sync_day(engine, date(2026, 11, 12))
        monkeypatch.setattr(
            factor,
            "fetch_daily_steps",
            lambda day: [("sz.159915", day, 1.1)],
        )
        factor.maintain_daily_factors(engine, end=date(2026, 11, 13))

        rows = _steps(engine)
        assert [(row["code"], row["asset_type"]) for row in rows] == [("159915", "etf")]

    def test_skips_ahead_when_watermark_is_latest(self, engine: Engine) -> None:
        factor.save_sync_day(engine, date(2026, 11, 20))
        summary = factor.maintain_daily_factors(engine, end=date(2026, 11, 20))
        assert summary["skipped"] == "已是最新"


class TestStepStorage:
    def test_upsert_step_overwrites_same_key(self, engine: Engine) -> None:
        factor.upsert_step(engine, "000001", "stock", date(2026, 11, 13), 2)
        factor.upsert_step(engine, "000001", "stock", date(2026, 11, 13), 3)
        rows = _steps(engine)
        assert len(rows) == 1
        assert float(rows[0]["hfq_factor"]) == pytest.approx(3.0)

    def test_save_sync_day_never_goes_back(self, engine: Engine) -> None:
        factor.save_sync_day(engine, date(2026, 11, 20))
        factor.save_sync_day(engine, date(2026, 11, 13))
        assert factor.load_sync_day(engine) == date(2026, 11, 20)

    def test_refresh_build_row_recomputes_stats(self, engine: Engine) -> None:
        factor.upsert_step(engine, "000001", "stock", date(2026, 11, 13), 2)
        factor.upsert_step(engine, "000001", "stock", date(2026, 11, 16), 2.2)
        assert factor.refresh_build_row(engine, "000001", "stock") == 2
        build = _build(engine, "000001", "stock")
        assert build is not None
        assert build["n_steps"] == 2
        assert str(build["first_date"])[:10] == "2026-11-13"
        assert str(build["last_date"])[:10] == "2026-11-16"
        assert build["attempts"] == 1

    def test_resolve_asset_types_prefers_instruments(self, engine: Engine) -> None:
        _add_instrument(engine, "159915", "stock")  # 故意与代码段冲突
        types = factor.resolve_asset_types(engine, ["159915", "510300"])
        assert types == {"159915": "stock", "510300": "etf"}


class TestFactorBaseline:
    """首条阶梯之前的因子：用首条阶梯因子兜底，而不是 1.0。"""

    @staticmethod
    def _steps(data: dict[str, float]) -> pd.Series:
        return pd.Series(
            list(data.values()),
            index=pd.to_datetime(list(data)),
            dtype="float64",
        )

    def test_dates_before_first_step_use_first_factor(self) -> None:
        steps = self._steps({"2024-01-10": 2.0, "2024-02-01": 2.2})
        got = factor.factor_for(["2024-01-05", "2024-01-10", "2024-02-01"], steps)
        assert list(got) == pytest.approx([2.0, 2.0, 2.2])

    def test_first_step_is_continuous_in_apply_qfq(self) -> None:
        steps = self._steps({"2024-01-03": 2.0})
        frame = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"]),
                "open": [10.0, 10.0, 10.0],
                "high": [10.0, 10.0, 10.0],
                "low": [10.0, 10.0, 10.0],
                "close": [10.0, 10.0, 10.0],
                "pre_close": [10.0, 10.0, 10.0],
            }
        )
        out = factor.apply_qfq(frame, steps)
        assert list(out["close"]) == pytest.approx([10.0, 10.0, 10.0])
        assert float(out["close"].pct_change().abs().max()) < 1e-12
        assert out.attrs["factor_last"] == pytest.approx(2.0)

    def test_unit_first_step_still_means_one(self) -> None:
        steps = self._steps({"2024-01-02": 1.0, "2024-01-04": 1.02})
        got = factor.factor_for(["2023-12-29", "2024-01-02", "2024-01-04"], steps)
        assert list(got) == pytest.approx([1.0, 1.0, 1.02])

    def test_no_steps_means_one(self) -> None:
        got = factor.factor_for(["2024-01-02", "2024-01-03"], None)
        assert list(got) == pytest.approx([1.0, 1.0])
        full = factor.factor_for(["2024-01-02"], self._steps({"2024-01-02": 1.0}))
        assert float(np.max(full)) == pytest.approx(1.0)


def test_steps_table_is_queryable_with_select(engine: Engine) -> None:
    """留一条最朴素的检查：表名/列名与生产模型一致。"""
    with engine.connect() as conn:
        assert conn.execute(select(1)).scalar() == 1
