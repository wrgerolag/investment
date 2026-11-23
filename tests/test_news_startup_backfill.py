"""开机补抓消息面的离线测试。

背景（真实事故）：新闻只在每交易日 16:05 的定时任务里抓一次，而服务不一定开着。
2026-10-21 实测全天 0 条新闻——那天程序是晚上才启动的，16:05 已经过去。
财联社/东财这类实时源只返回"最新 N 条"，**过时就拿不回来**，
错过一次就是一整天的空洞，而且不报错、不告警，只在消息面页悄悄显示"没有数据"。
所以 `job_startup_backfill` 必须开机即补，且这一步不能拖垮行情补全。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.config import AppSettings
from app.data.news import NewsItem, NewsReport
from app.scheduler import jobs


def _report(*, fetched: int = 120, stored: int = 40, written: int = 12, failed: dict[str, str] | None = None):
    return NewsReport(
        trade_date=date(2026, 10, 22),
        fetched=fetched,
        written=written,
        sources_ok=[] if failed else ["cls", "eastmoney"],
        sources_failed=failed or {},
        top=[NewsItem(news_date=date(2026, 10, 22), source="cls", title=f"新闻 {i}") for i in range(stored)],
    )


@pytest.fixture
def news_calls(monkeypatch):
    """打桩 `fetch_and_save`（签名与真实函数对齐，不吃 **kwargs）并记录调用。"""
    calls: list[dict[str, Any]] = []

    def fake_fetch_and_save(settings, *, trade_date=None, max_items=None):
        calls.append({"trade_date": trade_date, "max_items": max_items})
        return _report()

    monkeypatch.setattr("app.data.news.fetch_and_save", fake_fetch_and_save)
    monkeypatch.setattr("app.db.get_engine", lambda *a, **k: object())
    return calls


def _have_rows(monkeypatch, count: int) -> None:
    monkeypatch.setattr("app.db.fetch_scalar", lambda stmt, params=None, *, engine=None: count)


def test_skipped_when_news_disabled(monkeypatch, news_calls, settings: AppSettings) -> None:
    monkeypatch.setattr(settings.news, "enabled", False)
    _have_rows(monkeypatch, 0)

    result = jobs._ensure_today_news(settings)

    assert result["状态"] == "已跳过"
    assert news_calls == []


def test_no_refetch_when_today_already_has_news(monkeypatch, news_calls, settings: AppSettings) -> None:
    _have_rows(monkeypatch, 62)

    result = jobs._ensure_today_news(settings)

    assert result == {"状态": "当日已在库", "条数": 62}
    assert news_calls == []


def test_fetches_when_today_is_empty(monkeypatch, news_calls, settings: AppSettings) -> None:
    _have_rows(monkeypatch, 0)

    result = jobs._ensure_today_news(settings)

    assert len(news_calls) == 1
    assert result["状态"] == "已补抓"
    assert (result["抓到"], result["入库"], result["新增"]) == (120, 40, 12)


def test_all_sources_failed_is_reported_not_swallowed(monkeypatch, news_calls, settings: AppSettings) -> None:
    _have_rows(monkeypatch, 0)
    monkeypatch.setattr(
        "app.data.news.fetch_and_save",
        lambda settings, **_: _report(stored=0, written=0, failed={"cls": "TimeoutError"}),
    )

    result = jobs._ensure_today_news(settings)

    assert result["状态"] == "无数据"
    assert result["失败源"] == {"cls": "TimeoutError"}


def test_startup_backfill_survives_news_failure(monkeypatch, settings: AppSettings) -> None:
    """新闻抓不到不能让启动补全失败——行情与模拟仓的结论照旧产出。"""

    class _Result:
        status = "up_to_date"
        written = 0
        code = "510300"
        error = None

    class _SyncReport:
        target_date = date(2026, 10, 22)
        results = [_Result()]
        total = 1

        def summary(self) -> dict[str, Any]:
            return {"total": 1}

    def exploding_fetch(settings, **_):
        raise ConnectionError("源挂了")

    monkeypatch.setattr("app.data.sync.sync_watchlist", lambda settings, **_: _SyncReport())
    monkeypatch.setattr("app.db.fetch_scalar", lambda stmt, params=None, *, engine=None: 0)
    monkeypatch.setattr("app.db.get_engine", lambda *a, **k: object())
    monkeypatch.setattr("app.data.news.fetch_and_save", exploding_fetch)
    monkeypatch.setattr(jobs, "_advance_simulation", lambda *a, **k: {"状态": "已是最新"})

    summary = jobs.job_startup_backfill(settings)

    assert summary is not None
    assert summary["消息面"]["状态"] == "失败"
    assert "ConnectionError" in summary["消息面"]["错误"]
    assert summary["模拟仓"] == {"状态": "已是最新"}
