"""增量补全测试（对应需求第七节「启动补全机制」与验收第 2/3 条）。

用内存 SQLite + 假数据源/假交易日历驱动真实的 `DataSynchronizer` 代码路径：

1. 首次运行：没有水位时从配置的 `start_date` 开始补
2. 缺口计算：只补 `(last_date, target]` 之间的交易日，不全量重拉
3. 水位推进：写成功后 `last_date` 前进到目标交易日
4. 幂等：重复运行第二次不再拉数据、不再写行
5. 无数据（停牌/未上市）：久远缺口推进水位；最近交易日的披露延迟保持水位
6. 失败：不动水位、`retry_count` 累加
7. 单标的失败不影响其他标的
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import create_engine, event, func, select, text

from app.data.calendar import TradingCalendar
from app.data.sources.base import FetchAttempt, FetchResult
from app.data.sync import CodeSyncResult, DataSynchronizer, SyncReport
from app.models import daily_bars, fund_nav, instruments, sync_state

# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeConnection:
    """包装 SQLAlchemy Connection，提供 DBAPI 风格的 commit() 与上下文管理。"""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def commit(self) -> None:
        self._conn.commit()

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        # 与 SQLAlchemy 的连接上下文一致：正常退出提交，异常回滚
        if exc_type is not None:
            self._conn.rollback()
            return False
        self._conn.commit()
        return False

    def __getattr__(self, item: str) -> Any:
        return getattr(self._conn, item)


class FakeEngine:
    """假引擎：把 connect()/begin() 代理到真实 SQLite 引擎。"""

    def __init__(self, engine: Any, database: str = "test_db") -> None:
        self._engine = engine

        class _Url:
            def __init__(self, db: str) -> None:
                self.database = db

        self.url = _Url(database)
        self.connect_count = 0

    def begin(self):
        self.connect_count += 1
        return self._engine.begin()

    def connect(self):
        self.connect_count += 1
        return FakeConnection(self._engine.connect())

    def dispose(self) -> None:
        self._engine.dispose()


class FakeRegistry:
    """假数据源注册表：按代码返回预设结果，并记录调用。"""

    def __init__(self, bars: dict[str, list[Any]] | None = None, navs: dict[str, list[Any]] | None = None) -> None:
        from app.data.sources.base import BaseSource

        self._bars = bars or {}
        self._navs = navs or {}
        self.calls: list[tuple[str, str, date, date]] = []

        class _Source(BaseSource):
            name = "fake"
            label = "假数据源"

            def is_available(self) -> bool:
                return True

        self._source = _Source()

    @property
    def sources(self) -> list[Any]:
        return [self._source]

    def available(self, *, asset_type: str | None = None) -> list[Any]:
        return [self._source] if asset_type != "fund" or self._navs is not None else [self._source]

    def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None) -> FetchResult:
        self.calls.append(("bars", code, start, end))
        items = self._bars.get(code, [])
        result = FetchResult(bars=items, source="fake" if items else "")
        result.attempts.append(FetchAttempt(source="fake", ok=bool(items), rows=len(items), no_data=not items))
        result.no_data = not items
        return result

    def fetch_fund_nav(self, code, start, end) -> FetchResult:
        self.calls.append(("nav", code, start, end))
        items = self._navs.get(code, [])
        result = FetchResult(navs=items, source="fake" if items else "")
        result.attempts.append(FetchAttempt(source="fake", ok=bool(items), rows=len(items), no_data=not items))
        result.no_data = not items
        return result


def make_bar(code: str, day: date, close: float = 10.0, adjust: str = "qfq") -> Any:
    from app.data.sources.base import DailyBar

    return DailyBar(
        code=code, trade_date=day, open=close, high=close + 0.5, low=close - 0.5,
        close=close, volume=1000.0, amount=close * 1000, adjust=adjust, source="fake",
    )


def make_nav(code: str, day: date, nav: float = 1.5) -> Any:
    from app.data.sources.base import FundNav

    return FundNav(code=code, nav_date=day, unit_nav=nav, source="fake")


# ---------------------------------------------------------------------------
# fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def sync_env(settings, monkeypatch: pytest.MonkeyPatch):
    """构造一个「内存数据库 + 假日历 + 假数据源」的同步环境。"""
    engine = create_engine("sqlite://")

    # SQLite 兼容：PostgreSQL 的 now() 与 GREATEST(scalar, scalar)
    @event.listens_for(engine, "connect")
    def _register_functions(dbapi_conn, _record):  # pragma: no cover - 由 SQLite 调用
        import datetime as _dt

        dbapi_conn.create_function("now", 0, lambda: _dt.datetime.now().isoformat(sep=" ", timespec="seconds"))
        dbapi_conn.create_function("greatest", 2, lambda a, b: max(a, b) if a is not None else b)

    for table in (instruments, daily_bars, fund_nav, sync_state):
        table.create(engine, checkfirst=True)

    fake_engine = FakeEngine(engine)

    # 让 DataSynchronizer 内部拿到的都是假引擎
    import app.data.sync as sync_module

    monkeypatch.setattr(sync_module, "get_engine", lambda *a, **k: fake_engine)

    # 固定交易日历：2024-01-01 ~ 2024-01-31 的工作日
    days = []
    probe = date(2024, 1, 1)
    while probe <= date(2024, 1, 31):
        if probe.weekday() < 5:
            days.append(probe)
        probe += timedelta(days=1)
    calendar = TradingCalendar(days, source="test")

    def build(registry: FakeRegistry) -> DataSynchronizer:
        sync = DataSynchronizer(settings, engine=fake_engine, registry=registry, calendar=calendar)
        return sync

    return {
        "engine": engine,
        "fake_engine": fake_engine,
        "calendar": calendar,
        "days": days,
        "settings": settings,
        "build": build,
    }


def read_sync_state(engine: Any, code: str, data_type: str = "stock_daily") -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(
            select(
                sync_state.c.last_date,
                sync_state.c.retry_count,
                sync_state.c.last_error,
                sync_state.c.last_attempt_at,
            ).where(
                (sync_state.c.code == code) & (sync_state.c.data_type == data_type)
            )
        ).mappings().first()
    return dict(row) if row else None


def count_rows(engine: Any, table: Any, **where: Any) -> int:
    stmt = select(func.count()).select_from(table)
    for key, value in where.items():
        stmt = stmt.where(getattr(table.c, key) == value)
    with engine.connect() as conn:
        return conn.execute(stmt).scalar() or 0


# ---------------------------------------------------------------------------
# 1. 缺口计算
# ---------------------------------------------------------------------------


class TestMissingDays:
    def test_first_run_starts_from_configured_start_date(self, sync_env) -> None:
        sync = sync_env["build"](FakeRegistry())
        target = date(2024, 1, 31)
        last, missing = sync.missing_days("000001", "stock_daily", adjust="qfq", target=target)
        assert last is None, "首次运行没有水位"
        assert missing[0] == sync_env["settings"].start  # 2024-01-01
        assert missing[-1] == target
        assert len(missing) == 23  # 2024 年 1 月工作日数

    def test_missing_days_only_after_watermark(self, sync_env) -> None:
        engine = sync_env["engine"]
        with engine.begin() as conn:
            conn.execute(
                sync_state.insert().values(
                    code="000001", data_type="stock_daily", adjust="qfq", last_date=date(2024, 1, 10)
                )
            )
        sync = sync_env["build"](FakeRegistry())
        last, missing = sync.missing_days("000001", "stock_daily", adjust="qfq", target=date(2024, 1, 17))
        assert last == date(2024, 1, 10)
        assert missing == [date(2024, 1, 11), date(2024, 1, 12), date(2024, 1, 15), date(2024, 1, 16), date(2024, 1, 17)]
        assert date(2024, 1, 10) not in missing, "已同步的交易日不应重复出现在缺口里"
        assert date(2024, 1, 13) not in missing, "周末不应出现在缺口里"

    def test_no_missing_when_watermark_is_current(self, sync_env) -> None:
        engine = sync_env["engine"]
        target = date(2024, 1, 31)
        with engine.begin() as conn:
            conn.execute(
                sync_state.insert().values(
                    code="000001", data_type="stock_daily", adjust="qfq", last_date=target
                )
            )
        sync = sync_env["build"](FakeRegistry())
        _last, missing = sync.missing_days("000001", "stock_daily", adjust="qfq", target=target)
        assert missing == []

    def test_adjust_dimension_is_independent(self, sync_env) -> None:
        """qfq 水位不应影响 none 口径的缺口计算。"""
        engine = sync_env["engine"]
        with engine.begin() as conn:
            conn.execute(
                sync_state.insert().values(
                    code="000001", data_type="stock_daily", adjust="qfq", last_date=date(2024, 1, 31)
                )
            )
        sync = sync_env["build"](FakeRegistry())
        _last, missing = sync.missing_days("000001", "stock_daily", adjust="none", target=date(2024, 1, 5))
        assert len(missing) == 5, "none 口径没有水位，应从头补"

    def test_target_date_is_last_closed_trading_day(self, sync_env) -> None:
        """盘中运行时目标日应是上一个交易日（当天数据未定）。"""
        sync = sync_env["build"](FakeRegistry())
        # 周六 -> 最近交易日是周五
        assert sync.target_date(date(2024, 1, 6)) == date(2024, 1, 5)
        # 周三 -> 就是周三（模拟历史日期，不触发"今天未收盘"分支）
        assert sync.target_date(date(2024, 1, 3)) == date(2024, 1, 3)


# ---------------------------------------------------------------------------
# 2. 首次补全 + 幂等
# ---------------------------------------------------------------------------


class TestFirstSync:
    def test_first_sync_fetches_and_persists(self, sync_env) -> None:
        """首次运行：从配置的 start_date 开始补，水位推进到目标交易日。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        # 数据源提供到 1/5（与目标日一致）
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 5)]
        registry = FakeRegistry(bars={"000001": bars})
        sync = sync_env["build"](registry)

        report = sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")

        assert isinstance(report, SyncReport)
        assert report.total == 1
        assert report.rows_written == 5
        assert report.succeeded and not report.failed
        assert count_rows(engine, daily_bars, code="000001") == 5

        state = read_sync_state(engine, "000001")
        assert state is not None
        assert state["last_date"] == date(2024, 1, 5), "水位应推进到目标交易日"
        assert state["retry_count"] == 0

    def test_source_with_partial_tail_does_not_advance_to_target(self, sync_env) -> None:
        """数据源缺尾多天（延迟严重）：水位不能推到 target，否则会丢数据。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        # 目标 1/10，但数据源只给到 1/5（缺 1/8、1/9、1/10 三天）
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 5)]
        registry = FakeRegistry(bars={"000001": bars})
        sync = sync_env["build"](registry)

        report = sync.sync_all(as_of=date(2024, 1, 10), codes=["000001"], only="stock")

        assert report.rows_written == 5
        state = read_sync_state(engine, "000001")
        assert state["last_date"] == date(2024, 1, 5), "水位只能停在真正拿到数据的最后一天"
        assert "缺少 3 个交易日" in (state["last_error"] or ""), "缺尾原因必须留痕"

        # 再跑一次：应从 1/8 继续补，而不是认为已经补完
        registry.calls.clear()
        sync.sync_all(as_of=date(2024, 1, 10), codes=["000001"], only="stock")
        assert len(registry.calls) == 1, "缺尾的交易日必须再补一次"
        _kind, _code, start, _end = registry.calls[0]
        assert start == date(2024, 1, 8)

    def test_single_day_disclosure_delay_holds_watermark(self, sync_env) -> None:
        """最后一天未披露：水位停在它之前，下一次必须再次请求该日。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        # 先同步到 1/4
        first_bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 4)]
        sync_env["build"](FakeRegistry(bars={"000001": first_bars})).sync_all(
            as_of=date(2024, 1, 4), codes=["000001"], only="stock"
        )

        # 目标 1/8，数据源只补到 1/5：missing=[1/5, 1/8]，1/5 命中、1/8 未披露
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 5)]
        registry = FakeRegistry(bars={"000001": bars})
        sync = sync_env["build"](registry)

        sync.sync_all(as_of=date(2024, 1, 8), codes=["000001"], only="stock")

        state = read_sync_state(engine, "000001")
        assert state["last_date"] == date(2024, 1, 5), "水位必须停在已确认的最后一天，不能越过 1/8"
        assert "尚未披露" in (state["last_error"] or ""), "必须留下说明，便于事后核对"
        assert "2024-01-08" in (state["last_error"] or "")
        assert state["last_attempt_at"] is not None, "应记录本次尝试时间用于节流"

        # 再跑一次：必须再次请求 1/8，而不是认为已补完
        registry.calls.clear()
        sync.sync_all(as_of=date(2024, 1, 8), codes=["000001"], only="stock")
        assert len(registry.calls) == 1, "未披露日必须再次请求"
        _kind, _code, start, _end = registry.calls[0]
        assert start == date(2024, 1, 8), f"应从 1/8 重试，实际 {start}"

    def test_disclosure_throttle_skips_recent_attempt(self, sync_env) -> None:
        """同一天内重复触发：距上次请求不足节流窗口时跳过，不重复打数据源。"""
        sync = sync_env["build"](FakeRegistry())
        today = date.today()
        state = {
            "last_error": f"数据源尚未披露 {today}（当日数据延迟）",
            "last_attempt_at": datetime.now(),
        }
        assert sync._should_throttle_disclosure(state, today, [today]) is True

        state["last_attempt_at"] = datetime.now() - timedelta(minutes=999)
        assert sync._should_throttle_disclosure(state, today, [today]) is False

    def test_second_sync_is_noop(self, sync_env) -> None:
        """重复运行同步命令：不产生重复数据，也不再请求数据源。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 5)]
        registry = FakeRegistry(bars={"000001": bars})
        sync = sync_env["build"](registry)

        first = sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")
        calls_after_first = len(registry.calls)
        second = sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")

        assert first.rows_written == 5
        assert second.rows_written == 0
        assert second.up_to_date, "第二次应该报告「已是最新」"
        assert len(registry.calls) == calls_after_first, "没有缺口时不应再请求数据源"
        assert count_rows(engine, daily_bars, code="000001") == 5, "重复运行不得产生重复行"

    def test_incremental_only_fetches_gap(self, sync_env) -> None:
        """第二次同步只请求缺口区间，而不是全量重拉。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        all_bars = [make_bar("000001", d) for d in days]
        registry = FakeRegistry(bars={"000001": all_bars})
        sync = sync_env["build"](registry)

        sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")
        registry.calls.clear()
        sync.sync_all(as_of=date(2024, 1, 10), codes=["000001"], only="stock")

        assert len(registry.calls) == 1
        _kind, _code, start, end = registry.calls[0]
        assert start == date(2024, 1, 8), f"应从缺口第一天开始，实际 {start}"
        assert end == date(2024, 1, 10)
        # 该假数据源无论区间都会返回全部 23 天（真实源通常只返回请求区间），
        # 因此这里断言的是「区间之后的交易日也已入库、且无重复」。
        assert count_rows(engine, daily_bars, code="000001") == 23
        with engine.connect() as conn:
            distinct = conn.execute(
                select(func.count(func.distinct(daily_bars.c.trade_date))).where(daily_bars.c.code == "000001")
            ).scalar()
        assert distinct == 23, "同一交易日不得出现重复行"


# ---------------------------------------------------------------------------
# 3. 无数据 / 失败 / 隔离
# ---------------------------------------------------------------------------


class TestNoDataAndFailures:
    #: 用于区分「久远缺口」与「最近缺口」的固定时钟。
    #: 测试不能依赖真实系统日期 —— 系统日期一变，「最近 7 天」的判定就会翻转，
    #: 测试会莫名其妙地红/绿。这里把时钟钉死在 2024-02-01。
    FROZEN_TODAY = date(2024, 2, 1)
    #: 距冻结时钟 27 天（> NO_DATA_RECENT_DAYS）-> 判定为久远缺口
    OLD_TARGET = date(2024, 1, 5)
    #: 距冻结时钟 3 天（< NO_DATA_RECENT_DAYS）-> 判定为最近缺口（披露延迟）
    RECENT_TARGET = date(2024, 1, 29)

    @pytest.fixture(autouse=True)
    def _freeze_clock(self, monkeypatch: pytest.MonkeyPatch):
        """把 `today()` 固定住，让「最近缺口」的判定可复现。

        只替换模块级 `today()` 函数，**不动 `date` 类** ——
        替换 `date` 类会连 `isinstance(x, date)` 一起破坏（本项目踩过）。
        """
        import app.data.sync as sync_module

        monkeypatch.setattr(sync_module, "today", lambda: TestNoDataAndFailures.FROZEN_TODAY)

    def test_old_no_data_advances_watermark_and_records_reason(self, sync_env) -> None:
        """较早日期的区间没有数据（停牌/未上市）-> 推进水位，避免每次启动反复拉取。"""
        engine = sync_env["engine"]
        registry = FakeRegistry(bars={})  # 数据源成功但返回空
        sync = sync_env["build"](registry)

        report = sync.sync_all(as_of=self.OLD_TARGET, codes=["000001"], only="stock")

        assert report.no_data, "应被记为「无数据」而不是「失败」"
        assert not report.failed
        result = report.results[0]
        assert result.watermark_advanced is True, "久远区间确认无记录才叫推进水位"
        assert result.watermark == self.OLD_TARGET
        assert "水位推进到" in result.watermark_note()
        state = read_sync_state(engine, "000001")
        assert state is not None
        assert state["last_date"] == self.OLD_TARGET, "久远区间的无数据应推进水位"
        assert state["last_error"] and "无数据" in state["last_error"], "原因必须留痕"
        assert count_rows(engine, daily_bars) == 0

        # 再跑一次：水位已推进 -> 不再请求数据源
        registry.calls.clear()
        second = sync.sync_all(as_of=self.OLD_TARGET, codes=["000001"], only="stock")
        assert second.up_to_date
        assert registry.calls == [], "已确认无数据的区间不应反复拉取"

    def test_recent_no_data_holds_watermark_for_retry(self, sync_env) -> None:
        """**最近**交易日没有数据 -> 视为披露延迟，水位不推进，下次继续尝试。

        典型场景：基金当日净值要到晚上才更新，白天/刚收盘时拉不到。
        若推进水位，这一天就永久丢了；保持水位只多花一次 1 天的请求。
        """
        engine = sync_env["engine"]
        days = sync_env["days"]
        sync = sync_env["build"](FakeRegistry(bars={}))

        report = sync.sync_all(as_of=self.RECENT_TARGET, codes=["000001"], only="stock")
        assert report.no_data
        result = report.results[0]
        assert result.watermark_advanced is False, "没取到数据就不能说推进水位（12 只 QDII 的场景）"
        assert result.watermark is not None and result.watermark < self.RECENT_TARGET
        assert "水位保持在" in result.watermark_note()
        assert "已推进" not in result.watermark_note()

        state = read_sync_state(engine, "000001")
        assert state["last_date"] < self.RECENT_TARGET, (
            f"最近交易日的无数据不应把水位推到 {self.RECENT_TARGET}，实际 {state['last_date']}"
        )
        assert "下次" in (state["last_error"] or ""), "应说明会重试"

        # 数据源恢复后，同一天再跑必须能补上
        remaining = [d for d in days if d > state["last_date"] and d <= self.RECENT_TARGET]
        working = FakeRegistry(bars={"000001": [make_bar("000001", d) for d in remaining]})
        sync2 = sync_env["build"](working)
        second = sync2.sync_all(as_of=self.RECENT_TARGET, codes=["000001"], only="stock")
        assert second.results[0].missing_days > 0, "延后的交易日必须被重新请求"
        assert count_rows(engine, daily_bars) > 0, "数据源恢复后应补上缺失数据"

    def test_recent_no_data_with_existing_bars_holds_stored_max(self, sync_env) -> None:
        """库内已有行情时，最近无数据不得把水位写回 FULL_HISTORY_START-1。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 15)]
        with engine.begin() as conn:
            conn.execute(daily_bars.insert(), [b.to_row() for b in bars])

        sync = sync_env["build"](FakeRegistry(bars={}))
        sync.sync_all(as_of=self.RECENT_TARGET, codes=["000001"], only="stock")

        state = read_sync_state(engine, "000001")
        assert state["last_date"] == date(2024, 1, 15), (
            f"水位应停在库内最后一天，实际 {state['last_date']}"
        )
        assert "水位保持在 2024-01-15" in (state["last_error"] or "")

    def test_failure_keeps_watermark_and_bumps_retry(self, sync_env, monkeypatch: pytest.MonkeyPatch) -> None:
        engine = sync_env["engine"]
        registry = FakeRegistry(bars={})
        sync = sync_env["build"](registry)

        def boom(*args: Any, **kwargs: Any):
            raise RuntimeError("模拟数据源异常")

        monkeypatch.setattr(sync, "_sync_one", boom)
        report = sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")

        assert report.failed, "应被记为失败"
        state = read_sync_state(engine, "000001")
        assert state is not None
        assert state["last_date"] is None, "失败绝不能推进水位（否则会永久丢数据）"
        assert state["retry_count"] == 1
        assert "模拟数据源异常" in (state["last_error"] or "")

    def test_single_failure_does_not_break_others(self, sync_env, monkeypatch: pytest.MonkeyPatch) -> None:
        """单个标的失败不能中断整体任务。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        registry = FakeRegistry(
            bars={
                "000001": [make_bar("000001", d) for d in days[:3]],
                "600519": [make_bar("600519", d) for d in days[:3]],
            }
        )
        sync = sync_env["build"](registry)

        original = sync._sync_one

        def flaky(code: str, *args: Any, **kwargs: Any):
            if code == "000001":
                raise ConnectionError("模拟 000001 网络失败")
            return original(code, *args, **kwargs)

        monkeypatch.setattr(sync, "_sync_one", flaky)
        report = sync.sync_all(as_of=date(2024, 1, 3), codes=["000001", "600519"], only="stock")

        assert report.total == 2
        assert [r.code for r in report.failed] == ["000001"]
        assert [r.code for r in report.succeeded] == ["600519"]
        assert count_rows(engine, daily_bars, code="600519") == 3, "另一个标的必须照常写入"


# ---------------------------------------------------------------------------
# 4. 基金净值路径 + 简报
# ---------------------------------------------------------------------------


class TestFundAndReport:
    def test_fund_nav_sync(self, sync_env) -> None:
        engine = sync_env["engine"]
        days = sync_env["days"]
        navs = [make_nav("110022", d, nav=1.0 + i * 0.01) for i, d in enumerate(days[:4])]
        registry = FakeRegistry(navs={"110022": navs})
        sync = sync_env["build"](registry)

        report = sync.sync_all(as_of=date(2024, 1, 4), codes=["110022"], only="fund")

        assert report.rows_written == 4
        assert count_rows(engine, fund_nav, code="110022") == 4
        state = read_sync_state(engine, "110022", data_type="fund_nav")
        assert state is not None and state["last_date"] == date(2024, 1, 4)

        # 基金重复同步同样幂等
        second = sync.sync_all(as_of=date(2024, 1, 4), codes=["110022"], only="fund")
        assert second.rows_written == 0
        assert count_rows(engine, fund_nav, code="110022") == 4

    def test_report_summary_fields(self) -> None:
        report = SyncReport(target_date=date(2024, 1, 5))
        report.add(CodeSyncResult(code="000001", data_type="stock_daily", asset_type="stock",
                                  missing_days=5, written=5, status="ok", last_date=date(2024, 1, 5)))
        report.add(CodeSyncResult(code="600519", data_type="stock_daily", asset_type="stock",
                                  missing_days=2, status="failed", error="ConnectionError: 超时"))
        report.add(CodeSyncResult(code="510300", data_type="etf_daily", asset_type="etf", status="up_to_date"))

        summary = report.summary()
        assert summary["标的数"] == 3
        assert summary["缺失交易日合计"] == 7
        assert summary["写入行数"] == 5
        assert summary["成功"] == 1
        assert summary["失败"] == 1
        assert summary["已是最新"] == 1

        markdown = report.to_markdown()
        assert "数据同步简报" in markdown
        assert "600519" in markdown and "ConnectionError" in markdown

    def test_report_summary_is_json_serializable(self) -> None:
        report = SyncReport(target_date=date(2024, 1, 5))
        report.add(CodeSyncResult(code="000001", data_type="stock_daily", asset_type="stock", status="ok"))
        json.dumps(report.summary())  # 不应抛异常（保证能进日报 JSON）


# ---------------------------------------------------------------------------
# 4b. 数据完整性回归（2026-11-17 流程审查 P0-A/B/C + P1-D）
# ---------------------------------------------------------------------------


class RangeAwareRegistry(FakeRegistry):
    """按请求区间裁剪的假源，可模拟内部空洞与传输故障。

    `FakeRegistry` 无视区间返回同一批数据，测不出「定向补拉」这条路径。
    """

    def __init__(
        self,
        bars: dict[str, list[Any]],
        *,
        drop_first: set[date] | None = None,
        always_missing: set[date] | None = None,
        fail_ranges: list[tuple[date, date]] | None = None,
    ) -> None:
        super().__init__(bars=bars)
        self.drop_first = set(drop_first or ())
        self.always_missing = set(always_missing or ())
        self.fail_ranges = list(fail_ranges or ())

    def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None) -> FetchResult:
        self.calls.append(("bars", code, start, end))
        for lo, hi in self.fail_ranges:
            if lo <= start and end <= hi:
                result = FetchResult()
                result.attempts.append(
                    FetchAttempt(source="fake", ok=False, error="ConnectionError: 模拟传输故障")
                )
                result.no_data = False  # 关键：故障 ≠ 无数据
                return result
        items = []
        for bar in self._bars.get(code, []):
            if not (start <= bar.trade_date <= end):
                continue
            if bar.trade_date in self.always_missing:
                continue
            if bar.trade_date in self.drop_first:
                self.drop_first.discard(bar.trade_date)  # 只漏第一次，补拉时给
                continue
            items.append(bar)
        result = FetchResult(bars=items, source="fake" if items else "")
        result.attempts.append(
            FetchAttempt(source="fake", ok=bool(items), rows=len(items), no_data=not items)
        )
        result.no_data = not items
        return result


class TestInteriorHole:
    """P0-A：内部空洞不得被「≤ 最大日期」推断成已覆盖。"""

    def test_hole_is_refetched_and_filled(self, sync_env) -> None:
        """主源漏了中间日、补拉命中 -> 必须写库，水位才推进。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 5)]
        registry = RangeAwareRegistry({"000001": bars}, drop_first={date(2024, 1, 3)})
        sync = sync_env["build"](registry)

        sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")

        assert count_rows(engine, daily_bars, code="000001") == 5, "空洞必须被补上"
        assert count_rows(engine, daily_bars, code="000001", trade_date=date(2024, 1, 3)) == 1
        assert len(registry.calls) == 2, "应对空洞做一次定向补拉"
        _kind, _code, start, end = registry.calls[1]
        assert (start, end) == (date(2024, 1, 3), date(2024, 1, 3)), "补拉只请求缺失日，不全量重拉"
        state = read_sync_state(engine, "000001")
        assert state["last_date"] == date(2024, 1, 5)
        assert state["retry_count"] == 0
        assert not state["last_error"], "补齐后不该留错误"

    def test_hole_absent_in_source_advances_with_note(self, sync_env) -> None:
        """补拉后源确实没有该日（停牌）-> 推进水位但点名留痕，且不累加退避计数。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 5)]
        registry = RangeAwareRegistry({"000001": bars}, always_missing={date(2024, 1, 3)})
        sync = sync_env["build"](registry)

        sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")

        assert count_rows(engine, daily_bars, code="000001") == 4
        state = read_sync_state(engine, "000001")
        assert state["last_date"] == date(2024, 1, 5), "证实源无该日后应推进，避免每轮重复请求"
        assert "定向补拉仍无记录" in (state["last_error"] or "")
        assert "2024-01-03" in (state["last_error"] or ""), "必须点名是哪一天"
        assert state["retry_count"] == 0, "留痕说明不是失败，不能累加退避计数（P0-C）"

    def test_refetch_failure_does_not_cross_hole(self, sync_env) -> None:
        """补拉本身传输故障 -> 不得把空洞判成「源没有」，水位必须停在空洞前。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 5)]
        registry = RangeAwareRegistry(
            {"000001": bars},
            drop_first={date(2024, 1, 3)},
            fail_ranges=[(date(2024, 1, 3), date(2024, 1, 3))],
        )
        sync = sync_env["build"](registry)

        sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")

        state = read_sync_state(engine, "000001")
        assert state["last_date"] == date(2024, 1, 2), "水位越过空洞就永久不再回补"
        assert count_rows(engine, daily_bars, code="000001", trade_date=date(2024, 1, 3)) == 0

        # 下一轮网络恢复：空洞应被自动补上
        registry.fail_ranges.clear()
        sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")
        assert count_rows(engine, daily_bars, code="000001", trade_date=date(2024, 1, 3)) == 1
        assert read_sync_state(engine, "000001")["last_date"] == date(2024, 1, 5)


class TestTransportFailureVsNoData:
    """P0-B：请求失败不是「源没有这只标的」，不得推进水位。"""

    @pytest.fixture(autouse=True)
    def _freeze_clock(self, monkeypatch: pytest.MonkeyPatch):
        import app.data.sync as sync_module

        monkeypatch.setattr(sync_module, "today", lambda: date(2024, 2, 1))

    def test_failure_keeps_watermark_and_bumps_retry(self, sync_env) -> None:
        engine = sync_env["engine"]
        days = sync_env["days"]
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 5)]
        registry = RangeAwareRegistry(
            {"000001": bars}, fail_ranges=[(date(2024, 1, 1), date(2024, 1, 5))]
        )
        sync = sync_env["build"](registry)

        report = sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")

        assert report.rows_written == 0
        assert report.results[0].status == "failed"
        state = read_sync_state(engine, "000001")
        assert state["last_date"] is None, "故障时推进水位等于把这段数据永久判死"
        assert state["retry_count"] == 1
        assert "模拟传输故障" in (state["last_error"] or "")

    def test_genuine_no_data_still_advances(self, sync_env) -> None:
        """成功返回但为空（停牌/未上市）仍按原口径推进水位，避免每轮白跑。"""
        engine = sync_env["engine"]
        registry = RangeAwareRegistry({"000001": []})
        sync = sync_env["build"](registry)

        report = sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")

        assert report.results[0].status == "no_data"
        state = read_sync_state(engine, "000001")
        assert state["last_date"] == date(2024, 1, 5)


class TestRetryOnSuccess:
    """P0-C：成功路径上的留痕说明不得累加退避计数。"""

    def test_disclosure_delay_does_not_bump_retry(self, sync_env) -> None:
        """披露延迟是成功路径：连续多日延迟也不该被退避闸门永久跳过。"""
        engine = sync_env["engine"]
        days = sync_env["days"]
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 5)]
        registry = FakeRegistry(bars={"000001": bars})
        sync = sync_env["build"](registry)

        previous = None
        for target in (date(2024, 1, 8), date(2024, 1, 9), date(2024, 1, 10), date(2024, 1, 11)):
            sync.sync_all(as_of=target, codes=["000001"], only="stock")
            state = read_sync_state(engine, "000001")
            assert state["retry_count"] == 0, f"{target} 披露延迟不该累加退避计数"
            assert state["last_error"], "延迟原因必须留痕"
            if previous is not None:
                assert state["last_date"] >= previous, "水位不得后退"
            previous = state["last_date"]
        assert previous == date(2024, 1, 5), "未披露日不得推进水位（应停在已确认日）"


class TestWatermarkMonotonic:
    """P1-D：水位永不后退。"""

    #: 钉死时钟，让「最近 7 天」的判定不随系统日期翻转。
    FROZEN_TODAY = date(2024, 2, 1)

    @pytest.fixture(autouse=True)
    def _freeze_clock(self, monkeypatch: pytest.MonkeyPatch):
        import app.data.sync as sync_module

        monkeypatch.setattr(sync_module, "today", lambda: TestWatermarkMonotonic.FROZEN_TODAY)

    def test_smaller_watermark_does_not_overwrite(self, sync_env) -> None:
        engine = sync_env["engine"]
        days = sync_env["days"]
        bars = [make_bar("000001", d) for d in days if d <= date(2024, 1, 10)]
        registry = FakeRegistry(bars={"000001": bars})
        sync = sync_env["build"](registry)

        sync.sync_all(as_of=date(2024, 1, 10), codes=["000001"], only="stock")
        assert read_sync_state(engine, "000001")["last_date"] == date(2024, 1, 10)

        # 乱序/并发：一次更早的目标日不得把水位拉回去
        sync._advance_watermark("000001", "stock_daily", "qfq", date(2024, 1, 3), note="乱序请求")
        assert read_sync_state(engine, "000001")["last_date"] == date(2024, 1, 10)

    def test_recent_no_data_hold_does_not_bump_retry(self, sync_env) -> None:
        """「保持水位等披露」也不是失败，否则基金净值延迟 3 天就被永久跳过。"""
        engine = sync_env["engine"]
        registry = RangeAwareRegistry({"000001": []})
        sync = sync_env["build"](registry)

        for _ in range(4):
            sync.sync_all(as_of=date(2024, 1, 29), codes=["000001"], only="stock")
        state = read_sync_state(engine, "000001")
        assert state["retry_count"] == 0
        assert "以便下次重试" in (state["last_error"] or "")


class TestMarketOf:
    """instruments.market 的交易所判定：ETF 必须按代码段，不能落个股兜底。

    实测缺陷：510300/510500（沪市 ETF）被登记成 SZ——`_market_of` 没有 ETF
    分支，51 开头既不匹配 6/9（SH）也不匹配 4/8（BJ），一路落到兜底 SZ。
    同一套代码段规则在 `screener.register_candidates` 与
    `scripts/import_holdings.market_of` 里早已存在，这里是漏改的一处。
    """

    @pytest.mark.parametrize(
        "code,expected",
        [
            ("510300", "SH"), ("510500", "SH"), ("510050", "SH"), ("511010", "SH"),
            ("511260", "SH"), ("518880", "SH"), ("518800", "SH"), ("588000", "SH"),
            ("512100", "SH"), ("159915", "SZ"), ("159934", "SZ"), ("159972", "SZ"),
            ("158000", "SZ"),
        ],
    )
    def test_etf_by_code_segment(self, code, expected) -> None:
        assert DataSynchronizer._market_of(code, "etf") == expected

    def test_agrees_with_other_writers(self) -> None:
        """三个写入口必须同一口径，否则谁后跑谁把对方的值改错。"""
        from scripts.import_holdings import market_of

        for code in ("510300", "510500", "588000", "159915", "159972", "158000"):
            assert DataSynchronizer._market_of(code, "etf") == market_of(code, "etf"), code

    def test_stock_fund_index_unchanged(self) -> None:
        assert DataSynchronizer._market_of("600519", "stock") == "SH"
        assert DataSynchronizer._market_of("000001", "stock") == "SZ"
        assert DataSynchronizer._market_of("300750", "stock") == "SZ"
        assert DataSynchronizer._market_of("430047", "stock") == "BJ"
        assert DataSynchronizer._market_of("830799", "stock") == "BJ"
        assert DataSynchronizer._market_of("110022", "fund") == "OF"
        assert DataSynchronizer._market_of("000300", "index") == "SH"
        assert DataSynchronizer._market_of("399006", "index") == "SZ"


# ---------------------------------------------------------------------------
# 5. 真实 PostgreSQL（可选）
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestSyncAgainstPostgres:
    def test_upsert_then_resync_is_idempotent(self, settings, db_enabled: bool, monkeypatch) -> None:
        if not db_enabled:
            pytest.skip("未开启数据库测试（设置 RUN_DB_TESTS=1）")
        from app.db import dispose, ensure_database, get_engine, run_migrations

        ensure_database(settings.database)
        engine = get_engine(settings, fresh=True)
        run_migrations(engine, settings=settings)

        days = []
        probe = date(2024, 1, 1)
        while probe <= date(2024, 1, 31):
            if probe.weekday() < 5:
                days.append(probe)
            probe += timedelta(days=1)
        calendar = TradingCalendar(days, source="test")
        registry = FakeRegistry(bars={"000001": [make_bar("000001", d) for d in days[:5]]})

        import app.data.sync as sync_module

        monkeypatch.setattr(sync_module, "get_engine", lambda *a, **k: engine)
        sync = DataSynchronizer(settings, engine=engine, registry=registry, calendar=calendar)

        with engine.begin() as conn:
            conn.execute(text("DELETE FROM daily_bars WHERE code = '000001'"))
            conn.execute(text("DELETE FROM sync_state WHERE code = '000001'"))

        first = sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")
        second = sync.sync_all(as_of=date(2024, 1, 5), codes=["000001"], only="stock")

        assert first.rows_written == 5
        assert second.rows_written == 0
        with engine.connect() as conn:
            total = conn.execute(text("SELECT count(*) FROM daily_bars WHERE code = '000001'")).scalar()
        assert total == 5

        with engine.begin() as conn:
            conn.execute(text("DELETE FROM daily_bars WHERE code = '000001'"))
            conn.execute(text("DELETE FROM sync_state WHERE code = '000001'"))
        dispose()


def test_build_jobs_skips_delisted(sync_env) -> None:
    """退市标的只保留历史，不再进入日常同步任务。"""
    engine = sync_env["engine"]
    sync_env["settings"].watchlist.stocks.append("000016")
    with engine.begin() as conn:
        conn.execute(
            instruments.insert().values(
                code="000016", name="*ST康佳A", asset_type="stock", status="delisted", market="SZ"
            )
        )
    sync = sync_env["build"](FakeRegistry())
    jobs = sync._build_jobs(only=None, codes=None)
    assert ("000016", "stock") not in jobs
    assert ("000001", "stock") in jobs


def test_sync_uses_source_symbol_and_writes_internal_code(sync_env) -> None:
    """1B0016 通过 extra.source_symbol=sh000016 取数，落库仍是 1B0016。"""
    engine = sync_env["engine"]
    with engine.begin() as conn:
        conn.execute(
            instruments.insert().values(
                code="1B0016", name="上证50", asset_type="index", status="active",
                market="SH", extra=json.dumps({"source_symbol": "sh000016"}),
            )
        )
    registry = FakeRegistry(bars={"sh000016": [make_bar("sh000016", date(2024, 1, 2))]})
    sync = sync_env["build"](registry)
    sync.sync_all(as_of=date(2024, 1, 2), only="index", codes=["1B0016"])

    with engine.connect() as conn:
        codes = [r[0] for r in conn.execute(select(daily_bars.c.code)).all()]
    assert "1B0016" in codes
    assert "sh000016" not in codes
    assert any(call[1] == "sh000016" for call in registry.calls)
    assert all(call[1] in {"sh000016", "1B0016"} for call in registry.calls)


def test_no_data_cooling_after_three_confirmations(sync_env) -> None:
    """连续 3 次确认无记录 -> unavailable_until 生效；上市日变化后立即恢复。"""
    engine = sync_env["engine"]
    with engine.begin() as conn:
        conn.execute(
            instruments.insert().values(
                code="000002", name="万科A", asset_type="stock", status="active",
                market="SZ", list_date=date(2000, 1, 1),
            )
        )
    sync = sync_env["build"](FakeRegistry())  # 无 bars -> no_data
    for as_of in (date(2024, 1, 29), date(2024, 1, 30), date(2024, 1, 31)):
        sync.sync_all(as_of=as_of, only="stock", codes=["000002"])

    with engine.connect() as conn:
        row = conn.execute(
            select(
                sync_state.c.no_data_streak,
                sync_state.c.unavailable_until,
                sync_state.c.observed_status,
                sync_state.c.observed_list_date,
            ).where(sync_state.c.code == "000002")
        ).first()
    assert row is not None
    assert row[0] == 3
    assert row[1] is not None
    assert row[2] == "active"
    assert row[3] == date(2000, 1, 1), row

    assert sync._build_jobs(only="stock", codes=["000002"]) == []

    with engine.begin() as conn:
        conn.execute(
            instruments.update()
            .where(instruments.c.code == "000002")
            .values(list_date=date(2001, 1, 1))
        )
    assert ("000002", "stock") in sync._build_jobs(only="stock", codes=["000002"])


def test_reset_no_data_cooling(sync_env) -> None:
    engine = sync_env["engine"]
    with engine.begin() as conn:
        conn.execute(
            sync_state.insert().values(
                code="600000", data_type="stock_daily", adjust="qfq",
                no_data_streak=3, unavailable_until=date(2100, 1, 1),
                unavailable_reason="测试", observed_status="active",
                observed_list_date=date(2000, 1, 1),
            )
        )
    sync = sync_env["build"](FakeRegistry())
    sync._reset_no_data_cooling("600000", "stock_daily", "qfq")
    with engine.connect() as conn:
        row = conn.execute(
            select(sync_state.c.no_data_streak, sync_state.c.unavailable_until,
                   sync_state.c.observed_status).where(sync_state.c.code == "600000")
        ).first()
    assert row == (0, None, None)


def test_build_jobs_skips_untradable_bse(sync_env) -> None:
    """北交所标的即使 active 且未退市，也不生成同步任务。"""
    engine = sync_env["engine"]
    sync_env["settings"].watchlist.stocks.extend(["920003", "000002"])
    with engine.begin() as conn:
        conn.execute(
            instruments.insert().values(
                code="920003", name="北交所样本", asset_type="stock", status="active",
                market="BJ", tradable=False, exclude_reason="北交所标的不参与选股与交易",
            )
        )
        conn.execute(
            instruments.insert().values(
                code="000002", name="万科A", asset_type="stock", status="active",
                market="SZ", tradable=True,
            )
        )
    sync = sync_env["build"](FakeRegistry())
    jobs = sync._build_jobs(only=None, codes=None)
    assert ("920003", "stock") not in jobs
    assert ("000002", "stock") in jobs
