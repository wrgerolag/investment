"""Web 界面里一键触发的**计划生成**（`afc plan` + `afc pick plan` 的按钮版）。

为什么需要它
===========
用户想在页面上点一下就把「条件单（trade_plan）」和「可执行方案（action_plan）」
都重新生成，而不是开终端敲命令。计划生成涉及选股粗筛 + NAV 精算（联网、分钟级），
所以和行情同步一样走**后台线程 + 状态轮询**，请求立刻返回。

只跑一个
======
同一时刻只允许一个计划生成任务，避免两次点击并发抢数据源。

019 审查修复
============
* 选股线与选基线各自生成：三处旧生成器都不传 ``asset_types``，全市场
  精算把股票全部剔除，选股页「可执行股票方案」长期为空，而空态引导点的
  「生成计划」又调回同一个生成器。现在按 ``stock`` / ``fund,etf`` 分两线，
  并让按钮能指定只重算当前 mode。
* 后台任务加心跳与超时判定，卡在联网补净值时不让 ``running`` 永久为真。
* ``summary.by_kind`` 让前端能区分「该类型没分到方案」与「窗口内没方案」。

2026-11-16：旧行情上**拒绝生成**
================================
条件单的触发价 / 止损价全部由最新价推导。数据落后 20 个交易日时生成出来的
参数，页面只显示「计划日 = 今天」，用户分不出这批数字是旧价格算的——
这比"没有计划"更危险。现在入口处先跑新鲜度闸门，stale/unknown
直接停手，把原因写进状态让页面显示，等用户补完数据再点。

2026-11-17（P0-G）：闸门分层，与横幅口径对齐
==========================================
上面那道闸最初用的是 `check_freshness`（**排名层**：全市场 universe 快照）。
P0-E 把硬闸改锚到 `check_execution_freshness`（持仓 / 在途条件单 / 模拟仓 /
候选的最新日线）后，调度器与 CLI 都改了，唯独这个页面入口没改：横幅写着
「交易计划另有执行层硬闸，不随本告警冻结」，用户点按钮却仍被排名层拦下，
`trade_plan.plan_date` 因此长期停在旧快照日。现在硬闸只看执行层，
排名层落后转为 `summary.ranking_note` 披露 + 前端琥珀色提示。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from loguru import logger

from app.config import AppSettings
from app.plan_lock import PLAN_GENERATION_LOCK

#: 超过这个秒数没有心跳就判定卡死（NAV 逐只联网，正常几分钟内会完成）
MAX_RUN_SECONDS = 900.0

#: mode -> 传给筛选器的资产类型
#:
#: 2026-11-23 ETF-only：场外基金撤出主链路，"fund" 这条业务线现在只筛 ETF。
#: mode 键名保持不变，因为前端路径 /pick/funds（已改名「选 ETF」）仍传 mode="fund"。
MODE_ASSET_TYPES: dict[str, list[str]] = {
    "stock": ["stock"],
    "fund": ["etf"],
}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class PlanGenStatus:
    """一键计划生成的可展示状态（内存态，服务重启后回到空闲）。"""

    running: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    last_progress_at: str | None = None
    message: str = ""
    error: str | None = None
    action_message: str = ""
    action_ok: bool = False
    timed_out: bool = False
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
            "timed_out": self.timed_out,
            "summary": self.summary,
        }


def generate_trade_plan(settings: AppSettings) -> int:
    """生成并落库条件单（trade_plan）。返回落库条数。"""
    from app.analysis.trade_plan import build_trade_plan, save_trade_plan
    from app.data.freshness import check_execution_freshness, check_freshness

    try:
        freshness = check_freshness(settings).to_dict()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"排名层新鲜度检查失败：{exc}")
        freshness = {"level": "unknown", "message": f"检查失败：{exc}"}
    # P0-E：硬闸锚定执行层（持仓/在途条件单/模拟仓），排名层落后只披露不冻结。
    try:
        execution = check_execution_freshness(settings).to_dict()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"执行层新鲜度检查失败，按 unknown 处理：{exc}")
        execution = {"level": "unknown", "message": f"检查失败：{exc}"}

    report = build_trade_plan(
        settings, stock_picks=5, fund_picks=0, freshness=freshness, execution_freshness=execution
    )
    return save_trade_plan(settings, report)


def generate_action_plans_by_kind(
    settings: AppSettings,
    *,
    modes: list[str] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """按业务线分别生成可执行方案，返回 ``{mode: 落库条数}``。

    每条线独立跑一次 ``InstrumentScreener(asset_types=...)``。019 迁移已把
    ``action_plan`` 的唯一键扩成 ``(plan_date, action, code, asset_type)``，
    所以两线写同一张表不会因六位代码重码互相覆盖。
    """
    from app.analysis.action_plan import (
        ActionPlanBuilder,
        ActionSettings,
        save_action_plan,
    )
    from app.analysis.screener import InstrumentScreener, ScreenSettings

    wanted = [m for m in (modes or list(MODE_ASSET_TYPES)) if m in MODE_ASSET_TYPES]
    if not wanted:
        wanted = list(MODE_ASSET_TYPES)
    result: dict[str, int] = {}
    for mode in wanted:
        types = MODE_ASSET_TYPES[mode]
        if on_progress:
            on_progress(f"正在生成{'选股' if mode == 'stock' else 'ETF'}线方案（含 NAV 精算）……")
        screen = InstrumentScreener(settings, ScreenSettings()).run(
            with_nav=True, asset_types=types, use_cache=False
        )
        plan = ActionPlanBuilder(
            settings, ActionSettings(portfolio_size=200_000.0)
        ).run(candidates=screen.candidates, asset_types=types)
        result[mode] = save_action_plan(settings, plan, score_basis="screen_nav")
        logger.info(f"[Web 计划生成] {mode} 线落库 {result[mode]} 条")
    return result


def generate_action_plan(settings: AppSettings) -> int:
    """兼容旧调用方（调度器 / CLI）：生成全部业务线，返回总条数。"""
    return sum(generate_action_plans_by_kind(settings).values())


def _freshness_gate(settings: AppSettings) -> tuple[str, str, str]:
    """生成前的分层闸门：返回 (执行层 level, 执行层说明, 排名层披露)。

    硬闸只锚定**执行层**：条件单的触发价 / 止损价由持仓、在途条件单、
    模拟仓持仓与候选标的的最新价推导，这些标的旧了参数就不安全。
    排名层（全市场 universe 快照）落后只影响入选顺序，返回披露文本、不拦。

    **查不出来按 unknown**（fail-closed）：不能因为"没查到"就当成"数据是新的"。
    口径与调度器 `_plan_catch_up` / CLI `plan` 完全一致，不在这一层另立阈值。
    """
    from app.data.freshness import check_execution_freshness, check_freshness

    try:
        execution = check_execution_freshness(settings)
    except Exception as exc:  # noqa: BLE001 - 查不到=未知，按 stale 处理
        logger.warning(f"[Web 计划生成] 执行层新鲜度检查失败，按 unknown 处理：{exc}")
        return "unknown", f"执行层数据新鲜度检查失败：{type(exc).__name__}: {exc}", ""
    level = str(getattr(execution, "level", "unknown"))
    detail = str(getattr(execution, "message", "") or "") or f"执行层数据新鲜度 {level}"

    ranking_note = ""
    try:
        ranking = check_freshness(settings)
    except Exception as exc:  # noqa: BLE001 - 排名层查不到只影响披露，不影响硬闸
        logger.warning(f"[Web 计划生成] 排名层新鲜度检查失败：{exc}")
        ranking = None
    if ranking is not None and str(getattr(ranking, "level", "ok")) in ("stale", "warn", "unknown"):
        ranking_note = str(getattr(ranking, "message", "") or "")
    return level, detail, ranking_note


class PlanGenManager:
    """单例（模块级 `plan_jobs`）：同一时刻只允许一个计划生成任务。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._state = PlanGenStatus()
        self._progress_monotonic: float | None = None

    def _heartbeat(self, message: str) -> None:
        self._progress_monotonic = time.monotonic()
        self._state.last_progress_at = _now()
        self._state.message = message

    def start(self, settings: AppSettings, mode: str | None = None) -> tuple[bool, str]:
        """启动计划生成。``mode`` 为 stock/fund 时只重算该业务线。"""
        with self._lock:
            if self.is_running():
                reason = "计划生成正在进行中，等它跑完再点。"
                self._state.action_message = reason
                self._state.action_ok = False
                return False, reason
            label = {"stock": "选股线", "fund": "选基线"}.get(mode or "", "两条业务线")
            self._state = PlanGenStatus(
                running=True,
                started_at=_now(),
                last_progress_at=_now(),
                message=f"已启动，正在生成{label}计划……",
                action_message=f"计划生成已启动（{label}，含 NAV 精算，可能要几分钟），任务在后台继续。",
                action_ok=True,
            )
            self._progress_monotonic = time.monotonic()
            self._thread = threading.Thread(
                target=self._run,
                args=(settings, mode if mode in MODE_ASSET_TYPES else None),
                name="plan-gen-job",
                daemon=True,
            )
            self._thread.start()
            return True, self._state.action_message

    def is_running(self) -> bool:
        return (
            self._thread is not None
            and self._thread.is_alive()
            and not self._state.timed_out
        )

    def status(self) -> PlanGenStatus:
        # 019：没有看门狗时，NAV 联网卡住会让 running 永久为真、按钮永久禁用、
        # 前端 2s 轮询无限进行，只能重启服务。这里按「多久没心跳」判定卡死。
        if self.is_running() and self._progress_monotonic is not None:
            if time.monotonic() - self._progress_monotonic > MAX_RUN_SECONDS:
                self._state.timed_out = True
                self._state.running = False
                self._state.error = (
                    "计划生成超时未响应（可能卡在逐只联网补净值），已停止轮询；"
                    "请检查网络后重试，必要时重启服务"
                )
                self._state.message = "计划生成超时，详见错误信息。"
                return self._state
        self._state.running = self.is_running()
        return self._state

    def _run(self, settings: AppSettings, mode: str | None) -> None:
        started = time.monotonic()
        summary: dict[str, Any] = {}
        # 与内置调度器的每日计划互斥：手动触发时若自动任务正在跑，这里会等它。
        with PLAN_GENERATION_LOCK:
            try:
                # 「全集且最新」是前置条件：全量池未就绪时直接停手，
                # 绝不拿旧快照 / 自选小子集生成计划。Web 入口只启动后台补齐并立即返回。
                from app.data.universe_gate import UniverseNotReady, ensure_universe_ready

                try:
                    universe = ensure_universe_ready(
                        settings, asset_types=None, wait=False, trigger="auto"
                    )
                except UniverseNotReady as exc:
                    self._state.error = str(exc)
                    self._state.action_message = str(exc)
                    self._state.action_ok = False
                    refresh_started = bool(getattr(exc, "refresh_started", False))
                    self._state.summary = {
                        "blocked_by": "universe_not_ready",
                        "gate": "universe",
                        "universe": exc.details(),
                        "next_action": (
                            "等自动补齐完成；仍有缺口时到选股 / 选基页手动补齐"
                        ),
                    }
                    self._state.message = (
                        "已停止生成（全量池未就绪，不用旧池出计划）。"
                        + (" 已自动启动补齐，进度见选股 / 选基页。" if refresh_started else "")
                    )
                    logger.warning(f"[Web 计划生成] 已拒绝（全量池未就绪）：{exc}")
                    return

                # 与「开机追平」同一条安全边界：执行层旧行情上不生成条件单。
                #
                # 为什么手动点也要拦：条件单的触发价 / 止损价全由最新价推导，
                # 用 20 个交易日前的价格算出来的参数**看起来和今天算的一模一样**
                # （页面只显示计划日），用户根本分不出这批数字是旧的。
                # 与其产出一批贴今天日期的旧价格参数，不如明确说"先生数据"。
                #
                # P0-G：拦的判据是**执行层**，不是排名层。排名层落后只披露。
                level, detail, ranking_note = _freshness_gate(settings)
                if level != "ok":
                    # toast 只给一句能照做的短句；完整口径（哪一源落后几天）
                    # 放 summary.detail，页面另有横幅与计划卡说明，不靠 toast 讲完。
                    short = (
                        "执行层数据不新鲜，已停止生成：条件单必须建立在最新行情上。"
                        f"{detail} "
                        "请先在数据横幅点「同步行情」或运行 `python -m app.cli sync`"
                        "（只同步执行层的持仓 / 在途条件单 / 候选标的），完成后直接重试，无需改配置。"
                    )
                    self._state.error = short
                    self._state.action_message = short
                    self._state.action_ok = False
                    self._state.summary = {
                        "blocked_by": "stale_data",
                        "gate": "execution",
                        "level": level,
                        "detail": detail,
                        "ranking_note": ranking_note,
                        "next_action": "同步执行层后重试（无需改配置）",
                    }
                    self._state.message = "已停止生成（执行层行情过旧，不产出旧价格参数）。"
                    logger.warning(f"[Web 计划生成] 已拒绝（执行层新鲜度 {level}）：{detail}")
                    return

                if ranking_note:
                    logger.info(f"[Web 计划生成] 排名层落后，不冻结生成，随计划披露：{ranking_note}")
                    self._heartbeat("执行层行情已就绪；排名层快照落后，将带着披露生成……")

                self._heartbeat("正在生成条件单（trade_plan）……")
                saved_trade = generate_trade_plan(settings)
                summary["trade_plan"] = saved_trade
                self._heartbeat("条件单完成，正在生成可执行方案……")

                by_kind = generate_action_plans_by_kind(
                    settings,
                    modes=[mode] if mode else None,
                    on_progress=self._heartbeat,
                )
                saved_action = sum(by_kind.values())
                summary["action_plan"] = saved_action
                summary["by_kind"] = by_kind
                summary["mode"] = mode or "all"

                seconds = round(time.monotonic() - started, 1)
                summary["seconds"] = seconds
                summary["gate"] = "execution"
                summary["universe_checked_at"] = universe.checked_at
                summary["ranking_stale"] = bool(ranking_note)
                summary["ranking_note"] = ranking_note
                self._state.summary = summary
                self._state.message = (
                    f"生成完成：条件单 {saved_trade} 条、可执行方案 {saved_action} 条"
                    + (
                        "（" + "、".join(f"{k} {v} 条" for k, v in by_kind.items()) + "）"
                    )
                    + f"（共 {seconds:.0f} 秒）。重新读取页面即可看到最新计划。"
                    + (
                        " 排名层快照落后：入选顺序基于旧快照，条件单参数用的是执行层最新行情。"
                        if ranking_note
                        else ""
                    )
                )
                logger.info(f"[Web 计划生成] {self._state.message}")
                # 状态里的 action_* 描述的是「这次点击的结果」，跑完就要覆盖启动语，
                # 否则任务成功后接口仍在说「已启动」。
                self._state.action_ok = True
                self._state.action_message = self._state.message
            except Exception as exc:  # noqa: BLE001 - 失败要落到状态里让页面看见
                logger.warning(f"[Web 计划生成] 失败：{type(exc).__name__}: {exc}")
                self._state.error = f"{type(exc).__name__}: {exc}"
                self._state.summary = summary
                self._state.message = "计划生成失败，详见错误信息。"
                self._state.action_ok = False
                self._state.action_message = self._state.message
            finally:
                self._state.running = False
                self._state.finished_at = _now()
                self._progress_monotonic = time.monotonic()


#: 进程级单例
plan_jobs = PlanGenManager()

__all__ = ["PlanGenManager", "PlanGenStatus", "plan_jobs"]
