"""雪球正式源与「空响应≠无数据」判定的测试。"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytest

from app.data.sources.akshare_source import AkshareSource
from app.data.sources.xueqiu_source import XueqiuSource
from app.utils.retry import NoDataError, SourceError

START = date(2024, 1, 2)
END = date(2024, 1, 10)


def _ts(day: date) -> int:
    from datetime import timedelta, timezone

    bjt = timezone(timedelta(hours=8))
    return int(datetime(day.year, day.month, day.day, tzinfo=bjt).timestamp() * 1000)


def _items(day: date = START) -> list[list]:
    return [[_ts(day), 1000, 10.0, 11.0, 9.0, 10.5, 0, 0, 0, 10500.0]]


# ---------------------------------------------------------------------------
# 雪球源
# ---------------------------------------------------------------------------


def test_xueqiu_returns_qfq_bars(monkeypatch):
    src = XueqiuSource(timeout=1)
    monkeypatch.setattr(src, "_fetch_items", lambda symbol, start: _items())
    bars = src.fetch_daily_bars("159915", START, END, asset_type="etf", adjust="qfq")

    assert len(bars) == 1
    assert bars[0].close == 10.5
    assert bars[0].volume == 1000
    assert bars[0].adjust == "qfq"
    assert bars[0].source == "xueqiu"


def test_xueqiu_index_symbol_uses_sh(monkeypatch):
    seen = {}
    src = XueqiuSource(timeout=1)

    def fake(symbol, start):
        seen["symbol"] = symbol
        return _items()

    monkeypatch.setattr(src, "_fetch_items", fake)
    src.fetch_daily_bars("000300", START, END, asset_type="index", adjust="qfq")
    assert seen["symbol"] == "SH000300"


def test_xueqiu_empty_is_no_data(monkeypatch):
    src = XueqiuSource(timeout=1)
    monkeypatch.setattr(src, "_fetch_items", lambda symbol, start: [])
    with pytest.raises(NoDataError):
        src.fetch_daily_bars("159915", START, END, asset_type="etf", adjust="qfq")


def test_xueqiu_transport_error_is_source_error(monkeypatch):
    src = XueqiuSource(timeout=1)

    def boom(symbol, start):
        raise SourceError("Remote end closed connection without response")

    monkeypatch.setattr(src, "_fetch_items", boom)
    with pytest.raises(SourceError) as exc:
        src.fetch_daily_bars("159915", START, END, asset_type="etf", adjust="qfq")
    assert not isinstance(exc.value, NoDataError)


def test_xueqiu_fund_nav_explicitly_unsupported():
    """场外基金净值抓取已随 ETF-only 改造整体删除：入口不再存在，不是抛 NotImplementedError。"""
    src = XueqiuSource(timeout=1)
    assert "fund" not in src.supported
    assert not hasattr(src, "fetch_fund_nav"), "场外基金已停用（ETF-only），不应再有 fetch_fund_nav 入口"


def test_xueqiu_rejects_non_qfq():
    src = XueqiuSource(timeout=1)
    with pytest.raises(NotImplementedError):
        src.fetch_daily_bars("600519", START, END, asset_type="stock", adjust="hfq")


# ---------------------------------------------------------------------------
# akshare：空响应/连接失败都必须归 failed，而不是 no_data
# ---------------------------------------------------------------------------


def _offline_akshare(monkeypatch, etf_func):
    import akshare as ak

    monkeypatch.setattr(ak, "fund_etf_hist_em", etf_func)


def test_akshare_etf_connection_error_is_failed(monkeypatch):
    src = AkshareSource(timeout=1)
    monkeypatch.setattr(src, "_call", lambda fn, **kwargs: fn(**kwargs))

    def reset(**kwargs):
        raise ConnectionError("Remote end closed connection without response")

    _offline_akshare(monkeypatch, reset)
    with pytest.raises(SourceError) as exc:
        src._fetch_etf_bars("159915", START, END, "qfq")
    assert not isinstance(exc.value, NoDataError)


def test_akshare_etf_empty_response_is_failed(monkeypatch):
    src = AkshareSource(timeout=1)
    monkeypatch.setattr(src, "_call", lambda fn, **kwargs: fn(**kwargs))

    _offline_akshare(monkeypatch, lambda **kwargs: pd.DataFrame())
    with pytest.raises(SourceError) as exc:
        src._fetch_etf_bars("159915", START, END, "qfq")
    assert not isinstance(exc.value, NoDataError)


# ---------------------------------------------------------------------------
# 判定与降级
# ---------------------------------------------------------------------------


def test_empty_result_is_classified_as_failed():
    from app.data.sources.base import FetchAttempt, FetchResult
    from app.data.sync import classify_fetch_outcome

    result = FetchResult()
    result.attempts.append(FetchAttempt(source="akshare", ok=False, error="返回空（空响应不构成无数据）"))
    assert result.no_data is False
    assert classify_fetch_outcome(result) == "failed"


def test_confirmed_missing_is_classified_as_no_data():
    from app.data.sources.base import FetchResult
    from app.data.sync import classify_fetch_outcome

    result = FetchResult(no_data=True)
    assert classify_fetch_outcome(result) == "no_data"


def test_registry_falls_back_to_xueqiu_when_primary_fails(monkeypatch):
    from app.data.sources.base import BaseSource, SourceRegistry

    class Broken(BaseSource):
        name = "broken"
        label = "模拟东财重置"
        supported = ("stock", "etf", "index")

        def is_available(self) -> bool:
            return True

        def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None):
            raise ConnectionError("Remote end closed connection without response")

    xq = XueqiuSource(timeout=1)
    monkeypatch.setattr(xq, "_fetch_items", lambda symbol, start: _items())
    result = SourceRegistry([Broken(), xq]).fetch_daily_bars(
        "159915", START, END, asset_type="etf", adjust="qfq"
    )
    assert result.ok
    assert result.source == "xueqiu"
    assert [a.source for a in result.attempts] == ["broken", "xueqiu"]


def test_transport_failure_is_classified_as_failed_not_no_data():
    from app.data.sources.base import FetchAttempt, FetchResult
    from app.data.sync import classify_fetch_outcome

    result = FetchResult()
    result.attempts.append(
        FetchAttempt(source="akshare", ok=False, error="ConnectionError: Remote end closed connection")
    )
    assert classify_fetch_outcome(result) == "failed"
    assert result.no_data is False
