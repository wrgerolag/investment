"""启动器停止模式（桌面退出快捷方式 / afc stop）的离线测试。

不启动真实服务：`detect` / `netstat` / `taskkill` 全部打桩，
只验证"什么状态该杀、什么状态不能杀、失败怎么报"。
"""

from __future__ import annotations

from scripts import launch


def _mock_notify(monkeypatch) -> list[tuple[str, str, bool]]:
    calls: list[tuple[str, str, bool]] = []

    def fake_notify(title: str, message: str, *, error: bool = True) -> None:
        calls.append((title, message, error))

    monkeypatch.setattr(launch, "notify", fake_notify)
    monkeypatch.setattr(launch, "log", lambda message: None)
    return calls


def _patch_common(
    monkeypatch,
    *,
    state: str,
    pid: int | None = 4321,
    kill_ok: bool = True,
    closed: bool = True,
):
    monkeypatch.setattr(launch, "read_endpoint", lambda: ("127.0.0.1", 8848))
    monkeypatch.setattr(launch, "detect", lambda base, host, port: state)
    monkeypatch.setattr(launch, "find_pid_by_port", lambda port: pid)
    monkeypatch.setattr(launch, "process_image", lambda pid: "python.exe")
    monkeypatch.setattr(launch, "stop_service", lambda pid: kill_ok)
    monkeypatch.setattr(launch, "wait_port_closed", lambda host, port, timeout=10.0: closed)


def test_stop_when_down_is_noop(monkeypatch):
    calls = _mock_notify(monkeypatch)
    _patch_common(monkeypatch, state="down", pid=None)

    assert launch.main(["--stop"]) == 0
    assert calls
    assert calls[0][0] == "投资助手未在运行"
    assert calls[0][2] is False


def test_stop_refuses_foreign_port(monkeypatch):
    calls = _mock_notify(monkeypatch)
    _patch_common(monkeypatch, state="foreign", pid=987)

    def must_not_kill(pid: int) -> bool:
        raise AssertionError("端口属于其它程序时不允许调用 stop_service")

    monkeypatch.setattr(launch, "stop_service", must_not_kill)

    assert launch.main(["--stop"]) == 1
    assert calls[0][0] == "无法退出：端口被其它程序占用"
    assert "987" in calls[0][1]


def test_stop_kills_our_service(monkeypatch):
    calls = _mock_notify(monkeypatch)
    _patch_common(monkeypatch, state="up")
    killed: list[int] = []
    monkeypatch.setattr(launch, "stop_service", lambda pid: killed.append(pid) or True)

    assert launch.main(["--stop"]) == 0
    assert killed == [4321]
    assert calls[-1][0] == "已退出"
    assert calls[-1][2] is False


def test_stop_works_for_stale_process(monkeypatch):
    calls = _mock_notify(monkeypatch)
    _patch_common(monkeypatch, state="stale")

    assert launch.main(["--stop"]) == 0
    assert calls[-1][0] == "已退出"


def test_stop_reports_missing_pid(monkeypatch):
    calls = _mock_notify(monkeypatch)
    _patch_common(monkeypatch, state="up", pid=None)

    assert launch.main(["--stop"]) == 1
    assert calls[0][0] == "退出失败"
    assert "找不到" in calls[0][1]


def test_stop_reports_kill_failure(monkeypatch):
    calls = _mock_notify(monkeypatch)
    _patch_common(monkeypatch, state="up", kill_ok=False)

    assert launch.main(["--stop"]) == 1
    assert calls[0][0] == "退出失败"
    assert "4321" in calls[0][1]


def test_stop_reports_port_still_open(monkeypatch):
    calls = _mock_notify(monkeypatch)
    _patch_common(monkeypatch, state="up", closed=False)

    assert launch.main(["--stop"]) == 1
    assert calls[0][0] == "退出可能未完成"
    assert "仍在监听" in calls[0][1]


def test_find_pid_by_port_parses_listening_line(monkeypatch):
    output = (
        "  TCP    127.0.0.1:8848         0.0.0.0:0              LISTENING       321\n"
        "  TCP    127.0.0.1:8848         127.0.0.1:50000        ESTABLISHED     321\n"
        "  TCP    127.0.0.1:9000         0.0.0.0:0              LISTENING       999\n"
    )
    monkeypatch.setattr(launch, "_run", lambda cmd, timeout=15: (0, output))

    assert launch.find_pid_by_port(8848) == 321


def test_stop_service_refuses_non_python(monkeypatch):
    monkeypatch.setattr(launch, "process_image", lambda pid: "chrome.exe")
    monkeypatch.setattr(launch, "log", lambda message: None)

    def must_not_run(cmd, timeout=15):
        raise AssertionError("非 python 进程不允许 taskkill")

    monkeypatch.setattr(launch, "_run", must_not_run)

    assert launch.stop_service(123) is False


def test_stop_service_kills_python(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(launch, "process_image", lambda pid: "python.exe")
    monkeypatch.setattr(launch, "log", lambda message: None)
    monkeypatch.setattr(
        launch,
        "_run",
        lambda cmd, timeout=15: (calls.append(cmd) or (0, "SUCCESS")),
    )

    assert launch.stop_service(123) is True
    assert calls == [["taskkill", "/PID", "123", "/F"]]
