"""诊断工具的核心纯函数测试（FIFO 归因、成本结构、订单统计、IC）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]


def _load():
    path = ROOT / "scripts" / "bt_diagnose.py"
    spec = importlib.util.spec_from_file_location("bt_diagnose_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


diag = _load()


def _trade(**over):
    row = {
        "seq": 1,
        "trade_date": pd.Timestamp("2024-01-02"),
        "code": "510300",
        "asset_type": "etf",
        "side": "buy",
        "price": 10.0,
        "shares": 1000.0,
        "amount": 10000.0,
        "commission": 1.0,
        "stamp_tax": 0.0,
        "transfer_fee": 0.0,
        "slippage_cost": 5.0,
        "total_fee": 1.0,
        "reason": "rebalance",
        "status": "filled",
        "score": 0.5,
        "fwd_ret_20": 0.05,
        "adj_open": 9.99,
        "adj_close": 10.0,
    }
    row.update(over)
    return row


class TestFifoAttribution:
    def test_pairs_partial_and_realizes_pnl(self):
        trades = pd.DataFrame(
            [
                _trade(seq=1, side="buy", price=10.0, shares=1000, trade_date=pd.Timestamp("2024-01-02")),
                _trade(
                    seq=2,
                    side="sell",
                    price=11.0,
                    shares=600,
                    total_fee=2.0,
                    trade_date=pd.Timestamp("2024-01-12"),
                ),
            ]
        )
        out = diag.fifo_attribution(trades)
        row = out["trades"][0]
        assert row["code"] == "510300"
        assert row["n_lots"] == 1
        assert abs(row["pnl"] - (600 * 1.0 - 2.0)) < 1e-6
        assert row["avg_hold_days"] == 10.0
        assert out["by_asset_type"]["etf"] == row["pnl"]

    def test_requires_filled_rows(self):
        trades = pd.DataFrame(
            [
                _trade(seq=1, side="buy", shares=0.0, status="limit_up"),
                _trade(seq=2, side="sell", shares=1000.0, status="suspended"),
            ]
        )
        assert diag.fifo_attribution(trades)["trades"] == []


class TestCostsAndOrders:
    def test_cost_structure_bps(self):
        trades = pd.DataFrame([_trade(), _trade(seq=2, side="sell", slippage_cost=10.0, amount=10000.0)])
        costs = diag.cost_structure(trades)
        assert costs["amount"] == 20000.0
        assert costs["total_fee"] == 2.0
        assert costs["slippage_cost"] == 15.0
        assert abs(costs["all_in_bps_of_amount"] - 8.5) < 1e-9

    def test_order_stats_rejections(self):
        trades = pd.DataFrame(
            [
                _trade(),
                _trade(seq=2, status="below_lot", reason="rebalance:below_lot"),
                _trade(seq=3, status="suspended", reason="rebalance:suspended"),
                _trade(seq=4, side="sell", status="filled", reason="exit"),
            ]
        )
        stats = diag.order_stats(trades)
        assert stats["n_orders"] == 4
        assert stats["n_filled"] == 2
        assert stats["n_rejected"] == 2
        assert stats["by_side"] == {"buy": 1, "sell": 1}
        assert stats["rejected_by_reason"] == {"rebalance": 2}
        assert abs(stats["below_lot_share"] - 0.25) < 1e-9


class TestScoreIC:
    def test_needs_enough_samples(self):
        trades = pd.DataFrame([_trade()])
        assert "note" in diag.score_ic(trades)

    def test_perfect_rank_ic(self):
        rows = []
        for i in range(30):
            score = i / 30
            rows.append(_trade(seq=i + 1, score=score, fwd_ret_20=score * 0.1))
        out = diag.score_ic(pd.DataFrame(rows))
        assert abs(out["overall_ic"] - 1.0) < 1e-9
        assert len(out["quintiles"]) == 5
        assert out["quintiles"][-1]["mean_fwd"] > out["quintiles"][0]["mean_fwd"]
