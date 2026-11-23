"""消息面一键更新（消息面页「更新消息面」按钮）的离线测试。

`fetch_and_save` 全程打桩：不联网、不碰数据库。
要保住的是**状态机、互斥、摘要与文案**，外加"抓取成功但因子物化失败"的隔离。

两条容易糊过去的口径，这里各钉一个用例：
* `written=0` 且 `stored>0` 是**幂等生效**（已在库），不能说成"新增 0 条"——
  用户会读成"按钮白点了"；
* `stored=0` 才是真的没抓到（源全挂或返回空），必须明说，
  不能和幂等的 0 共用一句话。

任务**没有停止能力**（`NewsFetcher.fetch` 是逐源降级的一次性抓取，没有逐源回调），
所以这里不测停止——没有的东西不该假装有。
"""

from __future__ import annotations

import threading
import time
from datetime import date
from typing import Any

import pytest

from app.data.news import NewsItem, NewsReport
from app.web.news_job import NewsJobManager


def _report(*, fetched: int = 210, stored: int = 40, written: int = 12, failed: dict[str, str] | None = None):
    """替身必须与真实 `NewsReport` 语义一致：`written <= len(top)`，
    且 `top` 为空时 `written` 必为 0（全源失败）。"""
    return NewsReport(
        trade_date=date(2026, 10, 22),
        fetched=fetched,
        written=written,
        sources_ok=[] if failed else ["cls", "eastmoney"],
        sources_failed=failed or {},
        top=[NewsItem(news_date=date(2026, 10, 22), source="cls", title=f"新闻 {i}") for i in range(stored)],
    )


class _FactorReport:
    def __init__(self, days: int = 1) -> None:
        self.days = days
        self.events = 86
        self.source_version = "news_event@v4"
        self.skipped_days = 0
        self.pruned_days = 0


class NewsStub:
    """可控制的 `fetch_and_save` 替身（阻塞 / 抛异常 / 指定返回值）。"""

    def __init__(
        self,
        *,
        block: bool = False,
        raises: Exception | None = None,
        report: NewsReport | None = None,
    ) -> None:
        self.block = block
        self.raises = raises
        self.report = report
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def __call__(self, settings: Any, *, trade_date: Any = None, max_items: Any = None) -> Any:
        self.calls += 1
        self.entered.set()
        if self.block:
            self.release.wait(timeout=10)
        if self.raises is not None:
            raise self.raises
        return self.report if self.report is not None else _report()

    def wait_entered(self, timeout: float = 5.0) -> bool:
        return self.entered.wait(timeout=timeout)


def _wait(predicate, timeout: float = 10.0) -> bool:
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _wait_idle(manager: NewsJobManager, timeout: float = 10.0) -> bool:
    return _wait(lambda: not manager.is_running(), timeout)


@pytest.fixture
def manager() -> NewsJobManager:
    return NewsJobManager()


@pytest.fixture
def api_manager(monkeypatch) -> NewsJobManager:
    fresh = NewsJobManager()
    monkeypatch.setattr("app.web.news_job.news_jobs", fresh)
    return fresh


@pytest.fixture
def factor_build(monkeypatch):
    """打桩因子物化（纯聚合、不花钱），记录是否被调用。"""
    calls: list[dict[str, Any]] = []

    def fake_build(settings, *, start=None, end=None, prompt_version=None):
        calls.append({"start": start, "end": end})
        return _FactorReport()

    monkeypatch.setattr("app.analysis.news_factor.build_factors", fake_build)
    return calls


# ---------------------------------------------------------------------------
# 状态机与文案
# ---------------------------------------------------------------------------


def test_start_runs_to_completion_with_summary(manager, monkeypatch, settings, factor_build):
    blocking = NewsStub(block=True)
    monkeypatch.setattr("app.data.news.fetch_and_save", blocking)

    ok, message = manager.start(settings)
    assert ok is True
    assert "几十秒" in message
    assert blocking.wait_entered()
    assert manager.status().running is True

    blocking.release.set()
    assert _wait_idle(manager)

    status = manager.status()
    assert status.running is False
    assert status.error is None
    assert status.summary["trade_date"] == "2026-10-22"
    assert status.summary["fetched"] == 210
    assert status.summary["stored"] == 40
    assert status.summary["written"] == 12
    assert status.summary["sources_ok"] == ["cls", "eastmoney"]
    assert status.summary["factor_days"] == 1
    assert "抓到 210 条、保留 40 条，新增 12 条" in status.message
    assert "因子已物化 1 天" in status.message
    # 只算当天，不做全表重算
    assert factor_build == [{"start": date(2026, 10, 22), "end": date(2026, 10, 22)}]


def test_idempotent_refetch_says_already_stored(manager, monkeypatch, settings, factor_build):
    """`written=0` 且 `stored>0`：幂等生效，不能说成"新增 0 条"。"""
    monkeypatch.setattr(
        "app.data.news.fetch_and_save",
        NewsStub(report=_report(fetched=209, written=0)),
    )

    assert manager.start(settings)[0] is True
    assert _wait_idle(manager)

    message = manager.status().message
    assert "抓到 209 条、保留 40 条" in message
    assert "全部已在库" in message and "幂等" in message
    assert "新增" not in message


def test_all_sources_failed_is_stated_plainly(manager, monkeypatch, settings, factor_build):
    """`stored=0`：所有源都失败，必须明说，且不去物化因子（没有新数据可算）。"""
    monkeypatch.setattr(
        "app.data.news.fetch_and_save",
        NewsStub(report=_report(fetched=0, stored=0, written=0, failed={"cls": "TimeoutError: 超时"})),
    )

    assert manager.start(settings)[0] is True
    assert _wait_idle(manager)

    status = manager.status()
    assert "一条都没抓到" in status.message
    assert "1 个源失败或返回空" in status.message
    assert status.summary["stored"] == 0
    assert status.summary["sources_ok"] == []
    assert "factor_days" not in status.summary
    assert factor_build == []


def test_partial_source_failure_is_counted(manager, monkeypatch, settings, factor_build):
    monkeypatch.setattr(
        "app.data.news.fetch_and_save",
        NewsStub(report=_report(failed={"sina": "ConnectionError: 连接被重置"})),
    )

    assert manager.start(settings)[0] is True
    assert _wait_idle(manager)
    assert "1 个源失败" in manager.status().message


def test_failure_lands_in_state_not_killing_thread(manager, monkeypatch, settings, factor_build):  # noqa: ARG001
    monkeypatch.setattr(
        "app.data.news.fetch_and_save",
        NewsStub(raises=ConnectionError("新闻源全部超时")),
    )

    assert manager.start(settings)[0] is True
    assert _wait_idle(manager)

    status = manager.status()
    assert status.running is False
    assert status.error and "ConnectionError" in status.error
    assert "抓取失败" in status.message
    assert "本地新闻保持上一次的内容" in status.message


def test_factor_build_failure_does_not_break_fetch_summary(
    manager, monkeypatch, settings, factor_build
):  # noqa: ARG001 - 物化改由异常版本接管
    def exploding_build(settings, *, start=None, end=None, prompt_version=None):
        raise MemoryError("聚合时内存不足")

    monkeypatch.setattr("app.data.news.fetch_and_save", NewsStub())
    monkeypatch.setattr("app.analysis.news_factor.build_factors", exploding_build)

    assert manager.start(settings)[0] is True
    assert _wait_idle(manager)

    status = manager.status()
    # 抓取结论仍在，只是多了一条物化失败
    assert "抓到 210 条" in status.message
    assert "MemoryError" in status.summary["factor_error"]
    assert status.error is None


def test_second_start_is_rejected_while_running(manager, monkeypatch, settings, factor_build):  # noqa: ARG001
    blocking = NewsStub(block=True)
    monkeypatch.setattr("app.data.news.fetch_and_save", blocking)

    assert manager.start(settings)[0] is True
    assert blocking.wait_entered()

    ok, message = manager.start(settings)
    assert ok is False
    assert "正在进行" in message
    assert manager.status().action_ok is False

    blocking.release.set()
    assert _wait_idle(manager)


@pytest.mark.parametrize(
    ("target", "label"),
    [
        ("app.web.sync_job.sync_jobs", "一键同步"),
        ("app.web.universe_job.universe_jobs", "标的池刷新"),
        ("app.web.jobs.deepen_jobs", "补深"),
    ],
)
def test_start_rejected_while_other_network_job_running(manager, monkeypatch, settings, target, label):
    """与 sync / 标的池 / 补深互斥：四个任务都占网络与数据源，同时跑会互相拖慢。"""
    module, attr = target.rsplit(".", 1)
    monkeypatch.setattr(f"{module}.{attr}.is_running", lambda: True)

    ok, message = manager.start(settings)
    assert ok is False
    assert label in message


# ---------------------------------------------------------------------------
# 反向互斥：消息面在跑时，另外两个按钮也要拒绝
# ---------------------------------------------------------------------------


def test_sync_rejected_while_news_running(monkeypatch, settings):
    from app.web.news_job import news_jobs
    from app.web.sync_job import SyncJobManager

    monkeypatch.setattr(news_jobs, "is_running", lambda: True)
    ok, message = SyncJobManager().start(settings)
    assert ok is False
    assert "消息面" in message


def test_universe_rejected_while_news_running(monkeypatch, settings):
    from app.web.news_job import news_jobs
    from app.web.universe_job import UniverseJobManager

    monkeypatch.setattr(news_jobs, "is_running", lambda: True)
    ok, message = UniverseJobManager().start(settings)
    assert ok is False
    assert "消息面" in message


# ---------------------------------------------------------------------------
# `written` 这个数字本身（真实缺陷：psycopg 对 ON CONFLICT 返回 rowcount=-1）
# ---------------------------------------------------------------------------


class _Scalar:
    def __init__(self, value: int) -> None:
        self._value = value

    def scalar(self) -> int:
        return self._value


class _CountingConnection:
    """按调用顺序返回「写前行数」「写后行数」，并记录执行过的 SQL。"""

    def __init__(self, before: int, after: int) -> None:
        self._values = [before, after]
        self.sql: list[str] = []

    def execute(self, stmt: Any, params: Any = None) -> _Scalar:
        self.sql.append(str(stmt))
        return _Scalar(self._values.pop(0))


def _save_news_with_counts(monkeypatch, settings, *, before: int, after: int, upsert_rowcount: int) -> int:
    from contextlib import contextmanager

    from app.data.news import NewsItem, NewsReport, save_news

    connection = _CountingConnection(before, after)

    @contextmanager
    def fake_transaction(engine=None, *, settings=None):
        yield connection

    monkeypatch.setattr("app.data.news.get_engine", lambda *a, **k: object())
    monkeypatch.setattr("app.data.news.transaction", fake_transaction)
    # 真实驱动行为：INSERT ... ON CONFLICT 的 rowcount 是 -1，`app.db.upsert`
    # 只累加可信正数，所以这里传 0 才是线上看到的样子
    # （`news.py` 是模块级 `from app.db import upsert`，必须打在它自己那份绑定上）
    monkeypatch.setattr("app.data.news.upsert", lambda *a, **k: upsert_rowcount)

    report = NewsReport(
        trade_date=date(2026, 10, 22),
        fetched=60,
        top=[NewsItem(news_date=date(2026, 10, 22), source="cls", title=f"新闻 {i}") for i in range(3)],
    )
    written = save_news(settings, report)
    assert report.written == written
    return written


def test_save_news_reports_real_inserts_not_rowcount(monkeypatch, settings) -> None:
    """库里真多了 3 行就必须报 3 —— 以前直接拿 upsert 的 rowcount，恒报 0，
    于是"消息面新增 0 条"里混着真没新增和数字测不出来两种情况。"""
    assert _save_news_with_counts(monkeypatch, settings, before=100, after=103, upsert_rowcount=0) == 3


def test_save_news_reports_zero_when_truly_idempotent(monkeypatch, settings) -> None:
    assert _save_news_with_counts(monkeypatch, settings, before=103, after=103, upsert_rowcount=0) == 0


def test_save_news_empty_report_writes_nothing(monkeypatch, settings) -> None:
    from app.data.news import NewsReport, save_news

    def boom(*a, **k):
        raise AssertionError("top 为空时不该碰数据库")

    monkeypatch.setattr("app.data.news.get_engine", boom)
    assert save_news(settings, NewsReport(trade_date=date(2026, 10, 22))) == 0


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------


def test_news_refresh_endpoints_envelope(api_manager, monkeypatch, settings, factor_build):  # noqa: ARG001
    from fastapi.testclient import TestClient

    from app.web.app import create_app

    blocking = NewsStub(block=True)
    monkeypatch.setattr("app.data.news.fetch_and_save", blocking)
    client = TestClient(create_app(settings))

    response = client.get("/api/news/refresh/status")
    assert response.status_code == 200
    body = response.json()
    assert body["data"]["running"] is False
    assert "meta" in body

    response = client.post("/api/news/refresh")
    assert response.status_code == 200
    assert response.json()["data"]["running"] is True

    assert blocking.wait_entered()
    response = client.post("/api/news/refresh")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "news_busy"

    blocking.release.set()
    assert _wait_idle(api_manager)

    data = client.get("/api/news/refresh/status").json()["data"]
    assert data["running"] is False
    assert data["summary"]["written"] == 12
    assert "抓到 210 条" in data["message"]
