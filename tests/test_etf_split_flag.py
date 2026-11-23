"""ETF 补数收尾的折算检测：只告警，不自动改数。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pandas as pd

from app.data import etf_backfill


def test_split_candidate_is_flagged_but_not_adjusted(monkeypatch) -> None:
    closes = [1.0] * 40 + [0.5] * 10
    dates = pd.bdate_range("2024-01-02", periods=len(closes))
    frame = pd.DataFrame(
        {
            "trade_date": dates,
            "open": closes,
            "high": [value * 1.001 for value in closes],
            "low": [value * 0.999 for value in closes],
            "close": closes,
            "volume": [1e6] * len(closes),
        }
    )
    monkeypatch.setattr(etf_backfill, "fetch_etf_history", lambda code: (frame.copy(), "qfq"))
    monkeypatch.setattr(etf_backfill, "drop_unconfirmed_bars", lambda f, cutoff: (f, []))
    monkeypatch.setattr(etf_backfill, "_register_etf", lambda settings, code: 0)
    monkeypatch.setattr(etf_backfill, "_etf_name", lambda settings, code: "上证50ETF华夏")
    monkeypatch.setattr(
        "app.data.freshness.expected_trade_date", lambda settings: date(2024, 3, 1)
    )

    settings = SimpleNamespace(watchlist=SimpleNamespace(etfs=[]))
    report = etf_backfill.backfill_etf_history(
        settings, codes=["510050"], persist_bars=False, update_universe=False
    )

    assert len(report.split_candidates) == 1
    assert report.split_candidates[0]["code"] == "510050"
    assert report.split_candidates[0]["drop"] > 0.4
    # 关键：只记录，没有写日线、没有改收益
    assert report.written_bars == 0
    assert report.updated_returns == 0
    assert any("未自动改数" in note for note in report.notes)
