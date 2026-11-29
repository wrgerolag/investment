"""交易日历：本地缓存 + 数据源兜底 + 自动补全。

为什么需要它
------------
「启动补全」的核心是算出 `(last_date, today]` 之间**真正的交易日**，
只补这些天，而不是按自然日拉数据（会浪费大量请求且污染数据）。

数据来源优先级
--------------
1. 本地 `trade_calendar` 表（持久化，程序重启后仍在）
2. 数据源（AKShare `tool_trade_date_hist_sina`，被多个源共享）
3. 兜底：周一至周五视为交易日（并标记为「估计值」，日志给出警告）

存储策略
--------
把区间内**每一天**都落库（交易日 is_open=True，其余 False），
这样「表里没有这一天」= 「尚未同步」，语义无歧义；
否则无法区分「周末」和「数据没拉到」。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models import trade_calendar
from app.utils.retry import GLOBAL_LIMITER, SourceError, retry_call

#: 日历最多向前推算的天数（防止一次拉太多）
MAX_FILL_DAYS = 365 * 3


def _to_date(value: Any) -> date | None:
    """兼容 date / datetime / str / pandas.Timestamp。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"nan", "nat", "none"}:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10] if fmt != "%Y%m%d" else text[:8], fmt).date()
        except ValueError:
            continue
    return None


def iter_days(start: date, end: date) -> list[date]:
    """闭区间 [start, end] 的所有自然日。"""
    if end < start:
        return []
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


# ---------------------------------------------------------------------------
# 数据源：交易日历
# ---------------------------------------------------------------------------


def fetch_trade_calendar_akshare() -> list[date]:
    """从 AKShare 拉取历史交易日列表（新浪源，字段名随版本变动，做多重兼容）。"""
    import akshare as ak

    frame = retry_call(
        ak.tool_trade_date_hist_sina,
        limiter=GLOBAL_LIMITER,
        what="tool_trade_date_hist_sina",
    )
    if frame is None or len(frame) == 0:
        raise SourceError("tool_trade_date_hist_sina 返回空")
    column = None
    for candidate in ("trade_date", "trade_date_hist", "日期", frame.columns[0]):
        if candidate in frame.columns:
            column = candidate
            break
    days = [_to_date(v) for v in frame[column].tolist()]
    return sorted({d for d in days if d is not None})


#: 离线日历缓存文件（由 scripts/build_calendar_cache.py 生成）
LOCAL_CALENDAR_FILE = Path(__file__).resolve().parent.parent.parent / "data" / "trade_calendar.txt"


def fetch_trade_calendar_local(path: Path | None = None) -> list[date]:
    """从离线缓存文件读取交易日（数据源全部不可达时的兜底）。"""
    target = Path(path) if path else LOCAL_CALENDAR_FILE
    if not target.is_file():
        raise SourceError(f"离线日历文件不存在：{target}")
    days: list[date] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        parsed = _to_date(text)
        if parsed is not None:
            days.append(parsed)
    if not days:
        raise SourceError(f"离线日历文件为空：{target}")
    return sorted(set(days))


#: 数据源注册表：源名 -> 拉取函数（可测试时替换）
CALENDAR_FETCHERS: dict[str, Any] = {
    "akshare": fetch_trade_calendar_akshare,
    "local": fetch_trade_calendar_local,
}

#: 自动补全时依次尝试的顺序
CALENDAR_FETCH_ORDER: tuple[str, ...] = ("akshare", "local")


# ---------------------------------------------------------------------------
# TradingCalendar
# ---------------------------------------------------------------------------


class TradingCalendar:
    """交易日历对象：内存查询 + 可选持久化。"""

    def __init__(
        self,
        open_days: Iterable[date] | None = None,
        *,
        closed_known: Iterable[date] | None = None,
        source: str = "unknown",
        engine: Engine | None = None,
    ) -> None:
        self._open: set[date] = set(open_days or ())
        self._closed: set[date] = set(closed_known or ())
        self.source = source
        self.engine = engine
        self._complete = False  # 是否已覆盖到「今天」

    # -- 基础 ---------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._open)

    def __contains__(self, day: date) -> bool:
        return day in self._open

    @property
    def open_days(self) -> list[date]:
        return sorted(self._open)

    @property
    def min_date(self) -> date | None:
        return min(self._open) if self._open else None

    @property
    def max_date(self) -> date | None:
        return max(self._open) if self._open else None

    @property
    def is_complete(self) -> bool:
        """日历是否已被验证覆盖到今天（否则「未来是否为交易日」是估计值）。"""
        return self._complete

    def add_open_days(self, days: Iterable[date], *, source: str | None = None) -> None:
        for day in days:
            self._open.add(day)
            self._closed.discard(day)
        if source:
            self.source = source

    def add_closed_days(self, days: Iterable[date]) -> None:
        for day in days:
            self._closed.add(day)
            self._open.discard(day)

    # -- 查询 ---------------------------------------------------------------

    def is_trading_day(self, day: date) -> bool:
        """是否交易日。

        判定顺序（越靠前越权威）：
        1. 在已知交易日集合里 -> 是
        2. 在已知休市集合里 -> 否
        3. 落在已覆盖区间内但都不在 -> **否**（表里存的是全量日期，
           所以"区间内查不到"就等于休市）
        4. 超出已覆盖区间 -> 按「周一至周五」估计；
           此时 `is_complete` 为 False，调用方应知道这是估计值。

        注意：`ensure_coverage()` / `persist()` 会把区间内**每一天**都落库
        （交易日 is_open=True，其余 False），因此正常运行时第 3 条总是成立，
        不会退化到第 4 条的估计。
        """
        if day in self._open:
            return True
        if day in self._closed:
            return False
        if self._open and self.min_date is not None and self.min_date <= day <= (self.max_date or day):
            return False
        return day.weekday() < 5

    def is_known(self, day: date) -> bool:
        """该日期的开/休市是否已有**确定**结论（而非工作日估计）。"""
        if day in self._open or day in self._closed:
            return True
        return bool(self._open and self.min_date is not None and self.min_date <= day <= (self.max_date or day))

    def trading_days(self, start: date, end: date) -> list[date]:
        """闭区间 [start, end] 内的交易日。"""
        if end < start:
            return []
        return [d for d in iter_days(start, end) if self.is_trading_day(d)]

    def count(self, start: date, end: date) -> int:
        return len(self.trading_days(start, end))

    def prev_trading_day(self, day: date) -> date | None:
        """上一个交易日（严格早于 day；非交易日时返回其之前最近交易日）。"""
        candidates = [d for d in self._open if d < day]
        if candidates:
            return max(candidates)
        # 日历里没有，回退逐日回溯（最多 30 天）
        probe = day - timedelta(days=1)
        for _ in range(30):
            if self.is_trading_day(probe):
                return probe
            probe -= timedelta(days=1)
        return None

    def next_trading_day(self, day: date) -> date | None:
        """下一个交易日（严格晚于 day）。"""
        candidates = [d for d in self._open if d > day]
        if candidates:
            return min(candidates)
        probe = day + timedelta(days=1)
        for _ in range(30):
            if self.is_trading_day(probe):
                return probe
            probe += timedelta(days=1)
        return None

    def latest_open_on_or_before(self, day: date) -> date | None:
        """不晚于 day 的最近交易日（今天不是交易日时取上一个交易日）。"""
        if self.is_trading_day(day):
            return day
        return self.prev_trading_day(day)

    # -- 持久化 -------------------------------------------------------------

    def persist(self, start: date, end: date, *, engine: Engine | None = None) -> int:
        """把 [start, end] 内确认的日期写入 `trade_calendar`。"""
        eng = engine or self.engine
        if eng is None:
            raise RuntimeError("persist 需要 engine")

        rows = [
            {
                "trade_date": day,
                "is_open": self.is_trading_day(day),
                "source": self.source,
            }
            for day in iter_days(start, end)
            if self.is_known(day)
        ]
        if not rows:
            return 0

        total = 0
        for start_idx in range(0, len(rows), 1000):
            batch = rows[start_idx : start_idx + 1000]
            stmt = pg_insert(trade_calendar).values(batch)
            stmt = stmt.on_conflict_do_update(
                index_elements=["trade_date"],
                set_={
                    "is_open": stmt.excluded.is_open,
                    "source": stmt.excluded.source,
                },
            )
            from app.db import transaction

            with transaction(eng) as conn:
                total += conn.execute(stmt).rowcount or 0
        logger.debug(f"交易日历已落库 {total} 天（{start} ~ {end}）")
        return total

    # -- 构造 ---------------------------------------------------------------

    @classmethod
    def from_database(cls, engine: Engine, *, today: date | None = None) -> TradingCalendar:
        """从 `trade_calendar` 表加载（表不存在/为空时返回空日历）。"""
        from app.db import table_exists

        cal = cls(engine=engine)
        if not table_exists("trade_calendar", engine=engine):
            return cal
        with engine.connect() as conn:
            rows = conn.execute(
                select(trade_calendar.c.trade_date, trade_calendar.c.is_open)
            ).all()
        for trade_date, is_open in rows:
            day = _to_date(trade_date)
            if day is None:
                continue
            (cal._open if is_open else cal._closed).add(day)
        if cal._open:
            reference = today or date.today()
            # 已覆盖到参考日 -> 日历可用；未来日期不再靠猜
            cal._complete = (cal.max_date or reference) >= reference
            sources = set()
            with engine.connect() as conn:
                sources = {
                    s
                    for (s,) in conn.execute(
                        select(trade_calendar.c.source).distinct()
                    ).all()
                    if s
                }
            cal.source = ",".join(sorted(sources)) or "database"
        return cal

    @classmethod
    def from_days(cls, days: Iterable[date], *, source: str = "provided") -> TradingCalendar:
        return cls(days, source=source, closed_known=None)

    @classmethod
    def from_fetcher(cls, source: str = "akshare") -> TradingCalendar:
        """从指定数据源拉取。"""
        fetcher = CALENDAR_FETCHERS.get(source)
        if fetcher is None:
            raise SourceError(f"未知的日历数据源：{source}，可用：{sorted(CALENDAR_FETCHERS)}")
        days = fetcher()
        cal = cls(days, source=source)
        cal._complete = bool(days) and (cal.max_date or date.min) >= date.today() - timedelta(days=1)
        return cal

    @classmethod
    def from_first_available(cls, order: Iterable[str] = CALENDAR_FETCH_ORDER) -> TradingCalendar:
        """按顺序尝试多个来源，取第一个成功的（数据源 -> 离线文件）。"""
        errors: list[str] = []
        for name in order:
            try:
                cal = cls.from_fetcher(name)
                if len(cal) and cal.max_date and cal.max_date >= date.today() - timedelta(days=1):
                    return cal
                errors.append(f"{name}: 数据过期（最新 {cal.max_date}）")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
                logger.debug(f"日历来源 {name} 不可用：{exc}")
        raise SourceError(f"所有日历来源均失败：{'; '.join(errors)}")

    # -- 自动补全 -----------------------------------------------------------

    def ensure_coverage(
        self,
        start: date,
        end: date,
        *,
        source: str = "akshare",
        engine: Engine | None = None,
        persist: bool = True,
    ) -> TradingCalendar:
        """确保 [start, end] 的日历已知。

        本地数据不够覆盖时按需拉取；拉取失败则退回工作日兜底（不阻断主流程）。
        """
        eng = engine or self.engine
        need_fetch = not self._open or (self.min_date or end) > start or (self.max_date or start) < end
        if not need_fetch:
            return self

        try:
            fetched = self.from_first_available()
            self.add_open_days(fetched.open_days, source=fetched.source)
            self._complete = (self.max_date or date.min) >= start and (self.max_date or date.min) >= date.today()
            logger.info(f"交易日历已更新：{len(fetched)} 个交易日（来源：{fetched.source}）")
        except Exception as exc:  # 数据源全挂也不能影响主流程
            logger.warning(
                f"交易日历拉取失败：{type(exc).__name__}: {exc}；"
                "本次改用「周一至周五」兜底估计，可能把法定节假日误判为交易日"
            )
            self._complete = False

        if persist and eng is not None:
            try:
                self.persist(start, end, engine=eng)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"交易日历落库失败（不影响本次运行）：{exc}")
        return self


# ---------------------------------------------------------------------------
# 进程级缓存与便捷函数
# ---------------------------------------------------------------------------

_CALENDAR_CACHE: dict[str, TradingCalendar] = {}


def get_calendar(
    engine: Engine | None = None,
    *,
    start: date | None = None,
    end: date | None = None,
    source: str = "akshare",
    refresh: bool = False,
    persist: bool = True,
) -> TradingCalendar:
    """获取交易日历（优先本地库，不足则联网补全）。

    Args:
        engine: 数据库引擎；不传则用默认引擎。
        start/end: 需要覆盖的区间，缺省为「3 年前 ~ 今天」。
        refresh: True 时忽略进程缓存，重新加载。
    """
    from app.config import AppSettings, load_settings
    from app.db import get_engine

    if engine is None:
        settings: AppSettings = load_settings()
        engine = get_engine(settings)

    today = date.today()
    start = start or (today - timedelta(days=MAX_FILL_DAYS))
    end = end or today
    key = f"{engine.url.database}:{start}:{end}"

    if not refresh and key in _CALENDAR_CACHE:
        return _CALENDAR_CACHE[key]

    calendar = TradingCalendar.from_database(engine, today=today)
    calendar.ensure_coverage(start, end, source=source, engine=engine, persist=persist)
    _CALENDAR_CACHE[key] = calendar
    return calendar


def clear_calendar_cache() -> None:
    """清空进程级日历缓存（测试用）。"""
    _CALENDAR_CACHE.clear()


# ---------------------------------------------------------------------------
# 模块级便捷函数（不依赖数据库，纯计算）
# ---------------------------------------------------------------------------


def trading_days_between(
    start: date,
    end: date,
    *,
    calendar: TradingCalendar | None = None,
) -> list[date]:
    """[start, end] 内的交易日列表。

    不传 calendar 时用「周一至周五」估计（纯函数，便于单元测试）。
    """
    if calendar is not None:
        return calendar.trading_days(start, end)
    if end < start:
        return []
    return [d for d in iter_days(start, end) if d.weekday() < 5]


def last_trading_day(
    reference: date | None = None,
    *,
    calendar: TradingCalendar | None = None,
) -> date:
    """reference（含）当天或之前最近的交易日。"""
    reference = reference or date.today()
    if calendar is not None:
        found = calendar.latest_open_on_or_before(reference)
        if found:
            return found
    probe = reference
    for _ in range(30):
        if probe.weekday() < 5:
            return probe
        probe -= timedelta(days=1)
    return reference


def next_trading_day(
    reference: date | None = None,
    *,
    calendar: TradingCalendar | None = None,
) -> date:
    """reference 之后最近的交易日。"""
    reference = reference or date.today()
    if calendar is not None:
        found = calendar.next_trading_day(reference)
        if found:
            return found
    probe = reference + timedelta(days=1)
    for _ in range(30):
        if probe.weekday() < 5:
            return probe
        probe += timedelta(days=1)
    return probe


__all__ = [
    "TradingCalendar",
    "get_calendar",
    "clear_calendar_cache",
    "trading_days_between",
    "last_trading_day",
    "next_trading_day",
    "iter_days",
    "fetch_trade_calendar_akshare",
    "fetch_trade_calendar_local",
    "CALENDAR_FETCHERS",
    "CALENDAR_FETCH_ORDER",
    "LOCAL_CALENDAR_FILE",
]
