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


def test_load_price_frame_marks_missing_factor_as_none(monkeypatch) -> None:
    """方案 A：既没有不复权价、也没有因子/存量 qfq 时，如实标成 none 并说明原因。"""
    calls: list[str | None] = []

    def fake_read(_stmt, params=None, **_kwargs):
        calls.append(None if params is None else params.get("adjust"))
        return pd.DataFrame()

    monkeypatch.setattr(prices, "read_df", fake_read)
    monkeypatch.setattr(prices, "resolve_asset_type", lambda *_a, **_k: "stock")

    frame = prices.load_price_frame(SimpleNamespace(), "510300", adjust="qfq")
    assert frame.empty, "三段来源都空时不能凭空造出行情"
    assert frame.attrs["adjust_requested"] == "qfq"
    assert frame.attrs["adjust"] == "none"
    assert frame.attrs["adjust_fallback"] is True
    assert frame.attrs["source"] == "empty"
    assert frame.attrs["reason"] == "no_raw_no_factor"
    assert calls[0] == "none", "无论调用方要什么口径，方案 A 都先读不复权"


def test_backtest_notes_expose_adjust_fallback() -> None:
    frame = _frame()
    frame.attrs.update(
        {"adjust": "none", "adjust_requested": "qfq", "adjust_fallback": True}
    )
    result = bt.backtest_dual_ma(frame, fast=2, slow=5, code="510300", name="测试")
    joined = "\n".join(result.notes)
    assert "实际使用 none" in joined
    assert "回退" in joined
