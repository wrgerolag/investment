"""模拟仓实验 REST（R8）的离线契约测试。

不起真实库：lab 的函数与后台运行器全部替身，只锁 HTTP 形状——
query 参数校验、404/409 错误码，以及「先确认实验存在再启线程」的顺序。
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import AppSettings
from app.sim import lab
from app.web import api_lab
from app.web.app import create_app
from app.web.lab_job import LabJob


class _Job:
    """lab_job 替身：记录 start 调用，可注入「忙」与正常两种状态。"""

    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []
        self.raise_on_start: Exception | None = None
        self.state: dict[str, Any] = {
            "running": False,
            "experiment_id": None,
            "started_at": None,
            "finished_at": None,
            "result": None,
            "error": None,
        }

    def start(
        self,
        settings: AppSettings,
        experiment_id: str,
        *,
        max_arms: int | None = None,
        max_seconds: int | None = None,
        fail_fast: bool = False,
    ) -> dict[str, Any]:
        if self.raise_on_start:
            raise self.raise_on_start
        self.started.append(
            {
                "experiment_id": experiment_id,
                "max_arms": max_arms,
                "max_seconds": max_seconds,
                "fail_fast": fail_fast,
            }
        )
        self.state.update({"running": True, "experiment_id": experiment_id})
        return dict(self.state)

    def status(self) -> dict[str, Any]:
        return dict(self.state)


def _show_ok(settings: AppSettings, experiment_id: str, *, include_equity: bool = True) -> dict[str, Any]:
    return {"experiment": {"experiment_id": experiment_id}, "arms": [], "summary": {}}


def _wait_idle(job: LabJob, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = job.status()
        if not state["running"]:
            return state
        time.sleep(0.01)
    raise AssertionError("后台实验线程 5 秒内没有结束")


@pytest.fixture()
def client(monkeypatch):
    job = _Job()
    monkeypatch.setattr(api_lab, "lab_job", job)
    return TestClient(create_app(AppSettings())), job


# ---------------------------------------------------------------------------
# HTTP 契约
# ---------------------------------------------------------------------------


def test_list_experiments_returns_items(client, monkeypatch):
    http, _job = client
    monkeypatch.setattr(
        lab,
        "list_experiments",
        lambda settings, *, limit=50: {
            "items": [{"experiment_id": "EXP-a", "arms": 2, "arms_done": 1}],
            "total": 1,
            "limit": limit,
        },
    )

    response = http.get("/api/sim/lab/experiments?limit=5")

    assert response.status_code == 200
    body = response.json()
    assert body["data"]["items"][0]["experiment_id"] == "EXP-a"
    assert body["data"]["items"][0]["arms_done"] == 1
    assert body["data"]["limit"] == 5
    assert "server_time" in body["meta"]


def test_run_status_is_pollable(client):
    http, job = client
    job.state.update({"running": True, "experiment_id": "EXP-a"})

    response = http.get("/api/sim/lab/run/status")

    assert response.status_code == 200
    assert response.json()["data"]["running"] is True
    assert response.json()["data"]["experiment_id"] == "EXP-a"


def test_unknown_experiment_detail_is_404(client, monkeypatch):
    http, _job = client

    def missing(settings: AppSettings, experiment_id: str, *, include_equity: bool = True):
        raise ValueError(f"没有这个实验：{experiment_id}")

    monkeypatch.setattr(lab, "show_experiment", missing)

    response = http.get("/api/sim/lab/experiments/EXP-x")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "experiment_not_found"


def test_run_starts_background_job(client, monkeypatch):
    http, job = client
    monkeypatch.setattr(lab, "show_experiment", _show_ok)

    response = http.post(
        "/api/sim/lab/experiments/EXP-a/run?max_arms=2&max_seconds=30&fail_fast=true"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["data"]["running"] is True
    assert body["meta"]["experiment_id"] == "EXP-a"
    assert job.started == [
        {"experiment_id": "EXP-a", "max_arms": 2, "max_seconds": 30, "fail_fast": True}
    ]


def test_run_rejects_bad_budgets_without_starting(client, monkeypatch):
    http, job = client
    monkeypatch.setattr(lab, "show_experiment", _show_ok)

    arms = http.post("/api/sim/lab/experiments/EXP-a/run?max_arms=0")
    seconds = http.post("/api/sim/lab/experiments/EXP-a/run?max_seconds=0")

    assert arms.status_code == 400
    assert arms.json()["error"]["code"] == "invalid_max_arms"
    assert seconds.status_code == 400
    assert seconds.json()["error"]["code"] == "invalid_max_seconds"
    assert job.started == []


def test_run_does_not_start_job_for_unknown_experiment(client, monkeypatch):
    http, job = client

    def missing(settings: AppSettings, experiment_id: str, *, include_equity: bool = True):
        raise ValueError("没有这个实验")

    monkeypatch.setattr(lab, "show_experiment", missing)

    response = http.post("/api/sim/lab/experiments/EXP-x/run")

    assert response.status_code == 404
    assert job.started == []


def test_run_returns_409_when_another_experiment_runs(client, monkeypatch):
    http, job = client
    monkeypatch.setattr(lab, "show_experiment", _show_ok)
    job.raise_on_start = RuntimeError("实验已在运行：EXP-a")

    response = http.post("/api/sim/lab/experiments/EXP-b/run")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "lab_busy"
    assert "EXP-a" in response.json()["error"]["message"]


def test_evaluate_returns_verdict(client, monkeypatch):
    http, _job = client
    monkeypatch.setattr(
        lab,
        "evaluate_experiment",
        lambda settings, experiment_id: {
            "experiment_id": experiment_id,
            "verdict": "reject",
            "dsr": 0.42,
        },
    )

    response = http.post("/api/sim/lab/experiments/EXP-a/evaluate")

    assert response.status_code == 200
    assert response.json()["data"] == {
        "experiment_id": "EXP-a",
        "verdict": "reject",
        "dsr": 0.42,
    }


# ---------------------------------------------------------------------------
# 后台运行器本身
# ---------------------------------------------------------------------------


def test_lab_job_runs_in_background_and_records_result(monkeypatch):
    done = threading.Event()

    def fake_run(settings: AppSettings, experiment_id: str, **kwargs: Any) -> dict[str, Any]:
        done.set()
        return {"experiment_id": experiment_id, "kwargs": kwargs}

    monkeypatch.setattr(lab, "run_experiment", fake_run)
    job = LabJob()

    snapshot = job.start(AppSettings(), "EXP-a", max_arms=3, max_seconds=60)

    assert snapshot["running"] is True
    assert snapshot["experiment_id"] == "EXP-a"
    assert done.wait(5)
    state = _wait_idle(job)
    assert state["error"] is None
    assert state["result"] == {
        "experiment_id": "EXP-a",
        "kwargs": {"max_arms": 3, "max_seconds": 60, "fail_fast": False},
    }
    assert state["finished_at"] is not None


def test_lab_job_records_background_failure(monkeypatch):
    def boom(settings: AppSettings, experiment_id: str, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("撮合炸了")

    monkeypatch.setattr(lab, "run_experiment", boom)
    job = LabJob()

    job.start(AppSettings(), "EXP-a")
    state = _wait_idle(job)

    assert state["result"] is None
    assert "撮合炸了" in (state["error"] or "")
    assert state["running"] is False


def test_lab_job_rejects_concurrent_start():
    job = LabJob()
    job._state.update({"running": True, "experiment_id": "EXP-a"})

    with pytest.raises(RuntimeError, match="实验已在运行：EXP-a"):
        job.start(AppSettings(), "EXP-b")
