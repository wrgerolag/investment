"""一键同步（横幅「立即刷新数据」按钮）的离线测试。

`sync_watchlist` 全程打桩：不联网、不碰数据库。
这里要保住的是**状态机**——启动/心跳/完成摘要/重复启动/停止/与补深互斥，
以及三个端点的信封形状。
"""

from __future__ import annotations

import threading
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from app.web.sync_job import SyncJobManager


def _result(code: str, status: str, written: int = 0) -> SimpleNamespace:
    return SimpleNamespace(code=code, status=status, written=written)


def _report(*, stopped: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        stopped=stopped,
        target_date=date(2026, 10, 21),
        results=[
            _result("600011", "ok", written=1),
            _result("600519", "up_to_date"),
            _result("000001", "ok", written=2),
        ],
    )


def _news_report(written: int = 7, stored: int = 40) -> SimpleNamespace:
    """替身必须**与真实 NewsReport 的语义一致**：`top` 是保留下来的条数，
    `written` 是其中真正新增的行数（写前/写后求差），所以 `written <= len(top)`，
    且 `top` 为空时 `written` 必为 0（全源失败）。以前这里写的是
    `top=[] , written=7` 这种真实世界不存在的组合，
    正好把"页面看不到消息面更新"的那类 bug 掩盖掉。
    """
    return SimpleNamespace(
        trade_date=date(2026, 10, 21),
        fetched=42,
        written=written,
        sources_ok=["akshare"] if stored else [],
        sources_failed={} if stored else {"cls": "TimeoutError: 超时"},
        top=[{"title": f"新闻 {index}"} for index in range(stored)],
    )


class SyncStub:
    """可控制的 `sync_watchlist` 替身：记录调用、按需阻塞、按需抛异常。

    **签名与真实函数对齐**（显式关键字参数，不吃 `**kwargs`）：
    调用方多传一个参数就会在这里炸，和真实环境一样——
    避免"桩太宽松导致签名漂移测试全绿"。
    """

    def __init__(
        self,
        *,
        block: bool = False,
        raises: Exception | None = None,
        report: Any = None,
    ) -> None:
        self.block = block
        self.raises = raises
        self.report_override = report
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        settings: Any,
        *,
        register: bool = False,
        should_stop: Any = None,
        on_progress: Any = None,
        reset_backoff: bool = False,
        all_instruments: bool = False,
    ) -> Any:
        self.calls.append(
            {
                "register": register,
                "should_stop": should_stop,
                "on_progress": on_progress,
                "reset_backoff": reset_backoff,
                "all_instruments": all_instruments,
            }
        )
        self.entered.set()
        if self.block:
            self.release.wait(timeout=10)
        if on_progress is not None:
            on_progress(1, 3, "600011")
            on_progress(2, 3, "600519")
        if self.raises is not None:
            raise self.raises
        return self.report_override if self.report_override is not None else _report()

    def wait_entered(self, timeout: float = 5.0) -> bool:
        return self.entered.wait(timeout=timeout)


def _wait(predicate, timeout: float = 10.0) -> bool:
    """轮询等待条件成立（线程时序在测试里不可假设，只能等）。"""
    import time

    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _wait_idle(manager: SyncJobManager, timeout: float = 10.0) -> bool:
    return _wait(lambda: not manager.is_running(), timeout)


@pytest.fixture
def manager() -> SyncJobManager:
    return SyncJobManager()


@pytest.fixture
def stub_news(monkeypatch):
    """把新闻抓取换成可控制的替身（返回控制器，可设 raises 制造失败）。"""

    class NewsStub:
        def __init__(self) -> None:
            self.raises: Exception | None = None
            self.report: Any = None
            self.calls = 0

        def __call__(self, settings: Any, **_: Any) -> Any:
            self.calls += 1
            if self.raises is not None:
                raise self.raises
            return self.report if self.report is not None else _news_report()

    fake = NewsStub()
    monkeypatch.setattr("app.data.news.fetch_and_save", fake)
    return fake


@pytest.fixture
def stub_universe(monkeypatch):
    """把股票池刷新换成可控制的替身（真实实现要跑 3 分钟，测试必须挡掉）。"""

    class UniverseStub:
        def __init__(self) -> None:
            self.raises: Exception | None = None
            self.calls = 0

        def __call__(self, settings: Any, **_: Any) -> Any:
            self.calls += 1
            if self.raises is not None:
                raise self.raises
            return 5193

    fake = UniverseStub()
    monkeypatch.setattr("app.data.universe.sync_stock_universe_from_bars", fake)
    return fake


@pytest.fixture
def api_manager(monkeypatch) -> SyncJobManager:
    """给 API 端点用的独立 manager（端点在函数体内 import 单例，可被 patch）。"""
    fresh = SyncJobManager()
    monkeypatch.setattr("app.web.sync_job.sync_jobs", fresh)
    return fresh


# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------


def test_sync_watchlist_accepts_progress_callbacks():
    """契约测试：`sync_watchlist` 必须接受停止/心跳回调并透传。

    为什么值得单测：Web 一键同步靠这两个回调实现"停止"和"进度条"，
    而桩函数用 `**kwargs` 什么都接——签名不匹配时单元测试全绿、
    真实服务一跑就 `TypeError`（这个 bug 就是这么漏过去的）。
    """
    import inspect

    from app.data.sync import sync_watchlist

    params = inspect.signature(sync_watchlist).parameters
    assert "should_stop" in params
    assert "on_progress" in params


def test_start_runs_to_completion_with_summary(manager, monkeypatch, stub_news, stub_universe, settings):
    # 用会阻塞的替身：「运行中」这个窗口在测试里稳定存在
    # （不阻塞的桩会让线程瞬间跑完，running 断言变成拼手速）
    blocking = SyncStub(block=True)
    monkeypatch.setattr("app.data.sync.sync_watchlist", blocking)

    ok, message = manager.start(settings)

    assert ok is True
    assert "后台" in message
    assert blocking.wait_entered()
    assert manager.status().running is True

    blocking.release.set()
    # 心跳写进了状态（放行后逐只回调，时序确定）
    assert _wait(lambda: manager.status().done == 2)
    assert manager.status().current_code == "600519"

    assert _wait_idle(manager)
    status = manager.status()
    assert status.running is False
    assert status.summary["updated"] == 2
    assert status.summary["up_to_date"] == 1
    assert status.summary["failed"] == 0
    assert status.summary["written"] == 3
    assert status.summary["target_date"] == "2026-10-21"
    assert "同步完成" in status.message
    # 消息面一起刷了（这就是"行情新、消息面停昨天"的修复）
    assert status.summary["news"] == {
        "trade_date": "2026-10-21",
        "fetched": 42,
        "stored": 40,
        "written": 7,
        "sources_ok": ["akshare"],
        "sources_failed": {},
    }
    assert "消息面抓到 42 条、保留 40 条，新增 7 条" in status.message
    assert stub_news.calls == 1
    # 有新日线 → 股票池统计刷新（选股粗筛层的数据源）
    assert status.summary["universe"] == {"refreshed": True}
    assert "股票池统计已刷新" in status.message
    assert stub_universe.calls == 1
    # 登记标的 + 停止/心跳回调都传下去了
    assert blocking.calls[0]["register"] is True
    assert callable(blocking.calls[0]["should_stop"])
    assert callable(blocking.calls[0]["on_progress"])


def test_idempotent_news_says_already_stored(manager, monkeypatch, stub_news, stub_universe, settings):
    """重抓同一天：`written=0` 是幂等生效，不能说成"新增 0 条"让用户以为没更新。"""
    blocking = SyncStub(block=True)
    monkeypatch.setattr("app.data.sync.sync_watchlist", blocking)
    stub_news.report = _news_report(written=0)

    manager.start(settings)
    assert blocking.wait_entered()
    blocking.release.set()
    assert _wait_idle(manager)

    message = manager.status().message
    assert "消息面抓到 42 条、保留 40 条" in message
    assert "全部已在库" in message and "幂等" in message
    assert "新增" not in message


def test_all_news_sources_failed_is_not_reported_as_zero_new(
    manager, monkeypatch, stub_news, stub_universe, settings
):
    """所有源都失败时要明说"没抓到"——它和幂等的 0 条是两件不同的事。"""
    blocking = SyncStub(block=True)
    monkeypatch.setattr("app.data.sync.sync_watchlist", blocking)
    stub_news.report = _news_report(written=0, stored=0)

    manager.start(settings)
    assert blocking.wait_entered()
    blocking.release.set()
    assert _wait_idle(manager)

    status = manager.status()
    assert "所有新闻源都失败" in status.message
    assert "新增 0 条" not in status.message
    assert status.summary["news"]["stored"] == 0
    assert status.summary["news"]["sources_ok"] == []
    assert status.summary["news"]["sources_failed"] == {"cls": "TimeoutError: 超时"}
    # 行情结论不受影响
    assert status.summary["updated"] == 2


def test_universe_refresh_skipped_when_no_new_bars(manager, monkeypatch, stub_news, stub_universe, settings):
    """没有新日线时不刷新股票池——bars 没变，重算是白跑 3 分钟。"""
    all_fresh = SimpleNamespace(
        stopped=False,
        target_date=date(2026, 10, 21),
        results=[_result("600011", "up_to_date"), _result("600519", "up_to_date")],
    )
    monkeypatch.setattr("app.data.sync.sync_watchlist", SyncStub(report=all_fresh))

    assert manager.start(settings)[0] is True
    assert _wait_idle(manager)

    status = manager.status()
    assert status.summary["written"] == 0
    assert "universe" not in status.summary
    assert stub_universe.calls == 0


def test_universe_refresh_failure_does_not_break_summary(
    manager, monkeypatch, stub_news, stub_universe, settings
):
    """股票池刷新挂掉只让那一段失败，同步/新闻结论照常。"""
    blocking = SyncStub(block=True)
    monkeypatch.setattr("app.data.sync.sync_watchlist", blocking)
    stub_universe.raises = MemoryError("pandas 装不下 1720 万行")

    manager.start(settings)
    assert blocking.wait_entered()
    blocking.release.set()
    assert _wait_idle(manager)

    status = manager.status()
    assert status.summary["updated"] == 2
    assert "MemoryError" in status.summary["universe"]["error"]
    assert "股票池刷新失败" in status.message
    assert "消息面抓到 42 条、保留 40 条，新增 7 条" in status.message  # 新闻结论不受牵连


def test_news_failure_does_not_break_sync_summary(manager, monkeypatch, stub_news, stub_universe, settings):
    """新闻源挂掉只让消息面那段失败，行情结论照常产出。"""
    blocking = SyncStub(block=True)
    monkeypatch.setattr("app.data.sync.sync_watchlist", blocking)
    stub_news.raises = ConnectionError("新闻源超时")

    manager.start(settings)
    assert blocking.wait_entered()
    blocking.release.set()
    assert _wait_idle(manager)

    status = manager.status()
    assert status.running is False
    # 行情摘要完好
    assert status.summary["updated"] == 2
    assert "ConnectionError" in status.summary["news"]["error"]
    assert "消息面抓取失败" in status.message
    assert "不影响行情数据" in status.message


def test_second_start_is_rejected_while_running(manager, settings, stub_news, stub_universe):
    """`stub_news` / `stub_universe` 不是摆设：放行后任务还会接着抓新闻、刷股票池，
    不打桩就会真联网 + 真跑 3 分钟的本地重算，`_wait_idle` 变成拼手速。
    """
    blocking = SyncStub(block=True)
    import app.data.sync as sync_module

    original = sync_module.sync_watchlist
    sync_module.sync_watchlist = blocking
    try:
        assert manager.start(settings)[0] is True
        assert blocking.wait_entered()

        ok, message = manager.start(settings)
        assert ok is False
        assert "正在进行" in message
        assert manager.status().action_ok is False

        blocking.release.set()
        assert _wait_idle(manager)
    finally:
        sync_module.sync_watchlist = original


def test_stop_flows_into_sync_and_summary(manager, settings, stub_news, stub_universe):
    blocking = SyncStub(block=True)
    import app.data.sync as sync_module

    original = sync_module.sync_watchlist
    sync_module.sync_watchlist = blocking
    try:
        manager.start(settings)
        assert blocking.wait_entered()

        ok, message = manager.stop()
        assert ok is True
        assert "停止请求" in message
        assert "停止" in manager.status().message

        blocking.release.set()
        assert _wait_idle(manager)
        # should_stop 在放行后应为 True（同步会在下一只前退出）
        assert blocking.calls[0]["should_stop"]() is True
    finally:
        sync_module.sync_watchlist = original


def test_stop_without_running_job_is_rejected(manager):
    ok, message = manager.stop()
    assert ok is False
    assert "没有正在运行" in message


def test_failure_lands_in_state_instead_of_killing_thread(manager, monkeypatch, settings):
    monkeypatch.setattr(
        "app.data.sync.sync_watchlist",
        SyncStub(raises=ConnectionError("Remote end closed file")),
    )

    assert manager.start(settings)[0] is True
    assert _wait_idle(manager)

    status = manager.status()
    assert status.running is False
    assert "ConnectionError" in (status.error or "")
    assert "同步失败" in status.message


def test_start_rejected_while_deepen_running(manager, monkeypatch, settings):
    monkeypatch.setattr("app.web.jobs.deepen_jobs.is_running", lambda: True)

    ok, message = manager.start(settings)

    assert ok is False
    assert "补深" in message


def test_start_rejected_while_universe_refresh_running(manager, monkeypatch, settings):
    """标的池刷新在跑 → 拒绝同步（两个都抓网络，不互相拖慢）。"""
    monkeypatch.setattr("app.web.universe_job.universe_jobs.is_running", lambda: True)

    ok, message = manager.start(settings)

    assert ok is False
    assert "标的池刷新" in message


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------


def test_sync_endpoints_envelope(api_manager, monkeypatch, stub_news, stub_universe, settings):
    from fastapi.testclient import TestClient

    from app.web.app import create_app

    # 用会阻塞的替身，确保"运行中"这个窗口在测试里稳定存在
    blocking = SyncStub(block=True)
    monkeypatch.setattr("app.data.sync.sync_watchlist", blocking)
    client = TestClient(create_app(settings))

    # 空闲：状态可读、停止被拒
    response = client.get("/api/sync/status")
    assert response.status_code == 200
    body = response.json()
    assert body["data"]["running"] is False
    assert body["data"]["summary"] == {}

    response = client.post("/api/sync/stop")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "sync_not_running"

    # 启动 → 运行中 → 重复启动 409
    response = client.post("/api/sync")
    assert response.status_code == 200
    assert response.json()["data"]["running"] is True

    assert blocking.wait_entered()
    response = client.post("/api/sync")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "sync_busy"
    assert "正在进行" in response.json()["error"]["message"]

    # 放行 → 跑完出摘要
    blocking.release.set()
    assert _wait_idle(api_manager)
    response = client.get("/api/sync/status")
    data = response.json()["data"]
    assert data["running"] is False
    assert data["summary"]["updated"] == 2
    assert data["summary"]["news"]["written"] == 7
    assert "同步完成" in data["message"]
    assert "消息面抓到 42 条、保留 40 条，新增 7 条" in data["message"]
