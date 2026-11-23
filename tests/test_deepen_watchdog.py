"""看门狗「自动重来」语义回归（docs/deferred-landing-design-2026-11-18.md §3）。

修复前的真实缺陷
----------------
`_watchdog` 判定卡死后写文案「正在中止并自动重来」，然后置 **`self._stop`**——
而 `_stop` 同时是用户「停止」按钮的标志：

* 主循环条件 `while not self._stop.is_set()` 直接为假；
* 轮末 `if self._stop.is_set(): message = "已停止…"; break` 先命中；
* 于是 `if self._state.message.startswith("看门狗"): continue` **永不可达**。

结果：文案承诺「自动重来」，用户看到的是「已停止」，任务再也不动。
修法是把「中止本轮」（`_abort`）与「用户整体停止」（`_stop`）分成两个事件，
重来次数单独有界计数（`MAX_WATCHDOG_RESTARTS`）。

这里用假 `deepen_stock_history` + 缩短的巡检间隔驱动真实 `_run`，
不连数据库、不起真实补深。
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.config import AppSettings
from app.web import jobs


def _registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> tuple[Any, list[int]]:
    """造一个不落真实状态文件、不真重建标的池的 registry。"""
    monkeypatch.setattr(jobs, "_state_path", lambda: tmp_path / "deepen_job.json")
    reg = jobs.DeepenJobRegistry()
    rebuilt: list[int] = []
    monkeypatch.setattr(
        reg, "_rebuild_universe", lambda settings, total_done: rebuilt.append(total_done)
    )
    return reg, rebuilt


def _patch_deepen(monkeypatch: pytest.MonkeyPatch, fake: Any) -> None:
    """`_run` 在函数内部 import，所以打模块属性即可。"""
    import app.data.sync as sync_mod

    monkeypatch.setattr(sync_mod, "deepen_stock_history", fake)


def _drive(reg: Any) -> None:
    """跑一次任务主体，并确定性收尾看门狗线程（避免它继续改状态）。"""
    try:
        reg._run(AppSettings())
    finally:
        reg._thread = None
        reg._stop.set()
        for thread in threading.enumerate():
            if thread.name == "deepen-watchdog":
                thread.join(5)


def _stale_heartbeat(reg: Any) -> None:
    reg._state.last_progress_at = (
        datetime.now(UTC) - timedelta(hours=1)
    ).isoformat(timespec="seconds")


class _AliveThread:
    """让 is_running() 为真，又不真起线程（看门狗单测用）。"""

    def is_alive(self) -> bool:
        return True


class TestWatchdogFlags:
    """看门狗只能置 _abort，绝不能置 _stop。"""

    def test_stalled_heartbeat_sets_abort_not_stop(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        reg, _ = _registry(monkeypatch, tmp_path)
        monkeypatch.setattr(jobs, "WATCHDOG_POLL_SECONDS", 0.01)
        monkeypatch.setattr(jobs, "HANG_RESTART_SECONDS", 60)
        reg._thread = _AliveThread()
        _stale_heartbeat(reg)

        worker = threading.Thread(target=reg._watchdog, daemon=True)
        worker.start()
        try:
            assert reg._abort.wait(5), "心跳停了一小时，看门狗必须判定卡死"
            assert not reg._stop.is_set(), (
                "置 _stop 会让主循环条件为假，「自动重来」永不可达（原缺陷）"
            )
            assert "看门狗" in reg._state.message
            assert "自动重来" in reg._state.message
        finally:
            reg._stop.set()
            worker.join(5)
        assert not worker.is_alive(), "看门狗应在任务停止后自然退出"

    def test_fresh_heartbeat_does_not_fire(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        reg, _ = _registry(monkeypatch, tmp_path)
        monkeypatch.setattr(jobs, "WATCHDOG_POLL_SECONDS", 0.01)
        monkeypatch.setattr(jobs, "HANG_RESTART_SECONDS", 60)
        reg._thread = _AliveThread()
        reg._state.last_progress_at = datetime.now(UTC).isoformat(timespec="seconds")

        worker = threading.Thread(target=reg._watchdog, daemon=True)
        worker.start()
        try:
            assert not reg._abort.wait(0.3), "心跳正常时不该中止本轮"
            assert not reg._stop.is_set()
        finally:
            reg._stop.set()
            worker.join(5)

    def test_watchdog_rearms_after_restart(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """重来后的每一轮同样受保护：看门狗不是"一次性"的。

        原实现触发后直接 return，第二轮起就没有任何卡死保护。
        """
        reg, _ = _registry(monkeypatch, tmp_path)
        monkeypatch.setattr(jobs, "WATCHDOG_POLL_SECONDS", 0.01)
        monkeypatch.setattr(jobs, "HANG_RESTART_SECONDS", 60)
        reg._thread = _AliveThread()
        _stale_heartbeat(reg)

        worker = threading.Thread(target=reg._watchdog, daemon=True)
        worker.start()
        try:
            assert reg._abort.wait(5)
            # 主循环重来：清标志 + 刷新心跳
            reg._abort.clear()
            reg._state.last_progress_at = datetime.now(UTC).isoformat(timespec="seconds")
            assert not reg._abort.wait(0.2), "心跳已刷新，不该立刻重复触发"
            # 第二轮又卡死
            _stale_heartbeat(reg)
            assert reg._abort.wait(5), "重来后的轮次必须仍被看门狗保护"
        finally:
            reg._stop.set()
            worker.join(5)


class TestMainLoopRestart:
    """主循环必须**真的再跑一轮**，而不是写「已停止」。"""

    def test_stalled_round_really_restarts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """端到端：真实看门狗 + 真实主循环，卡死一轮后自动重来并跑完。"""
        reg, rebuilt = _registry(monkeypatch, tmp_path)
        monkeypatch.setattr(jobs, "WATCHDOG_POLL_SECONDS", 0.01)
        monkeypatch.setattr(jobs, "HANG_RESTART_SECONDS", 0.2)
        # 让 is_running() 为真：本测试线程就是"任务线程"
        reg._thread = threading.current_thread()
        calls: list[str] = []
        abort_at_call: list[bool] = []
        fired = threading.Event()

        def fake(settings: Any, **kw: Any) -> tuple[list[str], None]:
            calls.append(reg._state.message)
            abort_at_call.append(reg._abort.is_set())
            if len(calls) == 1:
                _stale_heartbeat(reg)
                if reg._abort.wait(5):
                    fired.set()
                return ["600011"], None
            return [], None

        _patch_deepen(monkeypatch, fake)
        _drive(reg)

        assert fired.is_set(), "看门狗应当真的触发"
        assert len(calls) == 2, f"必须再跑一轮，实际只跑了 {len(calls)} 轮"
        assert "自动重来" in calls[1] and "第 1/3 次" in calls[1], (
            f"重来文案要带次数，实际：{calls[1]}"
        )
        assert abort_at_call == [False, False], (
            "重来前必须清标志，否则下一轮开局就又被中止"
        )
        assert "已停止" not in reg._state.message
        assert rebuilt == [1], "真的跑完才重建标的池"

    def test_restarts_are_bounded(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """连续卡死 → 到上限就停，文案不再承诺「自动重来」，也不重建标的池。"""
        reg, rebuilt = _registry(monkeypatch, tmp_path)
        calls: list[str] = []

        def fake(settings: Any, **kw: Any) -> tuple[list[str], None]:
            calls.append(reg._state.message)
            reg._abort.set()  # 每轮都卡死
            return ["600011"], None

        _patch_deepen(monkeypatch, fake)
        _drive(reg)

        assert len(calls) == jobs.MAX_WATCHDOG_RESTARTS + 1, (
            f"最多重来 {jobs.MAX_WATCHDOG_RESTARTS} 次，实际跑了 {len(calls)} 轮"
        )
        assert f"已自动重来 {jobs.MAX_WATCHDOG_RESTARTS} 次仍然卡住" in reg._state.message
        assert "正在中止" not in reg._state.message, "到上限后不能再承诺重来"
        assert rebuilt == [], "没跑完不得重建标的池（会把没跑完说成补深完成）"

    def test_user_stop_does_not_restart(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """用户点停止 → 跑完当前批就退出，**不自动重来**，文案是「已停止」。"""
        reg, rebuilt = _registry(monkeypatch, tmp_path)
        reg._thread = threading.current_thread()
        calls: list[str] = []

        def fake(settings: Any, **kw: Any) -> tuple[list[str], None]:
            calls.append(reg._state.message)
            ok, _why = reg.stop()
            assert ok
            return ["600011"], None

        _patch_deepen(monkeypatch, fake)
        _drive(reg)

        assert len(calls) == 1, "用户叫停后不得再来一轮"
        assert reg._state.message == "已停止，本次共处理 1 只。"
        assert rebuilt == []

    def test_abort_exception_is_not_network_retry(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """看门狗中止本轮时抛出的异常按"卡死重来"计数，不谎报成网络异常。"""
        reg, _ = _registry(monkeypatch, tmp_path)
        calls: list[str] = []

        def fake(settings: Any, **kw: Any) -> tuple[list[str], None]:
            calls.append(reg._state.message)
            if len(calls) == 1:
                reg._abort.set()
                raise RuntimeError("连接被重置")
            return [], None

        _patch_deepen(monkeypatch, fake)
        _drive(reg)

        assert len(calls) == 2
        assert "自动重来" in calls[1]
        assert "遇到网络/数据源异常" not in calls[1]
        assert reg._state.error is None, "重来成功后不该留着上一条异常"

    def test_should_stop_covers_both_flags(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """传给补深的 should_stop 必须同时看两个标志，否则看门狗叫不停本轮。"""
        reg, _ = _registry(monkeypatch, tmp_path)
        seen: dict[str, bool] = {}

        def fake(settings: Any, **kw: Any) -> tuple[list[str], None]:
            should_stop = kw["should_stop"]
            seen["initial"] = should_stop()
            reg._abort.set()
            seen["abort"] = should_stop()
            reg._abort.clear()
            reg._stop.set()
            seen["stop"] = should_stop()
            return [], None

        _patch_deepen(monkeypatch, fake)
        _drive(reg)

        assert seen == {"initial": False, "abort": True, "stop": True}

    def test_restart_counter_is_per_run(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """重来后跑完 → 下一次启动重新从 0 计数（不是进程级累加）。"""
        reg, rebuilt = _registry(monkeypatch, tmp_path)
        calls: list[str] = []
        hang = {"once": True}

        def fake(settings: Any, **kw: Any) -> tuple[list[str], None]:
            calls.append(reg._state.message)
            if hang["once"]:
                hang["once"] = False
                reg._abort.set()
                return ["600011"], None
            return [], None

        _patch_deepen(monkeypatch, fake)
        _drive(reg)
        assert rebuilt == [1]
        assert "自动重来" in calls[1]

        calls.clear()
        reg._stop.clear()
        reg._abort.clear()
        _drive(reg)
        assert len(calls) == 1, "第二次启动不该带着上次的重来计数"
        assert "自动重来" not in reg._state.message
        assert rebuilt == [1], "第二次没有新增处理量，不重建"


class TestWatchdogBounds:
    def test_restart_limit_is_bounded(self) -> None:
        assert 1 <= jobs.MAX_WATCHDOG_RESTARTS <= 5, "必须有上限，否则无限重来"
        assert jobs.WATCHDOG_POLL_SECONDS < jobs.HANG_RESTART_SECONDS
