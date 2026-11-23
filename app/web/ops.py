"""运维中心：把「日常要敲 python 命令」的动作变成页面按钮。

设计要点
--------
* **目录先定义，前端只渲染**：每个操作在 `OPERATIONS` 里写清「做什么 / 影响哪些
  数据 / 大概耗时 / 前置条件 / 能不能停 / 是否危险」。页面不再散落文案，
  也不会出现 `run_incremental` 这种命令行术语。
* **长任务单并发**：本模块的本地操作与既有的 sync / universe / news / deepen /
  refreshAll 共用一个闸门；冲突时返回「谁在跑、跑到哪一步」，不静默失败。
* **状态落盘**：进度与最近 30 次执行结果写到 `logs/ops_state.json`，
  刷新页面或重启 Web 都能看到上次发生了什么。
* **失败可读**：异常统一转成 `类型: 文本`，不把 500 抛给前端。
* **不伪装进度**：没有逐条回调的操作只显示「已用 N 秒 + 当前阶段」，
  不编造百分比；不能停的操作不显示停止按钮。
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

ROOT = Path(__file__).resolve().parents[2]
STATE_PATH = ROOT / "logs" / "ops_state.json"
HISTORY_LIMIT = 30


# ---------------------------------------------------------------------------
# 操作目录
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Operation:
    """一个可点击的运维操作。字段全部直接展示给用户。"""

    id: str
    title: str
    #: 按钮上的动词短语（大白话，不用命令行术语）
    action_label: str
    #: 它做什么（一句大白话）
    summary: str
    #: 影响哪些数据 / 表
    affects: str
    #: 大概耗时
    eta: str
    #: 前置条件
    prerequisites: str
    #: 危险或耗时操作：必须二次确认
    danger: bool
    #: 是否能中途停止（false 时页面不显示停止按钮）
    can_stop: bool
    #: 内部执行方式：`delegate:<manager>:<arg>` 或 `local:<handler>`
    kind: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "action_label": self.action_label,
            "summary": self.summary,
            "affects": self.affects,
            "eta": self.eta,
            "prerequisites": self.prerequisites,
            "danger": self.danger,
            "can_stop": self.can_stop,
        }


OPERATIONS: tuple[Operation, ...] = (
    Operation(
        id="sync_market",
        title="全市场行情同步",
        action_label="开始同步全市场行情",
        summary="把全市场个股和 ETF 的日线补到最近一个交易日；顺带抓当日消息面、刷新股票池统计。",
        affects="daily_bars（股票 / ETF）、news、universe 统计",
        eta="约 20~60 分钟（取决于东财链路是否限流）",
        prerequisites="需要网络；建议 15:30 收盘数据落地后再点",
        danger=True,
        can_stop=True,
        kind="delegate:sync:market",
    ),
    Operation(
        id="sync_fund",
        title="自选基金净值同步",
        action_label="补自选基金净值",
        summary="补自选池里的场外基金净值。QDII 当晚未披露时会保持水位，下次自动重试。",
        affects="fund_nav",
        eta="约 10~40 秒",
        prerequisites="需要网络",
        danger=False,
        can_stop=True,
        kind="delegate:sync:fund",
    ),
    Operation(
        id="universe_refresh",
        title="刷新基金 / ETF 名录",
        action_label="刷新基金 / ETF 名录",
        summary="重新抓基金、ETF、指数成分股名录与规模，供选股粗筛使用。",
        affects="universe、instruments",
        eta="约 2~5 分钟",
        prerequisites="需要网络；会占用数据源配额",
        danger=True,
        can_stop=False,
        kind="delegate:universe:",
    ),
    Operation(
        id="news_refresh",
        title="抓取今日消息面",
        action_label="抓取今日消息面",
        summary="抓新闻和公告写入 news，影响市场温度里的情绪因子。",
        affects="news",
        eta="约 30~90 秒",
        prerequisites="需要网络",
        danger=False,
        can_stop=False,
        kind="delegate:news:",
    ),
    Operation(
        id="deepen",
        title="补齐历史行情",
        action_label="补齐历史行情",
        summary="把自选标的的日线回补到配置里的起始年份，只补缺口，不覆盖已有数据。",
        affects="daily_bars、fund_nav",
        eta="约 10 分钟到数小时",
        prerequisites="需要网络；建议收盘后执行",
        danger=True,
        can_stop=True,
        kind="delegate:deepen:",
    ),
    Operation(
        id="universe_snapshot",
        title="重建收益快照",
        action_label="重建收益快照",
        summary="用库里已有日线重算股票池的 1/5/20/60 日收益和行业排名，不联网。",
        affects="universe（returns_as_of、各区间收益、排名）",
        eta="约 1~3 分钟",
        prerequisites="daily_bars 已同步到当日；不联网",
        danger=False,
        can_stop=False,
        kind="local:universe_snapshot",
    ),
    Operation(
        id="universe_fund",
        title="重建基金 / ETF 收益快照",
        action_label="重建基金 / ETF 快照",
        summary="重建基金与 ETF 全市场池，并用本地日线重算 ETF 区间收益；选基页的候选排序依赖这批快照。",
        affects="universe（fund / etf 行）、选基候选排序",
        eta="约 2~6 分钟",
        prerequisites="需要网络重建池；本地 ETF 日线已同步",
        danger=True,
        can_stop=False,
        kind="delegate:refreshAll:universe_fund",
    ),
    Operation(
        id="sim_settle",
        title="模拟仓结算",
        action_label="结算模拟仓",
        summary="把 4 个模拟账户从上次结算日补跑到最新交易日，按真实日线撮合。",
        affects="sim_equity、sim_position、sim_trade、sim_decision",
        eta="约 5~20 秒",
        prerequisites="daily_bars 已有最新交易日行情",
        danger=False,
        can_stop=False,
        kind="local:sim_settle",
    ),
    Operation(
        id="paper_catchup",
        title="纸面台账补齐",
        action_label="补齐纸面台账",
        summary="重放模拟仓结算，并把每日快照补进 data/paper，供前向跟踪报表使用（幂等）。",
        affects="data/paper 快照、纸面跟踪报表",
        eta="约 10~60 秒",
        prerequisites="行情与模拟仓已就绪",
        danger=False,
        can_stop=False,
        kind="local:paper_catchup",
    ),
    Operation(
        id="quality_check",
        title="数据体检",
        action_label="检查数据质量",
        summary="检查最近 90 天的重复记录、异常价格、价格为空和缺失交易日，只读不改数据。",
        affects="只读：daily_bars、fund_nav",
        eta="约 2~10 秒",
        prerequisites="无",
        danger=False,
        can_stop=False,
        kind="local:quality_check",
    ),
)

SPECS: dict[str, Operation] = {op.id: op for op in OPERATIONS}

#: delegate 名称 -> 页面展示名（冲突提示用）
DELEGATE_LABELS = {
    "sync": "行情同步",
    "universe": "标的池刷新",
    "news": "消息面抓取",
    "deepen": "历史补深",
    "refreshAll": "数据刷新",
}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _seconds_since(started_at: str | None) -> int:
    if not started_at:
        return 0
    try:
        return max(0, int((datetime.now() - datetime.fromisoformat(started_at)).total_seconds()))
    except ValueError:
        return 0


def _delegate(spec_kind: str) -> tuple[str, str]:
    _, manager, arg = spec_kind.split(":", 2)
    return manager, arg


def _manager_status(name: str, settings: Any) -> dict[str, Any]:
    """读取既有长任务管理器的状态（统一成 dict）。"""
    if name == "sync":
        from app.web.sync_job import sync_jobs

        return sync_jobs.status().to_dict()
    if name == "universe":
        from app.web.universe_job import universe_jobs

        return universe_jobs.status().to_dict()
    if name == "news":
        from app.web.news_job import news_jobs

        return news_jobs.status().to_dict()
    if name == "deepen":
        from app.web.jobs import deepen_jobs

        return deepen_jobs.status(settings).to_dict()
    if name == "refreshAll":
        from app.web.refresh_all_job import refresh_all_jobs

        return refresh_all_jobs.status().to_dict()
    return {}


def _manager_start(name: str, arg: str, settings: Any) -> tuple[bool, str]:
    if name == "sync":
        from app.web.sync_job import sync_jobs

        return sync_jobs.start(settings, scope=arg or "market")
    if name == "universe":
        from app.web.universe_job import universe_jobs

        return universe_jobs.start(settings)
    if name == "news":
        from app.web.news_job import news_jobs

        return news_jobs.start(settings)
    if name == "deepen":
        from app.web.jobs import deepen_jobs

        return deepen_jobs.start(settings)
    if name == "refreshAll":
        from app.web.refresh_all_job import refresh_all_jobs

        return refresh_all_jobs.start(settings, steps=[arg] if arg else None)
    return False, f"未知任务管理器：{name}"


def _manager_is_running(name: str) -> bool:
    """廉价地在内存里判断任务是否在跑（`deepen.status` 每次要扫库，不能每 2.5 秒调）。"""
    try:
        if name == "sync":
            from app.web.sync_job import sync_jobs

            return sync_jobs.is_running()
        if name == "universe":
            from app.web.universe_job import universe_jobs

            return universe_jobs.is_running()
        if name == "news":
            from app.web.news_job import news_jobs

            return news_jobs.is_running()
        if name == "deepen":
            from app.web.jobs import deepen_jobs

            return deepen_jobs.is_running()
        if name == "refreshAll":
            from app.web.refresh_all_job import refresh_all_jobs

            return refresh_all_jobs.is_running()
    except Exception:  # noqa: BLE001 - 状态探测失败按「没在跑」处理
        return False
    return False


def other_long_task(exclude: str | None = None) -> dict[str, Any] | None:
    """当前是否有别的长任务在跑；有就返回「谁、跑到哪」。"""
    try:
        settings = _load_settings()
    except Exception:  # noqa: BLE001 - 配置读不到也不能让状态接口 500
        settings = None

    active = _runner.active
    if active and active.get("op_id") != exclude:
        return {
            "source": "ops",
            "op_id": active.get("op_id"),
            "label": active.get("title") or "运维操作",
            "message": active.get("message") or "正在执行",
            "done": active.get("done"),
            "total": active.get("total"),
            "elapsed_seconds": _seconds_since(active.get("started_at")),
        }

    for name, label in DELEGATE_LABELS.items():
        if name == exclude or settings is None:
            continue
        if not _manager_is_running(name):
            continue
        try:
            status = _manager_status(name, settings)
        except Exception:  # noqa: BLE001
            continue
        if status.get("running"):
            done = status.get("done") or status.get("processed")
            total = status.get("total")
            message = status.get("message") or "正在执行"
            if done and total:
                message = f"{message}（已完成 {done}/{total}）"
            return {
                "source": name,
                "op_id": None,
                "label": label,
                "message": message,
                "done": done,
                "total": total,
                "elapsed_seconds": _seconds_since(status.get("started_at")),
            }
    return None


def local_task_conflict() -> str | None:
    """给既有管理器用：运维中心有本地操作在跑时，别让它们同时开跑。"""
    active = _runner.active
    if not active:
        return None
    elapsed = _seconds_since(active.get("started_at"))
    return f"{active.get('title') or '运维操作'}正在进行（已 {elapsed} 秒），等它跑完再点。"


def _load_settings() -> Any:
    from app.config import load_settings

    return load_settings()


# ---------------------------------------------------------------------------
# 状态落盘
# ---------------------------------------------------------------------------


def _read_state() -> dict[str, Any]:
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "active": raw.get("active"),
                "history": raw.get("history") or [],
            }
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001 - 坏文件不能拖垮页面
        logger.warning(f"读取运维状态失败：{exc}")
    return {"active": None, "history": []}


def _write_state(state: dict[str, Any]) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(STATE_PATH)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"写入运维状态失败：{exc}")


# ---------------------------------------------------------------------------
# 本地操作实现
# ---------------------------------------------------------------------------


@dataclass
class Progress:
    """交给本地操作的进度回调；没有回调的操作就只更新阶段文案。"""

    update: Callable[..., None] = field(default=lambda *a, **k: None)


def _run_universe_snapshot(settings: Any, progress: Progress) -> str:
    from app.data.universe import sync_stock_universe_from_bars

    progress.update(message="读取日线并计算区间收益（不联网）…")
    rows = sync_stock_universe_from_bars(settings)
    progress.update(message=f"已重建 {rows} 行收益快照")
    return f"写入/更新 universe {rows} 行"


def _run_sim_settle(settings: Any, progress: Progress) -> str:
    from app.sim.runner import SimRunner

    progress.update(message="按交易日补跑模拟仓…")
    report = SimRunner(settings).run_incremental()
    days = sum(int(item.get("days") or 0) for item in report.reports)
    progress.update(message=f"{len(report.reports)} 个账户，推进 {days} 个交易日")
    return f"{len(report.reports)} 个账户补跑完成，共推进 {days} 个交易日"


def _run_paper_catchup(settings: Any, progress: Progress) -> str:
    from app.analysis import paper_tracking

    progress.update(message="重放模拟仓结算并补每日快照…")
    result = paper_tracking.catch_up(settings)
    progress.update(message=f"落后 {result.get('lag_before')} → {result.get('lag_after')} 天")
    return (
        f"落后交易日 {result.get('lag_before')} → {result.get('lag_after')}，"
        f"本次写入 {result.get('written')} 条快照"
    )


def _run_quality_check(settings: Any, progress: Progress) -> str:
    from app.db import check_data_quality

    progress.update(message="扫描最近 90 天的重复、异常价格与缺失交易日…")
    result = check_data_quality(recent_days=90)
    duplicates = result.get("重复记录") or result.get("duplicates") or 0
    abnormal = result.get("异常价格") or result.get("abnormal_prices") or 0
    missing = result.get("缺失交易日数") or result.get("missing_days") or 0
    summary = f"重复 {duplicates} 条、异常价格 {abnormal} 条、缺失交易日 {missing} 个"
    progress.update(message=summary)
    return summary


LOCAL_HANDLERS: dict[str, Callable[[Any, Progress], str]] = {
    "universe_snapshot": _run_universe_snapshot,
    "sim_settle": _run_sim_settle,
    "paper_catchup": _run_paper_catchup,
    "quality_check": _run_quality_check,
}


# ---------------------------------------------------------------------------
# 执行器
# ---------------------------------------------------------------------------


class OpsRunner:
    """单并发的运维任务执行器（本地操作起线程，delegate 交给既有管理器）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        state = _read_state()
        self.active: dict[str, Any] | None = state.get("active")
        self.history: list[dict[str, Any]] = state.get("history") or []
        self._thread: threading.Thread | None = None
        #: delegate 进度探测节流（deepen 的 status 要扫库，不能每个轮询都调）
        self._last_probe = 0.0
        # Web 重启后进程内线程没了：把残留的本地任务标成「结果未知」，不假装还在跑
        if self.active and not self.active.get("delegate"):
            self._finish(
                "unknown",
                summary="Web 进程已重启，这次执行的结果未知",
                error=None,
            )

    # -- 对外 ---------------------------------------------------------------

    def catalog(self) -> list[dict[str, Any]]:
        last = {item["op_id"]: item for item in self.history}
        rows = []
        for op in OPERATIONS:
            item = op.to_dict()
            item["last_run"] = last.get(op.id)
            item["running"] = bool(self.active and self.active.get("op_id") == op.id)
            rows.append(item)
        return rows

    def start(self, op_id: str, settings: Any, *, confirmed: bool = False) -> tuple[bool, str]:
        spec = SPECS.get(op_id)
        if spec is None:
            return False, f"未知操作：{op_id}"
        if spec.danger and not confirmed:
            return False, f"「{spec.title}」影响面较大，需要确认后再执行"

        manager, arg = ("", "")
        if spec.kind.startswith("delegate:"):
            manager, arg = _delegate(spec.kind)

        with self._lock:
            if self.active:
                return False, self._busy_message(self.active)
            blocker = other_long_task(exclude=manager or spec.id)
            if blocker:
                return False, self._blocker_message(blocker)

            if manager:
                started, message = _manager_start(manager, arg, settings)
                if not started:
                    return False, message
                self.active = {
                    "op_id": op_id,
                    "title": spec.title,
                    "started_at": _now(),
                    "message": message,
                    "delegate": manager,
                    "can_stop": spec.can_stop,
                    "done": None,
                    "total": None,
                }
                self._persist()
                return True, message

            handler = LOCAL_HANDLERS.get(op_id)
            if handler is None:
                return False, f"操作 {op_id} 没有实现"
            self.active = {
                "op_id": op_id,
                "title": spec.title,
                "started_at": _now(),
                "message": "已启动，准备中…",
                "delegate": None,
                "can_stop": spec.can_stop,
                "done": None,
                "total": None,
            }
            self._persist()
            self._thread = threading.Thread(
                target=self._run_local, args=(op_id, handler, settings), daemon=True, name=f"ops-{op_id}"
            )
            self._thread.start()
            return True, f"已启动：{spec.title}"

    def stop(self) -> tuple[bool, str]:
        with self._lock:
            active = self.active
            if not active:
                return False, "当前没有正在执行的运维操作"
            if not active.get("can_stop"):
                return False, f"「{active.get('title')}」不支持中途停止（通常几分钟内结束）"
            delegate = active.get("delegate")
            if delegate == "sync":
                from app.web.sync_job import sync_jobs

                ok, message = sync_jobs.stop()
            elif delegate == "deepen":
                from app.web.jobs import deepen_jobs

                ok, message = deepen_jobs.stop()
            else:
                return False, "该操作没有提供停止入口"
            if ok:
                active["message"] = "已请求停止，当前这一只处理完就退出…"
                self._persist()
            return ok, message

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_delegate()
            current = None
            if self.active:
                current = dict(self.active)
                current["elapsed_seconds"] = _seconds_since(current.get("started_at"))
                current["progress"] = (
                    round(current["done"] / current["total"], 4)
                    if current.get("done") is not None and current.get("total")
                    else None
                )
            return {
                "running": bool(self.active),
                "current": current,
                "history": list(self.history[:HISTORY_LIMIT]),
                "other": other_long_task() if not self.active else None,
                "server_time": _now(),
            }

    # -- 内部 ---------------------------------------------------------------

    def _run_local(self, op_id: str, handler: Callable[[Any, Progress], str], settings: Any) -> None:
        started = time.time()
        progress = Progress(update=self._progress)
        try:
            summary = handler(settings, progress)
            self._finish("ok", summary=summary, error=None, seconds=time.time() - started)
        except Exception as exc:  # noqa: BLE001 - 失败要变成人能读的原因
            logger.exception(f"运维操作 {op_id} 失败")
            self._finish(
                "failed",
                summary="",
                error=f"{type(exc).__name__}: {exc}",
                seconds=time.time() - started,
            )

    def _progress(self, *, message: str | None = None, done: int | None = None, total: int | None = None) -> None:
        with self._lock:
            if not self.active:
                return
            if message:
                self.active["message"] = message
            if done is not None:
                self.active["done"] = done
            if total is not None:
                self.active["total"] = total
            self.active["progress_at"] = _now()
            self._persist()

    def _finish(self, status: str, *, summary: str, error: str | None, seconds: float | None = None) -> None:
        active = self.active or {}
        entry = {
            "op_id": active.get("op_id"),
            "title": active.get("title") or "运维操作",
            "status": status,
            "started_at": active.get("started_at"),
            "finished_at": _now(),
            "seconds": round(seconds if seconds is not None else _seconds_since(active.get("started_at")), 1),
            "summary": summary,
            "error": error,
        }
        self.history = [entry] + [item for item in self.history if item.get("op_id") != entry["op_id"]]
        self.history = self.history[:HISTORY_LIMIT]
        self.active = None
        self._persist()

    def _refresh_delegate(self) -> None:
        """delegate 任务跑完后，把结果落进历史（不进线程也能完成收尾）。"""
        active = self.active
        if not active or not active.get("delegate"):
            return
        now = time.time()
        if now - self._last_probe < 4:
            return
        self._last_probe = now
        try:
            settings = _load_settings()
            status = _manager_status(active["delegate"], settings)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"读取 {active['delegate']} 状态失败：{exc}")
            return
        if status.get("running"):
            done = status.get("done") or status.get("processed")
            total = status.get("total")
            message = status.get("message")
            if message:
                active["message"] = message
            if done is not None:
                active["done"] = done
            if total is not None:
                active["total"] = total
            return

        error = status.get("error")
        summary = status.get("summary")
        if isinstance(summary, dict):
            parts = [f"{k}={v}" for k, v in summary.items() if isinstance(v, (str, int, float)) and k != "news"]
            summary_text = "；".join(parts[:6])
        elif summary:
            summary_text = str(summary)
        else:
            summary_text = status.get("message") or ""
        self._finish("failed" if error else "ok", summary=summary_text, error=str(error) if error else None)

    @staticmethod
    def _busy_message(active: dict[str, Any]) -> str:
        elapsed = _seconds_since(active.get("started_at"))
        tail = ""
        if active.get("done") is not None and active.get("total"):
            tail = f"，已完成 {active['done']}/{active['total']}"
        return f"「{active.get('title')}」正在执行（已 {elapsed} 秒{tail}），等它跑完再点。"

    @staticmethod
    def _blocker_message(blocker: dict[str, Any]) -> str:
        elapsed = int(blocker.get("elapsed_seconds") or 0)
        return f"{blocker.get('label')}正在执行（已 {elapsed} 秒），等它跑完再点。"

    def _persist(self) -> None:
        _write_state({"active": self.active, "history": self.history[:HISTORY_LIMIT]})


_runner = OpsRunner()


# ---------------------------------------------------------------------------
# 模块级入口（API 用，避免直接摸私有单例）
# ---------------------------------------------------------------------------


def catalog() -> list[dict[str, Any]]:
    return _runner.catalog()


def status() -> dict[str, Any]:
    return _runner.status()


def start(op_id: str, settings: Any, *, confirmed: bool = False) -> tuple[bool, str]:
    return _runner.start(op_id, settings, confirmed=confirmed)


def stop() -> tuple[bool, str]:
    return _runner.stop()
