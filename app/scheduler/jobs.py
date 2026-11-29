"""定时任务（APScheduler，时区 Asia/Shanghai）。

任务表
------
=================  ==========  ================================================
时间                任务         说明
=================  ==========  ================================================
启动时立即           启动补全     行情补缺 + 消息面补抓 + 模拟仓推进
启动时立即           开机追平     温度/信号/日报 + 条件单/可执行方案（按水位判定）
每交易日 15:30       增量更新     日线 / 指数 / ETF / 基金净值
每交易日 16:00       评分与信号   市场温度 + 双均线信号
每交易日 16:05       消息面       抓取当日新闻入库（幂等，供当日日报使用）
每交易日 16:15       模拟仓       多策略模拟仓增量补跑到最新交易日
每交易日 18:10       每日报告     汇总日报并入库（18 点后，排在谷时事件抽取之后）
=================  ==========  ================================================

健壮性要求（对应需求第八节「任务失败要重试并记录日志，不能因为单个标的失败中断整体任务」）
------------------------------------------------------------------------------------
1. 每个任务都被 `_guarded` 包裹：异常一律捕获并写日志，绝不让调度器线程死掉。
2. 每个任务失败后立即重试（`max_retries` 次，指数退避），仍失败则记 ERROR 等下一个周期。
3. 非交易日直接跳过（用交易日历判断，避免节假日空跑和误报）。
4. 单标的失败由 `DataSynchronizer` 内部隔离，不会中断整个任务。
5. 消息面与模拟仓任务都是**幂等**的：重复运行只写日志、不重复写库。
   模拟仓缺哪几天由「数据库水位 + 交易日历」算出，所以「同一天反复开机」
   或「跳过几天没开」都不会产生副作用，也不会有重复交易。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from loguru import logger

from app.config import AppSettings
from app.data.calendar import get_calendar
from app.db import get_engine
from app.plan_lock import PLAN_GENERATION_LOCK

#: 任务重试次数与间隔
MAX_RETRIES = 3
RETRY_BASE_DELAY = 30.0

#: 任务时间的**默认值**，仅作兜底与文档用途。
#:
#: 真正生效的时间来自 `settings.schedule.at(...)`（可在 config.yaml 的
#: `schedule:` 段覆盖）。这里保留常量有两个原因：
#:   1. 老代码/测试可能 import 它们；
#:   2. 让人一眼看到默认排期，而不用去翻 config.py。
#:
#: 顺序约束（**不是偏好，是依赖**）：
#:   行情同步 -> 市场评分 -> 模拟仓推进 -> 日报
#: 模拟仓必须晚于评分，否则它用的是昨天的市场状态，而且**不会报错**，
#: 只是结果悄悄变错。`ScheduleSettings._check_order` 会在配置层直接拦住。
NEWS_AT: tuple[int, int] = (16, 5)
SIM_AT: tuple[int, int] = (16, 15)


def _now() -> datetime:
    return datetime.now()


def _hhmm(at: tuple[int, int]) -> str:
    """(hour, minute) -> "HH:MM"（任务名与 describe_schedule 共用同一处定义）。"""
    return f"{at[0]:02d}:{at[1]:02d}"


def is_trading_day(settings: AppSettings, day: date | None = None) -> bool:
    """今天是否交易日（日历不可用时保守地按工作日处理）。"""
    day = day or date.today()
    try:
        calendar = get_calendar(get_engine(settings))
        return calendar.is_trading_day(day)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"交易日历不可用（{exc}），退化为「周一至周五」判断")
        return day.weekday() < 5


def _guarded(name: str, func: Callable[[], Any], *, retries: int = MAX_RETRIES) -> Any:
    """执行任务并重试；绝不向外抛异常（否则 APScheduler 会记录但任务可能被移除）。"""
    last_error: BaseException | None = None
    for attempt in range(retries):
        started = time.time()
        try:
            result = func()
            logger.info(f"[定时任务] {name} 完成，耗时 {time.time() - started:.1f}s")
            return result
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            delay = RETRY_BASE_DELAY * (2**attempt)
            logger.exception(f"[定时任务] {name} 第 {attempt + 1}/{retries} 次失败：{exc}")
            if attempt < retries - 1:
                time.sleep(delay)
    logger.error(f"[定时任务] {name} 重试 {retries} 次均失败，等待下一个调度周期：{last_error}")
    return None


# ---------------------------------------------------------------------------
# 任务实现
# ---------------------------------------------------------------------------


def _ensure_today_news(settings: AppSettings) -> dict[str, Any]:
    """开机时如果当天还没有任何新闻入库，立刻补抓一次。

    为什么必须补这一刀：16:05 的定时任务只在**服务正开着**的时候才会跑。
    实测 2026-10-21 全天 0 条新闻——那天服务是晚上才启动的，16:05 已经过了。
    财联社/东财这类实时源只返回"最新 N 条"，**过时就拿不回来**，
    错过一次就是一整天的空洞，而且不报错。开机即补（幂等，重复跑不写重复行）
    把这个静默失效的窗口关掉。
    """
    from sqlalchemy import text

    from app.data.news import fetch_and_save
    from app.db import fetch_scalar

    day = date.today()
    if not settings.news.enabled:
        return {"状态": "已跳过", "原因": "news.enabled=false"}

    have = int(
        fetch_scalar(
            text("SELECT COUNT(*) FROM news_items WHERE news_date = :day"),
            {"day": day},
            engine=get_engine(settings),
        )
        or 0
    )
    if have:
        return {"状态": "当日已在库", "条数": have}

    report = fetch_and_save(settings)
    if report.top:
        logger.info(
            f"[启动补抓] 消息面：抓到 {report.fetched} 条，保留 {len(report.top)} 条，"
            f"新增 {report.written} 条（重复抓取幂等，已在库的不算新增）"
        )
        return {
            "状态": "已补抓",
            "抓到": report.fetched,
            "入库": len(report.top),
            "新增": report.written,
            "成功源": len(report.sources_ok),
            "失败源": report.sources_failed,
        }
    logger.warning(f"[启动补抓] 消息面：一条都没抓到（源全失败或返回空）：{report.sources_failed}")
    return {"状态": "无数据", "原因": "所有新闻源失败或返回空", "失败源": report.sources_failed}


def job_startup_backfill(settings: AppSettings) -> dict[str, Any] | None:
    """启动补全：把上次运行到现在的缺失交易日补齐（核心功能）。

    除了行情，这里还会**顺带把模拟仓推进到最新**。
    理由：用户说过"程序不一定时刻运行"，如果只在 16:15 的定时任务里推进，
    那么程序在 17:00 才打开时，模拟仓就永远停在昨天——必须开机即追平。
    这一步是幂等的（`run_incremental` 按水位算缺口），重复启动没有副作用。

    消息面同理且更严格：新闻源没有历史，**开机不补就永久缺失**，
    所以排在行情之后、模拟仓之前。

    2026-11-16：**分析链路与计划也要追平**。原因见 `_analysis_catch_up` /
    `_plan_catch_up` 的文档——定时任务只在「那一刻程序正在运行」时才触发
    （`misfire_grace_time` 只有 1 小时），桌面程序常在 19 点后才开机，
    于是温度停在 10-16、计划停在 10-16、日报表 0 行，而页面照常渲染。
    """

    def run() -> dict[str, Any]:
        from app.data.sync import sync_watchlist

        report = sync_watchlist(settings, register=True)
        summary = report.summary()
        logger.info(f"启动补全结果：{summary}")
        if report.total == 0:
            logger.warning("自选池为空：请用 `afc add-stock` / `afc add-fund` 添加标的，或编辑 config.yaml")

        try:
            summary["消息面"] = _ensure_today_news(settings)
        except Exception as exc:  # noqa: BLE001 - 新闻抓不到不该拖垮启动补全
            logger.exception(f"启动补抓消息面失败（不影响行情补全）：{exc}")
            summary["消息面"] = {"状态": "失败", "错误": f"{type(exc).__name__}: {exc}"}

        # 开机即追平模拟仓。失败不能影响行情补全的结果，所以独立 try/except。
        try:
            summary["模拟仓"] = _advance_simulation(settings)
        except Exception as exc:  # noqa: BLE001 - 模拟仓失败不该让启动补全失败
            logger.exception(f"启动时的模拟仓推进失败（不影响行情补全）：{exc}")
            summary["模拟仓"] = {"状态": "失败", "错误": f"{type(exc).__name__}: {exc}"}

        # 纸面台账：用户无法常驻，开机必须补记到最新。
        # 模拟仓刚推进过，这里 replay_sim=False 避免重复跑；若模拟仓失败，
        # 仍尝试补记已有决策（快照只读 sim_decision / sim_equity）。
        try:
            from app.analysis import paper_tracking

            paper = paper_tracking.catch_up(settings, replay_sim=False)
            summary["纸面跟踪"] = {
                "落后": paper["lag_before"],
                "补记交易日": paper["filled_days"],
                "缺口": paper["gaps"],
            }
        except Exception as exc:  # noqa: BLE001 - 纸面跟踪失败不该拖垮启动
            logger.exception(f"启动时的纸面跟踪补齐失败（不影响其它步骤）：{exc}")
            summary["纸面跟踪"] = {"状态": "失败", "错误": f"{type(exc).__name__}: {exc}"}

        # 分析结论（温度/信号/日报）与计划（条件单/可执行方案）同样按水位补齐。
        # 两步都单独兜异常：分析失败不该让已经补好的行情/模拟仓白跑，
        # 计划失败更不该影响分析结论。
        try:
            summary["分析补全"] = _analysis_catch_up(settings)
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"启动时的分析补全失败（不影响行情与模拟仓）：{exc}")
            summary["分析补全"] = {"状态": "失败", "错误": f"{type(exc).__name__}: {exc}"}
        try:
            summary["计划补全"] = _plan_catch_up(settings)
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"启动时的计划补全失败（不影响其它步骤）：{exc}")
            summary["计划补全"] = {"状态": "失败", "错误": f"{type(exc).__name__}: {exc}"}

        # 收尾产物：纸面台账**对账** + 前向赛马榜 + 公开战法基准盘（B1）。
        # 为什么挂在这里：这三样都是"每天/每周该有一次"的结论，而它们原定的时点
        # 用户很可能没开机；对账且只有对账之后，前向命中率才是真的。
        # 成本很低（对账读本地 jsonl，基准盘一周才重算一次），失败只记录，
        # 绝不阻断服务启动——登录自启的链路不能因为一个统计文件卡住。
        try:
            from app.automation import extras

            summary["收尾产物"] = extras(settings)
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"启动时的收尾产物失败（不影响其它步骤）：{exc}")
            summary["收尾产物"] = {"状态": "失败", "错误": f"{type(exc).__name__}: {exc}"}
        logger.info(f"启动补全全部完成：{summary}")
        return summary

    return _guarded("启动补全", run, retries=2)


def _latest_bar_day(settings: AppSettings) -> date | None:
    """库里最新的日线日期（不晚于今天）。

    **这是「分析链路该不该重算」的唯一依据**，不能用 `date.today()`：
    周末/盘前开机时今天根本没有行情，按今天重算只会把上一交易日的
    指标复制成一条"今天"的记录——那是伪造日期，比不更新更糟。

    与 `compute_market_score(trade_date=None)` 复用同一个内部函数，
    保证「补到哪一天」和「afc score 自己会算哪一天」永远一致。
    """
    from app.analysis.market_score import _latest_trade_date

    try:
        return _latest_trade_date(settings, date.today())
    except Exception as exc:  # noqa: BLE001 - 读不到水位就当作"不补"，不猜日期
        logger.warning(f"读取最新日线日期失败，本次跳过开机追平：{exc}")
        return None


def _analysis_catch_up(settings: AppSettings) -> dict[str, Any]:
    """把温度 / 信号 / 日报补到最新行情日（幂等）。

    为什么必须有这一步
    ------------------
    `job_score_and_signals`（16:00）与 `job_daily_report`（18:10）是 cron 任务，
    APScheduler 的 `misfire_grace_time` 只有 3600 秒：程序 19 点才开机时，
    这两个任务**当天直接不执行**，而且不会报错。实测 2026-11-16 打开程序时：

        market_score 最新 2026-10-16（落后 21 个交易日）
        daily_reports 0 行（日报页永远空）
        页面照常渲染，只有数据横幅在说"行情旧"

    与模拟仓「开机即追平」是同一个设计原则：桌面程序不保证常驻，
    凡是一天只该有一次的结论，都必须能在开机时按水位补出来。

    口径
    ----
    * 触发条件：最新日线日 > 最新评分日。用**行情水位**而不是自然日。
    * 只走计算、不再同步（行情刚由启动补全做完），`with_sync=False`。
    * 幂等：`market_score` / `signals` / `daily_reports` 都按 trade_date 覆盖写。
    """
    from sqlalchemy import text

    from app.db import fetch_scalar

    day = _latest_bar_day(settings)
    if day is None:
        return {"状态": "已跳过", "原因": "本地没有行情数据，无法判断该补哪一天"}

    latest_scored = fetch_scalar(
        text("SELECT max(trade_date) FROM market_score"), engine=get_engine(settings)
    )
    if latest_scored is not None and hasattr(latest_scored, "date"):
        latest_scored = latest_scored.date()
    # 评分已经有了也要看日报：上次可能在「评分成功、日报失败」的半途中断
    # （LLM 叙述、模板渲染都可能单独失败），只看评分会永久跳过那一天。
    has_report = fetch_scalar(
        text("SELECT 1 FROM daily_reports WHERE trade_date = :day LIMIT 1"),
        {"day": day},
        engine=get_engine(settings),
    )
    if latest_scored is not None and latest_scored >= day and has_report:
        return {"状态": "已是最新", "行情日": str(day), "评分日": str(latest_scored)}

    logger.info(
        f"分析结论未齐：行情日 {day}、评分日 {latest_scored}、日报"
        f"{'已存在' if has_report else '缺失'}，开始补算温度/信号/日报"
    )
    from app.analysis import run_daily_pipeline

    result = run_daily_pipeline(settings, with_sync=False, trade_date=day)
    report = result.get("report")
    return {
        "状态": "已补算",
        "行情日": str(day),
        "评分日": str(result["score"].trade_date) if result.get("score") else None,
        "信号数": len(result.get("signals") or []),
        "日报日": str(result.get("report_date")) if result.get("report_date") else None,
        "日报长度": len(getattr(report, "content_md", "") or ""),
        "错误": result.get("errors") or [],
    }


def _plan_catch_up(settings: AppSettings) -> dict[str, Any]:
    """按 due 补生成条件单与可执行方案（晚开机时 16:20 的任务会被整个跳过）。

    安全边界（不能为了"有东西可看"就伪造交易参数）
    ----------------------------------------------
    * **执行层**（持仓 / 在途条件单 / 模拟仓持仓）新鲜度 stale / unknown 时
      **不生成**：条件单里的触发价 / 止损价全部来自这批标的的最新行情，
      用旧价格算出来的参数比"没有计划"更危险。
      页面会显示「计划未自动更新：执行层行情落后 N 个交易日」，把原因说清楚。
    * **排名层**（全市场 universe 快照）落后**不冻结**（P0-E）：全市场同步实测
      约 2 小时，塞不进每日流水线；用它当硬闸会让计划整月不生成、模拟仓拿不到
      新推荐。落后改为在计划 risks 与页面显式披露「排名基于 X 日快照」。
    * 频率与 16:20 的任务完全一致（股票每日、方案每周），
      用的是同一个 `should_update` / `_action_plan_due`，不另立口径。
    * 与手动「立即生成」共用 `PLAN_GENERATION_LOCK`，抢不到锁就跳过，
      不排队、不阻塞启动线程。
    """
    day = _latest_bar_day(settings)
    if day is None:
        return {"状态": "已跳过", "原因": "本地没有行情数据"}

    from app.analysis.trade_plan import should_update

    stock_due, stock_why = should_update(settings, "stock", as_of=day)
    action_due = _action_plan_due(settings, as_of=day)
    if not (stock_due or action_due):
        return {
            "状态": "已是最新",
            "行情日": str(day),
            "条件单": stock_why,
            "可执行方案": "未满一周",
        }

    from app.data.freshness import check_execution_freshness, check_freshness

    # P0-E 分层闸门：硬闸只看**执行层**（持仓/在途条件单/模拟仓持仓），
    # 排名层（全市场 universe 快照）落后改为显式披露，不再冻死整条价值链。
    try:
        execution = check_execution_freshness(settings)
    except Exception as exc:  # noqa: BLE001 - 查不出来按 unknown（fail-closed）
        logger.warning(f"执行层新鲜度检查失败，按 unknown 处理：{exc}")
        execution = None
    try:
        freshness = check_freshness(settings)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"排名层新鲜度检查失败：{exc}")
        freshness = None
    level = getattr(execution, "level", "unknown")
    if execution is None or level != "ok":
        reason = (
            getattr(execution, "message", "") if execution is not None else "执行层新鲜度检查失败"
        )
        logger.warning(
            f"计划未自动更新：执行层数据未达标（{level}：{reason}）。"
            "条件单参数必须建立在最新行情上；请先同步执行层（持仓/在途/候选）后重试。"
        )
        return {
            "状态": "已跳过",
            "原因": f"执行层数据未达标（{level}）",
            "说明": reason,
            "下一步": "同步执行层（持仓/在途/候选）后重试，无需改配置",
        }
    if freshness is not None and getattr(freshness, "level", "ok") in ("stale", "warn", "unknown"):
        logger.info(
            f"排名层数据落后（{getattr(freshness, 'level', '')}）：不冻结计划，"
            "但入选顺序基于旧快照，计划与页面会显式披露。"
        )

    # 「全集且最新」是前置条件：全量池未就绪时不生成计划，也不缩小到自选池。
    from app.data.universe_gate import UniverseNotReady, ensure_universe_ready

    try:
        ensure_universe_ready(settings, wait=False, trigger="auto")
    except UniverseNotReady as exc:
        logger.warning(f"计划未自动更新：全量池未就绪。{exc}")
        return {
            "状态": "已跳过",
            "原因": "全量池未就绪",
            "说明": str(exc),
            "缺口": exc.details().get("gaps", []),
            "下一步": "等自动补齐完成；仍有缺口时到选股 / 选基页手动补齐",
        }

    if not PLAN_GENERATION_LOCK.acquire(timeout=1):
        return {"状态": "已跳过", "原因": "计划生成锁被占用（可能正在手动生成）"}

    summary: dict[str, Any] = {"状态": "已生成", "行情日": str(day)}
    try:
        if stock_due:
            from app.analysis.trade_plan import build_trade_plan, save_trade_plan

            report = build_trade_plan(
                settings,
                as_of=day,
                stock_picks=5 if stock_due else 0,
                fund_picks=0,
                freshness=freshness.to_dict() if freshness is not None else None,
                execution_freshness=execution.to_dict(),
            )
            summary["条件单"] = save_trade_plan(settings, report)
            summary["条件单依据"] = stock_why

        if action_due:
            # 019：必须按业务线分别生成，否则股票方案会被基金式回撤阈值全灭。
            from app.web.plan_job import generate_action_plans_by_kind

            summary["可执行方案"] = generate_action_plans_by_kind(settings)

        logger.info(f"计划补全完成：{summary}")
        return summary
    finally:
        PLAN_GENERATION_LOCK.release()


def job_update_market_data(settings: AppSettings) -> dict[str, Any] | None:
    """15:30 增量更新行情与净值。"""

    def run() -> dict[str, Any]:
        if not is_trading_day(settings):
            logger.info("今天不是交易日，跳过行情更新")
            return {"skipped": "非交易日"}
        from app.data.sync import sync_watchlist

        report = sync_watchlist(settings)

        # 行情刚变，看板的进程内缓存必须清掉。
        # 不清的话，若同一交易日内重跑同步（或补数），页面还会显示旧结果。
        # 注意是**先同步再清**：反过来的话同步期间的缓存又会把旧值装回去。
        from app.utils.cache import clear

        cleared = clear("行情同步完成")
        if cleared:
            logger.debug(f"已清除 {cleared} 条看板缓存")

        summary = report.summary()
        summary["清除缓存"] = cleared

        # 方案 A：前复权在读取层用阶梯因子现算，所以除权除息事件必须跟上。
        # 每天一次全市场调用（baostock query_daily_adjust_factor）；失败只告警，
        # 不能拖垮行情更新——因子缺口会让新除息日的价格偏高一点，但行情本身可用。
        try:
            from app.data.factor import maintain_daily_factors
            from app.db import get_engine

            summary["复权因子"] = maintain_daily_factors(get_engine(settings))
        except Exception as exc:  # noqa: BLE001 - 因子维护失败不影响行情
            logger.warning(f"复权因子日更失败（不影响行情）：{type(exc).__name__}: {exc}")

        # 全市场当日行情：sync 只覆盖 watchlist（19 只），全市场靠收盘后一次快照
        # （5,500+ 只、约 25 秒）+ ETF/指数按缺失名单补齐。因子上面已经补过，
        # 这里显式关掉避免同一进程内跑两遍。
        try:
            from app.data.daily_fill import fill_day

            summary["全市场补数"] = fill_day(settings, factors=False)
        except Exception as exc:  # noqa: BLE001 - 补数失败不影响行情主链路
            logger.warning(f"全市场补数失败（不影响行情）：{type(exc).__name__}: {exc}")
            summary["全市场补数"] = f"失败：{type(exc).__name__}: {exc}"

        # 周一额外做一次数据体检（覆盖率/缺口/价格异常/台账），报告落 data/reports。
        # 体检要扫全量日线（约 20-30s），所以按周而不是每天；失败只告警。
        if datetime.now().weekday() == 0:
            try:
                from app.data.health import collect, write_report

                report = collect(settings)
                md_path, _ = write_report(report)
                summary["数据体检"] = {
                    "verdict": report["verdict"],
                    "issues": report["issues"],
                    "report": str(md_path),
                }
            except Exception as exc:  # noqa: BLE001 - 体检失败不影响补数
                logger.warning(f"数据体检失败：{type(exc).__name__}: {exc}")
                summary["数据体检"] = f"失败：{type(exc).__name__}: {exc}"
        return summary

    return _guarded("增量更新行情", run)


def job_score_and_signals(settings: AppSettings) -> dict[str, Any] | None:
    """16:00 计算市场温度并生成信号。"""

    def run() -> dict[str, Any]:
        if not is_trading_day(settings):
            logger.info("今天不是交易日，跳过评分")
            return {"skipped": "非交易日"}
        from app.analysis import compute_market_score, generate_signals

        market = compute_market_score(settings, persist=True)
        signal_list = generate_signals(settings, persist=True)
        return {
            "total_score": float(market.total_score) if market else None,
            "position_advice": market.position_advice if market else None,
            "signals": len(signal_list),
        }

    return _guarded("市场评分与信号", run)


def _action_plan_due(settings: AppSettings, *, as_of: date | None = None) -> bool:
    """可执行方案（action_plan）是否到了按周刷新的时间。

    它与 trade_plan 分开控频：NAV 精算较重，且建仓/定投/止盈是**类别预算级**
    的方案，按周刷新足够（和基金同频）。返回 True 表示需要重算。
    """
    from sqlalchemy import text

    from app.db import get_engine, read_df

    day = as_of or date.today()
    engine = get_engine(settings)
    frame = read_df(text("SELECT max(plan_date) AS d FROM action_plan"), engine=engine)
    if frame.empty or frame.iloc[0]["d"] is None:
        return True
    latest = frame.iloc[0]["d"]
    if hasattr(latest, "date"):
        latest = latest.date()
    return (day - latest).days >= 7


def job_trade_plan(settings: AppSettings) -> dict[str, Any] | None:
    """16:20 生成可执行交易计划（持仓调仓 + 每日股票推荐）。

    频率控制在这里做，而不是排两个任务：**股票推荐每天更新**——A 股短线
    信号衰减快，隔日就可能失效；持仓调仓建议也**每次重算**（温度变了就该
    调仓）。2026-11-23 ETF-only 后不再生成场外基金推荐，因此没有「每周」
    那一档了。
    """

    def run() -> dict[str, Any]:
        if not is_trading_day(settings):
            logger.info("今天不是交易日，跳过交易计划")
            return {"skipped": "非交易日"}
        from app.analysis.trade_plan import (
            build_trade_plan,
            save_trade_plan,
            should_update,
        )

        stock_due, stock_why = should_update(settings, "stock")
        if not stock_due:
            logger.info(f"交易计划无需更新：{stock_why}")
            return {"skipped": stock_why}

        # 「全集且最新」是前置条件：未就绪时不生成，也不退回自选小子集。
        from app.data.universe_gate import UniverseNotReady, ensure_universe_ready

        try:
            ensure_universe_ready(settings, wait=False, trigger="auto")
        except UniverseNotReady as exc:
            logger.warning(f"[交易计划] 已跳过：全量池未就绪。{exc}")
            return {
                "skipped": "全量池未就绪",
                "说明": str(exc),
                "缺口": exc.details().get("gaps", []),
                "next_action": "等自动补齐完成；仍有缺口时到选股 / 选基页手动补齐",
            }

        # 与「页面一键生成计划」互斥：若手动重算正在进行，本次自动任务让出锁、
        # 跳过（不阻塞调度器线程，下个交易日再补）。
        if not PLAN_GENERATION_LOCK.acquire(timeout=2):
            logger.info("[交易计划] 计划生成锁被占用（可能页面正在手动重算），本次自动任务跳过")
            return {"skipped": "计划生成锁被占用（可能页面正在手动重算）"}

        # F09 / P0-E：生产路径必须把新鲜度传给计划层；查不出来按 unknown（fail-closed）。
        # 硬闸锚定**执行层**，排名层（全市场快照）落后只披露不冻结。
        try:
            freshness: dict[str, Any]
            execution: dict[str, Any]
            try:
                from app.data.freshness import check_execution_freshness, check_freshness

                freshness = check_freshness(settings).to_dict()
                execution = check_execution_freshness(settings).to_dict()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"数据新鲜度检查失败，按 unknown 处理：{exc}")
                freshness = {"level": "unknown", "message": f"检查失败：{exc}"}
                execution = freshness

            report = build_trade_plan(
                settings,
                stock_picks=5 if stock_due else 0,
                fund_picks=0,
                freshness=freshness,
                execution_freshness=execution,
            )
            saved = save_trade_plan(settings, report)

            # 可执行方案（建仓/定投/止盈/减仓）：NAV 精算较重，按周刷新即可。
            # 与 trade_plan 分开控频——它不依赖单只标的最新价，按类别预算给方案，
            # 日内频率无意义，且频繁重算会拖长每天的任务。
            action_saved = 0
            try:
                if _action_plan_due(settings):
                    # 019：调度器也要按业务线分别生成，否则股票方案恒空。
                    from app.web.plan_job import generate_action_plans_by_kind

                    by_kind = generate_action_plans_by_kind(settings)
                    action_saved = sum(by_kind.values())
                    logger.info(
                        f"[交易计划] 可执行方案重算 {action_saved} 条（按周）{by_kind}"
                    )
                else:
                    logger.info("[交易计划] 可执行方案未到刷新周期（按周），跳过")
            except Exception as exc:  # noqa: BLE001 - 可执行方案失败不影响条件单
                logger.warning(f"[交易计划] 可执行方案生成失败（不影响条件单）：{exc}")

            # 顺手把**历史推荐**按最新行情回放一遍（回答"到底能不能执行"）。
            # 放在同一个任务里而不是单独排一个：它依赖刚同步的行情，
            # 且数据量小（几十条），失败也不该影响当天新计划的生成。
            tracked: dict[str, int] = {}
            try:
                from app.analysis.plan_tracking import track_plans

                outcome = track_plans(settings, days=90, write=True)
                tracked = outcome.by_outcome()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[交易计划] 兑现追踪失败（不影响新计划）：{exc}")

            logger.info(
                f"[交易计划] 股票 {len(report.stocks)} 条（{stock_why}），落库 {saved}；"
                f"历史推荐回放：{tracked or '无'}"
            )
            return {
                "trade_date": str(report.as_of),
                "stock": len(report.stocks),
                "saved": saved,
                "action_saved": action_saved,
                "stock_reason": stock_why,
                "tracked": tracked,
            }
        finally:
            # 不论成功/失败/被外层 _guarded 捕获，都必须释放锁。
            PLAN_GENERATION_LOCK.release()
            logger.debug("[交易计划] 计划生成锁已释放")

    return _guarded("交易计划", run)


def job_etf_daily_report(
    settings: AppSettings, *, as_of: date | None = None
) -> dict[str, Any] | None:
    """16:25 生成 ETF 每日操作报告（空仓/非调仓日也出，明确写“今日无操作”）。

    用户要求每天都能照着报告挂条件单，所以报告**每天必出**：
    调仓日给买卖动作与条件单价，非调仓日只列持仓与保护止损。
    """

    def run() -> dict[str, Any]:
        day = as_of or date.today()
        if not is_trading_day(settings, day):
            logger.info(f"{day} 不是交易日，跳过 ETF 每日报告")
            return {"skipped": "非交易日"}
        from app.analysis.etf_plan import (
            build_etf_plan,
            effective_equity,
            save_etf_plan,
            write_daily_report,
        )

        try:
            report = build_etf_plan(
                settings,
                as_of=as_of,
                daily=True,
                equity=effective_equity(settings),
            )
        except ValueError as exc:
            logger.warning(f"[ETF 日报] 未生成：{exc}")
            return {"skipped": str(exc)}

        path = write_daily_report(report)
        saved = save_etf_plan(settings, report)
        logger.info(
            f"[ETF 日报] {report.as_of} {report.headline}；"
            f"调仓日={report.rebalance_day}；落库 {saved} 条；{path}"
        )
        return {
            "report_date": report.as_of.isoformat(),
            "headline": report.headline,
            "rebalance_day": report.rebalance_day,
            "next_rebalance": report.next_rebalance.isoformat() if report.next_rebalance else None,
            "actions": len(report.buys) + len(report.sells),
            "fallback_amount": round(report.fallback_amount, 2),
            "cash_parking": report.cash_parking,
            "saved": saved,
            "path": str(path),
        }

    return _guarded("ETF 每日报告", run)


def job_etf_weekly_plan(
    settings: AppSettings, *, as_of: date | None = None
) -> dict[str, Any] | None:
    """周五 16:35 生成下周 ETF 条件单周报，并把这份计划落库给模拟仓跟单。

    每日报告回答「今天挂什么单」，周报回答「这周的目标组合长什么样、
    模拟仓 I 跟到了哪一步」。两者读的是同一份计划逻辑，不会互相矛盾，
    也不会给用户两份不同的建议。
    """

    def run() -> dict[str, Any]:
        day = as_of or date.today()
        if not is_trading_day(settings, day):
            logger.info(f"{day} 不是交易日，跳过 ETF 周报")
            return {"skipped": "非交易日"}
        from pathlib import Path

        from app.analysis.etf_plan import (
            build_etf_plan,
            effective_equity,
            render_report,
            save_etf_plan,
        )

        try:
            report = build_etf_plan(settings, as_of=as_of, equity=effective_equity(settings))
        except ValueError as exc:
            logger.warning(f"[ETF 周报] 未生成：{exc}")
            return {"skipped": str(exc)}

        saved = save_etf_plan(settings, report)

        snap = _account_snapshot(settings, "I-etf-plan")
        lines: list[str] = [
            f"# ETF 条件单周报 · {report.as_of.isoformat()}",
            "",
            f"> {report.headline}",
        ]
        if report.cash_parking:
            cp = report.cash_parking
            lines.append(
                f"> 闲置现金 {cp['amount']:,.0f} 元按余额宝/货币基金计息"
                f"（参考年化 {cp['annual_yield']:.2%}）"
            )
        lines += ["", "~~~text"]
        lines.extend(render_report(report))
        if snap is not None and snap["initial_cash"] > 0:
            capital_text = f"{snap['initial_cash']:,.0f} 元"
        else:
            capital_text = "自动跟单"
        lines += ["~~~", "", f"## 模拟仓 I（{capital_text}）", ""]
        if snap is None:
            lines.append("模拟仓还没有净值记录（账户刚启用或计划尚未被跟单执行）。")
        else:
            dd_text = "--" if snap["drawdown"] is None else format(snap["drawdown"], ".2%")
            lines.append(f"- 最新结算日：{snap['trade_date']}")
            lines.append(
                f"- 权益：{snap['equity']:,.2f}"
                f"（现金 {snap['cash']:,.2f} / 市值 {snap['market_value']:,.2f}）"
            )
            lines.append(f"- 持仓数：{snap['position_count']}")
            lines.append(f"- 回撤：{dd_text}")
        lines += [
            "",
            "---",
            "",
            "*周报与每日报告共用同一份条件单逻辑；模拟仓只读计划、不自动下单。*",
            "",
        ]
        directory = Path("data/reports")
        directory.mkdir(parents=True, exist_ok=True)
        name = "etf_weekly_" + report.as_of.strftime("%Y%m%d") + ".md"
        path = directory / name
        path.write_text("\n".join(lines), encoding="utf-8")
        logger.info(f"[ETF 周报] {report.as_of} {report.headline}；落库 {saved} 条；{path}")
        return {
            "report_date": report.as_of.isoformat(),
            "headline": report.headline,
            "actions": len(report.buys) + len(report.sells),
            "saved": saved,
            "path": str(path),
            "sim": snap,
        }

    return _guarded("ETF 周报", run)

def job_daily_report(settings: AppSettings) -> dict[str, Any] | None:
    """18:10 生成每日报告（18 点后，此时行情/计划/事件抽取都已完成）。"""

    def run() -> dict[str, Any]:
        if not is_trading_day(settings):
            logger.info("今天不是交易日，跳过日报")
            return {"skipped": "非交易日"}
        from app.analysis import build_daily_report

        report = build_daily_report(settings)
        return {"trade_date": str(report.trade_date), "length": len(report.content_md)}

    return _guarded("每日报告", run)


def _account_snapshot(settings: AppSettings, account_id: str) -> dict[str, Any] | None:
    """模拟仓某账户的最新净值快照（表缺失或账户未建仓时返回 None）。"""
    from sqlalchemy import text

    from app.db import get_engine, read_df

    sql = text(
        "SELECT e.trade_date, e.equity, e.cash, e.market_value, e.drawdown, "
        "e.position_count, a.initial_cash "
        "FROM sim_equity e LEFT JOIN sim_account a ON a.id = e.account_id "
        "WHERE e.account_id = :aid ORDER BY e.trade_date DESC LIMIT 1"
    )
    try:
        frame = read_df(sql, {"aid": account_id}, engine=get_engine(settings))
    except Exception as exc:  # noqa: BLE001 - 表还没建时不该挡住周报
        logger.debug(f"[ETF 周报] 读取模拟仓快照失败：{exc}")
        return None
    if frame.empty:
        return None
    row = frame.iloc[0]
    return {
        "trade_date": str(row["trade_date"]),
        "equity": float(row["equity"] or 0.0),
        "cash": float(row["cash"] or 0.0),
        "market_value": float(row["market_value"] or 0.0),
        "drawdown": None if row["drawdown"] is None else float(row["drawdown"]),
        "position_count": int(row["position_count"] or 0),
        "initial_cash": float(row["initial_cash"] or 0.0),
    }


def _equity_snapshot(report: Any) -> dict[str, float]:
    """各账户最新期末权益（取自运行后的绩效快照；账户尚未建仓时返回空表）。"""
    return {str(m.account_id): float(m.final_equity) for m in (getattr(report, "metrics", None) or [])}


def _equity_text(equity: dict[str, float]) -> str:
    """把 {账户: 期末权益} 拼成一行中文摘要；没有账户时返回空串。"""
    if not equity:
        return ""
    return "，期末权益 " + "、".join(f"{aid} {value:,.2f}" for aid, value in equity.items())


def _advance_simulation(settings: AppSettings) -> dict[str, Any]:
    """把模拟仓推进到最新交易日并返回中文摘要（幂等；异常向上抛由调用方决定语义）。

    为什么抽成独立函数：
        16:15 的定时任务与「完整流水线」要用**同一段**逻辑，否则两处各写一遍，
        日后一定会行为漂移（比如一边加了交易日判断、另一边忘了）。
    """
    if not settings.simulation.enabled:
        logger.info("simulation.enabled=false，跳过模拟仓更新")
        return {"状态": "已跳过", "原因": "simulation.enabled=false"}

    from app.sim.runner import SimRunner

    # run_incremental 是幂等补跑：缺哪几天由「数据库水位 + 交易日历」算出，
    # 已跑过的交易日不会重放，因此重复调用没有副作用。
    report = SimRunner(settings).run_incremental()
    equity = _equity_snapshot(report)
    todo = [p for p in report.plans if p.count]

    if not todo:
        # 这是**正常路径**，不是错误：同一天反复打开程序、或休市日运行时都会走到这里。
        logger.info(f"模拟仓已是最新（{len(report.plans)} 个账户均无待补交易日）{_equity_text(equity)}")
        return {"状态": "已是最新", "账户数": len(report.plans), "补跑交易日": 0, "期末权益": equity}

    days = sum(p.count for p in todo)
    # 「补跑交易日」只能取自引擎真正跑完的 reports。plan.count 是**计划**：
    # 盘中未确认的当日、超补跑上限、horizon 截断都会让计划一天都没执行。
    # 早先把计划当已推进上报，实测 2026-11-18 开机摘要写「已推进 4 个交易日」
    # 而 reports 为空、期末权益 {}，日志里 INFO「已推进」紧跟 WARNING「没有任何
    # 账户被推进」——引擎拒绝结算未确认行情是对的，报数是错的。
    advanced = sum(int(item.get("days") or 0) for item in report.reports)
    ran = {str(item.get("account_id")) for item in report.reports}
    missing = [p.account_id for p in todo if p.account_id not in ran]
    reason = "；".join(report.notes)
    if missing:
        reason = (reason + "；" if reason else "") + "未运行账户：" + "、".join(missing)

    if advanced == 0:
        logger.warning(
            f"模拟仓本次未推进：计划补 {days} 个交易日，实际推进 0 天。"
            + (f"原因：{reason}" if reason else "引擎未给出原因")
        )
        return {
            "状态": "未推进",
            "账户数": len(report.plans),
            "补跑交易日": 0,
            "计划补跑交易日": days,
            "原因": reason or "引擎未返回任何账户的运行结果",
            "期末权益": equity,
        }

    logger.info(
        f"模拟仓已推进：{len(report.reports)}/{len(report.plans)} 个账户共补 {advanced} 个交易日"
        + (f"（计划 {days} 天，其余留待下次补跑）" if advanced < days else "")
    )
    for item in report.reports:
        logger.info(
            f"  - {item['account_id']}：{item['start']} ~ {item['end']} 运行 {item['days']} 个交易日，"
            f"成交 {item['trades']} 笔，期末权益 {item['final_equity']:,.2f}"
            f"（{item['total_return'] * 100:+.2f}%）"
        )
    result = {"状态": "已推进", "账户数": len(report.plans), "补跑交易日": advanced, "期末权益": equity}
    if advanced < days:
        result["计划补跑交易日"] = days
    if missing:
        result["未运行账户"] = missing
    return result


def job_sim_update(settings: AppSettings) -> dict[str, Any] | None:
    """16:15 把多策略模拟仓推进到最新交易日（增量补跑，幂等）。

    为什么不判断交易日：
        `SimRunner.run_incremental` 自己按「数据库水位 + 交易日历」算缺哪几天，
        休市日算出来就是 0 天，天然是空操作；这里再加一层交易日判断反而有害——
        周末/节假日开机时会把「上一个交易日还没结算」这件事一起跳过去。
    """

    def run() -> dict[str, Any]:
        return _advance_simulation(settings)

    return _guarded("模拟仓更新", run)


def job_paper_snapshot(settings: AppSettings) -> dict[str, Any] | None:
    """收盘后把当日决策与权益冻结成不可变快照，供六个月后对账。

    为什么独立于模拟仓任务：
        模拟仓可能因为行情未确认而"未推进"，但决策台账已经有内容；快照只依赖
        ``sim_decision`` / ``sim_equity``，独立运行才能保证不漏记。任务本身幂等，
        重复调用只补缺失的交易日。
    """

    def run() -> dict[str, Any]:
        from app.analysis import paper_tracking

        return paper_tracking.snapshot(settings)

    return _guarded("纸面跟踪快照", run)


def job_news_update(settings: AppSettings) -> dict[str, Any] | None:
    """16:05 抓取当日消息面并入库（幂等：唯一键 (news_date, source, title)）。

    为什么不判断交易日：
        政策与海外消息在周末/节假日同样会发布，且抓取本身幂等，
        多跑一次没有副作用，没必要按交易日历跳过。
    """

    def run() -> dict[str, Any]:
        if not settings.news.enabled:
            logger.info("news.enabled=false，跳过消息面抓取")
            return {"状态": "已跳过", "原因": "news.enabled=false"}

        from app.data.news import fetch_and_save

        report = fetch_and_save(settings)
        if report.written:
            logger.info(
                f"消息面：抓到 {report.fetched} 条，保留 {len(report.top)} 条，"
                f"新增 {report.written} 条（成功源 {len(report.sources_ok)} 个）"
            )
            status = "已写入"
        elif report.top:
            # written=0 是幂等生效的正常表现：这些行已存在且内容一致，不是写入失败。
            logger.info(
                f"消息面：抓到 {report.fetched} 条，保留 {len(report.top)} 条，"
                "均已在库，无需重复写入（幂等，不是失败）"
            )
            status = "已在库"
        else:
            logger.warning("消息面：今天没有抓到任何新闻（所有源失败或返回空），日报将不含当日消息面")
            status = "无数据"
        return {"状态": status, **report.summary()}

    return _guarded("消息面抓取", run)


def job_event_extraction(settings: AppSettings) -> dict[str, Any] | None:
    """18:05 谷时抽取当日新闻事件并物化因子（默认避开 14:00-18:00 高峰）。

    为什么排在这里：
        * 新闻在 16:05 已经入库，这里只做**要花钱**的那一步；
        * 18:00 之后是 DeepSeek 的谷时，单价是高峰的一半；
        * 幂等：已抽过的新闻不会重复调用模型，重复运行不花钱。

    与模拟仓的关系：
        16:15 的模拟仓已经推进过，所以当天因子要等下一次补跑才被消费；
        `simulation.factor_max_age_days`（默认 1 天，M-27）正好覆盖这条
        流水线固有的 1 天延迟——**不允许多日陈旧**：窗口外视为没有数据，
        策略维持现状，不会拿几天前的消息调今天的仓。

    不判断交易日的理由与消息面抓取相同：周末与节假日同样有政策消息，
    而且谷时价格全天便宜，多跑一次没有副作用。
    """

    def run() -> dict[str, Any]:
        if not settings.llm.enabled:
            return {"状态": "已跳过", "原因": "llm.enabled=false"}
        if not settings.llm.auto_extract:
            # 因子已在 253 天样本上判定 fail（IC -0.006 / 命中率 49.5%）。
            # 默认不再自动花钱；要重测就打开 llm.auto_extract 并登记新试验。
            return {"状态": "已跳过", "原因": "llm.auto_extract=false（因子已否决，默认不自动抽取）"}
        if not settings.news.enabled:
            return {"状态": "已跳过", "原因": "news.enabled=false"}

        from app.llm.peak import is_peak

        if settings.llm.off_peak_only and is_peak(settings):
            logger.info("当前是高峰时段，事件抽取推迟到谷时窗口再跑")
            return {"状态": "已跳过", "原因": "高峰时段（off_peak_only）"}

        from app.analysis.news_factor import build_factors
        from app.data.news_event import NEWS_EVENT_PROMPT, extract_day

        day = date.today()
        report = extract_day(settings, day=day, limit=settings.news.max_items)
        factor = build_factors(settings, start=day, end=day, prompt_version=NEWS_EVENT_PROMPT.version)
        logger.info(
            f"事件抽取：候选 {report.candidates}，采纳 {report.accepted}，"
            f"入库 {report.written}；因子物化 {factor.days} 天"
        )
        return {
            "状态": "已抽取",
            "候选": report.candidates,
            "采纳": report.accepted,
            "入库": report.written,
            "降级": report.fallback,
            "因子天数": factor.days,
        }

    return _guarded("事件抽取", run)


def job_full_pipeline(settings: AppSettings) -> dict[str, Any] | None:
    """一次性跑完整流水线（手动触发 / 补跑某天用）。"""

    def run() -> dict[str, Any]:
        from app.analysis import run_daily_pipeline

        result = run_daily_pipeline(settings, with_sync=True)

        # 流水线本身只做到日报；模拟仓推进必须排在**最后**，
        # 这样它用到的才是刚同步进来的当日行情与刚算出的市场状态。
        # 这里只调用一次、不再套 `_guarded`：重试策略由 16:15 的独立任务负责，
        # 手动补跑时不该为了重试卡住几分钟（失败也不影响已生成的日报）。
        sim: dict[str, Any] | None = None
        try:
            sim = _advance_simulation(settings)
        except Exception as exc:  # noqa: BLE001 - 模拟仓失败不能让整条流水线失败
            logger.exception(f"流水线中的模拟仓推进失败：{exc}")
            result["errors"].append(f"模拟仓推进失败：{type(exc).__name__}: {exc}")

        return {
            "report_date": str(result.get("report_date")),
            "errors": result.get("errors") or [],
            "sync": (result.get("sync").summary() if result.get("sync") else None),
            "sim": sim,
        }

    return _guarded("完整流水线", run)


# ---------------------------------------------------------------------------
# 调度器
# ---------------------------------------------------------------------------


def job_account_restore(settings: AppSettings):
    from argparse import Namespace

    from scripts.account_backup import backup, verify

    args = Namespace(archive=None, pg_bin=settings.schedule.account_restore_pg_bin,
                     replay_batch=settings.schedule.account_restore_batches, status_file=None)
    path = backup(settings, args)
    verify(settings, args, path)
    return path.name


def add_closing_delivery(scheduler, settings):
    from zoneinfo import ZoneInfo

    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    from app.analysis.closing_report import scheduled_tick

    if not settings.closing_report.enabled:
        return
    hour, minute = map(int, settings.closing_report.delivery_time.split(":"))
    trading_tz = "Asia/Shanghai"
    scheduler.add_job(scheduled_tick, CronTrigger(hour=hour, minute=minute, timezone=trading_tz), args=[settings],
                      id="closing_delivery", name="ETF 与股票每日收盘报告", replace_existing=True)
    scheduler.add_job(scheduled_tick, IntervalTrigger(minutes=settings.closing_report.retry_minutes, timezone=trading_tz),
                      args=[settings], next_run_time=datetime.now(ZoneInfo(trading_tz)), id="closing_retry",
                      name="收盘报告重试与缺日报补记", replace_existing=True)


def build_scheduler(settings: AppSettings, *, background: bool = False):
    """构建调度器（不启动）。

    Args:
        background: True 时用 ``BackgroundScheduler``（``start`` 不阻塞、自己起线程），
            供 Web 仪表盘在进程生命周期内常驻；False 用 ``BlockingScheduler``
            （CLI 前台阻塞）。两种调度器的 ``add_job/start/shutdown`` 接口一致。
    """
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger

    tz = settings.timezone
    SchedulerCls = BackgroundScheduler if background else BlockingScheduler
    scheduler = SchedulerCls(
        timezone=tz,
        job_defaults={
            "coalesce": True,  # 错过的任务合并成一次执行，避免开机后连跑几十次
            "max_instances": 1,  # 同一任务不并发
            "misfire_grace_time": 3600,  # 迟到 1 小时内仍执行
        },
    )

    update_h, update_m = settings.schedule.at("update")
    score_h, score_m = settings.schedule.at("score")
    plan_h, plan_m = settings.schedule.at("plan")
    sim_h, sim_m = settings.schedule.at("sim")
    report_h, report_m = settings.schedule.at("report")
    llm_h, llm_m = settings.schedule.at("llm")

    scheduler.add_job(
        job_update_market_data,
        CronTrigger(day_of_week="mon-fri", hour=update_h, minute=update_m, timezone=tz),
        args=[settings],
        id="update_market_data",
        name=f"每交易日 {settings.schedule.update_time} 增量更新行情",
        replace_existing=True,
    )
    scheduler.add_job(
        job_score_and_signals,
        CronTrigger(day_of_week="mon-fri", hour=score_h, minute=score_m, timezone=tz),
        args=[settings],
        id="score_and_signals",
        name=f"每交易日 {settings.schedule.score_time} 市场评分与信号",
        replace_existing=True,
    )
    # 消息面：收盘后为主，另有多个补充时点，供当日日报的风险提示使用。
    #
    # 为什么不是一天只跑一次：快讯源只返回"当前最新 N 条"，**没有日期回溯能力**。
    # 服务当天没开机（或 16:05 那一刻没在跑），这一整天就永久空洞且不报错。
    # 实测 2026-10 有 4 个交易日完全 0 条、9 天只剩「财经早餐」1 条。
    # 打散成多个时点后，只要当天开过几小时机就至少能采到一次。
    for _hour, _minute in settings.schedule.news_times_all():
        scheduler.add_job(
            job_news_update,
            CronTrigger(day_of_week="mon-fri", hour=_hour, minute=_minute, timezone=tz),
            args=[settings],
            id=f"news_update_{_hour:02d}{_minute:02d}",
            name=f"每交易日 {_hour:02d}:{_minute:02d} 抓取当日消息面",
            replace_existing=True,
        )
    # 模拟仓：排在评分与信号之后，模拟仓才能看到当天最新行情与市场状态
    scheduler.add_job(
        job_sim_update,
        CronTrigger(day_of_week="mon-fri", hour=sim_h, minute=sim_m, timezone=tz),
        args=[settings],
        id="sim_update",
        name=f"每交易日 {settings.schedule.sim_time} 推进模拟仓",
        replace_existing=True,
    )
    # 纸面跟踪：模拟仓之后 10 分钟冻结当日决策与权益（幂等补记缺失交易日）。
    # 独立于模拟仓是否推进，避免"行情未确认导致整天不记录"。
    _paper_total = sim_h * 60 + sim_m + 10
    scheduler.add_job(
        job_paper_snapshot,
        CronTrigger(day_of_week="mon-fri", hour=(_paper_total // 60) % 24, minute=_paper_total % 60, timezone=tz),
        args=[settings],
        id="paper_snapshot",
        name="每交易日收盘后冻结纸面跟踪快照",
        replace_existing=True,
    )
    # 交易计划：排在模拟仓之后、日报之前（日报要引用当天生成的价格）。
    # 股票部分每天更新、基金部分每周更新，频率控制见 job_trade_plan。
    scheduler.add_job(
        job_trade_plan,
        CronTrigger(day_of_week="mon-fri", hour=plan_h, minute=plan_m, timezone=tz),
        args=[settings],
        id="trade_plan",
        name=f"每交易日 {settings.schedule.plan_time} 生成可执行交易计划（股票每日）",
        replace_existing=True,
    )
    # ETF 每日操作报告：排在建仓计划之后 5 分钟，行情已由 15:30 的补数任务补齐。
    # 每天都出（含非调仓日/空仓），以便用户每天有确定的挂单结论。
    _etf_total = plan_h * 60 + plan_m + 5
    scheduler.add_job(
        job_etf_daily_report,
        CronTrigger(
            day_of_week="mon-fri",
            hour=(_etf_total // 60) % 24,
            minute=_etf_total % 60,
            timezone=tz,
        ),
        args=[settings],
        id="etf_daily_report",
        name="每交易日 ETF 每日操作报告（非调仓日也出）",
        replace_existing=True,
    )
    # ETF 周报：周五收盘后再出一次（每日报告已覆盖当天，这份是给周末复盘用）。
    _etf_weekly = _etf_total + 10
    scheduler.add_job(
        job_etf_weekly_plan,
        CronTrigger(
            day_of_week="fri",
            hour=(_etf_weekly // 60) % 24,
            minute=_etf_weekly % 60,
            timezone=tz,
        ),
        args=[settings],
        id="etf_weekly_plan",
        name="每周五 ETF 条件单周报（落库供模拟仓跟单）",
        replace_existing=True,
    )
    scheduler.add_job(
        job_daily_report,
        CronTrigger(day_of_week="mon-fri", hour=report_h, minute=report_m, timezone=tz),
        args=[settings],
        id="daily_report",
        name=f"每交易日 {settings.schedule.report_time} 生成日报",
        replace_existing=True,
    )
    # 事件抽取（要花钱的那一步）：排在 18:00 之后，用谷时价格。
    # 不限制周几：周末/节假日的政策消息同样值得抽，且谷时全天便宜。
    scheduler.add_job(
        job_event_extraction,
        CronTrigger(hour=llm_h, minute=llm_m, timezone=tz),
        args=[settings],
        id="event_extraction",
        name=f"每天 {settings.schedule.llm_time} 谷时抽取事件（llm.enabled=false 时跳过）",
        replace_existing=True,
    )
    if settings.schedule.account_restore_weekday is not None:
        hour, minute = map(int, settings.schedule.account_restore_time.split(":"))
        scheduler.add_job(
            job_account_restore,
            CronTrigger(day_of_week=settings.schedule.account_restore_weekday, hour=hour, minute=minute, timezone=tz),
            args=[settings], id="account_restore", name="账本备份与隔离恢复演练", replace_existing=True,
        )
    if not background:
        add_closing_delivery(scheduler, settings)
    return scheduler


def describe_schedule(settings: AppSettings) -> list[dict[str, str]]:
    """给 CLI / Web 展示的任务清单。"""
    sched = settings.schedule
    return [
        {
            "任务": "启动补全（开机即追平）",
            "时间": "程序启动时立即执行",
            "说明": (
                "补齐缺失交易日的行情 / 消息面 / 模拟仓，并按水位补算温度、信号、日报"
                "与条件单 / 可执行方案。桌面程序不保证 16:00~18:10 常驻，"
                "这一步保证晚开机也有当天的结论（计划在数据 stale 时拒绝生成）"
            ),
        },
        {
            "任务": "增量更新行情",
            "时间": f"每交易日 {sched.update_time}",
            "说明": "A 股日线 / 指数 / ETF / 基金净值",
        },
        {
            "任务": "市场评分与信号",
            "时间": f"每交易日 {sched.score_time}",
            "说明": "0-100 市场温度 + 双均线信号",
        },
        {
            "任务": "消息面抓取",
            "时间": "每交易日 " + " / ".join(f"{h:02d}:{m:02d}" for h, m in sched.news_times_all()),
            # 快讯源只给"最新 N 条"，没有日期回溯能力：错过一次 = 永久丢一天。
            # 所以一天要采多次，而不是赌 16:05 那一刻。
            "说明": "多源抓取当日新闻并入库（一天多个时点，避免错过；重复抓取不写重复行）",
        },
        {
            "任务": "模拟仓更新",
            "时间": f"每交易日 {sched.sim_time}",
            "说明": "把多策略模拟仓增量补跑到最新交易日（幂等可断点续跑）",
        },
        {
            "任务": "可执行交易计划",
            "时间": f"每交易日 {sched.plan_time}",
            "说明": (
                "生成带条件单价格的推荐：持仓调仓建议每次重算；"
                "股票推荐每日更新、基金推荐每周更新（场外基金 T+1~T+2 确认，"
                "日内频率无意义且频繁申赎会被赎回费吃掉）"
            ),
        },
        {
            "任务": "ETF 每日操作报告",
            "时间": f"每交易日 {sched.plan_time} 后 5 分钟",
            "说明": (
                "给出当天该挂的条件单，或明确“今日无操作”：周频调仓日才换仓，"
                "非调仓日只维护保护止损；报告写到 data/reports/etf_daily_<日期>.md"
            ),
        },
        {"任务": "每日报告", "时间": f"每交易日 {sched.report_time}", "说明": "汇总日报并入库"},
        {
            "任务": "事件抽取（谷时）",
            "时间": f"每天 {sched.llm_time}",
            "说明": (
                "抽取当日新闻事件并物化因子；18:00 之后是谷时，单价是高峰的一半。"
                "llm.enabled=false 时跳过（默认关闭）"
            ),
        },
    ]


def run_scheduler(settings: AppSettings, *, run_on_start: bool = True, once: bool = False) -> None:
    """启动调度器（阻塞）。

    Args:
        run_on_start: 启动时立刻做一次补全检查（需求第七节）。
        once: True 时只跑一次完整流程就退出（供 cron/任务计划程序调用）。
    """
    if not is_trading_day(settings):
        logger.info(f"今天（{date.today()}）不是交易日；启动补全仍会执行，但定时任务会自行跳过")

    if run_on_start or once:
        job_startup_backfill(settings)

    if once:
        logger.info("--once 模式：补全完成，已退出")
        return

    scheduler = build_scheduler(settings)
    logger.success(f"定时任务已启动（时区 {settings.timezone}）：")
    for item in describe_schedule(settings):
        logger.info(f"  - {item['任务']}：{item['时间']} —— {item['说明']}")
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("收到退出信号，正在停止调度器…")
        scheduler.shutdown(wait=False)
        logger.info("调度器已停止")


__all__ = [
    "MAX_RETRIES",
    "NEWS_AT",
    "SIM_AT",
    "is_trading_day",
    "build_scheduler",
    "describe_schedule",
    "run_scheduler",
    "job_startup_backfill",
    "job_update_market_data",
    "job_score_and_signals",
    "job_news_update",
    "job_sim_update",
    "job_etf_daily_report",
    "job_etf_weekly_plan",
    "job_daily_report",
    "job_full_pipeline",
]
