"""回归测试：补深任务状态的持久化。

为什么需要落盘
==============
"进度数字"本身**从数据库推导**，所以重启不会丢。
但「上次什么时候跑的、跑了多少只、报了什么错」只存在于内存，
进程一重启就空白——用户会以为"从来没跑过"，于是重复点击。

更要紧的是**诚实**：如果磁盘上写着 `running=True` 而进程里根本没有线程，
说明上次是被强杀的（关机 / 任务管理器结束进程 / 崩溃）。
这时必须如实说"上次中断了"，不能假装它还在跑，也不能假装一切正常。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import app.web.jobs as jobs


@pytest.fixture()
def state_file(tmp_path, monkeypatch):
    """把状态文件重定向到临时目录，**绝不碰真实的 logs/**。

    这条 monkeypatch 是硬性要求：测试如果写到真实的
    `logs/deepen_job.json`，界面上会显示"补深完成（210 只）"这种**假状态**，
    而用户完全无从分辨。实测踩到过一次，所以这里显式隔离。
    """
    target = tmp_path / "deepen_job.json"
    monkeypatch.setattr(jobs, "_state_path", lambda: target)
    # 双保险：确认重定向真的生效（否则整个测试类都会污染真实文件）
    assert jobs._state_path() == target, "状态文件重定向失败，会污染真实 logs/"
    assert not str(jobs._state_path()).startswith(str(Path.cwd() / "logs")), (
        "测试不得写入项目真实的 logs/ 目录"
    )
    return target


class TestSaveAndLoad:
    def test_roundtrip_normal_completion(self, state_file) -> None:
        status = jobs.DeepenStatus(
            running=False,
            started_at="2026-10-18T08:00:00+00:00",
            last_progress_at="2026-10-18T09:30:00+00:00",
            finished_at="2026-10-18T09:31:00+00:00",
            message="补深完成（210 只），标的池已重建。",
        )
        jobs._save_state(status)

        assert state_file.exists()
        restored = jobs._load_state()
        assert restored.running is False
        assert restored.message == "补深完成（210 只），标的池已重建。"
        assert restored.finished_at == "2026-10-18T09:31:00+00:00"
        assert restored.error is None

    def test_error_survives(self, state_file) -> None:
        status = jobs.DeepenStatus(
            message="补深任务出错",
            error="OperationalError: 连接被重置",
        )
        jobs._save_state(status)
        restored = jobs._load_state()
        assert "连接被重置" in (restored.error or "")

    def test_progress_numbers_not_persisted(self, state_file) -> None:
        """**进度数字不落盘**——它每次从数据库重算，落盘只会记录过期数字。"""
        status = jobs.DeepenStatus(
            stocks_total=5233, stocks_full=44, pending=5189, bars_total=8_719_076,
            db_size="1914 MB", message="x",
        )
        jobs._save_state(status)
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        for key in ("stocks_total", "stocks_full", "pending", "bars_total", "db_size", "percent"):
            assert key not in raw, f"{key} 不该落盘（会变成过期数字）"


class TestCrashRecovery:
    """上次被强杀的情况。"""

    def test_running_on_disk_but_no_thread(self, state_file) -> None:
        """磁盘 running=True 但本进程没线程 -> 如实说"中断了"。"""
        status = jobs.DeepenStatus(
            running=True,
            last_progress_at="2026-10-18T09:30:00+00:00",
            message="补深中：已处理 210/5189 只……",
        )
        jobs._save_state(status)

        restored = jobs._load_state()
        assert restored.running is False, "磁盘上的 running 一律不信"
        assert "中断" in restored.message
        assert "接着跑" in restored.message, "必须告诉用户可以直接继续"
        # 错误字段要清掉：这不是"任务出错"，是"被强行结束"
        assert restored.error is None

    def test_running_is_always_false_after_load(self, state_file) -> None:
        for running in (True, False):
            jobs._save_state(jobs.DeepenStatus(running=running, message="m"))
            assert jobs._load_state().running is False


class TestBrokenFile:
    """状态文件坏了不能连页面一起坏。"""

    def test_missing_file(self, state_file) -> None:
        assert not state_file.exists()
        restored = jobs._load_state()
        assert restored.running is False
        assert restored.message == ""

    def test_corrupt_json(self, state_file) -> None:
        state_file.write_text("{ 这不是 json", encoding="utf-8")
        restored = jobs._load_state()
        assert restored.running is False
        assert restored.message == ""

    def test_write_failure_is_silent(self, state_file) -> None:
        """写盘失败只记 debug 日志，**不能影响补深任务本身**。"""

        def boom(*_a, **_k):
            raise OSError("磁盘满了")

        original = jobs._state_path
        jobs._state_path = boom  # type: ignore[assignment]
        try:
            jobs._save_state(jobs.DeepenStatus(message="x"))  # 不应抛出
        finally:
            jobs._state_path = original  # type: ignore[assignment]


class TestStatusPayload:
    """给模板/接口的字典必须字段齐全。"""

    def test_to_dict_has_all_keys(self) -> None:
        payload = jobs.DeepenStatus().to_dict()
        for key in (
            "running", "started_at", "last_progress_at", "finished_at",
            "message", "error", "action_message", "action_ok",
            "stocks_total", "stocks_full", "pending", "percent", "stalled",
        ):
            assert key in payload, f"缺少 {key}"

    def test_percent_counts_pending_out(self) -> None:
        """`percent` = (总数 - 待补) / 总数。

        注意它**不是** `stocks_full / total`：`stocks_full` 只统计"已确认完成"的，
        而 `pending` 已经扣除了"有完成标记"的，两者口径不同。
        用 pending 反推才是真实的"还剩多少没处理"。
        """
        status = jobs.DeepenStatus(stocks_total=100, stocks_full=44, pending=56)
        assert status.to_dict()["percent"] == 44.0

    def test_percent_zero_when_no_stocks(self) -> None:
        """没有股票时百分比必须是 0，不能除零。"""
        payload = jobs.DeepenStatus(stocks_total=0, pending=0).to_dict()
        assert payload["percent"] == 0.0

    def test_percent_full(self) -> None:
        payload = jobs.DeepenStatus(stocks_total=5233, pending=0).to_dict()
        assert payload["percent"] == 100.0
