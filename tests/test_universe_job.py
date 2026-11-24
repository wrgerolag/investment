"""标的池刷新（设置页「刷新标的池」按钮）的离线测试。

`build_universe` 全程打桩：不联网、不碰数据库。
要保住的是**状态机与互斥**——启动/完成摘要/失败/重复启动/与同步、补深互斥，
以及两个端点的信封形状。任务**没有停止能力**（底层抓取无逐批回调），
所以这里也不测停止——没有的东西不该假装有。
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.web.universe_job import UniverseJobManager


def _report(*, rejected: int = 3) -> SimpleNamespace:
    # ETF-only：build_universe 现在只抓 ETF 快照 + 指数成分股，
    # 场外基金名录/排行已不再进入标的池。
    return SimpleNamespace(
        fetched={"ETF 快照": 1683, "成分股(000300)": 300},
        by_asset={"etf": 1683, "stock": 300},
        by_category={"宽基": 1200, "行业": 783},
        rejected_returns=rejected,
        notes=[],
    )


class UniverseStub:
    """可控制的 `build_universe` 替身：记录调用、按需阻塞、按需抛异常。

    签名与真实函数对齐（显式关键字参数，不吃 `**kwargs`）——
    桩太宽松会让签名漂移测试全绿、线上才炸（上一个任务踩过）。
    """

    def __init__(self, *, block: bool = False, raises: Exception | None = None) -> None:
        self.block = block
        self.raises = raises
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def __call__(self, settings: Any, **_: Any) -> Any:
        self.calls += 1
        self.entered.set()
        if self.block:
            self.release.wait(timeout=10)
        if self.raises is not None:
            raise self.raises
        return _report()

    def wait_entered(self, timeout: float = 5.0) -> bool:
        return self.entered.wait(timeout=timeout)


def _wait(predicate, timeout: float = 10.0) -> bool:
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _wait_idle(manager: UniverseJobManager, timeout: float = 10.0) -> bool:
    return _wait(lambda: not manager.is_running(), timeout)


@pytest.fixture
def manager() -> UniverseJobManager:
    return UniverseJobManager()


@pytest.fixture
def api_manager(monkeypatch) -> UniverseJobManager:
    fresh = UniverseJobManager()
    monkeypatch.setattr("app.web.universe_job.universe_jobs", fresh)
    return fresh


# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------


def test_start_runs_to_completion_with_summary(manager, monkeypatch, settings):
    blocking = UniverseStub(block=True)
    monkeypatch.setattr("app.data.universe.build_universe", blocking)

    ok, message = manager.start(settings)
    assert ok is True
    assert "几分钟" in message
    assert blocking.wait_entered()
    assert manager.status().running is True

    blocking.release.set()
    assert _wait_idle(manager)

    status = manager.status()
    assert status.running is False
    assert status.summary["by_asset"]["etf"] == 1683
    assert "fund" not in status.summary["by_asset"], "ETF-only：标的池不再产出 fund"
    assert status.summary["rejected_returns"] == 3
    assert "刷新完成" in status.message
    assert "ETF 1,683 只" in status.message
    assert "数据质量闸门拦下 3 条异常收益" in status.message
    assert blocking.calls == 1


def test_second_start_is_rejected_while_running(manager, monkeypatch, settings):
    blocking = UniverseStub(block=True)
    monkeypatch.setattr("app.data.universe.build_universe", blocking)

    assert manager.start(settings)[0] is True
    assert blocking.wait_entered()

    ok, message = manager.start(settings)
    assert ok is False
    assert "正在进行" in message

    blocking.release.set()
    assert _wait_idle(manager)


def test_failure_lands_in_state(manager, monkeypatch, settings):
    monkeypatch.setattr(
        "app.data.universe.build_universe",
        UniverseStub(raises=ConnectionError("排行接口超时")),
    )

    assert manager.start(settings)[0] is True
    assert _wait_idle(manager)

    status = manager.status()
    assert status.error and "ConnectionError" in status.error
    assert "刷新失败" in status.message


def test_start_rejected_while_sync_running(manager, monkeypatch, settings):
    """一键同步在跑 → 拒绝（都在抓网络，不互相拖慢）。"""
    monkeypatch.setattr("app.web.sync_job.sync_jobs.is_running", lambda: True)

    ok, message = manager.start(settings)
    assert ok is False
    assert "一键同步" in message


def test_start_rejected_while_deepen_running(manager, monkeypatch, settings):
    monkeypatch.setattr("app.web.jobs.deepen_jobs.is_running", lambda: True)

    ok, message = manager.start(settings)
    assert ok is False
    assert "补深" in message


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------


def test_universe_endpoints_envelope(api_manager, monkeypatch, settings):
    from fastapi.testclient import TestClient

    from app.web.app import create_app

    blocking = UniverseStub(block=True)
    monkeypatch.setattr("app.data.universe.build_universe", blocking)
    client = TestClient(create_app(settings))

    response = client.get("/api/universe/refresh/status")
    assert response.status_code == 200
    assert response.json()["data"]["running"] is False

    response = client.post("/api/universe/refresh")
    assert response.status_code == 200
    assert response.json()["data"]["running"] is True

    assert blocking.wait_entered()
    response = client.post("/api/universe/refresh")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "universe_busy"

    blocking.release.set()
    assert _wait_idle(api_manager)

    data = client.get("/api/universe/refresh/status").json()["data"]
    assert data["running"] is False
    assert data["summary"]["by_asset"]["etf"] == 1683
    assert "刷新完成" in data["message"]
