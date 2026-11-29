"""Web 界面里一键触发的**行情同步**（`afc sync` 的按钮版）。

为什么需要它
===========
同步是每天都要做的事（"数据截至昨天，落后 1 个交易日"的横幅就是指这个）。
要求用户为此开一个终端、记住 `python -m app.cli sync`，是不必要的负担——
横幅上那个「立即刷新数据」按钮（设计规范 6.1）就是为这件事设计的。

为什么比补深（`jobs.py`）简单那么多
==================================
补深要十几个小时，需要看门狗、自动重试、落盘恢复；同步自选池增量通常
只要几十秒到几分钟，所以这里**只有四样东西**：

1. **后台线程**：请求立刻返回，同步在 daemon 线程里跑（服务活着它就活着）。
2. **逐只心跳**：`sync_all` 的 `on_progress(index, total, code)` 直接映射成
   页面上的 `done/total/当前代码`——用户能区分"在跑"和"卡死"。
3. **可停止**：`should_stop` 回调，下一只开始前退出（同步幂等，随时可停）。
4. **消息面一起刷**：行情跑完接着抓今日新闻（`afc news fetch` 的按钮版），
   失败隔离——新闻源挂掉不影响行情结论。事件抽取要花 LLM 钱，不自动跑。

与补深互斥
==========
补深也在抓行情。两个任务同时跑会互相拖慢、还可能把数据源打到限流。
点击时若补深正在运行，**直接拒绝**并说明原因（`deepen_jobs.is_running()`
只查内存里的线程，不碰数据库，成本为零）。

状态与重试
==========
进度保存在内存，尝试及目标交易日另有持久记录。数据本身幂等，重试从已落库行情继续。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from loguru import logger

from app.config import AppSettings

# 启动文案按作用域区分：按钮承诺的范围必须与后台实际执行范围一致。
SCOPE_MESSAGE: dict[str, tuple[str, str]] = {
    "market": (
        "已启动，正在同步全市场约 5,500 只个股的日线（约 1~1.5 小时）……",
        "全市场行情同步已启动，约 1~1.5 小时；可以关掉页面，任务在后台继续。",
    ),
    "watchlist": (
        "已启动，正在同步 config.yaml 里的自选池……",
        "自选池同步已启动，只处理 config.yaml 里登记的标的。",
    ),
}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class SyncStatus:
    """一键同步的可展示状态（内存态，服务重启后回到空闲）。"""

    running: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    last_progress_at: str | None = None
    message: str = ""
    error: str | None = None
    #: 上一次「点按钮」的结果回执（被拒绝时用户看得到原因，而不是"点了没反应"）。
    action_message: str = ""
    action_ok: bool = False
    #: 逐只心跳进度
    done: int = 0
    total: int = 0
    current_code: str = ""
    #: 跑完后的摘要（成功/失败/已是最新各多少只、目标交易日、耗时）
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "last_progress_at": self.last_progress_at,
            "message": self.message,
            "error": self.error,
            "action_message": self.action_message,
            "action_ok": self.action_ok,
            "done": self.done,
            "total": self.total,
            "current_code": self.current_code,
            "summary": self.summary,
        }


class SyncJobManager:
    """单例（模块级 `sync_jobs`）：同一时刻只允许一个同步任务。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = SyncStatus()

    # -- 对外接口 ---------------------------------------------------------

    def start(
        self, settings: AppSettings, scope: str = "market"
    ) -> tuple[bool, str]:
        """启动同步。

        ``scope``：
        * ``market``（默认）：覆盖 instruments 全市场约 5,500 只个股，约 1~1.5 小时；
        * ``watchlist``：旧行为，只同步 config 里的自选池。

        2026-11-23 ETF-only 后场外基金停用，不再有 ``fund`` 作用域。
        """
        with self._lock:
            from app.web.ops import local_task_conflict

            ops_busy = local_task_conflict()
            if ops_busy:
                self._state.action_message = ops_busy
                self._state.action_ok = False
                return False, ops_busy
            if self.is_running():
                reason = "同步正在进行中，等它跑完或先点「停止」。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason

            from app.web.jobs import deepen_jobs
            from app.web.news_job import news_jobs
            from app.web.universe_job import universe_jobs

            if deepen_jobs.is_running():
                reason = "补深任务正在进行（它也在抓行情），等它跑完再同步，避免两个任务抢数据源。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason
            if universe_jobs.is_running():
                reason = "标的池刷新正在进行（也在抓网络数据），等它跑完再同步。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason
            if news_jobs.is_running():
                reason = "消息面抓取正在进行（也在抓网络数据），等它跑完再同步（通常几十秒）。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason

            self._stop.clear()
            self._state = SyncStatus(
                running=True,
                started_at=_now(),
                last_progress_at=_now(),
                message=SCOPE_MESSAGE.get(scope, SCOPE_MESSAGE["market"])[0],
                action_message=SCOPE_MESSAGE.get(scope, SCOPE_MESSAGE["market"])[1],
                action_ok=True,
            )
            # 019：scope 必须透传。此前 start() 收到 "fund" 却把线程按默认
            # "market" 启动，导致「补基金净值」按钮实际跑 1~1.5 小时全市场。
            self._thread = threading.Thread(
                target=self._run, args=(settings, scope), name="sync-job", daemon=True
            )
            self._thread.start()
            return True, self._state.action_message

    def stop(self) -> tuple[bool, str]:
        """请求停止。**不强杀线程**——它在下一只标的开始前退出。"""
        with self._lock:
            if not self.is_running():
                reason = "没有正在运行的同步任务。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason
            self._stop.set()
            self._state.message = "收到停止请求，正在跑完当前这只后退出……"
            self._state.action_message = "已发送停止请求，会在当前这只抓完后停下。"
            self._state.action_ok = True
            return True, self._state.action_message

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> SyncStatus:
        """当前状态。`running` 以线程为准，其余是最近一次任务留下的快照。"""
        self._state.running = self.is_running()
        return self._state

    # -- 内部 -------------------------------------------------------------

    def _on_progress(self, index: int, total: int, code: str) -> None:
        """逐只心跳：页面据此显示 `done/total` 与当前代码。"""
        self._state.done = index
        self._state.total = total
        self._state.current_code = code
        self._state.last_progress_at = _now()
        if index == 1 or index % 10 == 0:
            logger.info(f"[Web 同步] {index}/{total} {code}")

    def _run(self, settings: AppSettings, scope: str = "market") -> None:
        from app.data.freshness import expected_trade_date
        from app.web import operation_log

        try:
            target_hint = expected_trade_date(settings)
        except Exception:
            target_hint = None
        job_id = operation_log.begin(settings, "market_sync", first=target_hint, last=target_hint)
        try:
            self._sync(settings, scope)
        except Exception as exc:
            self._state.error = str(exc)
            self._state.message = "同步失败，可重新运行并从已落库的行情继续。"
            logger.warning("行情同步失败 {}", type(exc).__name__)
        finally:
            result = self._state.summary
            target_raw = result.get("target_date")
            target = date.fromisoformat(target_raw) if target_raw else None
            stopped = result.get("stopped", False)
            failed = result.get("failed", 0)
            state = "failed" if self._state.error or failed else "stopped" if stopped else "done"
            reason = self._state.error or (f"{failed} 个标的同步失败" if failed else self._state.message if stopped else None)
            operation_log.finish(settings, job_id, state, reason, first=target, last=target)
            self._state.running = False
            self._state.finished_at = _now()

    def _sync(self, settings: AppSettings, scope: str) -> None:
        from app.data.sync import sync_watchlist

        started = time.monotonic()
        # 019：watchlist.stocks 实测为 0，旧实现只同步 2 只 ETF + 8 只基金，
        # 5577 只个股的日线永远不会前进。现在 market 覆盖 instruments 全市场，
        # watchlist 只同步 config 里登记的自选池；场外基金作用域已随 ETF-only 删除。
        extra: dict[str, Any] = (
            {} if scope == "watchlist" else {"all_instruments": True}
        )
        try:
            report = sync_watchlist(
                settings,
                register=True,
                should_stop=self._stop.is_set,
                on_progress=self._on_progress,
                # 手动刷新要重置「连续失败退避」：否则自选基金一旦被标为
                # skipped，之后每次点按钮都还是跳过，净值永远不更新。
                reset_backoff=True,
                **extra,
            )
        except Exception as exc:  # noqa: BLE001 - 失败要落到状态里让页面看见，而不是炸掉线程
            logger.warning(f"[Web 同步] 失败：{type(exc).__name__}: {exc}")
            self._state.error = f"{type(exc).__name__}: {exc}"
            self._state.message = "同步失败，详见错误信息（网络或数据源问题，重试即可）。"
            return
        results = list(report.results)
        ok = [r for r in results if r.status == "ok"]
        up_to_date = [r for r in results if r.status == "up_to_date"]
        failed = [r for r in results if r.status == "failed"]
        written = sum(int(r.written or 0) for r in results)
        seconds = round(time.monotonic() - started, 1)
        target = str(report.target_date) if report.target_date else None
        self._state.summary = {
            "target_date": target,
            "total": len(results),
            "updated": len(ok),
            "up_to_date": len(up_to_date),
            "failed": len(failed),
            "written": written,
            "stopped": bool(report.stopped),
            "seconds": seconds,
        }
        if report.stopped:
            base = f"已手动停止：处理了 {len(results)} 只（目标日 {target or '未知'}）。"
        elif failed:
            base = (
                f"同步完成，但有 {len(failed)} 只失败："
                f"更新 {len(ok)}、已是最新 {len(up_to_date)}（目标日 {target or '未知'}）。"
            )
        else:
            base = (
                f"同步完成：更新 {len(ok)} 只、已是最新 {len(up_to_date)} 只"
                f"（目标日 {target or '未知'}，共 {seconds:.0f} 秒）。"
            )
        logger.info(f"[Web 同步] {base}")
        if report.stopped:
            self._state.message = base
            return

        # ---- 消息面抓取 ----
        #
        # 为什么并进来：用户点「立即刷新数据」期望的是"所有本地数据到最新"，
        # 而 `afc sync` 只抓行情——新闻要单独跑 `afc news fetch`，
        # 结果就是"行情天天新、消息面永远停昨天"（实测踩到）。
        #
        # 失败隔离：新闻源挂掉只让这一段失败，**不影响行情同步的结论**；
        # 事件抽取（`afc llm news-extract`）要花 LLM 钱，是用户的成本决策，
        # 这里不自动跑——消息面页会显示"新闻已入库，事件尚未抽取"的引导。
        self._state.message = base + "，正在抓取今日新闻…"
        try:
            from app.data.news import fetch_and_save

            news = fetch_and_save(settings)
            news_written = int(news.written or 0)
            stored = len(news.top)
            self._state.summary["news"] = {
                "trade_date": str(news.trade_date),
                "fetched": int(news.fetched or 0),
                "stored": stored,
                "written": news_written,
                "sources_ok": list(news.sources_ok),
                "sources_failed": dict(news.sources_failed),
            }
            if not stored:
                # 一条都没抓到就说"没抓到"。以前这里照样输出「消息面新增 0 条」，
                # 与幂等重抓的 0 长得一模一样，用户分不清到底是源挂了还是没更新。
                self._state.message = base + "，消息面：所有新闻源都失败或返回空（本地新闻保持上一次的内容）"
                logger.warning(f"[Web 同步] 消息面空手而归：{news.sources_failed}")
            else:
                # 三个数都给：抓到多少、保留多少、其中真新增多少。
                # 只报"新增 0 条"会被读成"按钮白点了"，而实际是幂等生效。
                self._state.message = (
                    base
                    + f"，消息面抓到 {news.fetched} 条、保留 {stored} 条"
                    + (f"，新增 {news_written} 条" if news_written else "，全部已在库（幂等，不是失败）")
                )
        except Exception as exc:  # noqa: BLE001 - 新闻挂不拖垮行情结论
            logger.warning(f"[Web 同步] 消息面抓取失败：{type(exc).__name__}: {exc}")
            self._state.summary["news"] = {"error": f"{type(exc).__name__}: {exc}"}
            self._state.message = base + "，消息面抓取失败（不影响行情数据）"
        logger.info(f"[Web 同步] {self._state.message}")

        # ---- 刷新股票池统计 ----
        #
        # 为什么需要：选股的粗筛层读 `universe` 的区间收益（ret_1y 等），
        # 那是**快照**。没有任何每日机制刷新它，统计就停在最后一次 rebuild
        # 的日子（实测股票池停 10-20、基金/ETF 池停 10-15）。
        # 滞后一天的 ret_1y 平均差 2.75 个百分点（窗口滚动效应），
        # 粗筛门槛极少翻转、精算层用实时日线，但**不刷新就会无限累积**。
        #
        # 只在行情真有新数据时才跑：bars 没变的话重算是白跑 3 分钟。
        # 失败隔离：刷失败不影响上面的同步/新闻结论。
        if written > 0:
            self._state.message += "，正在刷新股票池统计…"
            try:
                from app.data.universe import sync_stock_universe_from_bars

                sync_stock_universe_from_bars(settings)
                self._state.summary["universe"] = {"refreshed": True}
                self._state.message += "，股票池统计已刷新"
            except Exception as exc:  # noqa: BLE001 - 刷不拖垮同步结论
                logger.warning(f"[Web 同步] 股票池刷新失败：{type(exc).__name__}: {exc}")
                self._state.summary["universe"] = {"error": f"{type(exc).__name__}: {exc}"}
                self._state.message += "，股票池刷新失败（不影响本次数据）"
            logger.info(f"[Web 同步] {self._state.message}")


#: 进程级单例（与 `deepen_jobs` 同一风格）
sync_jobs = SyncJobManager()

__all__ = ["SyncJobManager", "SyncStatus", "sync_jobs"]
