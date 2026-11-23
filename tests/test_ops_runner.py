"""运维中心目录与单并发的离线测试（不连库、不联网）。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from app.web import ops


def test_catalog_fields_are_human_readable():
    ids = [op.id for op in ops.OPERATIONS]
    assert len(ids) == len(set(ids)), "操作 id 不能重复"
    assert "run_incremental" not in ids and "catch_up" not in ids, "按钮不能用命令行术语命名"
    for op in ops.OPERATIONS:
        assert op.title and op.summary and op.affects and op.eta and op.prerequisites
        assert op.kind.startswith(("delegate:", "local:")), op.kind


def test_dangerous_operations_need_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ops, "STATE_PATH", tmp_path / "ops_state.json")
    monkeypatch.setattr(ops, "other_long_task", lambda exclude=None: None)
    runner = ops.OpsRunner()

    started, message = runner.start("sync_market", settings=object(), confirmed=False)
    assert not started
    assert "确认" in message
    assert runner.status()["current"] is None


def test_single_flight_with_progress_and_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ops, "STATE_PATH", tmp_path / "ops_state.json")
    monkeypatch.setattr(ops, "other_long_task", lambda exclude=None: None)

    gate = {"release": False}

    def slow(settings, progress):
        progress.update(message="正在计算区间收益…")
        while not gate["release"]:
            time.sleep(0.01)
        return "写入/更新 universe 3 行"

    monkeypatch.setitem(ops.LOCAL_HANDLERS, "universe_snapshot", slow)
    runner = ops.OpsRunner()

    started, _ = runner.start("universe_snapshot", settings=object())
    assert started

    # 第二次点击：必须被拒绝，并说明谁在跑、已跑多久
    again, reason = runner.start("sim_settle", settings=object())
    assert not again
    assert "重建收益快照" in reason and "秒" in reason

    time.sleep(0.05)
    state = runner.status()
    assert state["running"] is True
    assert state["current"]["op_id"] == "universe_snapshot"
    assert "区间收益" in state["current"]["message"]

    # 不支持停止的操作要给出可读原因，而不是假装停止
    stopped, why = runner.stop()
    assert not stopped and "不支持中途停止" in why

    gate["release"] = True
    deadline = time.time() + 3
    while runner.status()["running"] and time.time() < deadline:
        time.sleep(0.02)

    done = runner.status()
    assert done["running"] is False
    assert done["history"][0]["status"] == "ok"
    assert "universe" in done["history"][0]["summary"]
    # 落盘后重建实例（模拟刷新页面 / 重启）仍能看到上次结果
    reopened = ops.OpsRunner()
    assert reopened.history[0]["op_id"] == "universe_snapshot"


def test_failure_keeps_readable_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ops, "STATE_PATH", tmp_path / "ops_state.json")
    monkeypatch.setattr(ops, "other_long_task", lambda exclude=None: None)

    def boom(settings, progress):
        raise RuntimeError("数据库连接被拒绝")

    monkeypatch.setitem(ops.LOCAL_HANDLERS, "quality_check", boom)
    runner = ops.OpsRunner()
    started, _ = runner.start("quality_check", settings=object())
    assert started

    deadline = time.time() + 3
    while runner.status()["running"] and time.time() < deadline:
        time.sleep(0.02)

    last = runner.status()["history"][0]
    assert last["status"] == "failed"
    assert "RuntimeError" in last["error"] and "数据库连接被拒绝" in last["error"]


def test_conflict_with_existing_long_task_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ops, "STATE_PATH", tmp_path / "ops_state.json")
    monkeypatch.setattr(
        ops,
        "other_long_task",
        lambda exclude=None: {
            "source": "sync",
            "label": "行情同步",
            "message": "已处理 100/5000",
            "elapsed_seconds": 120,
        },
    )
    runner = ops.OpsRunner()
    started, reason = runner.start("sim_settle", settings=object())
    assert not started
    assert "行情同步" in reason and "120 秒" in reason
