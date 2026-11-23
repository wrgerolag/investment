"""Web 界面里一键刷新**消息面**（`afc news fetch` 的按钮版）。

为什么单独一个按钮
==================
横幅上的「立即刷新数据」跑的是 `afc sync`：自选池行情 + 今日新闻 + 股票池统计，
分钟级。而消息面页想要的是"只把新闻抓一下"——新闻源白天一直在出新内容，
用户不希望为了刷一次消息面去等一轮全量行情同步。

与 `sync_job` 的分工
====================
* `sync_job`：行情增量（顺带抓新闻，保证"行情新、消息面也新"）
* 本模块：**只抓新闻**，不动行情

三者与补深、标的池刷新都走网络，**互斥**：任一方在跑，另一方拒绝启动并说明原因。

关于停止与进度
=============
`NewsFetcher.fetch` 是"逐源请求、任一失败降级下一个"的一次性抓取，
**没有逐源回调**，所以这里不提供「停止」按钮（点下去没效果就是骗人），
也不显示假百分比。状态只有空闲 / 抓取中 / 完成 / 失败，
外加跑完后的真实统计：抓到多少条、保留多少条、其中新增多少条、哪些源挂了。

`written=0` 是**幂等生效**（同一天重复抓、内容一致就不重复写），不是失败；
但"所有源都失败"同样给 0——这两件事必须分开说，否则用户分不清
"按钮没干活"和"没新东西"。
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
class NewsJobStatus:
    """消息面抓取任务的可展示状态（内存态，服务重启后回到空闲）。"""

    running: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    message: str = ""
    error: str | None = None
    #: 上一次「点按钮」的结果回执（被拒绝时用户看得到原因，而不是"点了没反应"）
    action_message: str = ""
    action_ok: bool = False
    #: 跑完后的摘要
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


class NewsJobManager:
    """单例（模块级 `news_jobs`）：同一时刻只允许一次消息面抓取。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._state = NewsJobStatus()

    # -- 对外接口 ---------------------------------------------------------

    def start(self, settings: AppSettings) -> tuple[bool, str]:
        """启动抓取。返回 (是否成功启动, 给用户看的一句话)。"""
        with self._lock:
            from app.web.ops import local_task_conflict

            ops_busy = local_task_conflict()
            if ops_busy:
                self._state.action_message = ops_busy
                self._state.action_ok = False
                return False, ops_busy
            if self.is_running():
                reason = "消息面抓取正在进行，等这一次跑完（通常几十秒）。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason

            from app.web.jobs import deepen_jobs
            from app.web.sync_job import sync_jobs
            from app.web.universe_job import universe_jobs

            for job, label in (
                (sync_jobs, "一键同步"),
                (universe_jobs, "标的池刷新"),
                (deepen_jobs, "补深任务"),
            ):
                if job.is_running():
                    reason = f"{label}正在进行（同样在占用网络与数据源），等它跑完再更新消息面。"
                    self._state.action_message = reason
                    self._state.action_ok = False
                    return False, reason

            self._state = NewsJobStatus(
                running=True,
                started_at=_now(),
                message="已启动，正在抓取当日新闻……",
                action_message="抓取已启动，通常几十秒，可以关掉页面让它跑完。",
                action_ok=True,
            )
            self._thread = threading.Thread(target=self._run, args=(settings,), name="news-job", daemon=True)
            self._thread.start()
            return True, self._state.action_message

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> NewsJobStatus:
        """当前状态。`running` 以线程为准，其余是最近一次任务留下的快照。"""
        self._state.running = self.is_running()
        return self._state

    # -- 内部 -------------------------------------------------------------

    def _run(self, settings: AppSettings) -> None:
        from app.data.news import fetch_and_save

        started = time.monotonic()
        try:
            report = fetch_and_save(settings)
        except Exception as exc:  # noqa: BLE001 - 失败要落到状态里让页面看见，而不是炸掉线程
            logger.warning(f"[消息面更新] 失败：{type(exc).__name__}: {exc}")
            self._state.error = f"{type(exc).__name__}: {exc}"
            self._state.message = "抓取失败（网络或新闻源问题），本地新闻保持上一次的内容。"
            self._state.running = False
            self._state.finished_at = _now()
            return

        seconds = round(time.monotonic() - started, 1)
        stored = len(report.top)
        written = int(report.written or 0)
        self._state.summary = {
            "trade_date": str(report.trade_date),
            "fetched": int(report.fetched or 0),
            "stored": stored,
            "written": written,
            "sources_ok": list(report.sources_ok),
            "sources_failed": dict(report.sources_failed),
            "seconds": seconds,
        }

        if not stored:
            self._state.message = (
                f"{report.trade_date} 一条都没抓到（{len(report.sources_failed)} 个源失败或返回空），"
                "本地新闻保持上一次的内容。"
            )
        else:
            # 三个数都给：抓到 / 保留 / 新增。只报"新增 0 条"会被读成"白点了"，
            # 而实际是幂等生效。
            self._state.message = (
                f"{report.trade_date} 抓到 {report.fetched} 条、保留 {stored} 条"
                + (f"，新增 {written} 条" if written else "，全部已在库（幂等，不是失败）")
                + (f"；{len(report.sources_failed)} 个源失败" if report.sources_failed else "")
                + f"（共 {seconds:.0f} 秒）。"
            )
            self._refresh_factors(settings)

        self._state.running = False
        self._state.finished_at = _now()
        logger.info(f"[消息面更新] {self._state.message}")

    def _refresh_factors(self, settings: AppSettings) -> None:
        """抽完新闻顺带把当天因子重算一次（确定性聚合，不花钱、不调模型）。

        只有当天**已有事件**时才会真写出因子行；没有事件就是无事可做，
        绝不能因此显示"0 天"来让人以为抓了却没算。
        失败隔离：算不动不影响抓取结论。
        """
        try:
            from app.analysis.news_factor import build_factors

            today = self._state.summary.get("trade_date")
            if not today:
                return
            from datetime import date

            day = date.fromisoformat(str(today)[:10])
            report = build_factors(settings, start=day, end=day)
            if report.days:
                self._state.summary["factor_days"] = report.days
                self._state.message += f" 因子已物化 {report.days} 天。"
        except Exception as exc:  # noqa: BLE001 - 物化失败不拖垮抓取结论
            logger.warning(f"[消息面更新] 因子物化失败（不影响新闻抓取）：{type(exc).__name__}: {exc}")
            self._state.summary["factor_error"] = f"{type(exc).__name__}: {exc}"


#: 进程级单例（与 `sync_jobs` / `universe_jobs` 同一风格）
news_jobs = NewsJobManager()

__all__ = ["NewsJobManager", "NewsJobStatus", "news_jobs"]
