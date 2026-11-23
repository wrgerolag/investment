"""回归测试：长任务的保活与防卡死。

背景（真实事故，2026-10-18）
============================
补深任务跑到第 250 只后**整晚卡死**，页面上一直显示"很久没进展"。
用户点了「停止」也没反应。

排查结果（`Get-NetTCPConnection`）：

    [Established] 10.127.239.248:54459 -> 114.94.20.42:10030

`114.94.20.42:10030` 是 **baostock 的行情服务器**。TCP 连上了，
但服务端再也不返回数据，而客户端**没有 socket 超时** → `recv()` 永久阻塞。

三个独立缺陷叠在一起才造成这个结果：

    1. **没有网络超时**：`self.timeout = 15` 只是个属性，
       管不到 baostock 内部的裸 socket，也管不到不传 timeout 的 requests。
    2. **`retry` 不触发**：它只在**抛异常**时重试，永久阻塞不抛异常。
    3. **停止/心跳只在批边界**：一批 210 只 ≈ 50 分钟，
       所以「停止」要等一小时才生效，心跳一小时才更新一次
       → 页面必然误报"卡住"，而真正的卡死也看不出来。

本文件守住这三点的修复。
"""

from __future__ import annotations

import socket

import pytest


class TestNetworkGuard:
    """第 1 层修复：网络超时必须真的装上。"""

    def test_install_sets_socket_default_timeout(self) -> None:
        from app.utils.netguard import install_network_guard

        install_network_guard(12.0)
        assert socket.getdefaulttimeout() == pytest.approx(12.0)
        # 恢复，别影响别的测试
        socket.setdefaulttimeout(None)

    def test_install_patches_requests(self) -> None:
        from requests.adapters import HTTPAdapter

        from app.utils.netguard import install_network_guard

        install_network_guard(10.0)
        assert getattr(HTTPAdapter.send, "_dsh_timeout_patched", False), (
            "requests 必须被打上默认超时补丁，否则 akshare/efinance 会无限等待"
        )

    def test_install_is_idempotent(self) -> None:
        """重复装不能反复打补丁（否则一次调用套一层，把超时改乱）。"""
        from app.utils.netguard import install_network_guard

        install_network_guard(10.0)
        first = __import__("requests.adapters", fromlist=["HTTPAdapter"]).HTTPAdapter.send
        install_network_guard(99.0)  # 第二次应被跳过
        second = __import__("requests.adapters", fromlist=["HTTPAdapter"]).HTTPAdapter.send
        assert first is second, "重复安装不该重新替换 HTTPAdapter.send"
        socket.setdefaulttimeout(None)

    def test_blackhole_fails_within_timeout(self) -> None:
        """**核心断言**：连不通的地址必须在超时内失败，而不是永久阻塞。

        修之前这里会挂到天荒地老——正是事故的形态。
        """
        from app.utils.netguard import install_network_guard

        install_network_guard(2.0)
        try:
            # 10.255.255.1 是不可路由地址，几乎必然超时
            with pytest.raises((TimeoutError, OSError)):
                socket.create_connection(("10.255.255.1", 80))
        finally:
            socket.setdefaulttimeout(None)

    def test_registry_build_installs_guard(self) -> None:
        """构建数据源注册表时**必须**顺手把保护装上。

        单个入口装一次，比要求每个调用方记得装更可靠。
        """
        from app.data.sources import build_registry
        from app.utils import netguard

        # 重置标记以验证 build_registry 会装
        netguard._INSTALLED = False
        socket.setdefaulttimeout(None)
        try:
            build_registry(["baostock"], timeout=10)
            assert socket.getdefaulttimeout() is not None, (
                "build_registry 没有装网络超时保护"
            )
        finally:
            socket.setdefaulttimeout(None)
            netguard._INSTALLED = False


class TestPerStockHooks:
    """第 3 层修复：心跳与停止检查必须**逐只**发生，不能只在批边界。"""

    def test_sync_all_accepts_hooks(self) -> None:
        """`sync_all` 必须接受 `should_stop` / `on_progress`。

        这是"逐只心跳"与"点了立刻停"的基础设施：
        没有这两个参数，Web 任务就只能等一整批（50 分钟）才更新/退出。
        """
        import inspect

        from app.data.sync import DataSynchronizer

        params = inspect.signature(DataSynchronizer.sync_all).parameters
        assert "should_stop" in params
        assert "on_progress" in params

    def test_backfill_and_deepen_forward_hooks(self) -> None:
        """钩子要从 deepen 一路透传到 sync_all，中间断一层就失效。"""
        import inspect

        from app.data.sync import backfill, deepen_stock_history

        for fn in (backfill, deepen_stock_history):
            params = inspect.signature(fn).parameters
            assert "should_stop" in params, f"{fn.__name__} 丢了 should_stop"
            assert "on_progress" in params, f"{fn.__name__} 丢了 on_progress"

    def test_loop_checks_stop_every_iteration(self) -> None:
        """源码级断言：停止检查在 `for` 循环体内，不是只在外层批循环。

        这条测的是**意图**——如果以后有人把它挪回"每批一次"，
        用户点「停止」就会重新变成要等一小时。
        """
        import inspect

        from app.data.sync import DataSynchronizer

        src = inspect.getsource(DataSynchronizer.sync_all)
        # 找 for 循环后的前若干行，应当出现 should_stop 调用
        loop_at = src.find("for index, (code, asset_type) in enumerate(jobs")
        assert loop_at > 0, "找不到主循环"
        # 窗口要覆盖整个循环体：心跳在 `finally` 里，位置比较靠后
        body = src[loop_at : loop_at + 3000]
        assert "should_stop()" in body, (
            "停止检查必须出现在逐只循环体内（每批一次会让「停止」延迟近一小时）"
        )
        assert "on_progress(" in body, "心跳必须逐只回调"

    def test_sync_report_has_stopped_flag(self) -> None:
        """`SyncReport.stopped` 用来区分「被用户停止」和「出错」。"""
        from app.data.sync import SyncReport

        report = SyncReport()
        assert report.stopped is False
        report.stopped = True
        assert report.stopped is True


class TestTimeoutIsLargeEnough:
    """超时**不能太小** —— 这是我犯过的错，必须被测试挡住。

    实测（baostock，socket 超时 22.5 秒）：

        请求区间      耗时    行数    结果
        2 个月        0.1s      23    ✓
        2018 起       7.9s   2,130    ✓
        全历史       46.0s   6,096    ✗ err=10002007 网络接收错误

    全历史要传几千行，服务端**分包发送**；包间隔超过超时，`recv()` 抛 timeout，
    整次请求作废。于是**每一只老股票都拿不到全历史**——
    界面上就是"一直在跑但数字不动"，正好是本次事故的直接原因。

    所以：超时必须足够大（>= 60 秒）以容纳大 payload，
    同时又必须有界（不能是 None），否则回到"永久阻塞"。
    """

    def test_default_timeout_is_large_enough_for_full_history(self) -> None:
        from app.utils.netguard import DEFAULT_TIMEOUT_SECONDS

        assert DEFAULT_TIMEOUT_SECONDS >= 60.0, (
            "超时小于 60 秒会让全历史请求（数千行、分包传输）失败，"
            "表现为「一直在跑但数据不增长」"
        )

    def test_default_timeout_is_still_bounded(self) -> None:
        from app.utils.netguard import DEFAULT_TIMEOUT_SECONDS

        assert DEFAULT_TIMEOUT_SECONDS <= 300.0, (
            "超时太大等于没有保护：一个死连接会拖住一只股票好几分钟"
        )

    def test_registry_never_installs_a_short_timeout(self) -> None:
        """即使 config 里写了很小的 timeout，也不允许把 socket 超时压到 60 秒以下。"""
        from app.data.sources import build_registry
        from app.utils import netguard

        netguard._INSTALLED = False
        socket.setdefaulttimeout(None)
        try:
            build_registry(["baostock"], timeout=5)  # 故意给个很小的
            got = socket.getdefaulttimeout()
            assert got is not None and got >= 60.0, (
                f"config 的 timeout=5 不该让 socket 超时变成 {got}；"
                "全历史请求会被掐断"
            )
        finally:
            socket.setdefaulttimeout(None)
            netguard._INSTALLED = False


class TestSourceCircuitBreaker:
    """熔断：一个坏源不该让每只股票都白等一次超时。"""

    def _registry(self):
        from app.data.sources.base import SourceRegistry

        class _Src:
            def __init__(self, name):
                self.name = name

            def supports(self, _t):
                return True

            def is_available(self):
                return True

        return SourceRegistry([_Src("bad"), _Src("good")])

    def test_disabled_after_threshold(self) -> None:
        reg = self._registry()
        assert [s.name for s in reg.available()] == ["bad", "good"]
        for _ in range(reg.FAIL_STREAK_THRESHOLD):
            reg.record_source_failure("bad")
        assert [s.name for s in reg.available()] == ["good"], (
            "连续失败达到阈值后必须跳过该源"
        )

    def test_success_restores(self) -> None:
        reg = self._registry()
        for _ in range(reg.FAIL_STREAK_THRESHOLD):
            reg.record_source_failure("bad")
        reg.record_source_success("bad")
        assert "bad" in [s.name for s in reg.available()]

    def test_all_down_does_not_return_empty(self) -> None:
        """**所有源都熔断时不能返回空列表**。

        返回空会让调用方以为"没有支持该类型的源"，进而把整只股票判成失败——
        实际只是临时冷却。这里要放开一个继续试，避免任务停摆。
        """
        reg = self._registry()
        for name in ("bad", "good"):
            for _ in range(reg.FAIL_STREAK_THRESHOLD):
                reg.record_source_failure(name)
        assert reg.available(), "全部熔断时应临时放开，而不是返回空"

    def test_threshold_is_reasonable(self) -> None:
        from app.data.sources.base import SourceRegistry

        assert 2 <= SourceRegistry.FAIL_STREAK_THRESHOLD <= 10
        assert SourceRegistry.COOLDOWN_SECONDS >= 60, "冷却太短等于不熔断"


class TestWatchdogConstants:
    """看门狗的阈值必须与心跳频率匹配。"""

    def test_stall_threshold_shorter_than_hang_restart(self) -> None:
        from app.web.jobs import HANG_RESTART_SECONDS, STALL_THRESHOLD_SECONDS

        assert STALL_THRESHOLD_SECONDS < HANG_RESTART_SECONDS, (
            "「提示卡住」应早于「强制重启」"
        )

    def test_stall_threshold_fits_per_stock_heartbeat(self) -> None:
        """心跳是逐只的（10-30 秒），所以 5 分钟阈值是合理的。

        **不能回到"20 分钟"那种按批心跳的值**：一批 210 只要 50 分钟，
        那样任何时刻看起来都像卡住（这正是用户看到的误报）。
        """
        from app.web.jobs import STALL_THRESHOLD_SECONDS

        assert STALL_THRESHOLD_SECONDS <= 10 * 60, (
            "阈值超过 10 分钟就无法与'逐只心跳'匹配"
        )

    def test_retry_is_bounded(self) -> None:
        from app.web.jobs import MAX_AUTO_RETRIES, RETRY_BACKOFF_SECONDS

        assert 1 <= MAX_AUTO_RETRIES <= 10, "必须有上限，否则会无限重试"
        assert RETRY_BACKOFF_SECONDS >= 10, "退避太短等于不等待数据源恢复"

    def test_batch_size_keeps_checkpoints_frequent(self) -> None:
        """一批不能太大：中断要重做的是"这一批的标记"。

        210 只 ≈ 50 分钟，一次中断白干一小时；60 只 ≈ 20 分钟可接受。
        """
        from app.data.sync import DEEPEN_BATCH

        assert DEEPEN_BATCH <= 100, "批次过大导致中断代价高、标记写入太稀疏"


class TestJsonCharset:
    """接口必须声明 charset，否则中文会变成 `æ¶å°` 这种乱码。"""

    def test_deepen_status_declares_charset(self) -> None:
        from app.web.routes import api_deepen_status

        src = api_deepen_status.__doc__ or ""
        # 直接查函数是否传了 media_type：用源码判断，避免起整个 app
        import inspect

        code = inspect.getsource(api_deepen_status)
        assert "charset=utf-8" in code, (
            "/api/deepen/status 必须声明 media_type='application/json; charset=utf-8'，"
            "否则部分客户端按 latin-1 解码中文会出现乱码"
        )
        assert src  # 文档字符串要说明原因
