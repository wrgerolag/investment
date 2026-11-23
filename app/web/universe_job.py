"""Web 界面里一键刷新**全市场标的池**（`afc pick refresh` 的按钮版）。

为什么单独一个模块
=================
选股的粗筛层读 `universe` 表，而它的**基金/ETF 部分**来自网络排行接口
（`fetch_fund_catalog` + `fetch_fund_rank`），本地日线刷新不了那部分。
不刷新的话基金池统计就停在最后一次手动刷新的日子（实测停 10-15，滞后 4 天），
QDII/港股类的粗筛排序会明显失真。这个按钮就是给这件事一个入口。

与 `sync_job` 的分工
===================
* `sync_job`：行情增量 + 今日新闻 + **股票池统计**（`universe` 的 stock 行，
  从本地日线算，零网络）
* 本模块：**基金/ETF/指数成分股**名录与收益（网络抓取，`build_universe`）

两个任务都跑网络，**互斥**：任一方在跑，另一方拒绝启动并说明原因。
补深（`deepen_jobs`）同理——小时级任务在跑时不许再起网络任务。

关于停止与进度
=============
`build_universe` 是"几个大请求"的一次性抓取，**没有逐批回调**，
所以：不提供「停止」按钮（给了就是骗人——点下去没有任何效果），
也不显示假百分比。状态只有"空闲/正在刷新/已完成/失败"，
以及跑完后的抓取统计。实测分钟级（约 3 万个标的，一次请求拿下名录与排行）。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from loguru import logger

from app.config import AppSettings


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class UniverseStatus:
    """标的池刷新任务的可展示状态（内存态，服务重启后回到空闲）。"""

    running: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    message: str = ""
    error: str | None = None
    #: 上一次「点按钮」的结果回执（被拒绝时用户看得到原因）。
    action_message: str = ""
    action_ok: bool = False
    #: 跑完后的抓取统计（各源条数 / 按资产类型 / 按大类 / 被拦的异常收益）
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "message": self.message,
            "error": self.error,
            "action_message": self.action_message,
            "action_ok": self.action_ok,
            "summary": self.summary,
        }


class UniverseJobManager:
    """单例（模块级 `universe_jobs`）：同一时刻只允许一次刷新。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._state = UniverseStatus()

    # -- 对外接口 ---------------------------------------------------------

    def start(self, settings: AppSettings) -> tuple[bool, str]:
        """启动刷新。返回 (是否成功启动, 给用户看的一句话)。"""
        with self._lock:
            from app.web.ops import local_task_conflict

            ops_busy = local_task_conflict()
            if ops_busy:
                self._state.action_message = ops_busy
                self._state.action_ok = False
                return False, ops_busy
            if self.is_running():
                reason = "标的池刷新正在进行中，等它跑完（约几分钟）。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason

            from app.web.jobs import deepen_jobs
            from app.web.news_job import news_jobs
            from app.web.sync_job import sync_jobs

            if deepen_jobs.is_running():
                reason = "补深任务正在进行（也在抓数据），等它跑完再刷新标的池。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason
            if sync_jobs.is_running():
                reason = "一键同步正在进行（也在抓数据），等它跑完再刷新标的池。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason
            if news_jobs.is_running():
                reason = "消息面抓取正在进行（也在抓网络数据），等它跑完再刷新标的池（通常几十秒）。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason

            self._state = UniverseStatus(
                running=True,
                started_at=_now(),
                message="已启动，正在抓取全市场标的池……",
                action_message="刷新已启动，约需几分钟，可以关掉页面。",
                action_ok=True,
            )
            self._thread = threading.Thread(
                target=self._run, args=(settings,), name="universe-job", daemon=True
            )
            self._thread.start()
            return True, self._state.action_message

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> UniverseStatus:
        """当前状态（空闲时返回上一次任务的快照）。"""
        self._state.running = self.is_running()
        return self._state

    # -- 内部 -------------------------------------------------------------

    def _run(self, settings: AppSettings) -> None:
        from app.data.universe import build_universe

        started = time.monotonic()
        try:
            report = build_universe(settings)
        except Exception as exc:  # noqa: BLE001 - 失败要落到状态里让页面看见
            logger.warning(f"[标的池刷新] 失败：{type(exc).__name__}: {exc}")
            self._state.error = f"{type(exc).__name__}: {exc}"
            self._state.message = "刷新失败，详见错误信息（网络问题，重试即可）。"
            return
        finally:
            self._state.running = False
            self._state.finished_at = _now()

        seconds = round(time.monotonic() - started, 1)
        fetched = dict(getattr(report, "fetched", {}) or {})
        by_asset = dict(getattr(report, "by_asset", {}) or {})
        by_category = dict(getattr(report, "by_category", {}) or {})
        rejected = int(getattr(report, "rejected_returns", 0) or 0)
        self._state.summary = {
            "fetched": fetched,
            "by_asset": by_asset,
            "by_category": by_category,
            "rejected_returns": rejected,
            "seconds": seconds,
        }
        funds = int(by_asset.get("fund", 0) or 0)
        etfs = int(by_asset.get("etf", 0) or 0)
        self._state.message = f"刷新完成：基金 {funds:,} 只、ETF {etfs:,} 只（共 {seconds:.0f} 秒）。"
        if rejected:
            self._state.message += f"数据质量闸门拦下 {rejected} 条异常收益（未入池）。"
        logger.info(f"[标的池刷新] {self._state.message}")


#: 进程级单例（与 `sync_jobs` / `deepen_jobs` 同一风格）
universe_jobs = UniverseJobManager()

__all__ = ["UniverseJobManager", "UniverseStatus", "universe_jobs"]
