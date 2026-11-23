"""一键刷新**全部四类数据源**（新鲜度横幅的分源按钮共用）。

为什么需要它
============
新鲜度横幅会分别检查四个源：行情 / 收益快照 / 基金净值 / 同类排名。
但旧版横幅只有一个「立即刷新数据」按钮，它只调 `/api/sync`（行情），
于是出现用户实际遇到的情况：

    点了「立即刷新」→ 行情早就是最新 → 横幅里另外三个源仍然落后
    → 用户以为按钮坏了。

真相不是按钮坏了，是**一个按钮只覆盖了一个源**。本模块把四步编排成
一个可观察的任务，同时前端保留分源按钮，用户既能一键全刷，也能只补
某一个源。

四个源与对应动作
================
1. 行情（K 线 / 均线 / ATR / 买卖点）
   `sync_watchlist(register=True, reset_backoff=True)`
   —— reset_backoff 修的是「自选基金连续失败 3 次后被永久跳过」：
      实测 8 只基金全部 skipped、fund_nav 停在 10-21，点多少次都不动。
2. 股票收益快照（选股页的候选排序与反追高）
   `sync_stock_universe_from_bars()`：从本地日线算，零网络、秒级。
3. 基金 / ETF 收益快照（选基页的候选排序）
   `build_universe(include_stocks=False)` + `backfill_etf_returns(only_missing=False)`：
   联网抓排行，再用本地日线重算 ETF 收益，分钟级。
4. 同类排名（4433 判定）
   `refresh_fund_ranks()`：无密钥/缓存过期时明确标 skipped，不伪装成功。

互斥
====
与 `sync_jobs` / `universe_jobs` / `plan_jobs` 互斥：都在抓网络或写同一批表。

停止
====
* 行情步骤逐只检查 `should_stop`，当前标的下完成后停止；
* `universe_stock` / `universe_fund` 底层没有逐批回调，**无法中途停止**，
  只会在该步骤结束后响应。取消时如实标注，不假装进度可停。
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


#: 步骤键 -> 给用户看的名字与「它影响什么」
STEP_LABELS: dict[str, tuple[str, str]] = {
    "market": ("行情", "K 线、均线、ATR、买卖点"),
    "universe_stock": ("股票收益快照", "选股页的候选排序与反追高"),
    "universe_fund": ("基金/ETF 收益快照", "选基页的候选排序"),
    "etf_history": ("ETF 历史补数", "ETF 收益覆盖率（联网，仅手动触发）"),
    "peer_rank": ("同类排名", "4433 判定"),
}


#: 默认四步。`etf_history` 是联网重活，只有显式传入 steps 时才执行。
DEFAULT_STEPS = ("market", "universe_stock", "universe_fund", "peer_rank")


@dataclass
class RefreshAllStatus:
    """全源刷新任务的可展示状态（内存态）。"""

    running: bool = False
    cancelled: bool = False
    cancelling: bool = False
    trigger: str = "manual"
    started_at: str | None = None
    finished_at: str | None = None
    elapsed_seconds: float | None = None
    progress: float = 0.0
    current_step: str = ""
    current_step_index: int = 0
    total_steps: int = 0
    message: str = ""
    error: str | None = None
    action_message: str = ""
    action_ok: bool = False
    steps: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "cancelled": self.cancelled,
            "cancelling": self.cancelling,
            "trigger": self.trigger,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_seconds": self.elapsed_seconds,
            "progress": self.progress,
            "current_step": self.current_step,
            "current_step_index": self.current_step_index,
            "total_steps": self.total_steps,
            "message": self.message,
            "error": self.error,
            "action_message": self.action_message,
            "action_ok": self.action_ok,
            "steps": self.steps,
            "summary": self.summary,
        }


class RefreshAllManager:
    """单例（模块级 `refresh_all_jobs`）：同一时刻只允许一个全源刷新。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._state = RefreshAllStatus()
        #: 取消信号。行情步骤逐只检查；基金/ETF 快照步骤无法中途停止，
        #: 只会在该步骤结束后响应。
        self._cancel = threading.Event()

    def _blocking_job(self) -> str:
        """返回正在运行的其它任务名；没有就返回空串。"""
        try:
            from app.web.plan_job import plan_jobs
            from app.web.sync_job import sync_jobs
            from app.web.universe_job import universe_jobs

            if sync_jobs.is_running():
                return "行情同步"
            if universe_jobs.is_running():
                return "标的池刷新"
            if plan_jobs.is_running():
                return "计划生成"
        except Exception:  # noqa: BLE001 - 检查失败不阻塞手动刷新
            return ""
        return ""

    def start(
        self,
        settings: AppSettings,
        *,
        steps: list[str] | None = None,
        trigger: str = "manual",
    ) -> tuple[bool, str]:
        """启动刷新。``steps`` 指定只跑某几步（None = 全部四步）。"""
        wanted = (
            list(DEFAULT_STEPS)
            if steps is None
            else [key for key in STEP_LABELS if key in steps]
        )
        if not wanted:
            return False, "没有指定要刷新的数据源。"
        with self._lock:
            from app.web.ops import local_task_conflict

            ops_busy = local_task_conflict()
            if ops_busy:
                self._state.action_message = ops_busy
                self._state.action_ok = False
                return False, ops_busy
            if self.is_running():
                current = self._state.current_step or "准备中"
                seconds = int(self._state.elapsed_seconds or 0)
                reason = f"全源刷新正在进行中（当前步骤：{current}，已运行 {seconds} 秒），等它跑完再点。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason
            blocker = self._blocking_job()
            if blocker:
                reason = f"{blocker}正在运行，先等它结束再刷新全部（避免抢数据源）。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason
            self._cancel.clear()
            labels = " → ".join(STEP_LABELS[key][0] for key in wanted)
            self._state = RefreshAllStatus(
                running=True,
                trigger=trigger,
                started_at=_now(),
                message=f"已启动，正在刷新：{labels}……",
                action_message=f"刷新已启动（{labels}），任务在后台继续。",
                action_ok=True,
                current_step_index=0,
                total_steps=len(wanted),
                steps=[
                    {
                        "key": key,
                        "label": STEP_LABELS[key][0],
                        "affects": STEP_LABELS[key][1],
                        "status": "pending",
                        "message": "",
                        "processed": 0,
                        "total": 0,
                    }
                    for key in wanted
                ],
            )
            self._thread = threading.Thread(
                target=self._run, args=(settings, wanted), name="refresh-all-job", daemon=True
            )
            self._thread.start()
            return True, self._state.action_message

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> RefreshAllStatus:
        self._state.running = self.is_running()
        if self._state.started_at and (self._state.running or not self._state.finished_at):
            try:
                started = datetime.fromisoformat(self._state.started_at)
                self._state.elapsed_seconds = round(
                    max(0.0, (datetime.now(UTC) - started).total_seconds()), 1
                )
            except ValueError:
                pass
        return self._state

    def cancel(self) -> tuple[bool, str]:
        """请求停止。行情逐只检查；基金/ETF 快照步骤无法中途停止。"""
        if not self.is_running():
            return False, "当前没有可停止的补齐任务。"
        self._cancel.set()
        self._state.cancelling = True
        message = (
            "已请求停止：行情会在当前标的下完成后停止；"
            "基金/ETF 快照步骤无法中途停止，会在该步骤结束后停止。"
        )
        self._state.action_message = message
        return True, message

    # -- 单步实现 ---------------------------------------------------------

    def _mark(self, key: str, status: str, message: str, seconds: float | None = None) -> None:
        for step in self._state.steps:
            if step["key"] == key:
                step["status"] = status
                step["message"] = message
                if seconds is not None:
                    step["seconds"] = round(seconds, 1)
                break
        self._state.message = f"{STEP_LABELS[key][0]}：{message}"

    def _mark_progress(self, key: str, processed: int, total: int, code: str = "") -> None:
        label = STEP_LABELS.get(key, (key, ""))[0]
        for step in self._state.steps:
            if step["key"] == key:
                step["processed"] = processed
                step["total"] = total
                step["message"] = (
                    f"已处理 {processed:,}/{total:,}" + (f"（{code}）" if code else "")
                )
                break
        done = sum(
            1
            for step in self._state.steps
            if step["status"] in ("ok", "failed", "cancelled")
        )
        fraction = (processed / total) if total > 0 else 0.0
        total_steps = max(self._state.total_steps, 1)
        self._state.progress = round(min(1.0, (done + fraction) / total_steps), 4)
        self._state.message = (
            f"{label}：已处理 {processed:,}/{total:,}" + (f"（{code}）" if code else "")
        )

    def _step_market(
        self,
        settings: AppSettings,
        *,
        should_stop: Any = None,
        on_progress: Any = None,
    ) -> str:
        from app.data.sync import sync_watchlist

        report = sync_watchlist(
            settings,
            register=True,
            reset_backoff=True,
            all_instruments=True,
            should_stop=should_stop,
            on_progress=on_progress,
        )
        ok = len(report.succeeded)
        failed = len(report.failed)
        skipped = len([r for r in report.results if r.status == "skipped"])
        return (
            f"更新 {ok} 只、失败 {failed} 只、跳过 {skipped} 只"
            f"（目标日 {report.target_date or '未知'}）"
        )

    def _step_universe_stock(self, settings: AppSettings) -> str:
        from app.data.universe import sync_stock_universe_from_bars

        rows = sync_stock_universe_from_bars(settings)
        return f"从本地日线写回 {rows} 只股票的收益快照"

    def _step_universe_fund(self, settings: AppSettings) -> str:
        from app.data.etf_backfill import backfill_etf_returns
        from app.data.universe import build_universe, sync_fund_universe_from_nav

        report = build_universe(settings, include_stocks=False)
        # ETF 快照本身不带区间收益；重建后必须用本地日线重算，
        # 否则 ETF 的 returns_as_of 会停在旧日期，闸门反复要求补齐。
        etf = backfill_etf_returns(settings, only_missing=False)
        # 基金排行来自东财；东财被限流时排行不可用。本地已有净值的基金
        # 直接用净值算收益，保证基金池不会因为一个源被限流而整体停在旧日期。
        fund_rows = sync_fund_universe_from_nav(settings)
        by_asset = dict(getattr(report, "by_asset", {}) or {})
        return (
            f"基金 {int(by_asset.get('fund', 0) or 0):,} 只、"
            f"ETF {int(by_asset.get('etf', 0) or 0):,} 只；"
            f"ETF 收益回填 {int(etf.get('updated', 0) or 0):,} 只"
            f"（失败 {int(etf.get('failed', 0) or 0):,} 只）；"
            f"基金净值回填 {fund_rows:,} 只"
        )

    def _step_etf_history(
        self, settings: AppSettings, *, on_progress: Any = None, should_stop: Any = None
    ) -> str:
        from sqlalchemy import text

        from app.data.etf_backfill import backfill_etf_history
        from app.db import get_engine, read_df

        frame = read_df(
            text(
                "SELECT code FROM universe"
                " WHERE asset_type = 'etf' AND ret_1y IS NULL"
                " AND COALESCE(tradable, TRUE)"
                " ORDER BY code"
            ),
            engine=get_engine(settings),
        )
        codes = [str(c) for c in frame["code"].tolist()] if not frame.empty else []
        if not codes:
            return "没有需要补历史的 ETF"
        report = backfill_etf_history(
            settings, codes=codes, progress=on_progress, should_stop=should_stop
        )
        return (
            f"处理 {len(codes):,} 只：写入日线 "
            f"{int(getattr(report, 'written_bars', 0) or 0):,} 行、"
            f"更新收益 {int(getattr(report, 'updated_returns', 0) or 0):,} 只、"
            f"失败 {len(getattr(report, 'failed', {}) or {}):,} 只"
        )

    def _step_peer_rank(self, settings: AppSettings) -> str:
        from app.data.fund_rank import refresh_fund_ranks

        report = refresh_fund_ranks(settings, candidate_pool=settings.watchlist.funds)
        if getattr(report, "reason", ""):
            raise RuntimeError(str(report.reason))
        updated = int(getattr(report, "updated", 0) or 0)
        failed = int(getattr(report, "failed", 0) or 0)
        if updated == 0:
            raise RuntimeError("上游没有返回可用的同类排名（可能是限流或代码后缀不匹配）")
        return f"更新 {updated} 只基金的同类排名、失败 {failed} 只"

    def _run(self, settings: AppSettings, wanted: list[str] | None = None) -> None:
        all_runners = (
            ("market", self._step_market),
            ("universe_stock", self._step_universe_stock),
            ("universe_fund", self._step_universe_fund),
            ("etf_history", self._step_etf_history),
            ("peer_rank", self._step_peer_rank),
        )
        allowed = set(wanted or DEFAULT_STEPS)
        runners = [(key, fn) for key, fn in all_runners if key in allowed]
        summary: dict[str, Any] = {}
        started_all = time.monotonic()
        errors: list[str] = []
        stopped = False
        completed = 0
        total_steps = max(len(runners), 1)
        for index, (key, runner) in enumerate(runners):
            self._state.current_step = key
            self._state.current_step_index = index
            if self._cancel.is_set():
                # 已取消：剩余步骤明确标 cancelled，不伪装成成功。
                self._mark(key, "cancelled", "已停止：未执行")
                summary[key] = {"status": "cancelled", "message": "已停止：未执行"}
                stopped = True
                continue
            self._mark(key, "running", "正在执行…")
            started = time.monotonic()
            try:
                if key == "market":
                    message = runner(
                        settings,
                        should_stop=self._cancel.is_set,
                        on_progress=lambda i, t, c, _key=key: self._mark_progress(_key, i, t, c),
                    )
                elif key == "etf_history":
                    message = runner(
                        settings,
                        should_stop=self._cancel.is_set,
                        on_progress=lambda i, t, c, _key=key: self._mark_progress(_key, i, t, c),
                    )
                else:
                    message = runner(settings)
                if key in ("market", "etf_history") and self._cancel.is_set():
                    # 这两步是逐只检查的，可能只跑了一部分；如实标注已停止。
                    self._mark(
                        key,
                        "cancelled",
                        f"{message}（已按请求停止）",
                        time.monotonic() - started,
                    )
                    summary[key] = {"status": "cancelled", "message": message}
                    stopped = True
                    completed += 1
                    self._state.progress = round(min(1.0, completed / total_steps), 4)
                    continue
                self._mark(key, "ok", message, time.monotonic() - started)
                summary[key] = {"status": "ok", "message": message}
            except Exception as exc:  # noqa: BLE001 - 单步失败不中断后续
                text = f"{type(exc).__name__}: {exc}"
                logger.warning(f"[全源刷新] {key} 失败：{text}")
                self._mark(key, "failed", text, time.monotonic() - started)
                summary[key] = {"status": "failed", "message": text}
                errors.append(f"{STEP_LABELS[key][0]}失败")
            completed += 1
            self._state.progress = round(min(1.0, completed / total_steps), 4)
        seconds = round(time.monotonic() - started_all, 1)
        summary["seconds"] = seconds
        self._state.summary = summary
        self._state.current_step = ""
        self._state.running = False
        self._state.finished_at = _now()
        self._state.elapsed_seconds = seconds
        if stopped:
            self._state.cancelled = True
            self._state.message = (
                f"已停止（完成 {completed}/{len(runners)} 步，共 {seconds:.0f} 秒）。"
                "已完成的步骤结果保留；未执行 / 未跑完的部分需要重新补齐。"
            )
        elif errors:
            self._state.error = "；".join(errors)
            self._state.message = f"刷新结束，但 {'、'.join(errors)}（共 {seconds:.0f} 秒），详见各步骤。"
        else:
            self._state.progress = 1.0
            self._state.message = f"四类数据已全部刷新（共 {seconds:.0f} 秒）。"


#: 进程级单例
refresh_all_jobs = RefreshAllManager()

__all__ = ["RefreshAllManager", "RefreshAllStatus", "refresh_all_jobs"]
