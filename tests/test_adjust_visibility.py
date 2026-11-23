"""复权口径不再静默兜底：回退要写进结果 notes / frame.attrs。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pandas as pd

from app.analysis import backtest as bt
from app.analysis import prices


def _frame() -> pd.DataFrame:
    prices_list = [10.0] * 20 + [11.0] * 20
    count = len(prices_list)
    return pd.DataFrame(
        {
            "trade_date": pd.date_range("2023-01-02", periods=count, freq="B"),
            "open": prices_list,
            "high": prices_list,
            "low": prices_list,
            "close": prices_list,
            "volume": [1e9] * count,
            "amount": [1e9] * count,
        }
    )


def test_load_price_frame_marks_qfq_to_none_fallback(monkeypatch) -> None:
    calls: list[str | None] = []

    def fake_read(_stmt, params=None, **_kwargs):
        calls.append(None if params is None else params.get("adjust"))
        if len(calls) == 1:
            return pd.DataFrame()  # qfq 无数据
        return pd.DataFrame(
            {
                "trade_date": [date(2024, 1, 2)],
                "open": [1.0],
                "high": [1.0],
                "low": [1.0],
                "close": [1.0],
                "volume": [100.0],
                "amount": [100.0],
            }
        )

    monkeypatch.setattr(prices, "read_df", fake_read)
    monkeypatch.setattr(prices, "resolve_asset_type", lambda *_a, **_k: "stock")
    monkeypatch.setattr(
        prices,
        "_resolve_adjust",
        lambda _code, wanted, own=True, **_kw: wanted if not own else "none",
    )

    frame = prices.load_price_frame(SimpleNamespace(), "510300", adjust="qfq")
    assert len(frame) == 1, "显式要 qfq 但库里只有 none 时应退到 none，而不是返回空"
    assert frame.attrs["adjust_requested"] == "qfq"
    assert frame.attrs["adjust"] == "none"
    assert frame.attrs["adjust_fallback"] is True


def test_backtest_notes_expose_adjust_fallback() -> None:
    frame = _frame()
    frame.attrs.update(
        {"adjust": "none", "adjust_requested": "qfq", "adjust_fallback": True}
    )
    result = bt.backtest_dual_ma(frame, fast=2, slow=5, code="510300", name="测试")
    joined = "\n".join(result.notes)
    assert "实际使用 none" in joined
    assert "回退" in joined
