"""回归测试：补深「只标记真的处理过的股票」。

这个 bug 很隐蔽，但后果是**永久的数据空洞**
==========================================
`deepen_stock_history` 是分批跑的（`DEEPEN_BATCH` 只一批）：

    chunk = todo[start : start + DEEPEN_BATCH]
    backfill(..., should_stop=...)      # 可能在**批中途**退出
    _mark_deepened(engine, chunk, ...)  # 早先：把整批都标记

`should_stop` 会逐只检查，所以用户在批中途点「停止」时，
`backfill` 只处理了前几只就退出。这时如果给**整批**打上
「已尝试补深」标记，剩下没跑到的股票就被记成"试过了"。

后果链条（都不会报错）：

    标记存在 -> 之后每次查「待补深」都排除它们
             -> 数据永远是浅的（只有 2 年）
             -> 周期位置 pos_5y 永远算不准
             -> 而界面上显示"已补深完毕"

这正是本项目反复强调的那类缺陷：**看着成功，其实错了**。
所以标记必须从 `report.results` 取实际处理过的代码。
"""

from __future__ import annotations

import inspect

from app.data.sync import DEEPEN_BATCH, deepen_stock_history


class TestMarkOnlyProcessed:
    def test_source_marks_from_report_not_chunk(self) -> None:
        """源码级断言：标记用的是 `processed`，不是原始 `chunk`。

        这是**意图保护**——如果以后有人改回 `_mark_deepened(engine, chunk, ...)`，
        测试立刻失败，而不是等用户几天后发现某些股票永远没数据。
        """
        src = inspect.getsource(deepen_stock_history)
        assert "_mark_deepened(engine, processed" in src, (
            "必须只标记实际处理过的代码；标记整批会永久跳过没跑到的股票"
        )
        assert "_mark_deepened(engine, chunk" not in src, (
            "不能用整批 chunk 打标记（批中途停止时会误标）"
        )

    def test_processed_comes_from_report_results(self) -> None:
        src = inspect.getsource(deepen_stock_history)
        assert "last_report.results" in src, (
            "处理过的代码要从 report.results 取，那才是真实执行记录"
        )

    def test_done_list_also_uses_processed(self) -> None:
        """返回给调用方的"本次完成"也必须是实际处理的，不能用整批充数。"""
        src = inspect.getsource(deepen_stock_history)
        assert "done.extend(processed)" in src
        assert "done.extend(chunk)" not in src

    def test_log_reports_actual_batch_progress(self) -> None:
        """日志要能看出「本批实际处理了几只」，便于事后核对。"""
        src = inspect.getsource(deepen_stock_history)
        assert "本批实际处理" in src


class TestBatchSize:
    """批次大小决定"中断最多丢多少标记"。"""

    def test_batch_is_reasonably_small(self) -> None:
        """60 只 ≈ 15-30 分钟。太大则中断代价高、标记写入太稀疏。"""
        assert 20 <= DEEPEN_BATCH <= 100, f"DEEPEN_BATCH={DEEPEN_BATCH} 不合理"

    def test_batch_not_zero(self) -> None:
        """0 会导致 `range(..., 0)` 报错，必须是正数。"""
        assert DEEPEN_BATCH > 0
