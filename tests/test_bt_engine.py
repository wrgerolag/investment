"""回测引擎端到端测试（SQLite 内存库）：确定性、断点续跑、落库结构。

引擎依赖的三块数据（交易日历、面板、宇宙掩码）全部用 monkeypatch 替换，
所以这里验证的是编排、撮合、落库与状态重建逻辑，不触网也不碰生产库。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, text

from app.bt import engine as bt_engine
from app.bt.panel import Panel
from app.models import bt_day, bt_equity, bt_holding, bt_run, bt_trade, metadata

CODES = ["510300", "510500", "159915", "512880", "518880", "511990", "513100", "588000"]


def _make_days(n: int = 400) -> list:
    return [ts.date() for ts in pd.bdate_range("2022-01-03", periods=n)]


def _make_panel(days: list) -> Panel:
    rng = np.random.default_rng(11)
    n = len(days)
    logret = rng.normal(0.0004, 0.011, size=(n, len(CODES)))
    close = 100.0 * np.exp(np.cumsum(logret, axis=0))
    open_ = close * (1.0 + rng.normal(0.0, 0.0008, size=close.shape))
    amount = np.full(close.shape, 2e9)
    volume = np.full(close.shape, 2e7)
    index = pd.DatetimeIndex(days)

    def frame(values) -> pd.DataFrame:
        return pd.DataFrame(values, index=index, columns=CODES, dtype="float32")

    return Panel(
        dates=list(days),
        codes=list(CODES),
        asset_types={c: "etf" for c in CODES},
        close=frame(close),
        open=frame(open_),
        raw_close=frame(close),
        raw_open=frame(open_),
        volume=frame(volume),
        amount=frame(amount),
    )


class _Calendar:
    def __init__(self, days: list) -> None:
        self._days = days

    def trading_days(self, start, end):
        return [d for d in self._days if start <= d <= end]


class _Mask:
    def __init__(self, panel: Panel) -> None:
        self.mask = pd.DataFrame(
            True, index=pd.DatetimeIndex(panel.dates), columns=panel.codes
        )
        self.stats: dict = {}


@pytest.fixture()
def engine():
    eng = create_engine("sqlite://")
    metadata.create_all(
        bind=eng, tables=[bt_run, bt_equity, bt_holding, bt_trade, bt_day]
    )
    yield eng
    eng.dispose()


def _patch(monkeypatch, panel: Panel, days: list) -> None:
    monkeypatch.setattr(bt_engine, "get_calendar", lambda **kw: _Calendar(days))
    monkeypatch.setattr(bt_engine, "load_panel", lambda *a, **k: panel)
    monkeypatch.setattr(bt_engine, "load_instruments", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(bt_engine, "pit_universe", lambda *a, **k: _Mask(panel))
    monkeypatch.setattr(bt_engine, "_benchmark_series", lambda *a, **k: None)


def _equity(engine, run_id: str) -> list:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT trade_date, equity FROM bt_equity "
                "WHERE run_id = :r ORDER BY trade_date"
            ),
            {"r": run_id},
        ).fetchall()
    return [(str(r[0]), float(r[1])) for r in rows]


def _count(engine, table: str, run_id: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(f"SELECT COUNT(*) FROM {table} WHERE run_id = :r"), {"r": run_id}
            ).scalar_one()
        )


class TestBacktestEngine:
    def test_deterministic_and_resume(self, monkeypatch, engine) -> None:
        days = _make_days()
        panel = _make_panel(days)
        _patch(monkeypatch, panel, days)
        start, end, mid = days[250], days[-1], days[300]
        common = {
            "cash": 1_000_000.0,
            "start": start,
            "policy": "etf_rotation",
            "params": {"top_k": 3},
            "benchmark": "",
            "engine": engine,
        }

        first = bt_engine.run_backtest(end=end, run_id="det-a", **common)
        second = bt_engine.run_backtest(end=end, run_id="det-b", **common)
        eq_a = _equity(engine, "det-a")
        eq_b = _equity(engine, "det-b")
        assert first.status == second.status == "done"
        assert len(eq_a) == len(eq_b) == 150
        assert eq_a == eq_b
        assert first.summary["n_trades"] > 0
        assert first.summary["final_equity"] == pytest.approx(eq_a[-1][1])

        bt_engine.run_backtest(end=mid, run_id="resume-x", **common)
        assert len(_equity(engine, "resume-x")) == 51
        resumed = bt_engine.run_backtest(
            end=end, run_id="resume-x", resume=True, **common
        )
        assert resumed.resumed_from is not None
        assert _equity(engine, "resume-x") == eq_a
        assert _count(engine, "bt_trade", "resume-x") == _count(
            engine, "bt_trade", "det-a"
        )
        assert _count(engine, "bt_equity", "resume-x") == 150

    def test_persisted_structure_and_invariants(self, monkeypatch, engine) -> None:
        days = _make_days()
        panel = _make_panel(days)
        _patch(monkeypatch, panel, days)
        result = bt_engine.run_backtest(
            cash=1_000_000.0,
            start=days[250],
            end=days[-1],
            policy="etf_rotation",
            params={"top_k": 3},
            benchmark="",
            run_id="shape",
            engine=engine,
        )
        del result
        with engine.connect() as conn:
            run = conn.execute(
                text("SELECT status, policy, code_version FROM bt_run WHERE run_id = 'shape'")
            ).one()
            assert run[0] == "done"
            assert run[1] == "etf_rotation"
            assert run[2] == bt_engine.bt_version

            equity = conn.execute(
                text(
                    "SELECT MIN(drawdown), MAX(drawdown), MIN(cash), MAX(positions) "
                    "FROM bt_equity WHERE run_id = 'shape'"
                )
            ).one()
            assert equity[1] <= 0.0
            assert equity[2] >= -1.0
            assert equity[3] <= 8

        assert _count(engine, "bt_equity", "shape") == 150
        assert _count(engine, "bt_day", "shape") == 150
        assert _count(engine, "bt_holding", "shape") > 0
        assert _count(engine, "bt_trade", "shape") > 0

        with engine.connect() as conn:
            bad = conn.execute(
                text(
                    "SELECT COUNT(*) FROM bt_trade "
                    "WHERE run_id = 'shape' AND status = 'filled' AND shares <= 0"
                )
            ).scalar_one()
        assert bad == 0

    def test_resume_without_state_raises(self, monkeypatch, engine) -> None:
        days = _make_days()
        panel = _make_panel(days)
        _patch(monkeypatch, panel, days)
        with pytest.raises(ValueError):
            bt_engine.run_backtest(
                cash=1_000_000.0,
                start=days[250],
                end=days[-1],
                policy="etf_rotation",
                engine=engine,
                run_id="missing",
                resume=True,
            )
