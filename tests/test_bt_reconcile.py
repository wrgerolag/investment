"""回测引擎与 SimEngine 记账对账的测试。"""

from __future__ import annotations

from datetime import date

import pandas as pd

from app.bt import panel as bt_panel
from app.bt.reconcile import ReplayState, _grade, reconcile_run

D1 = date(2024, 1, 2)
D2 = date(2024, 1, 3)


class _FakePanel:
    """最小面板：只提供 PanelMarket 需要的 close 与 price。"""

    def __init__(self, closes: dict[date, float]) -> None:
        index = pd.DatetimeIndex([pd.Timestamp(day) for day in closes])
        self.close = pd.DataFrame({"510300": list(closes.values())}, index=index)

    def price(self, frame: pd.DataFrame, day, code: str) -> float | None:
        key = pd.Timestamp(day)
        if code not in frame.columns or key not in frame.index:
            return None
        return float(frame.at[key, code])


def _run_frames():
    equity = pd.DataFrame(
        {
            "trade_date": [pd.Timestamp(D1), pd.Timestamp(D2)],
            "equity": [99999.0, 100999.0],
            "cash": [89999.0, 89999.0],
        }
    )
    trades = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp(D1),
                "seq": 1,
                "code": "510300",
                "asset_type": "etf",
                "side": "buy",
                "price": 10.0,
                "shares": 1000.0,
                "amount": 10000.0,
                "total_fee": 1.0,
                "status": "filled",
                "reason": "rebalance",
            }
        ]
    )
    holdings = pd.DataFrame(
        [
            {"trade_date": pd.Timestamp(D1), "code": "510300", "asset_type": "etf", "shares": 1000.0},
            {"trade_date": pd.Timestamp(D2), "code": "510300", "asset_type": "etf", "shares": 1000.0},
        ]
    )
    meta = {"cash_start": 100000.0, "policy": "etf_rotation_dynamic", "benchmark": "510300"}
    return meta, equity, trades, holdings


def test_reconcile_replays_fills_within_tolerance(monkeypatch):
    meta, equity, trades, holdings = _run_frames()
    monkeypatch.setattr(bt_panel, "load_panel", lambda *a, **k: _FakePanel({D1: 10.0, D2: 11.0}))
    from app.bt import report as bt_report

    monkeypatch.setattr(bt_report, "load_run", lambda eng, rid: (meta, equity, trades, holdings))

    result = reconcile_run(object(), "run-x", engine=object(), tolerance=1e-6)

    assert result["days"] == 2
    assert result["fills_replayed"] == 1
    assert result["max_abs_shares_diff"] == 0.0
    assert result["max_abs_amount_diff"] == 0.0
    assert result["max_abs_equity_diff"] <= 1e-6
    assert result["max_abs_cash_diff"] <= 1e-6
    assert result["status"] == "exact"
    assert result["passed"] is True


def test_grade_buckets_differences():
    base = dict(run_id="x", start="a", end="b", days=10, tolerance=1e-6)

    exact = ReplayState(**base, max_abs_equity_diff=1e-7, max_abs_cash_diff=1e-7)
    exact.rounding_budget = 3e-5
    assert _grade(exact, 1e-6) == "exact"

    rounding = ReplayState(**base, max_abs_equity_diff=2e-5, max_abs_cash_diff=2e-5)
    rounding.rounding_budget = 3e-5
    assert _grade(rounding, 1e-6) == "rounding"

    too_big = ReplayState(**base, max_abs_equity_diff=1e-3, max_abs_cash_diff=1e-3)
    too_big.rounding_budget = 3e-5
    assert _grade(too_big, 1e-6) == "fail"

    shares = ReplayState(**base, max_abs_shares_diff=1.0)
    shares.rounding_budget = 3e-5
    assert _grade(shares, 1e-6) == "fail"

    errors = ReplayState(**base, errors=["boom"])
    errors.rounding_budget = 3e-5
    assert _grade(errors, 1e-6) == "fail"
