"""数据同步：启动补全 + 增量更新 + 幂等写入 + 同步简报。

核心流程（对应需求第七节「启动补全机制」）
------------------------------------------
对每个标的、每种数据类型：

1. 读 `sync_state` 拿 `last_date`（没有就用配置的 `start_date`）
2. 用交易日历算出 `(last_date, today]` 里**缺的交易日**（只补缺口，不全量重拉）
3. 按缺口区间向数据源请求 → 归一化 → `ON CONFLICT DO UPDATE` 幂等写入
4. 写成功后把 `last_date` 推进到本次检查到的最新交易日
5. 若区间内**确实没有数据**（停牌/未上市/基金未更新）：
   久远缺口推进 `last_date` 并留原因；**最后一个交易日的披露延迟不推进**，
   水位停在它之前，靠 `last_attempt_at` 节流后重试，避免把该日永久跳过。
6. 单个标的失败不影响其他标的；失败时 `retry_count += 1` 并保留水位
7. 全部结束后产出简报：标的数、缺失交易日数、新增行数、失败列表
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import Engine, func, select, text, tuple_

from app.config import AppSettings, normalize_code
from app.data.calendar import TradingCalendar, get_calendar
from app.data.sources import DailyBar, SourceRegistry, build_registry, data_type_of
from app.data.tradable import is_bse_stock
from app.db import get_engine, upsert
from app.models import daily_bars, fund_nav, instruments, sync_state

#: `sync_state` 里没有记录时的默认最终确认点位（不要无限往前推）
DEFAULT_WATERMARK = "qfq"

#: 「无数据」的缺口落在最近多少天内时，视为数据源披露延迟（保持水位以便重试）
NO_DATA_RECENT_DAYS = 7

#: 连续确认无记录达到该次数后进入冷却（转月度重试）
NO_DATA_COOLDOWN_STREAK = 3
NO_DATA_COOLDOWN_DAYS = 30

#: sync_state.data_type -> instruments.asset_type
_DATA_TYPE_ASSET = {
    "stock_daily": "stock",
    "stock_deepen": "stock",
    "etf_daily": "etf",
    "etf_deepen": "etf",
    "index_daily": "index",
    "fund_nav": "fund",
}

#: instruments.asset_type -> sync_state.data_type（任务键与冷却快照对齐）
_ASSET_DATA_TYPE = {
    "stock": "stock_daily",
    "etf": "etf_daily",
    "index": "index_daily",
    "fund": "fund_nav",
}

#: **连续失败多少次后先跳过该标的**（避免每天在永远拿不到数据的标的上白跑）。
#:
#: 实测：全 A 股扩池时，北交所 920xxx 有 344 只**三个数据源全都没有**。
#: 每只 3 源 × 2 次重试 ≈ 18 秒。不退避的话，每天增量同步要在这 344 只上
#: **白跑约 1.7 小时**，而且永远不会有结果。
#:
#: 取 3：给网络抖动留余量（一次超时不该判死刑），但不至于无限重试。
#: 成功一次即清零；想强制重试用 `--force`。
MAX_SYNC_RETRIES = 3

#: 补深时每批处理多少只，然后**写一次「已尝试补深」标记**。
#:
#: 取 60 的理由：单只 10-30 秒 → 一批约 15-30 分钟，
#: 中断最多丢半小时的标记重做；而每批一条批量 upsert 的开销可以忽略。
#:
#: 早先取 210（约 50 分钟/批）太粗：一次中断就要重做近一个小时的活。
DEEPEN_BATCH = 60

#: 补深尝试标记在 `sync_state.data_type` 里的名字。
#:
#: 用途见 `_mark_deepened`：没有它，**上市晚于目标起点的股票会被每次重抓**。
DEEPEN_MARKER_TYPE = "stock_deepen"

#: 补深互斥锁的 PostgreSQL 咨询锁 id（任意固定常量，本项目专用）。
DEEPEN_ADVISORY_LOCK = 7_312_001


class DeepenLock:
    """**跨进程**的补深互斥锁（PostgreSQL 会话级咨询锁）。

    为什么需要它
    ------------
    补深是十几个小时的长任务，有两条启动路径：

        Web 设置页的「继续补全扩池」按钮
        命令行 `python -m app.cli deepen`

    两者如果同时跑，会**重复抓取同一批股票**、互相拖慢，
    极端情况下还会在同一标的上互相覆盖写入。

    为什么用咨询锁而不是表里的一行标志位
    ------------------------------------
    * 咨询锁是**会话级**的：持锁连接一断（进程崩溃、电脑关机），
      数据库自动释放，**不会留下"死锁导致以后永远跑不了"**。
      用表标志位就必须自己处理超时清理。
    * `pg_try_advisory_lock` 是**非阻塞**的：抢不到立刻返回 false，
      可以马上给用户一句人话提示，而不是干等。

    用法：

        lock = DeepenLock(settings)
        ok, why = lock.acquire()
        if not ok:
            ...  # why 是给用户看的说明
        try:
            ...  # 干活
        finally:
            lock.release()
    """

    def __init__(self, settings: AppSettings) -> None:
        self._settings = settings
        self._conn: Any = None

    def acquire(self) -> tuple[bool, str]:
        """尝试抢锁。返回 (是否成功, 说明)。**非阻塞**。"""
        try:
            conn = get_engine(self._settings).connect()
            got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": DEEPEN_ADVISORY_LOCK}).scalar()
            if not got:
                conn.close()
                return False, (
                    "已有一个补深任务在运行（可能是网页上的「继续补全扩池」，"
                    "或命令行里的 `app.cli deepen`）。等它结束再来。"
                )
            self._conn = conn
            return True, "已获得补深锁"
        except Exception as exc:  # noqa: BLE001
            return False, f"无法连接数据库：{exc}"

    def release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": DEEPEN_ADVISORY_LOCK})
            conn.close()
        except Exception:  # noqa: BLE001 - 连接可能已断，锁会自动释放
            pass

    def __enter__(self) -> DeepenLock:
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.release()
        return False


#: 补深的默认目标起点 = 「有数据以来」。
#:
#: **拉全历史并不比拉 2 年慢**（实测茅台的 6,022 根 8.9 秒 vs 2,130 根 9.0 秒，
#: 都是一次 HTTP 请求，瓶颈在网络往返）。早先按数据量线性估时是错的。
#: 代价只是数据库体积：约 860 万行 → 2,600 万行。
#:
#: 为什么值得存全历史：周期股（钢铁/煤炭/有色/航运）的完整周期 5-8 年，
#: 而且很多股票经历过 ST、重组、借壳——**只看 8 年可能整段都在同一个周期位置**。
#: 存全历史后，分析时再按窗口取（比如周期位置用 5 年、长期一致性用 10 年），
#: 这样既不丢信息，也不会被 30 年前的股本结构变化干扰。
FULL_HISTORY_START = date(1990, 1, 1)  # A股最早的交易所成立于 1990-11

#: **证明「已经拉到全历史」的水位线**：起点早于它，说明 1990 起点那次回填成功过。
#:
#: 为什么需要它（实测事故）：项目先后用过三个历史起点
#: **2024-10（2 年铺底）-> 2018（配置默认）-> 1990（全历史）**。
#: 于是"有 2024-10 之前的数据"**根本不能证明补深完成**：
#: 实测 5,233 只里有 4,213 只是被 2018 那一轮填的（起点正好 2018-01-02）。
#:
#: 而这个常量的用途是"**别再重抓已经够深的**"：
#: 250 只已拉到 1991 年的股票因为没有标记，被 `ORDER BY bars DESC`
#: 永久排在最前面反复重抓，`已补深` 的数字一动不动。
#:
#: 取 2018 而不是 2024：起点 <= 2018-01-02 的，只可能来自 1990 起点那次成功回填。
FULL_HISTORY_PROOF_START = date(2018, 1, 1)


def today() -> date:
    """当前日期。

    单独抽成模块级函数是为了让测试能替换「今天」——
    直接 patch `date` 类会连 `isinstance(x, date)` 一起破坏，非常容易踩坑。
    """
    return date.today()


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------


@dataclass
class CodeSyncResult:
    """单个标的的同步结果。"""

    code: str
    data_type: str
    asset_type: str
    missing_days: int = 0
    fetched: int = 0
    written: int = 0
    status: str = "pending"  # ok / no_data / skipped / failed / up_to_date
    source: str = ""
    last_date: date | None = None
    #: no_data / ok 时同步水位的最终落点。
    #: ``watermark_advanced=False`` 表示这轮**没写任何行情**、水位原地不动，
    #: 汇报时不能说"已推进水位"（12 只 QDII 未披露时就是这种状态）。
    watermark: date | None = None
    watermark_advanced: bool = False
    error: str = ""
    duration: float = 0.0

    @property
    def failed(self) -> bool:
        return self.status == "failed"

    def watermark_note(self) -> str:
        """给汇报用的水位说明：没写数据就不能说「已推进」。"""
        if self.watermark is None:
            return "（水位未变动）"
        if self.watermark_advanced:
            return f"（已确认无记录，水位推进到 {self.watermark}，下次不再重复拉取）"
        return f"（水位保持在 {self.watermark}，下次仍会重试）"


@dataclass
class SyncReport:
    """一次同步的完整简报。"""

    started_at: float = field(default_factory=time.time)
    target_date: date | None = None
    results: list[CodeSyncResult] = field(default_factory=list)
    #: 是否因为收到停止请求而提前结束（不是失败）
    stopped: bool = False

    # -- 统计 ---------------------------------------------------------------

    def add(self, result: CodeSyncResult) -> None:
        self.results.append(result)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def succeeded(self) -> list[CodeSyncResult]:
        return [r for r in self.results if r.status == "ok"]

    @property
    def failed(self) -> list[CodeSyncResult]:
        return [r for r in self.results if r.status == "failed"]

    @property
    def no_data(self) -> list[CodeSyncResult]:
        return [r for r in self.results if r.status == "no_data"]

    @property
    def up_to_date(self) -> list[CodeSyncResult]:
        return [r for r in self.results if r.status == "up_to_date"]

    @property
    def missing_days(self) -> int:
        return sum(r.missing_days for r in self.results)

    @property
    def rows_written(self) -> int:
        return sum(r.written for r in self.results)

    @property
    def elapsed(self) -> float:
        return time.time() - self.started_at

    def summary(self) -> dict[str, Any]:
        """结构化简报（CLI 表格、日报、Web 都用它）。"""
        return {
            "目标交易日": self.target_date.isoformat() if self.target_date else None,
            "标的数": self.total,
            "缺失交易日合计": self.missing_days,
            "写入行数": self.rows_written,
            "成功": len(self.succeeded),
            "已是最新": len(self.up_to_date),
            "无数据": len(self.no_data),
            "失败": len(self.failed),
            "耗时秒": round(self.elapsed, 1),
        }

    def to_markdown(self) -> str:
        """简报 Markdown（写入日志/日报）。"""
        lines = ["### 数据同步简报", ""]
        for key, value in self.summary().items():
            lines.append(f"- {key}：{value}")

        if self.failed:
            lines += ["", "**失败列表**", ""]
            lines.append("| 代码 | 类型 | 错误 |")
            lines.append("| --- | --- | --- |")
            for item in self.failed[:50]:
                error = (item.error or "").replace("|", "/")[:160]
                lines.append(f"| {item.code} | {item.data_type} | {error} |")

        if self.no_data:
            lines += ["", "**无数据（已推进水位，不再重复拉取）**", ""]
            lines.append("| 代码 | 类型 | 原因 |")
            lines.append("| --- | --- | --- |")
            for item in self.no_data[:50]:
                reason = (item.error or "区间内无数据").replace("|", "/")[:120]
                lines.append(f"| {item.code} | {item.data_type} | {reason} |")

        changed = self.succeeded
        if changed:
            lines += ["", "**本次有新增数据**", ""]
            lines.append("| 代码 | 类型 | 缺失日 | 写入行 | 最新日期 | 来源 |")
            lines.append("| --- | --- | --- | --- | --- | --- |")
            for item in changed[:80]:
                lines.append(
                    f"| {item.code} | {item.data_type} | {item.missing_days} | {item.written} "
                    f"| {item.last_date or '-'} | {item.source or '-'} |"
                )
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 同步器
# ---------------------------------------------------------------------------


def classify_fetch_outcome(fetch_result: Any) -> str:
    """把取数结果归为 ``ok`` / ``failed`` / ``no_data``。

    判定规则（2026-11-19 修正）：
    * 空响应、连接重置、熔断跳过 -> ``failed``（保留水位，下次重试）；
    * 只有至少一个源**正常应答并明确查不到**才允许 ``no_data``。
    """
    if getattr(fetch_result, "ok", False):
        return "ok"
    return "no_data" if getattr(fetch_result, "no_data", False) else "failed"


class DataSynchronizer:
    """增量同步器。"""

    def __init__(
        self,
        settings: AppSettings,
        *,
        engine: Engine | None = None,
        registry: SourceRegistry | None = None,
        calendar: TradingCalendar | None = None,
    ) -> None:
        self.settings = settings
        # 长任务用独立连接池，避免占满主池导致看板查不动
        self.engine = engine or get_engine(settings, for_long_task=True)
        self.registry = registry or build_registry(
            settings.data_sources.priority,
            priority_by_asset=settings.data_sources.priority_by_asset,
            adjust=settings.strategy.adjust,
            timeout=settings.data_sources.timeout_seconds,
        )
        self._calendar = calendar

    # -- 日历 ---------------------------------------------------------------

    @property
    def calendar(self) -> TradingCalendar:
        if self._calendar is None:
            self._calendar = get_calendar(self.engine)
        return self._calendar

    # -- 目标区间 -----------------------------------------------------------

    def target_date(self, as_of: date | None = None) -> date:
        """同步的「截止确认日」：最近一个已收盘的交易日。

        盘中运行时不包含当天（当天数据还没定），因此返回上一个交易日。

        注意：判断「今天是否还没收盘」时用的是**真实系统时间**，
        只有 `as_of` 就是系统今天时才会触发。回填历史日期（as_of 在过去）
        不受影响 —— 历史日期的数据早已定型。
        """
        current = today()
        as_of = as_of or current
        latest = self.calendar.latest_open_on_or_before(as_of)
        if latest is None:
            return as_of
        if latest == as_of == current:
            import datetime as _dt

            if _dt.datetime.now().hour < 15:
                prev = self.calendar.prev_trading_day(as_of)
                if prev:
                    return prev
        return latest

    def missing_days(
        self, code: str, data_type: str, *, adjust: str, target: date
    ) -> tuple[date | None, list[date]]:
        """算某标的的缺口。

        Returns:
            (last_date, 缺失交易日列表)。缺 last_date 时用配置的 start_date 作为起点。
        """
        row = self._get_sync_state(code, data_type, adjust)
        start = self.settings.start
        last: date | None = None
        if row and row.get("last_date"):
            last = row["last_date"]
            start = last + timedelta(days=1)
        if start > target:
            return last, []
        return last, self.calendar.trading_days(start, target)

    def _get_sync_state(self, code: str, data_type: str, adjust: str) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    select(
                        sync_state.c.last_date,
                        sync_state.c.retry_count,
                        sync_state.c.last_error,
                        sync_state.c.last_attempt_at,
                    ).where(
                        (sync_state.c.code == code)
                        & (sync_state.c.data_type == data_type)
                        & (sync_state.c.adjust == adjust)
                    )
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    # -- 主流程 -------------------------------------------------------------

    def sync_all(
        self,
        *,
        as_of: date | None = None,
        only: str | None = None,
        codes: Sequence[str] | None = None,
        force: bool = False,
        since: date | None = None,
        all_instruments: bool = False,
        should_stop: Any = None,
        on_progress: Any = None,
        reset_backoff: bool = False,
    ) -> SyncReport:
        """同步自选池全部标的。

        Args:
            as_of: 模拟「今天」（测试用）。
            only: 只同步某类资产 stock/etf/fund/index。
            codes: 只同步指定代码（与 only 共同过滤）。
            force: True 时忽略水位，从 start_date 重新拉取（修复历史数据用）。
            since: **历史起点下限**（None = 用配置的 `start_date`）。

                为什么需要它：扩到全部 A 股时，"每只都拉 8.5 年"要 11+ 小时，
                而**选股只用近 1 年窗口**（`权益主动` 要求 ret_3m/6m/1y）。
                先按 2 年拉一遍让 5,400 只全部可筛（约 3.5 小时），
                再对入围的少数标的加深历史——两级推进比一次拉满快得多。

                注意：已有 `sync_state` 水位的标的仍按水位增量；
                这个参数只影响**从未同步过**的标的的起点。
            all_instruments: **同步 `instruments` 表里的全部在场标的**
                （不只是 `watchlist`）。配合 `register_all_stocks()` 使用，
                即可覆盖全部 A 股而不必把 5,500 个代码塞进 config.yaml。
            reset_backoff: 手动刷新时把「连续失败退避」清零。
                `_sync_one` 对 retry_count >= 3 的标的直接 skipped；用户点
                「立即刷新」不带 force 时会永远跳过（实测 8 只自选基金全部
                skipped、fund_nav 停在 10-21）。force=True 会重拉全部历史，
                代价太大；这里只清退避计数，仍按水位增量。
        """
        if since is not None and since > self.settings.start:
            # 用配置副本覆盖起点，复用同一条增量链路（与 backfill 的做法一致）
            self.settings = self.settings.model_copy(update={"start_date": since.isoformat()})
            if hasattr(self, "_assumed_start"):
                self._assumed_start = since
            logger.info(f"本次同步的历史起点限制为 {since}（用于批量扩池）")

        target = self.target_date(as_of)
        report = SyncReport(target_date=target)
        logger.info(
            f"开始增量同步：目标交易日 {target}，数据源优先级 {[s.name for s in self.registry.sources]}"
        )

        jobs = self._build_jobs(only=only, codes=codes, include_instruments=all_instruments)
        if not jobs:
            logger.warning("自选池为空，没有需要同步的标的。请先执行 add-stock / add-fund 或编辑 config.yaml")
            return report

        if reset_backoff:
            reset = self._reset_backoff(jobs)
            if reset:
                logger.info(f"手动刷新：已重置 {reset} 条同步退避计数，被跳过的标的会重新尝试")

        for index, (code, asset_type) in enumerate(jobs, start=1):
            # **每只股票都检查一次停止标志**。
            #
            # 早先只在"每批结束"时检查，而一批是 210 只、约 50 分钟——
            # 用户点了「停止」后要等快一个小时才真的停，观感就是"按钮没反应"。
            # 单只耗时是秒级，逐只检查的代价可以忽略。
            if should_stop is not None:
                try:
                    if should_stop():
                        logger.info(f"[{index}/{len(jobs)}] 收到停止请求，提前结束本轮同步")
                        report.stopped = True
                        break
                except Exception as exc:  # noqa: BLE001 - 回调出错不该中断同步
                    logger.debug(f"should_stop 回调失败：{exc}")

            data_type = data_type_of(asset_type)
            adjust = self._adjust_for(asset_type)
            started = time.time()
            result = CodeSyncResult(code=code, data_type=data_type, asset_type=asset_type)

            try:
                self._sync_one(code, asset_type, target, report, result, force=force)
            except Exception as exc:  # 单标的失败绝不中断整体
                result.status = "failed"
                result.error = f"{type(exc).__name__}: {exc}"
                logger.exception(f"[{index}/{len(jobs)}] {code} 同步失败：{result.error}")
                self._mark_failure(code, data_type, adjust, result.error)
            finally:
                result.duration = time.time() - started
                report.add(result)
                logger.info(
                    f"[{index}/{len(jobs)}] {code}({asset_type}) -> {result.status}，"
                    f"缺失 {result.missing_days} 日，写入 {result.written} 行"
                    f"（{result.duration:.1f}s）"
                )
                # **每只股票回一次心跳**。
                #
                # 早先只在每批结束时回，于是页面的 `last_progress_at` 会在
                # 启动那一刻后就再也不更新——"卡住检测"必然误报，
                # 而且真正的卡死也看不出来（实测就这样卡了一整晚）。
                if on_progress is not None:
                    try:
                        on_progress(index, len(jobs), code)
                    except Exception as exc:  # noqa: BLE001 - 心跳失败不该中断同步
                        logger.debug(f"on_progress 回调失败：{exc}")

        logger.success(f"同步完成：{report.summary()}")
        return report

    def _reset_backoff(self, jobs: Sequence[tuple[str, str]]) -> int:
        """把目标标的的连续失败计数清零（手动刷新用，不重拉历史）。"""
        pairs = {
            (normalize_code(code), data_type_of(asset_type))
            for code, asset_type in jobs
        }
        reset = 0
        try:
            with self.engine.begin() as conn:
                for code, data_type in pairs:
                    result = conn.execute(
                        text(
                            "UPDATE sync_state SET retry_count = 0 "
                            "WHERE code = :code AND data_type = :data_type"
                        ),
                        {"code": code, "data_type": data_type},
                    )
                    reset += int(result.rowcount or 0)
        except Exception as exc:  # noqa: BLE001 - 重置失败不影响同步本身
            logger.warning(f"重置同步退避失败（继续按原退避策略同步）：{exc}")
        return reset

    def _sync_one(
        self,
        code: str,
        asset_type: str,
        target: date,
        report: SyncReport,
        result: CodeSyncResult,
        *,
        force: bool,
    ) -> None:
        """同步单个标的（含水位推进与幂等写入）。"""
        data_type = data_type_of(asset_type)
        adjust = self._adjust_for(asset_type)

        # ---- 连续失败退避 ----
        # 全 A 股扩池实测：北交所 920xxx 有 344 只**三个数据源全都没有**。
        # 每只都要 3 源 × 2 次重试 ≈ 18 秒，然后记 no_data。
        # 不退避的话，**每天增量同步都会在这 344 只上白跑约 1.7 小时**，
        # 而且永远不会有结果。
        #
        # 退避规则：连续失败达到 `MAX_SYNC_RETRIES` 次就先跳过，
        # 成功一次就清零（`_touch_success` 里重置）。
        # 想强制重试某个标的时用 `force=True` / `--force`。
        if not force:
            state = self._get_sync_state(code, data_type, adjust)
            failures = int((state or {}).get("retry_count") or 0)
            if failures >= MAX_SYNC_RETRIES:
                result.status = "skipped"
                result.error = (
                    f"连续 {failures} 次无数据/失败，本轮跳过（数据源可能不支持该标的；用 --force 强制重试）"
                )
                logger.debug(f"{code} {result.error}")
                return

        last, missing = self.missing_days(code, data_type, adjust=adjust, target=target)
        if force:
            last, missing = None, self.calendar.trading_days(self.settings.start, target)

        result.last_date = last
        result.missing_days = len(missing)

        # 披露延迟节流：最后一个交易日尚未确认时，水位保持不动；但同一天内
        # 调度器可能被重复触发，用 last_attempt_at 避免连续请求同一个未披露日。
        if not force and self._should_throttle_disclosure(state, target, missing):
            minutes = self.settings.data_sources.disclosure_retry_minutes
            result.status = "skipped"
            result.error = (
                f"最后一个交易日 {missing[-1]} 尚未披露；距上次请求不足 {minutes} 分钟，暂不重复请求"
            )
            logger.debug(f"{code} {result.error}")
            return

        if not missing:
            result.status = "up_to_date"
            self._touch_success(code, data_type, adjust, target, note=None)
            return

        # 请求区间：从第一个缺口到目标日（一次请求覆盖整段，避免逐日拉取）
        fetch_start, fetch_end = missing[0], missing[-1]
        if asset_type == "fund":
            fetch_result = self.registry.fetch_fund_nav(code, fetch_start, fetch_end)
            rows: list[dict[str, Any]] = [nav.to_row() for nav in fetch_result.navs]
            table = fund_nav
            conflict = ["code", "nav_date"]
        else:
            source_symbol = self._source_symbol(code, asset_type)
            fetch_result = self.registry.fetch_daily_bars(
                source_symbol or code, fetch_start, fetch_end, asset_type=asset_type, adjust=adjust
            )
            if source_symbol:
                # 源按 sh000016 取数，落库仍用内部代码 1B0016，避免与股票/基金 000016 混行
                for bar in fetch_result.bars:
                    bar.code = code
            rows = self._bar_rows(fetch_result.bars, adjust, asset_type)
            table = daily_bars
            conflict = ["code", "trade_date", "adjust"]

        result.fetched = len(rows)
        result.source = fetch_result.source

        if not rows:
            # 先分清「源没有这只标的」与「请求本身失败了」。
            # `no_data=False` 表示至少有一个源是**传输/接口故障**（超时、登录失败、
            # 服务端报错）。这时推进水位等于把这一段永久判死——下次不再请求，
            # 数据就永久缺失。必须记失败、保留水位。
            if classify_fetch_outcome(fetch_result) == "failed":
                reason = fetch_result.error_summary() or "所有数据源请求失败（非无数据）"
                self._mark_failure(code, data_type, adjust, reason)
                result.status = "failed"
                result.error = reason
                logger.warning(f"{code} 请求失败（保留水位 {last}）：{reason}")
                return

            # 区间内没有数据，分两种情况处理：
            #
            # 判据是「缺口离**现在**有多近」，而不是「离 as_of 有多近」——
            # 回填历史日期时，as_of 在过去，但缺口本身依然可能很新。
            #
            # a) 缺口里有**最近**（NO_DATA_RECENT_DAYS 天内）的交易日 -> 极可能是
            #    「数据源尚未披露」（例如基金当日净值要到晚上才更新）。这时水位只推进到
            #    缺口前一天，下次运行会自然重试；代价是连续几天拉不到时重复请求这 1 天，
            #    成本极低，却能保证不漏数据。
            # b) 缺口全是**较早**的交易日 -> 判定为停牌/退市/未上市，推进水位并留痕，
            #    避免每次启动都反复拉同一段空区间。
            recent_cutoff = today() - timedelta(days=NO_DATA_RECENT_DAYS)
            recent_gap = [d for d in missing if d >= recent_cutoff]
            result.status = "no_data"
            reason = (
                fetch_result.error_summary()
                or f"{fetch_start} ~ {fetch_end} 区间内数据源无该标的记录（停牌/未上市/基金未更新）"
            )
            result.error = reason

            if recent_gap:
                watermark = missing[0] - timedelta(days=1)
                watermark = self.calendar.latest_open_on_or_before(watermark) or watermark
                # 库内已有行情时，绝不能再把水位写回 FULL_HISTORY_START-1：
                # 否则下一次同步会按 30+ 年缺口重新请求（P1-D 的 8 只就是这种状态）。
                stored_max = self._stored_max_date(code, data_type, adjust)
                if stored_max is not None and stored_max > watermark:
                    watermark = stored_max
                note = f"无数据：{reason}；缺口含最近交易日 {recent_gap[-1]}，水位保持在 {watermark} 以便下次重试"
                # 这是「主动保持水位等披露」，不是失败：用 note 留痕但不累加退避计数，
                # 否则基金净值连续延迟 3 天就被退避闸门永久跳过（实测 000411）。
                self._advance_watermark(code, data_type, adjust, watermark, error=None, note=note, no_data=True)
                result.watermark = watermark
                result.watermark_advanced = False
                logger.info(
                    f"{code} 区间 {fetch_start}~{fetch_end} 无数据（含最近交易日），"
                    f"水位保持在 {watermark}，下次继续尝试"
                )
            else:
                self._advance_watermark(
                    code, data_type, adjust, target, error=f"无数据：{reason}", no_data=True
                )
                self._apply_no_data_cooling(code, data_type, adjust, reason)
                result.watermark = target
                result.watermark_advanced = True
                logger.info(
                    f"{code} 区间 {fetch_start}~{fetch_end} 无数据，已推进水位至 {target}（原因已记录）"
                )
            return

        # 幂等写入：一个标的一次事务，失败回滚不影响其他标的
        written = self._write_rows(table, rows, conflict)
        result.written = written
        self._reset_no_data_cooling(code, data_type, adjust)

        # ------------------------------------------------------------------
        # 水位推进策略（关键：既要补全，又不能丢数据）
        #
        # 水位 = 「截至哪一天的数据已确认完整」。判定「缺口是否已补齐」时必须用
        # **「库里已有的 + 本次拿到的」并集**，而不是只看本次返回的数据 ——
        # 全量回补（force）时请求区间只覆盖旧数据之前的那一段，若只看本次返回，
        # 会误判成「数据源缺尾，差了几百个交易日」。这正是本项目踩过的坑。
        #
        #   * 并集覆盖到缺口最后一天 -> 推进到 target
        #   * 只差最后一个交易日（数据源当日披露延迟）-> **不推进**，水位停在它之前
        #   * 缺尾多天 -> 水位只推进到真正有数据的地方，下次继续补，避免中间被跳过
        # ------------------------------------------------------------------
        date_key = "nav_date" if asset_type == "fund" else "trade_date"
        fetched_dates = {row[date_key] for row in rows if isinstance(row.get(date_key), date)}
        covered = set(fetched_dates) | self._existing_dates(
            table, code, date_key, adjust if table is daily_bars else None, missing
        )
        tail_missing = [d for d in missing if d not in covered]
        latest_in_data = max(fetched_dates) if fetched_dates else None

        # 内部空洞：本次返回覆盖了缺口末尾却漏掉中间日。主源可能对该日无记录
        # 而降级源有（实测 001201 的 2026-10-20：baostock 无、akshare 有 close 14.51）。
        # 只针对缺失日再请求一次，命中即补写——否则水位越过该日就永久不再回补。
        interior = [d for d in tail_missing if latest_in_data is not None and d < latest_in_data]
        proven_absent: set[date] = set()
        if interior:
            gap_start, gap_end = min(interior), max(interior)
            patch_rows: list[dict[str, Any]] = []
            try:
                if asset_type == "fund":
                    patch = self.registry.fetch_fund_nav(code, gap_start, gap_end)
                    patch_rows = [nav.to_row() for nav in patch.navs]
                else:
                    patch_symbol = self._source_symbol(code, asset_type)
                    patch = self.registry.fetch_daily_bars(
                        patch_symbol or code, gap_start, gap_end, asset_type=asset_type, adjust=adjust
                    )
                    if patch_symbol:
                        for bar in patch.bars:
                            bar.code = code
                    patch_rows = self._bar_rows(patch.bars, adjust, asset_type)
            except Exception as exc:  # noqa: BLE001 - 补拉失败不能当作「源确实没有」
                logger.warning(f"{code} 内部缺口 {gap_start}~{gap_end} 定向补拉失败：{exc}")
            else:
                # 只有请求**成功返回**（含返回空）才敢判定这些日子源确实没有；
                # 传输故障时必须保留缺口，否则一次网络抖动就把数据永久判死。
                if patch_rows or patch.no_data:
                    proven_absent = set(interior)
                else:
                    logger.warning(
                        f"{code} 内部缺口 {gap_start}~{gap_end} 定向补拉失败：{patch.error_summary()}"
                    )
            if patch_rows:
                written += self._write_rows(table, patch_rows, conflict)
                result.written = written
                result.fetched += len(patch_rows)
                fetched_dates |= {
                    row[date_key] for row in patch_rows if isinstance(row.get(date_key), date)
                }
                covered |= fetched_dates
                logger.info(f"{code} 内部缺口 {gap_start}~{gap_end} 定向补拉命中 {len(patch_rows)} 行")
            tail_missing = [d for d in missing if d not in covered]
            latest_in_data = max(fetched_dates) if fetched_dates else None

        # 已证实「源确实没有」的内部日不再阻挡水位；其余缺口一律保守处理。
        holes = sorted(proven_absent & set(tail_missing))
        blocking = [d for d in tail_missing if d not in proven_absent]
        hole_note = (
            f"数据源缺 {len(holes)} 个交易日（{holes[0]}~{holes[-1]}），定向补拉仍无记录"
            if holes
            else None
        )

        if not blocking:
            watermark = target
            self._advance_watermark(code, data_type, adjust, watermark, error=None, note=hole_note)
            result.status = "ok"
            result.error = hole_note
            if hole_note:
                logger.warning(f"{code} {hole_note}；水位推进到 {target}")
        elif len(blocking) == 1 and blocking[0] == missing[-1]:
            # 只差**最后一个**交易日：这是数据源正常的披露延迟（例如基金当日净值
            # 要到晚上才更新）。**水位必须停在它之前**：一旦推进到 target，这一天
            # 就再也不会被增量请求，后续交易日入库后会变成永久内部空洞。
            # 用 `last_attempt_at` 做节流，避免同一天内重复请求同一个未披露日。
            watermark = self.calendar.latest_open_on_or_before(
                blocking[0] - timedelta(days=1)
            ) or (blocking[0] - timedelta(days=1))
            note = (
                f"数据源尚未披露 {blocking[0]}（当日数据延迟），水位保持在 {watermark}；"
                "下次重试该日"
            )
            if hole_note:
                note = f"{hole_note}；{note}"
            self._advance_watermark(code, data_type, adjust, watermark, note=note)
            result.status = "ok"
            result.error = note
            logger.info(f"{code} {note}")
        else:
            # 缺尾多天：**水位只能停在第一个未确认缺口的前一天**。
            # 早先这里取 `max(数据内最新日, 首个缺口日)`，一旦存在内部空洞，
            # 水位就会越过空洞直达数据末尾，那些日子从此不再被请求（P0-A 的另一条路径）。
            watermark = self.calendar.latest_open_on_or_before(
                blocking[0] - timedelta(days=1)
            ) or (blocking[0] - timedelta(days=1))
            reason = f"数据未覆盖到 {target}，缺少 {len(blocking)} 个交易日（最新 {blocking[-1]}）"
            if hole_note:
                reason = f"{hole_note}；{reason}"
            result.status = "ok"
            result.error = reason
            self._advance_watermark(code, data_type, adjust, watermark, note=reason)
            logger.warning(f"{code} 数据源缺尾：{reason}；水位保守推进到 {watermark}")

        result.last_date = watermark
        result.watermark = watermark
        result.watermark_advanced = last is None or watermark > last

        logger.debug(
            f"{code} 写入 {written} 行（数据内最新 {latest_in_data}，水位 {watermark}，源 {result.source}）"
        )

    def _existing_dates(
        self,
        table: Any,
        code: str,
        date_key: str,
        adjust: str | None,
        days: Sequence[date],
    ) -> set[date]:
        """库里该标的在给定日期中**真实存在**的日期集合。

        不能用「≤ 最大日期」推断：内部空洞会被误判成已覆盖，水位越过缺失日
        就永久不再回补。实测 2026-10-20 有 66 只标的如此，而数据源确有该日数据。
        查不到时返回空集合（按未覆盖处理，保守推进）。
        """
        if not days:
            return set()
        column = getattr(table.c, date_key)
        stmt = select(column).where(
            table.c.code == code, column >= min(days), column <= max(days)
        )
        if adjust is not None:
            stmt = stmt.where(table.c.adjust == adjust)
        try:
            with self.engine.connect() as conn:
                values = conn.execute(stmt).scalars().all()
        except Exception as exc:  # noqa: BLE001 - 查不到就按未覆盖处理
            logger.debug(f"查询 {code} 已存日期失败（按未覆盖处理）：{exc}")
            return set()
        out: set[date] = set()
        for value in values:
            if isinstance(value, datetime):
                out.add(value.date())
            elif isinstance(value, date):
                out.add(value)
        return out

    # -- 写入辅助 -----------------------------------------------------------

    @staticmethod
    def _bar_rows(
        bars: Iterable[DailyBar], adjust: str, asset_type: str
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for bar in bars:
            row = bar.to_row()
            row["adjust"] = bar.adjust or adjust
            # **写入路径必须显式带 asset_type**：034 已删除列默认值，
            # 漏给会直接因 NOT NULL 报错（刻意 fail-closed），
            # 而不是静默把 ETF/指数量写成 stock。
            row["asset_type"] = asset_type
            rows.append(row)
        return rows

    def _write_rows(self, table: Any, rows: Sequence[dict[str, Any]], conflict: Sequence[str]) -> int:
        """一个标的的写入作为一个事务；行数多时分批（每 batch_size 行 commit）。

        返回**实际新增的行数**：`upsert` 的返回值是受影响行数（含更新），
        不是新增，因此这里用「写入前后按主键计数之差」，
        这样简报里的「写入行数」才是可信的（重复运行显示 0）。
        """
        batch_size = max(1, self.settings.data_sources.batch_size)
        before = self._count_keys(table, rows, conflict)
        try:
            with self.engine.begin() as conn:
                upsert(table, list(rows), conflict, conn=conn, chunk_size=batch_size)
        except Exception:
            logger.exception("批量写入失败，本标的整体回滚")
            raise
        after = self._count_keys(table, rows, conflict)
        return max(0, after - before)

    def _count_keys(self, table: Any, rows: Sequence[dict[str, Any]], conflict: Sequence[str]) -> int:
        """统计这批主键在库里已存在的行数。

        ⚠️ **必须分块**：`tuple_(...).in_([...])` 会生成一个**巨大的嵌套表达式**，
        行数一多 PostgreSQL 就报 `StatementTooComplex: 堆栈深度超过限制`。

        实测踩到：拉全历史时单只股票有 8,671 根日线 →
        `000001` 直接写入失败（`写入 0 行`），而 600519 只有 3,966 根就成功了。
        **历史最长的老股票恰好会失败**——正是周期分析最需要的那批。
        这个错误只影响老股票，很容易被误判成"数据源没数据"。
        """
        keys = {
            tuple(row.get(col) for col in conflict)
            for row in rows
            if all(row.get(col) is not None for col in conflict)
        }
        if not keys:
            return 0
        columns = [getattr(table.c, col) for col in conflict]
        key_list = list(keys)
        # 每块 200 组：200 × 关键列数，远低于任何表达式深度限制
        total = 0
        with self.engine.connect() as conn:
            for start in range(0, len(key_list), 200):
                chunk = key_list[start : start + 200]
                stmt = select(func.count()).select_from(table).where(tuple_(*columns).in_(chunk))
                total += int(conn.execute(stmt).scalar() or 0)
        return total

    # -- sync_state 维护 ----------------------------------------------------

    def _stored_max_date(self, code: str, data_type: str, adjust: str | None) -> date | None:
        """库内该标的已存行情/净值的最大日期（用于禁止水位写回起始日）。"""
        with self.engine.connect() as conn:
            if data_type == "fund_nav":
                value = conn.execute(
                    select(func.max(fund_nav.c.nav_date)).where(fund_nav.c.code == code)
                ).scalar()
            else:
                value = conn.execute(
                    select(func.max(daily_bars.c.trade_date)).where(
                        daily_bars.c.code == code,
                        daily_bars.c.adjust == (adjust or "qfq"),
                    )
                ).scalar()
        return value if isinstance(value, date) else None

    def _should_throttle_disclosure(
        self, state: Mapping[str, Any] | None, target: date, missing: Sequence[date]
    ) -> bool:
        """最后一天未披露时，是否应跳过本轮重复请求。

        只对「唯一缺口正好是目标日」且上次请求留有「尚未披露」说明、且距上次
        请求不足 `disclosure_retry_minutes` 的情况生效。历史回补（目标日早于
        昨天）不节流，避免测试/补数据时被误跳过。
        """
        if not state or len(missing) != 1 or missing[0] != target:
            return False
        if "尚未披露" not in (state.get("last_error") or ""):
            return False
        minutes = self.settings.data_sources.disclosure_retry_minutes
        if minutes <= 0:
            return False
        if target < today() - timedelta(days=1):
            return False
        attempted = state.get("last_attempt_at")
        if isinstance(attempted, str):
            try:
                attempted = datetime.fromisoformat(attempted)
            except ValueError:
                return False
        if not isinstance(attempted, datetime):
            return False
        return datetime.now() - attempted < timedelta(minutes=minutes)

    def _advance_watermark(
        self,
        code: str,
        data_type: str,
        adjust: str,
        watermark: date,
        *,
        error: str | None = None,
        note: str | None = None,
        no_data: bool = False,
    ) -> None:
        """推进水位。成功则清零重试计数。

        `error` 与 `note` 语义严格分开：
        * `error` = **真失败**（网络/解析/写入），累加 `retry_count`；
        * `note` = **成功路径上的留痕说明**（源缺某日、披露延迟），
          写进 `last_error` 供人排查，但 `retry_count = 0`。

        ⚠️ **`retry_count` 必须累加，不能设成常量**。
        早先这里写的是 `retry_count=1`（插入）与 `retry_count=excluded.retry_count`
        （更新），意思是"每次都是 1"——于是计数**永远不增长**，
        `MAX_SYNC_RETRIES` 那把退避闸门**永远打不开**。
        实测后果：北交所 920xxx 有 344 只三源全无数据，
        每天增量同步都要在它们身上白跑约 1.7 小时。

        ⚠️ 反过来，**成功路径也不能累加**。早先「披露延迟」等分支把说明
        当 `error` 传进来，于是天天成功的标的 `retry_count` 一路涨到 3 被
        退避闸门永久跳过（实测 000411 净值卡在 11-13）。
        """
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        reason = error or note
        with self.engine.begin() as conn:
            ins = pg_insert(sync_state).values(
                code=code,
                data_type=data_type,
                adjust=adjust,
                last_date=watermark,
                last_error=reason,
                last_attempt_at=func.now(),
                retry_count=0 if not error else 1,
            )
            ins = ins.on_conflict_do_update(
                index_elements=["code", "data_type", "adjust"],
                set_={
                    # 取两者较大值：水位永不后退（并发/乱序请求下小水位不能覆盖大水位）
                    "last_date": text("GREATEST(COALESCE(sync_state.last_date, :wm), :wm)").bindparams(
                        wm=watermark
                    ),
                    # 无数据时保留上一次真正取到数据的时间，语义更准
                    "last_success_at": (sync_state.c.last_success_at if no_data else text("now()")),
                    "last_error": ins.excluded.last_error,
                    # 真失败才**累加**（而不是重置成 1）；成功（含 note）清零
                    "retry_count": (sync_state.c.retry_count + 1 if error else 0),
                    "last_attempt_at": text("now()"),
                    "updated_at": text("now()"),
                },
            )
            conn.execute(ins)

    def _touch_success(
        self, code: str, data_type: str, adjust: str, watermark: date, *, note: str | None
    ) -> None:
        """没有缺口时只更新心跳，不动水位（避免把水位推到没有数据的地方）。"""
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        with self.engine.begin() as conn:
            ins = pg_insert(sync_state).values(
                code=code,
                data_type=data_type,
                adjust=adjust,
                last_date=watermark,
                last_error=note,
                last_attempt_at=func.now(),
                retry_count=0,
            )
            ins = ins.on_conflict_do_update(
                index_elements=["code", "data_type", "adjust"],
                set_={
                    # 取两者较大值：水位永不后退
                    "last_date": text("GREATEST(COALESCE(sync_state.last_date, :wm), :wm)").bindparams(
                        wm=watermark
                    ),
                    "last_success_at": text("now()"),
                    "last_error": ins.excluded.last_error,
                    "retry_count": 0,
                    "last_attempt_at": text("now()"),
                    "updated_at": text("now()"),
                },
            )
            conn.execute(ins)

    def _apply_no_data_cooling(self, code: str, data_type: str, adjust: str, reason: str) -> None:
        """连续 3 次确认无记录 -> 标记不可用并冷却 30 天。"""
        from sqlalchemy import select as _select

        asset_type = _DATA_TYPE_ASSET.get(data_type)
        until = date.today() + timedelta(days=NO_DATA_COOLDOWN_DAYS)
        try:
            with self.engine.begin() as conn:
                meta = None
                if asset_type:
                    meta = conn.execute(
                        _select(instruments.c.status, instruments.c.list_date).where(
                            (instruments.c.code == code) & (instruments.c.asset_type == asset_type)
                        )
                    ).first()
                conn.execute(
                    text(
                        """
                        UPDATE sync_state
                        SET no_data_streak = no_data_streak + 1,
                            unavailable_until = CASE WHEN no_data_streak + 1 >= :limit THEN :until ELSE unavailable_until END,
                            unavailable_reason = CASE WHEN no_data_streak + 1 >= :limit THEN :reason ELSE unavailable_reason END,
                            observed_status = coalesce(:st, observed_status),
                            observed_list_date = coalesce(:ld, observed_list_date),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE code=:code AND data_type=:dt AND adjust=:adjust
                        """
                    ),
                    {
                        "limit": NO_DATA_COOLDOWN_STREAK,
                        "until": until,
                        "reason": reason[:500],
                        "st": meta[0] if meta else None,
                        "ld": meta[1] if meta else None,
                        "code": code,
                        "dt": data_type,
                        "adjust": adjust,
                    },
                )
                if conn.dialect.name != "sqlite" and asset_type:
                    conn.execute(
                        text(
                            "UPDATE universe SET data_status='unavailable', data_status_reason=:r "
                            "WHERE code=:code AND asset_type=:at"
                        ),
                        {"r": reason[:500], "code": code, "at": asset_type},
                    )
        except Exception as exc:  # noqa: BLE001 - 冷却失败不应阻断同步
            logger.warning(f"{code} 冷却标记失败：{exc}")

    def _reset_no_data_cooling(self, code: str, data_type: str, adjust: str) -> None:
        asset_type = _DATA_TYPE_ASSET.get(data_type)
        try:
            with self.engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE sync_state SET no_data_streak=0, unavailable_until=NULL, "
                        "unavailable_reason=NULL, observed_status=NULL, observed_list_date=NULL, "
                        "updated_at=CURRENT_TIMESTAMP "
                        "WHERE code=:code AND data_type=:dt AND adjust=:adjust"
                    ),
                    {"code": code, "dt": data_type, "adjust": adjust},
                )
                if conn.dialect.name != "sqlite" and asset_type:
                    conn.execute(
                        text(
                            "UPDATE universe SET data_status='ok' "
                            "WHERE code=:code AND asset_type=:at AND data_status='unavailable'"
                        ),
                        {"code": code, "at": asset_type},
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"{code} 冷却状态重置失败：{exc}")

    def _mark_failure(self, code: str, data_type: str, adjust: str, error: str) -> None:
        """失败：只累加 retry_count 与 last_error，**不动水位**（下次会重试这一天）。"""
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        try:
            with self.engine.begin() as conn:
                ins = pg_insert(sync_state).values(
                    code=code,
                    data_type=data_type,
                    adjust=adjust,
                    last_date=None,
                    last_error=error[:2000],
                    last_attempt_at=func.now(),
                    retry_count=1,
                )
                ins = ins.on_conflict_do_update(
                    index_elements=["code", "data_type", "adjust"],
                    set_={
                        "last_error": ins.excluded.last_error,
                        "retry_count": sync_state.c.retry_count + 1,
                        "last_attempt_at": text("now()"),
                        "updated_at": text("now()"),
                    },
                )
                conn.execute(ins)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"记录 {code} 失败状态时又出错了（忽略）：{exc}")

    # -- 任务组装 -----------------------------------------------------------

    def _adjust_for(self, asset_type: str) -> str:
        """复权口径：委托 `adjust_for_asset`（单一真源，M-12）。

        ETF 从 2026-10-23 起按配置口径（默认 qfq）——ETF 有年度分红，
        一律 none 会让除息日在指标上制造假跌。只有指数保持 none。
        存量 ETF 数据还是 none 键：重新同步后自动补 qfq 键
        （`missing_days` 按 (code, adjust) 判增量，会整段重抓一次）。
        """
        from app.config import adjust_for_asset

        return adjust_for_asset(asset_type, self.settings.strategy.adjust)

    def _build_jobs(
        self,
        *,
        only: str | None,
        codes: Sequence[str] | None,
        include_instruments: bool = False,
    ) -> list[tuple[str, str]]:
        """(代码, 资产类型) 任务列表，去重且保持配置顺序。

        Args:
            include_instruments: **把 `instruments` 表里的全部在场标的也纳入**。

                为什么要这个开关：用户要"扩池到全部 A 股"（约 5,500 只）。
                `watchlist` 是"我关注的"，把它塞满 5,500 个代码会让
                `config.yaml` 臃肿到没法手改，而且 `_add_codes` 用
                `yaml.safe_dump` 重写整份文件会**冲掉所有注释**（实测已发生）。

                所以分成两层
                    `watchlist`     = 我关注的（少量，写在 config.yaml）
                    `instruments`   = 全市场名录（大量，写在数据库）

                `--all-stocks` 时从 `instruments` 取全部 `stock`，与 watchlist 合并去重。
        """
        watch = self.settings.watchlist
        groups = {
            "stock": watch.stocks,
            "etf": watch.etfs,
            "fund": watch.funds,
            "index": watch.indices,
        }
        wanted = {normalize_code(c) for c in codes} if codes else None
        jobs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for asset_type, items in groups.items():
            if only and asset_type != only:
                continue
            for code in items:
                code = normalize_code(code)
                if wanted is not None and code not in wanted:
                    continue
                key = (code, asset_type)
                if key in seen:
                    continue
                seen.add(key)
                jobs.append(key)

        # **显式指定的 codes 也要能在 instruments 里解析**。
        #
        # 早先 `_build_jobs` 只遍历 `watchlist`，于是
        # `backfill --codes <不在 watchlist 里的代码>` **静默不生效**：
        # 用户点名要回补 5,225 只，实际只处理了 watchlist 里的 301 只，
        # 而且**不报错、不提示**。
        if wanted is not None and not include_instruments:
            found = {code for code, _ in jobs}
            missing = wanted - found
            if missing:
                from sqlalchemy import select as _select

                with self.engine.connect() as conn:
                    rows = conn.execute(
                        _select(instruments.c.code, instruments.c.asset_type).where(
                            instruments.c.code.in_(sorted(missing)),
                            instruments.c.status == "active",
                        )
                    ).all()
                for code_raw, asset_type_raw in rows:
                    asset_type = str(asset_type_raw)
                    if only and asset_type != only:
                        continue
                    key = (normalize_code(str(code_raw)), asset_type)
                    if key in seen:
                        continue
                    seen.add(key)
                    jobs.append(key)

        if include_instruments:
            # 从 instruments 补全（按类型过滤；状态为 active 才同步）
            from sqlalchemy import select as _select

            with self.engine.connect() as conn:
                rows = conn.execute(
                    _select(instruments.c.code, instruments.c.asset_type).where(
                        instruments.c.status == "active"
                    )
                ).all()
            for code_raw, asset_type_raw in rows:
                asset_type = str(asset_type_raw)
                if only and asset_type != only:
                    continue
                code = normalize_code(str(code_raw))
                if wanted is not None and code not in wanted:
                    continue
                key = (code, asset_type)
                if key in seen:
                    continue
                seen.add(key)
                jobs.append(key)
        elif wanted is None:
            # **执行层标的必须纳入每日自动同步**（P0-E）。
            #
            # 只同步 watchlist 时，持仓 / 在途条件单 / 模拟仓持仓的行情没人推进：
            # 实测 watchlist.stocks 为空 -> 自动链路只覆盖 12 只 -> 5193 只全市场
            # 快照落后 -> 新鲜度 stale -> 计划整月不生成 -> 模拟仓拿不到新推荐。
            # 执行层是几十只的量级（秒级），与「全市场 2 小时」不是一个数量级。
            for code, asset_type in self._execution_layer_codes():
                if only and asset_type != only:
                    continue
                key = (code, asset_type)
                if key in seen:
                    continue
                seen.add(key)
                jobs.append(key)

        # 退市标的只保留历史，不再追加行情（watchlist / 显式 codes 同样适用）。
        # 否则每天都会对退市股重试并反复写 no_data。
        if jobs:
            from sqlalchemy import select as _select

            codes = sorted({c for c, _ in jobs})
            with self.engine.connect() as conn:
                meta_rows = conn.execute(
                    _select(
                        instruments.c.code,
                        instruments.c.asset_type,
                        instruments.c.status,
                        instruments.c.list_date,
                        instruments.c.tradable,
                    ).where(instruments.c.code.in_(codes))
                ).all()
                cool_rows = conn.execute(
                    _select(
                        sync_state.c.code,
                        sync_state.c.data_type,
                        sync_state.c.observed_status,
                        sync_state.c.observed_list_date,
                    ).where(sync_state.c.unavailable_until >= date.today())
                ).all()
            meta = {
                (normalize_code(str(c)), str(t)): (st, ld, tr)
                for c, t, st, ld, tr in meta_rows
            }
            cooling = {(str(c), str(dt)): (st, ld) for c, dt, st, ld in cool_rows}
            kept_jobs: list[tuple[str, str]] = []
            skipped_dead = skipped_cool = skipped_excluded = 0
            for job in jobs:
                info = meta.get(job)
                if info and (info[2] is False or info[0] == "delisted"):
                    skipped_dead += 1
                    continue
                if is_bse_stock(job[0], job[1]):
                    skipped_excluded += 1
                    continue
                snap = cooling.get((job[0], _ASSET_DATA_TYPE.get(job[1], "")))
                if snap and info and snap[0] == info[0] and snap[1] == info[1]:
                    skipped_cool += 1
                    continue
                kept_jobs.append(job)
            if skipped_dead:
                logger.info(f"跳过 {skipped_dead} 个已退市/不可交易标的（只保留历史，不再追加）")
            if skipped_excluded:
                logger.info(f"跳过 {skipped_excluded} 个北交所标的（不参与交易）")
            if skipped_cool:
                logger.info(f"跳过 {skipped_cool} 个冷却中的标的")
            jobs = kept_jobs
        return jobs

    def _source_symbol(self, code: str, asset_type: str) -> str | None:
        """读取 `instruments.extra.source_symbol`（如 1B0016 -> sh000016）。"""
        from json import loads

        from sqlalchemy import select as _select

        try:
            with self.engine.connect() as conn:
                extra = conn.execute(
                    _select(instruments.c.extra).where(
                        (instruments.c.code == code) & (instruments.c.asset_type == asset_type)
                    )
                ).scalar_one_or_none()
        except Exception:  # noqa: BLE001 - 映射缺失不应阻断同步
            return None
        if isinstance(extra, str):
            try:
                extra = loads(extra)
            except ValueError:
                return None
        if isinstance(extra, dict):
            symbol = str(extra.get("source_symbol") or "").strip()
            return symbol or None
        return None

    def _execution_layer_codes(self) -> list[tuple[str, str]]:
        """持仓 ∪ 在途条件单 ∪ 模拟仓持仓 ∪ 模拟仓在途条件单（见模块级同名函数）。"""
        return execution_layer_codes(self.engine)

    # -- 标的登记 -----------------------------------------------------------

    def register_instruments(
        self,
        *,
        fetch_names: bool = False,
        names: Mapping[str, str] | None = None,
        names_by_type: Mapping[str, Mapping[str, str]] | None = None,
    ) -> int:
        """把自选池写入 `instruments`（幂等）。

        Args:
            fetch_names: 是否联网补全中文名。默认 False —— 名称查询要走数据源、
                慢且可能在东财接口不可用时反复重试，**不应该拖慢每次同步**。
                名称通常由 `add-stock` / `add-fund` 时补一次即可；
                已有记录的名称不会被空值覆盖。
            names: 调用方**已经拉好**的 `代码 -> 名称` 映射（优先于前两者）。

                为什么需要这个参数：调用方刚为一批新代码取过名，如果这里再用
                `_known_names()` 从库里找，新代码还没入库 -> 名字丢失 ->
                等于白拉一次；而 `fetch_names=True` 又会**逐只**重新拉全量名录
                （N 次全量查询，实测 80 只要 20 分钟以上）。
                把映射传进来，拉一次、用 N 次。
            names_by_type: **按资产类型分开**的名称映射 `{asset_type: {code: name}}`。

                ⚠️ 优先用这个参数而不是 `names`。原因是**代码空间会冲突**：
                A 股代码是 6 位数字，基金代码也是 6 位数字——
                `000001` 既是"平安银行"（股票）也是"华夏成长混合"（基金）。
                把三类名录合并成一个 dict 时，后拉的那类会覆盖前一类，
                于是 `instruments` 里股票的名字被基金名字污染。实测踩到过：
                平安银行被写成了华夏成长混合。
        """
        rows: list[dict[str, Any]] = []
        watch = self.settings.watchlist
        groups = {
            "stock": watch.stocks,
            "etf": watch.etfs,
            "fund": watch.funds,
            "index": watch.indices,
        }
        provided_flat = dict(names or {})
        provided_typed = {key: dict(value) for key, value in (names_by_type or {}).items()}
        known = self._known_names() if not (fetch_names or provided_flat or provided_typed) else {}
        for asset_type, items in groups.items():
            # 该类专属的名称表优先；没有就退回扁平表（向后兼容）
            typed = provided_typed.get(asset_type)
            for code in items:
                code = normalize_code(code)
                if typed is not None:
                    name = typed.get(code, "")
                elif provided_flat:
                    name = provided_flat.get(code, "")
                elif fetch_names:
                    name = self._lookup_name(code, asset_type)
                else:
                    name = known.get((asset_type, code), "")
                # 指数名称以静态表为准：按代码回读可能拿到同码股票的名字
                # （000905 = 中证500 / 厦门港务）。静态表只有 6 个常用指数，
                # 名称固定，比库里的行可靠。
                if asset_type == "index":
                    from app.config import INDEX_NAMES

                    name = INDEX_NAMES.get(code) or name
                row: dict[str, Any] = {
                    "code": code,
                    "asset_type": asset_type,
                    "market": self._market_of(code, asset_type),
                    "status": "active",
                }
                # 名称未知时不要写入空串，避免把已有的名称覆盖掉
                if name:
                    row["name"] = name
                    # F-TB3：名称推断主题标签，写 instruments.theme/theme_source，
                    # 让 concentration 的主题去重真正生效（不再恒 NULL 退化）。
                    # 名称推断是启发式，落 theme_source='keyword' 以便报表区分。
                    try:
                        from app.data.universe import infer_theme

                        theme, theme_source = infer_theme(code, name)
                        if theme:
                            row["theme"] = theme
                            row["theme_source"] = theme_source
                    except Exception as exc:  # noqa: BLE001 - 主题推断失败绝不影响登记
                        logger.debug(f"主题推断失败（忽略）{code}: {exc}")
                rows.append(row)
        if not rows:
            return 0
        with self.engine.begin() as conn:
            upsert(instruments, rows, ["code", "asset_type"], conn=conn)
        logger.info(f"已登记 {len(rows)} 个标的到 instruments 表（fetched_names={fetch_names}）")
        # F-TB3：存量 instruments 若名称已知但 theme 仍 NULL，补打主题标签。
        try:
            from app.data.universe import backfill_instrument_themes

            backfill_instrument_themes(self.settings)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"存量主题回填失败（忽略）：{exc}")
        return len(rows)

    def _known_names(self) -> dict[tuple[str, str], str]:
        """读取库里已有的名称，**按 (asset_type, code) 区分**。

        为什么不能只按 code：A 股 / 基金 / 指数共用 6 位代码空间，
        `000905` 既是"中证500"（指数）也是"厦门港务"（股票）。
        早先返回扁平 dict，最后一次写入的名字会覆盖其它类型——
        实测指数行被写成"厦门港务"，行情页下拉框与标题都显示错误名称。
        （`register_instruments(names_by_type=...)` 的 docstring 早就警告过
        这个坑，但 `_known_names` 自己又踩了一遍。）

        名称来源：
          1. `instruments` 自身（按类型）；
          2. `universe` 名录补缺（ETF 有"沪深300ETF华泰柏瑞"这类完整名）；
          3. 指数在 `register_instruments` 里用 `INDEX_NAMES` 静态兜底。
        """
        known: dict[tuple[str, str], str] = {}
        try:
            with self.engine.connect() as conn:
                rows = conn.execute(
                    select(
                        instruments.c.code,
                        instruments.c.asset_type,
                        instruments.c.name,
                    ).where(instruments.c.name.isnot(None))
                ).all()
                for code, asset_type, name in rows:
                    if name:
                        known[(str(asset_type), str(code))] = str(name)
                # universe 只补缺、不覆盖：它可能比 instruments 更新，但 instruments
                # 里用户手工改过的名字（如果有）应当保留。
                try:
                    extra = conn.execute(
                        text(
                            "SELECT code, asset_type, name FROM universe "
                            "WHERE name IS NOT NULL AND name <> ''"
                        )
                    ).all()
                except Exception as exc:  # noqa: BLE001 - universe 可能还没建
                    logger.debug(f"读取 universe 名称失败（忽略）：{exc}")
                    extra = []
                for code, asset_type, name in extra:
                    known.setdefault((str(asset_type), str(code)), str(name))
        except Exception as exc:  # noqa: BLE001 - 表可能还没建
            logger.debug(f"读取已有标的名称失败（忽略）：{exc}")
        return known

    def _lookup_name(self, code: str, asset_type: str) -> str:
        """尽量取中文名；失败就用代码占位（不阻断流程）。"""
        if asset_type == "index":
            from app.config import INDEX_NAMES

            return INDEX_NAMES.get(code, code)
        for source in self.registry.available(asset_type=asset_type):
            try:
                name = source.fetch_name(code, asset_type=asset_type)
                if name:
                    return name
            except Exception:  # noqa: BLE001
                continue
        return code

    @staticmethod
    def _market_of(code: str, asset_type: str) -> str:
        if asset_type == "fund":
            return "OF"
        if asset_type == "index":
            return "SH" if code.startswith("000") else "SZ"
        if asset_type == "etf":
            # ETF 按代码段判交易所（51/56/58=沪，15/16=深）。落到下面的个股
            # 兜底会把所有沪市 ETF 判成 SZ——实测 510300/510500 就被登记成 SZ。
            from app.data.etf_backfill import exchange_of

            prefix = exchange_of(code)
            if prefix is not None:
                return prefix.upper()
        if code.startswith(("6", "9")):
            return "SH"
        if code.startswith(("4", "8")):
            return "BJ"
        return "SZ"


# ---------------------------------------------------------------------------
# 对外便捷函数
# ---------------------------------------------------------------------------


def register_all_stocks(settings: AppSettings | None = None) -> int:
    """把**全部 A 股名录**登记进 `instruments`（不碰 config.yaml）。

    为什么单独一个函数，而不是复用 `register_instruments`
    ---------------------------------------------------
    `register_instruments` 读的是 `watchlist`（"我关注的"）。要覆盖全 A 股
    （约 5,500 只）有两条路：

        1. 把 5,500 个代码写进 `config.yaml` 的 `watchlist.stocks`
           ❌ 会把配置文件撑到几万行、没法手改；而且 `_add_codes` 用
              `yaml.safe_dump` **重写整份文件**，会**冲掉所有注释**——
              实测已经发生过一次，用户的解释性注释全部丢失。

        2. 名录进数据库（`instruments`），`watchlist` 只留"我关注的"
           ✅ 本函数走这条路。同步时用 `sync --all-stocks` 从 `instruments`
              取全部标的，两层各司其职。

    Returns:
        写入/更新的股票行数。
    """
    from app.config import load_settings

    settings = settings or load_settings()
    synchronizer = DataSynchronizer(settings)
    items = synchronizer.registry.fetch_instruments("stock")
    if not items:
        return 0

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        code = normalize_code(getattr(item, "code", "") or "")
        if not code or code in seen:
            continue
        seen.add(code)
        row: dict[str, Any] = {
            "code": code,
            "asset_type": "stock",
            "market": synchronizer._market_of(code, "stock"),
            "status": "active",
        }
        name = getattr(item, "name", "") or ""
        if name:
            row["name"] = name
        rows.append(row)

    if not rows:
        return 0
    with synchronizer.engine.begin() as conn:
        total = 0
        for chunk in _chunks(rows, 500):
            total += upsert(instruments, chunk, ["code", "asset_type"], conn=conn)
    logger.info(f"已登记全部 A 股名录：{len(rows)} 只（写入 {total} 行）")
    return len(rows)


def _chunks(rows: Sequence[dict[str, Any]], size: int) -> Iterable[list[dict[str, Any]]]:
    """把行列表切成固定大小的块（避免单条 SQL 过大）。"""
    buffer: list[dict[str, Any]] = []
    for row in rows:
        buffer.append(row)
        if len(buffer) >= size:
            yield buffer
            buffer = []
    if buffer:
        yield buffer


def execution_layer_codes(engine: Engine) -> list[tuple[str, str]]:
    """执行层标的：持仓 ∪ 在途条件单 ∪ 模拟仓持仓 ∪ 模拟仓在途条件单。

    这些标的的**最新日线/净值直接决定触发价、止损、止盈与数量**，
    不能依赖「用户恰好把它加进 watchlist」。新鲜度硬闸与每日同步范围共用这一份名单，
    避免两处各抄一套口径。查不到就返回空（不阻断同步、不让横幅 500）。
    """
    from app.models import portfolio, sim_advice_order, sim_position, trade_plan

    queries = [
        select(portfolio.c.code, portfolio.c.asset_type).where(portfolio.c.shares > 0),
        select(trade_plan.c.code, trade_plan.c.asset_type).where(trade_plan.c.status == "pending"),
        select(sim_position.c.code, sim_position.c.asset_type).where(sim_position.c.shares > 0),
        select(sim_advice_order.c.code, sim_advice_order.c.asset_type).where(
            sim_advice_order.c.status == "pending"
        ),
    ]
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    try:
        with engine.connect() as conn:
            for stmt in queries:
                for code_raw, asset_type_raw in conn.execute(stmt).all():
                    code = normalize_code(str(code_raw or ""))
                    asset_type = str(asset_type_raw or "stock")
                    if not code or asset_type not in ("stock", "etf", "fund", "index"):
                        continue
                    key = (code, asset_type)
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append(key)
    except Exception as exc:  # noqa: BLE001 - 表还没建/查询失败都不该阻断调用方
        logger.debug(f"读取执行层标的失败：{exc}")
        return []
    return out


def sync_watchlist(
    settings: AppSettings | None = None,
    *,
    as_of: date | None = None,
    only: str | None = None,
    codes: Sequence[str] | None = None,
    force: bool = False,
    register: bool = False,
    since: date | None = None,
    all_instruments: bool = False,
    should_stop: Any = None,
    on_progress: Any = None,
    reset_backoff: bool = False,
) -> SyncReport:
    """同步自选池（CLI / 调度器 / 启动补全都走它）。

    Args:
        since: 历史起点下限（批量扩池时压到 2 年，见 `sync_all`）。
        all_instruments: 连 `instruments` 表里的全部在场标的一起同步
            （`--all-stocks` 用它覆盖全 A 股，不必把 5,500 个代码塞进 config）。
        should_stop: 逐只检查的停止回调（Web「立即刷新数据」按钮用）。
        on_progress: 逐只心跳回调 `(index, total, code)`（同上，页面显示进度）。
            两个参数只是**透传给 `sync_all`**，不传时行为与以前完全一致。
    """
    from app.config import load_settings

    settings = settings or load_settings()
    synchronizer = DataSynchronizer(settings)
    if register and not all_instruments:
        # 默认不联网取名称，避免每次同步都被名称查询拖慢。
        # `all_instruments` 模式下 instruments 已经由 register_all_stocks 填好，
        # 再跑一次 register_instruments 只会写 watchlist 那几百条，纯属浪费。
        synchronizer.register_instruments(fetch_names=False)
    return synchronizer.sync_all(
        as_of=as_of,
        only=only,
        codes=codes,
        force=force,
        since=since,
        all_instruments=all_instruments,
        should_stop=should_stop,
        on_progress=on_progress,
        reset_backoff=reset_backoff,
    )


def backfill(
    settings: AppSettings | None = None,
    *,
    start: date | None = None,
    end: date | None = None,
    only: str | None = None,
    codes: Sequence[str] | None = None,
    should_stop: Any = None,
    on_progress: Any = None,
) -> SyncReport:
    """全量回补：从 start（默认配置的 start_date）重新拉取到 end（默认目标交易日）。

    用于首次运行或修复历史数据。定期运行同样幂等。

    Args:
        should_stop: 逐只检查的停止回调（见 `sync_all`）。
        on_progress: 逐只心跳回调 `(index, total, code)`（见 `sync_all`）。
    """
    from app.config import load_settings

    settings = settings or load_settings()
    if start is not None:
        settings = settings.model_copy(update={"start_date": start.isoformat()})
    synchronizer = DataSynchronizer(settings)
    synchronizer.register_instruments()
    return synchronizer.sync_all(
        as_of=end,
        only=only,
        codes=codes,
        force=True,
        should_stop=should_stop,
        on_progress=on_progress,
    )


def update_sync_state_error(engine: Engine, code: str, data_type: str, adjust: str, error: str) -> None:
    """外部工具函数：只更新错误信息与重试计数。"""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    with engine.begin() as conn:
        ins = pg_insert(sync_state).values(
            code=code, data_type=data_type, adjust=adjust, last_error=error[:2000], retry_count=1
        )
        ins = ins.on_conflict_do_update(
            index_elements=["code", "data_type", "adjust"],
            set_={
                "last_error": ins.excluded.last_error,
                "retry_count": sync_state.c.retry_count + 1,
                "updated_at": text("now()"),
            },
        )
        conn.execute(ins)


def deepen_stock_history(
    settings: AppSettings | None = None,
    *,
    target_start: date | None = None,
    codes: Sequence[str] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    should_stop: Any = None,
    on_progress: Any = None,
) -> tuple[list[str], SyncReport | None]:
    """把股票的日线**向前补深**到 `target_start`（默认配置的 `start_date`）。

    为什么需要单独一个函数
    ----------------------
    增量同步的水位是**向前**的（"已同步到 2026-10-16"），它永远不会回头补
    更早的数据。扩全 A 股时为了省时间用了 `--since 2024-10-01`，
    于是每只只有约 2 年数据。

    而**周期股需要更长历史**：钢铁、煤炭、航运的完整周期约 5-8 年。
    只给 2 年，可能整段都落在同一个周期位置——选出来的"强势股"
    只是周期高位，用户的原话正是「时间越长胜率越高」。

    **拉全历史不额外花时间（实测）**
    -------------------------------
    早先以为"历史越长越慢"，按数据量线性估时，那是**错的**：
    一次 HTTP 请求无论返回 2,000 行还是 6,000 行，瓶颈都在网络往返。

        600519 茅台  全历史 6,022 根 8.9 秒  |  2018起 2,130 根 9.0 秒
        600019 宝钢  全历史 6,108 根 9.4 秒  |  2018起 2,130 根 8.3 秒
        601088 神华  全历史 4,544 根 8.7 秒  |  2018起 2,120 根 9.3 秒

    所以默认直接拉到「有数据以来」（`FULL_HISTORY_START`），
    代价只是数据库体积（约 860 万行 → 2,600 万行，1.9 GB → 5-6 GB）。

    怎么做到"只补缺的、不重复劳动"
    ------------------------------
    两条判据一起用：

    1. **看数据本身**：最早的日线若晚于目标起点，说明还没补深。
       补完后 `min(trade_date)` 前移，自然从列表里消失。

    2. **看尝试标记**：上市晚于目标起点的股票（如 2020 年上市的），
       它的最早日线**永远**晚于 1990，判据 1 会把它一直算作"待补深"，
       于是**每次运行都白抓一遍**。所以补完一次就往 `sync_state` 写一条
       `data_type='stock_deepen'`、`last_date=本次目标起点` 的标记：
       只要"已尝试的起点 <= 本次目标起点"，就不再重抓。

       要往更早推（比如以后想扩到上市日），传一个更早的 `target_start`
       即可让标记失效——语义是"这个深度还没试过"。

    Args:
        target_start: 目标起点；None = `FULL_HISTORY_START`（1990-01-01）。
        codes: 只补指定代码；None = 全部待补深的股票。
        limit: 本次最多补多少只（分批跑用）。
        dry_run: 只算出"要补哪些"，**不联网**。CLI 的 `--dry-run` 用它，
            保证预览与实际执行走**同一份判据**（否则预览说 2115 只、
            实跑却是 5233 只，这种不一致会让人误判工作量）。

        should_stop: 可选回调，返回 True 时**在当前这一批结束后**停止。
            不强杀的原因：杀在中间可能留下写了一半的批次，
            而这个函数本来就是分批提交的，等在批边界退出最干净。
        on_progress: 可选回调 `(已完成, 总数)`，每批调用一次。
            Web 任务用它写心跳，页面才能区分"跑得慢"和"卡死了"。

    Returns:
        (本次要补的代码列表, 同步简报)。列表为空或 dry_run 时简报为 None。
    """
    from app.config import load_settings
    from app.db import read_df

    settings = settings or load_settings()
    engine = get_engine(settings)
    target = target_start or FULL_HISTORY_START
    # **容差**：目标起点若恰好是休市日（元旦），实际首个交易日会晚一天。
    # 不比容差的话，**已经补全的股票也会被算成待补深**
    # （实测：target=2018-01-01 而首个交易日是 2018-01-02，
    #  于是 max(bars)=2622 的老股票也被纳入了）。
    threshold = target + timedelta(days=10)

    frame = read_df(
        text(
            """
            SELECT b.code, min(b.trade_date) AS first_day, count(*) AS bars
            FROM daily_bars b
            JOIN instruments i ON i.code = b.code AND i.asset_type = 'stock'
            WHERE i.status = 'active'
              -- **必须限定行情归属**：000905 的 none 行是指数（起于 2005），
              -- 不限定会把股票序列（qfq，起于 2024-10）误判成"已够深"，
              -- 于是永远不再补深，选股拿到的是 6,000 量级的指数价。
              AND b.asset_type = 'stock'
            GROUP BY b.code
            -- **数据本身已经证明够深的不必再抓**。
            --
            -- 实测事故：250 只已经拉到 1991 年的股票被反复重抓，
            -- 因为它们没有「已尝试」标记（上一轮旧代码拉完就崩了），
            -- 而 `ORDER BY bars DESC` 让它们永远排在最前面。
            -- 结果任务一直在这 250 只上打转，`已补深` 的数字一动不动。
            --
            -- 判据：起点早于 `FULL_HISTORY_PROOF_START`(2018-01-01)
            -- 只可能来自 1990 起点那次成功的回填。
            -- 注意用 `>=`：起点正好 2018-01-02 的是**还没补**的。
            HAVING min(b.trade_date) > :threshold
               AND min(b.trade_date) >= :proof_start
               AND NOT EXISTS (
                   SELECT 1 FROM sync_state s
                   WHERE s.code = b.code
                     AND s.data_type = :marker_type
                     AND s.last_date <= :target
               )
            ORDER BY bars DESC, b.code
            """
        ),
        {
            "threshold": threshold,
            "proof_start": FULL_HISTORY_PROOF_START,
            "target": target,
            "marker_type": DEEPEN_MARKER_TYPE,
        },
        engine=engine,
    )
    wanted = {normalize_code(c) for c in codes} if codes else None
    todo = [
        str(row["code"])
        for row in (frame.to_dict("records") if not frame.empty else [])
        if wanted is None or str(row["code"]) in wanted
    ]
    if limit:
        todo = todo[: max(0, int(limit))]
    if not todo:
        return [], None
    if dry_run:
        return todo, None

    logger.info(
        f"[加深历史] {len(todo)} 只股票的日线起点晚于 {target}，开始向前回补"
        f"（单只约 9 秒，总计约 {len(todo) * 9 / 3600:.1f} 小时）"
    )

    # **分批回填 + 每批写标记**。
    #
    # 为什么不一次性跑完再写标记：补深要十几个小时，中断概率很高。
    # 如果标记只在全部完成后写，中断一次就全丢，下次又从零翻一遍
    # （实测 1,000+ 只上市晚的股票会被反复重抓）。
    # 分批后最多丢 `DEEPEN_BATCH` 只的标记重做，代价可以忽略。
    done: list[str] = []
    last_report: SyncReport | None = None
    for start in range(0, len(todo), DEEPEN_BATCH):
        if should_stop is not None and should_stop():
            logger.info(f"[加深历史] 收到停止请求，已处理 {len(done)} 只")
            break
        chunk = todo[start : start + DEEPEN_BATCH]

        # **把停止检查与心跳逐只往下传**，不要只停在这一层的"每批"。
        #
        # 一层一批是 210 只 ≈ 50 分钟。只在批边界检查的话：
        #   * 用户点「停止」要等快一小时才生效，观感是"按钮没反应"
        #   * 心跳 50 分钟才更新一次，页面必然误报"很久没进展"，
        #     而真正的卡死也看不出来（实测就这样卡了一整晚）
        # 往下传之后，单只（秒级）就会检查一次、回一次心跳。
        total_todo = len(todo)
        batch_progress = None
        if on_progress is not None:
            offset = len(done)

            # 用默认参数**绑死**偏移量：否则闭包会捕获循环变量，
            # 一旦回调被延后调用就会算错进度（B023 也是这个原因）。
            def batch_progress(index: int, total: int, code: str, _offset=offset, _total=total_todo) -> None:
                try:
                    on_progress(_offset + index, _total, code)
                except Exception as exc:  # noqa: BLE001 - 心跳失败不该中断补深
                    logger.debug(f"[加深历史] 心跳回调失败：{exc}")

        last_report = backfill(
            settings,
            start=target,
            codes=chunk,
            should_stop=should_stop,
            on_progress=batch_progress,
        )

        # **只给"真的处理过"的代码打标记**。
        #
        # 这是个隐蔽的正确性陷阱：`backfill(should_stop=...)` 可能在**批中途**
        # 就退出了（用户点停止 / 看门狗介入）。如果这时把整批 `chunk` 都标记，
        # 那些还没跑到的股票会被记成"已尝试"，
        # 于是**以后每次查待补深都把它们排除掉**——数据永远补不上，
        # 而且不会报错、不会提示，只是那几只的周期位置一直算不出来。
        #
        # 从 `report.results` 取实际处理过的代码，才是准的。
        processed = [r.code for r in last_report.results] if last_report is not None else []
        if processed:
            _mark_deepened(engine, processed, target)
            done.extend(processed)

        logger.info(
            f"[加深历史] 进度 {len(done)}/{len(todo)}"
            f"（{(len(done) / len(todo) * 100) if todo else 0:.1f}%）"
            f"，本批实际处理 {len(processed)}/{len(chunk)} 只"
        )
        # 批结束再补一次汇总心跳（覆盖"这只立即完成、没触发逐只回调"的情况）
        if on_progress is not None:
            try:
                on_progress(len(done), len(todo), "")
            except Exception as exc:  # noqa: BLE001 - 回调出错不该中断补深
                logger.debug(f"[加深历史] 进度回调失败：{exc}")
    return done, last_report


def _mark_deepened(engine: Engine, codes: Sequence[str], target: date) -> None:
    """给已尝试补深的代码打标记（写进 `sync_state`）。

    **没有这个标记就会每次重抓全部股票**：上市晚于目标起点的股票
    （如 2020 年上市、而目标起点是 1990）最早日线永远晚于起点，
    永远被算作"待补深"。实测全 A 股里有 1,000+ 只属于这种情况，
    每次白跑约 2.5 小时。

    ⚠️ **必须去重**。实测事故：同一批里出现了重复代码，导致
    PostgreSQL 报

        CardinalityViolation: ON CONFLICT DO UPDATE command
        cannot affect row a second time

    这不是"某个数据写坏了"那么轻——标记写不进去，下一轮就**重新选中同一批**，
    于是任务永远在同样这几十只上打转：界面上看着一直在跑，
    `已补深` 的数字却一动不动。

    标记同一只股票两次本身没有任何意义（幂等），
    所以这里直接去重，而不是去追查重复从哪来。
    """
    if not codes:
        return
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    # 去重并保持稳定顺序（顺序只影响日志可读性）
    unique_codes = list(dict.fromkeys(str(c) for c in codes))
    if len(unique_codes) != len(codes):
        logger.warning(
            f"[加深历史] 待标记代码里有重复（{len(codes)} -> {len(unique_codes)}），"
            "已去重（重复会让 ON CONFLICT 报 CardinalityViolation，进而卡死循环）"
        )

    rows = [
        {
            "code": code,
            "data_type": DEEPEN_MARKER_TYPE,
            "adjust": "qfq",
            "last_date": target,
            "retry_count": 0,
        }
        for code in unique_codes
    ]
    with engine.begin() as conn:
        for chunk in _chunks(rows, 500):
            ins = pg_insert(sync_state).values(chunk)
            ins = ins.on_conflict_do_update(
                index_elements=["code", "data_type", "adjust"],
                set_={
                    # 取更早的：记录了"最深试过哪里"
                    "last_date": text("LEAST(COALESCE(sync_state.last_date, :t), :t)").bindparams(t=target),
                    "updated_at": text("now()"),
                },
            )
            conn.execute(ins)
    logger.info(f"[加深历史] 已给 {len(unique_codes)} 只打上『补深已尝试至 {target}』标记")


__all__ = [
    "CodeSyncResult",
    "SyncReport",
    "DataSynchronizer",
    "sync_watchlist",
    "execution_layer_codes",
    "backfill",
    "deepen_stock_history",
    "register_all_stocks",
    "update_sync_state_error",
]
