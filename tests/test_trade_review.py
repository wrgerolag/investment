"""逐笔评价的纯函数测试（不连数据库）。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.analysis import trade_review as tr


def _series(values: list[float], start: str = "2024-01-02") -> pd.Series:
    return pd.Series(
        [float(value) for value in values],
        index=pd.bdate_range(start, periods=len(values)),
        dtype="float64",
    )


def _trade(day: date, price: float, side: str = "buy") -> dict[str, object]:
    return {
        "id": 1,
        "account_id": "A-test",
        "trade_date": day,
        "code": "000001",
        "name": "样本",
        "side": side,
        "price": price,
        "amount": 10000.0,
        "total_fee": 5.0,
    }


def test_evaluate_buy_fill_and_signal_basis() -> None:
    series = _series([10.0, 10.5, 11.0, 11.5, 12.0, 12.6, 13.2])
    day = series.index[4].date()
    row = tr.evaluate_trade(_trade(day, 12.0), series, adjust="qfq")

    assert row["status"] == "ok"
    assert row["close_fill"] == pytest.approx(12.0)
    assert row["fill_gap"] == pytest.approx(0.0)
    assert row["signal_close"] == pytest.approx(11.5)
    assert row["entry_gap"] == pytest.approx(12.0 / 11.5 - 1)
    assert row["fwd_1"] == pytest.approx(12.6 / 12.0 - 1)
    assert row["judge_fill_1"] == "right"
    assert row["sig_1"] == pytest.approx(12.0 / 11.5 - 1)
    assert row["judge_signal_1"] == "right"
    assert row["signed_1"] == pytest.approx(0.05)
    assert row["fee_bps"] == pytest.approx(5.0)
    # 持有 5 日还没有数据：pending 而不是 no_data。
    assert row["fwd_5"] is None
    assert row["judge_fill_5"] == "pending"
    assert row["judge_signal_5"] == "pending"


def test_evaluate_sell_judged_inverted() -> None:
    series = _series([13.0, 12.5, 12.0, 11.5, 11.0, 10.5, 10.0])
    day = series.index[4].date()
    row = tr.evaluate_trade(_trade(day, 11.0, side="sell"), series, adjust="qfq")

    assert row["fwd_1"] == pytest.approx(10.5 / 11.0 - 1)
    assert row["judge_fill_1"] == "right"
    assert row["sig_1"] == pytest.approx(11.0 / 11.5 - 1)
    assert row["judge_signal_1"] == "right"
    assert row["signed_1"] == pytest.approx((10.5 / 11.0 - 1) * -1)


def test_signal_basis_ignores_fill_price() -> None:
    series = _series([10.0, 10.5, 11.0, 11.5, 12.0, 12.6])
    day = series.index[4].date()
    row = tr.evaluate_trade(_trade(day, 13.0), series, adjust="qfq")

    # 信号口径固定用信号日收盘，与成交价无关。
    assert row["sig_1"] == pytest.approx(12.0 / 11.5 - 1)
    assert row["fwd_1"] == pytest.approx(12.6 / 13.0 - 1)
    assert row["entry_gap"] == pytest.approx(13.0 / 11.5 - 1)


def test_missing_bar_on_fill_day_is_no_data() -> None:
    series = _series([10.0, 10.5, 11.0])
    row = tr.evaluate_trade(_trade(date(2024, 1, 6), 11.0), series, adjust="qfq")

    assert row["status"] == "no_price_data"
    assert row["reason"] == "no_bar_on_fill_day"
    assert row["judge_fill_1"] == "no_data"
    assert row["entry_gap"] is None


def test_empty_series_keeps_horizon_fields() -> None:
    row = tr.evaluate_trade(_trade(date(2024, 1, 3), 10.0), pd.Series(dtype="float64"), adjust="none")

    assert row["status"] == "no_price_data"
    assert row["reason"] == "no_bar_series"
    assert row["judge_fill_1"] == "no_data"
    # 汇总不能因为缺行情而行键缺失（回归：曾 KeyError judge_fill_1）。
    summary = tr.summarize([row])
    assert summary["horizons"]["1"]["fill"]["n_scored"] == 0
    assert summary["horizons"]["1"]["fill"]["no_data"] == 1


def test_div_in_window_flags_factor_event() -> None:
    series = _series([10.0, 10.5, 11.0, 11.5, 12.0, 12.6, 13.2, 13.8, 14.4, 15.0])
    day = series.index[4].date()
    row = tr.evaluate_trade(
        _trade(day, 12.0),
        series,
        adjust="none",
        factor_dates=[series.index[6].date()],
    )

    # 事件在成交日之后第 2 天：落在 5 日窗口，不落在 1 日窗口。
    assert row["div_in_window"] == [5]


def test_summarize_hit_rate_and_wilson() -> None:
    series = _series([10.0, 10.5, 11.0, 11.5, 12.0, 12.6])
    day = series.index[4].date()
    right = tr.evaluate_trade(_trade(day, 12.0), series, adjust="qfq")
    wrong = tr.evaluate_trade(_trade(day, 13.0), series, adjust="qfq")

    summary = tr.summarize([right, wrong])
    item = summary["horizons"]["1"]["fill"]
    assert item["n_scored"] == 2
    assert item["right"] == 1
    assert item["wrong"] == 1
    assert item["hit_rate"] == pytest.approx(0.5)
    low, high = item["wilson95"]
    assert low < 0.5 < high
    assert item["mean_signed"] == pytest.approx(((12.6 / 12.0 - 1) + (12.6 / 13.0 - 1)) / 2, abs=1e-6)


def test_summarize_entry_gap_prefers_sell_above_signal_close() -> None:
    series = _series([10.0, 10.5, 11.0, 11.5, 12.0, 12.6])
    day = series.index[4].date()
    buy = tr.evaluate_trade(_trade(day, 11.0), series, adjust="qfq")  # 买在信号日收盘之下
    sell = tr.evaluate_trade(_trade(day, 12.0, side="sell"), series, adjust="qfq")  # 卖在之上

    summary = tr.summarize([buy, sell])
    by_side = summary["entry_gap"]["by_side"]
    assert by_side["buy"]["favorable_share"] == pytest.approx(1.0)
    assert by_side["buy"]["mean"] < 0
    assert by_side["sell"]["favorable_share"] == pytest.approx(1.0)
    assert by_side["sell"]["mean"] > 0


def test_choose_basis_prefers_raw_when_qfq_misaligned(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _series([10.0, 10.2, 10.4, 10.6, 10.8, 11.0])
    qfq = raw * 3.0
    day = raw.index[4].date()

    def fake_load(engine: object, code: str, asset_type: str, adjust: str):
        series = qfq if adjust == "qfq" else raw
        return series, {"source": "raw+factor" if adjust == "qfq" else "raw"}

    monkeypatch.setattr(tr, "load_close_series", fake_load)
    basis = tr.choose_basis(None, "510500", "etf", [_trade(day, float(raw.iloc[4]))])

    assert basis is not None
    assert basis["adjust"] == "raw"
    assert basis["basis_ok"] is True
    assert basis["median_abs_gap"] == pytest.approx(0.0)
    assert len(basis["candidates"]) == 2


def test_choose_basis_marks_unverified_when_both_far(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _series([10.0, 10.2, 10.4, 10.6, 10.8, 11.0])
    qfq = raw * 1.05
    day = raw.index[4].date()

    def fake_load(engine: object, code: str, asset_type: str, adjust: str):
        return (qfq if adjust == "qfq" else raw), {}

    monkeypatch.setattr(tr, "load_close_series", fake_load)
    basis = tr.choose_basis(None, "601728", "stock", [_trade(day, float(raw.iloc[4]) * 1.10)])

    assert basis is not None
    assert basis["adjust"] == "qfq"
    assert basis["basis_ok"] is False


def test_choose_basis_skips_fund_codes() -> None:
    assert tr.choose_basis(None, "014867", "fund", []) is None
    assert tr.choose_basis(None, "014867", "", []) is None
