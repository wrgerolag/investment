"""模拟仓收益率双口径（ADR-5）的离线测试。

设计规范要求模拟仓页头常驻「单位净值 / 含分红」双口径切换，且两个数字
**必须真的不同**（实测 009267：单位净值口径 -0.30% vs 含分红 +22.81%）。
后端原来只有权益法一套，前端只能把第二档做成 disabled —— 那是诚实标注，
不是功能。020 起 `sim_equity.dividend_credited` 逐日记录现金分红入账，
单位净值口径 = 权益 − 累计分红，用**同一套** MDD / 波动 / 夏普公式重算。

这里锁定四件事：
1. 剔除分红后收益正好少掉「分红 / 本金」，不是拍脑袋的近似；
2. 没有分红（ETF-only）时两口径逐位相同；
3. 缺分红记录（迁移前的库）→ 不提供单位净值口径，不拿 0 冒充；
4. 序列长度不符 → 拒绝计算并写明原因。
"""

from __future__ import annotations

import pandas as pd
import pytest

from app.sim.metrics import BASIS_UNAVAILABLE_NOTE, compute_metrics


def _curve(values: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-05", periods=len(values), freq="B"),
            "equity": values,
        }
    )


def _metrics(values: list[float], dividends: list[float] | None, *, initial: float = 100.0):
    return compute_metrics(
        account_id="T",
        strategy="test",
        equity_curve=_curve(values),
        initial_cash=initial,
        dividends=dividends,
    )


def test_unit_nav_strips_dividend_cash() -> None:
    """权益 100 → 105 → 103（其中最后一天入账 2 元分红）。"""
    metrics = _metrics([100.0, 105.0, 103.0], [0.0, 0.0, 2.0])

    assert metrics.total_return == pytest.approx(0.03)
    assert metrics.dividend_total == pytest.approx(2.0)
    assert metrics.unit_nav is not None
    # 单位净值口径：(103 - 2) / 100 - 1 = +1%
    assert metrics.unit_nav["total_return"] == pytest.approx(0.01)
    assert metrics.unit_nav["nav_end"] == pytest.approx(1.01)


def test_unit_nav_equals_equity_when_no_dividends() -> None:
    """ETF-only 账户（前复权价已含分红）两口径必须完全相同。"""
    values = [100.0, 103.0, 99.0, 104.0]
    with_dividends = _metrics(values, [0.0, 0.0, 0.0, 0.0])
    without = _metrics(values, None)

    assert with_dividends.unit_nav is not None
    # unit_nav 是 to_dict() 的产物（已按显示精度 round），比较时留 1e-3 容差
    assert with_dividends.unit_nav["total_return"] == pytest.approx(without.total_return, abs=1e-4)
    assert with_dividends.unit_nav["max_drawdown"] == pytest.approx(without.max_drawdown, abs=1e-4)
    assert with_dividends.unit_nav["sharpe"] == pytest.approx(without.sharpe, abs=1e-3)


def test_missing_dividend_records_disable_basis() -> None:
    """迁移前没有逐日分红记录 → 不给单位净值口径，并说明怎么回填。"""
    metrics = _metrics([100.0, 101.0, 102.0], None)

    assert metrics.unit_nav is None
    assert metrics.dividend_total is None
    payload = metrics.to_dict()
    assert payload["unit_nav"] is None
    assert payload["dividend_total"] is None
    assert "backfill_sim_dividends" in payload["basis_note"]
    assert payload["basis_note"] == BASIS_UNAVAILABLE_NOTE


def test_length_mismatch_refuses_to_guess() -> None:
    metrics = _metrics([100.0, 101.0, 102.0], [0.0, 1.0])

    assert metrics.unit_nav is None
    assert any("不一致" in note for note in metrics.notes)


def test_depth_of_drawdown_changes_with_basis() -> None:
    """分红是下跌时的缓冲：剔除后回撤必须更深，不能被"总额平移"抹平。"""
    # 100 → 120（分红 10 入账）→ 90（再分红 5）
    metrics = _metrics([100.0, 120.0, 90.0], [0.0, 10.0, 5.0])

    assert metrics.max_drawdown == pytest.approx(-0.25)
    # 单位净值序列：100 → 110 → 75，回撤 75/110-1 = -31.8%
    assert metrics.unit_nav is not None
    assert metrics.unit_nav["max_drawdown"] == pytest.approx(75.0 / 110.0 - 1.0, abs=1e-4)


def test_to_dict_exposes_basis_note_when_available() -> None:
    payload = _metrics([100.0, 101.0], [0.0, 1.0]).to_dict()

    assert payload["unit_nav"] is not None
    assert "单位净值口径" in payload["basis_note"]
    assert "ETF / 股票走前复权价" in payload["basis_note"]


# ---------------------------------------------------------------------------
# 落库：引擎必须把当日分红写进 sim_equity
# ---------------------------------------------------------------------------


def test_persist_day_writes_dividend_credited(monkeypatch, settings) -> None:
    """只把分红算进内存是不够的：不落库，历史曲线永远算不出单位净值口径。"""
    from contextlib import contextmanager

    from app.sim import engine as engine_mod
    from app.sim.engine import AccountState, DayResult, SimEngine

    engine = SimEngine(settings, rebalance_band=0.0)
    engine.accounts["A"] = AccountState(
        account_id="A", name="A", strategy_name="test", initial_cash=1000.0, cash=12.0
    )

    captured: list[tuple[str, list[dict]]] = []

    class _Conn:
        def execute(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return None

    @contextmanager
    def fake_transaction(_engine):  # noqa: ANN001
        yield _Conn()

    def fake_upsert(table, rows, conflict_cols, **kwargs):  # noqa: ANN001, ANN003
        captured.append((str(getattr(table, "name", table)), [dict(row) for row in rows]))
        return len(rows)

    monkeypatch.setattr(engine_mod, "transaction", fake_transaction)
    monkeypatch.setattr(engine_mod, "get_engine", lambda *a, **k: object())
    monkeypatch.setattr(engine_mod, "upsert", fake_upsert)

    engine._persist_day(
        DayResult(
            trade_date=pd.Timestamp("2026-11-16").date(),
            account_id="A",
            regime="neutral",
            orders=[],
            skipped=[],
            equity=1234.5,
            drawdown=-0.01,
            dividend_credited=12.34,
        )
    )

    equity_rows = [rows for name, rows in captured if name == "sim_equity"]
    assert equity_rows, "没有写 sim_equity"
    assert equity_rows[0][0]["dividend_credited"] == pytest.approx(12.34)
