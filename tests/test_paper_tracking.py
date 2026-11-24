"""前向纸面跟踪的离线测试：幂等写入、判定规则、Wilson 区间。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from app.analysis import paper_tracking as pt


def _row(account: str, equity: float) -> dict:
    return {
        "schema_version": 1,
        "trade_date": "2026-11-20",
        "account_id": account,
        "strategy": "demo",
        "regime": "neutral",
        "targets": [],
        "orders": [{"code": "510300", "side": "buy"}],
        "skipped": [],
        "equity": equity,
        "cash": 1.0,
        "market_value": equity - 1.0,
        "position_count": 1,
        "drawdown": 0.0,
        "notes": "",
        "positions": [],
        "positions_note": "",
        "recorded_at": "2026-11-20T16:30:00",
    }


def test_write_snapshot_is_idempotent_and_appends_missing_accounts(tmp_path: Path):
    day = date(2026, 11, 20)
    first = pt.write_snapshot_rows(day, [_row("A", 100.0)], tmp_path)
    assert first["written"] == 1

    again = pt.write_snapshot_rows(day, [_row("A", 999.0)], tmp_path)
    assert again["written"] == 0
    # 已有账户不被覆盖
    saved = [json.loads(x) for x in (tmp_path / "2026-11-20.jsonl").read_text(encoding="utf-8").splitlines()]
    assert saved[0]["equity"] == 100.0

    # 新账户只补缺
    third = pt.write_snapshot_rows(day, [_row("A", 999.0), _row("B", 200.0)], tmp_path)
    assert third["written"] == 1
    assert third["total"] == 2


def test_manifest_counts_dates_and_rows(tmp_path: Path):
    pt.write_snapshot_rows(date(2026, 11, 20), [_row("A", 100.0), _row("B", 100.0)], tmp_path)
    pt.write_snapshot_rows(date(2026, 11, 23), [_row("A", 101.0)], tmp_path)
    manifest = pt.update_manifest(tmp_path)
    assert manifest["n_dates"] == 2
    assert manifest["n_rows"] == 3
    assert manifest["last_trade_date"] == "2026-11-23"
    assert manifest["paper_start"] == pt.PAPER_START.isoformat()


def test_judge_order_directions():
    assert pt.judge_order(0.02, "buy") == "right"
    assert pt.judge_order(-0.02, "buy") == "wrong"
    assert pt.judge_order(-0.02, "sell") == "right"
    assert pt.judge_order(0.02, "sell") == "wrong"
    assert pt.judge_order(None, "buy") == "pending"
    assert pt.judge_order(None, "buy", status="no_data") == "no_data"
    assert pt.judge_order(0.02, "unknown") == "unscored"


@pytest.mark.parametrize("code", ["000411", "000960", "000016"])
def test_fund_order_forward_return_reads_daily_bars_only(code: str):
    """场外基金已停用（ETF-only）：基金订单也只读 daily_bars，不再分流 fund_nav。

    ``_order_forward_return`` 现在只有一条 daily_bars 查询路径，asset_type 只是
    WHERE 条件之一；同码股票日线（9~10.5 元）就是它拿到的价，fund_nav 永远
    不会再被查询。
    """
    import pandas as pd

    days = [date(2026, 10, 19), date(2026, 10, 20), date(2026, 10, 21), date(2026, 10, 22)]

    def fake_read_df(sql, params=None, engine=None, parse_dates=None):
        sql_text = str(sql)
        assert "FROM fund_nav" not in sql_text, "场外基金已停用，不能再读 fund_nav"
        assert "asset_type = :asset_type" in sql_text, "日线查询必须带 asset_type"
        return pd.DataFrame({"trade_date": days, "close": [9.0, 9.5, 10.0, 10.5]})

    fwd, status = pt._order_forward_return(
        None, fake_read_df, lambda s: s, {}, code, days[2], 1, "fund"
    )
    assert status == "ok"
    assert fwd == pytest.approx(10.5 / 10.0 - 1)
    assert pt.judge_order(fwd, "buy", status=status) == "right"

    # 同一个 code 按 stock 取：走同一条 daily_bars 路径，数值一致
    stock_fwd, stock_status = pt._order_forward_return(
        None, fake_read_df, lambda s: s, {}, code, days[2], 1, "stock"
    )
    assert stock_status == "ok"
    assert stock_fwd == pytest.approx(10.5 / 10.0 - 1)
    assert stock_fwd == fwd


def test_fund_order_without_bars_is_no_data_not_pending():
    """基金没有日线行情时必须显式 no_data（已无 fund_nav 兜底），不能默默 pending。"""
    import pandas as pd

    def empty_read_df(sql, params=None, engine=None, parse_dates=None):
        return pd.DataFrame(columns=["trade_date", "close"])

    fwd, status = pt._order_forward_return(
        None, empty_read_df, lambda s: s, {}, "009267", date(2026, 10, 19), 1, "fund"
    )
    assert fwd is None
    assert status == "no_data"
    assert pt.judge_order(fwd, "buy", status=status) == "no_data"


def test_wilson_interval_bounds():
    low, high = pt.wilson_interval(8, 10)
    assert 0.49 < low < 0.8
    assert 0.90 <= high <= 1.0
    assert pt.wilson_interval(0, 0) == (0.0, 1.0)


def test_forward_return_pending_when_horizon_not_reached():
    series = [(date(2026, 11, 20), 1.0), (date(2026, 11, 23), 1.01)]
    assert pt._forward_return(series, 0, 1) == pytest.approx(0.01)
    assert pt._forward_return(series, 0, 5) is None


def test_account_forward_uses_real_trading_days_across_gap():
    calendar = [date(2026, 11, 19), date(2026, 11, 20), date(2026, 11, 23), date(2026, 11, 24)]
    day_index = {d: i for i, d in enumerate(calendar)}
    equity = {calendar[0]: 1.0, calendar[2]: 1.1}
    # 第 1 个交易日是 11-20，但当天缺快照 → 不能拿 11-23 顶替
    assert pt._account_forward(calendar, day_index, equity, calendar[0], 1) is None
    # 第 2 个交易日是 11-23 → 0.1
    assert pt._account_forward(calendar, day_index, equity, calendar[0], 2) == pytest.approx(0.1)
    # 越界
    assert pt._account_forward(calendar, day_index, equity, calendar[-1], 1) is None


def test_status_reports_lag_fillable_and_gaps(monkeypatch):
    monkeypatch.setattr(pt, "_snapshot_dates", lambda: [date(2026, 11, 18)])
    monkeypatch.setattr(pt, "_latest_data_day", lambda settings, end=None: date(2026, 11, 23))
    monkeypatch.setattr(
        pt,
        "_calendar_days",
        lambda settings, start, end: [date(2026, 11, 19), date(2026, 11, 20), date(2026, 11, 23)],
    )
    monkeypatch.setattr(
        pt,
        "_settle_info",
        lambda settings, days: {"horizon": date(2026, 11, 20), "laggards": "009267 行情只到 2026-11-17", "source": "engine"},
    )
    info = pt.status(object())
    assert info["last_snapshot"] == "2026-11-18"
    assert info["lag_trading_days"] == 3
    assert info["fillable_days"] == ["2026-11-19", "2026-11-20"]
    assert info["gaps"] == ["2026-11-23"]


def test_backfilled_flag_survives_write(tmp_path: Path):
    row = _row("A", 100.0)
    row["backfilled"] = True
    row["fill_mode"] = "backfill"
    pt.write_snapshot_rows(date(2026, 11, 20), [row], tmp_path)
    saved = json.loads((tmp_path / "2026-11-20.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert saved["backfilled"] is True
    assert saved["fill_mode"] == "backfill"
