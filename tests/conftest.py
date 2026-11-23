"""pytest 公共 fixture。

设计原则
--------
* **默认零外部依赖**：不连数据库、不访问网络也能跑完绝大多数测试。
* 需要真实 PostgreSQL 的测试统一打 `@pytest.mark.integration`，用 `RUN_DB_TESTS=1` 打开。
* 需要联网的测试打 `@pytest.mark.network`，用 `RUN_NETWORK_TESTS=1` 打开。
* 提供一个「假数据源」和一个「SQLite 版 upsert」，让核心逻辑（补全、幂等）可离线验证。
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import (
    Column,
    Date,
    MetaData,
    Numeric,
    String,
    Table,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.config import AppSettings, DatabaseSettings, DataSourceSettings, StrategySettings, WatchlistSettings

ROOT = Path(__file__).resolve().parent.parent

#: 测试用数据库连接（默认和业务库隔离，避免误操作真实数据）
TEST_DB_NAME = os.environ.get("AFC_TEST_DATABASE", "ashare_fund_test")


def _load_dotenv() -> None:
    """把项目根目录的 `.env` 载入进程环境。

    pydantic-settings 会自己读 `.env` 来构造 AppSettings，但**不会**导出到
    `os.environ`；集成测试需要拿口令时就得自己加载一次。
    """
    try:
        from dotenv import load_dotenv
    except ImportError:  # python-dotenv 未安装也不影响离线测试
        return
    env_file = ROOT / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)


_load_dotenv()


# ---------------------------------------------------------------------------
# 跳过标记
# ---------------------------------------------------------------------------


def _db_tests_enabled() -> bool:
    return os.environ.get("RUN_DB_TESTS", "").strip().lower() in {"1", "true", "yes", "on"}


def _network_tests_enabled() -> bool:
    return os.environ.get("RUN_NETWORK_TESTS", "").strip().lower() in {"1", "true", "yes", "on"}


@pytest.fixture(scope="session")
def db_enabled() -> bool:
    return _db_tests_enabled()


@pytest.fixture(scope="session")
def network_enabled() -> bool:
    return _network_tests_enabled()


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


@pytest.fixture
def settings() -> AppSettings:
    """内存中的测试配置（不读 config.yaml，不受本机环境影响）。

    集成测试的库名可用环境变量 `AFC_TEST_DATABASE` 覆盖（默认 `ashare_fund_test`，
    与业务库隔离）；host 固定 127.0.0.1 —— 用 `localhost` 在部分 Windows 机器上
    会解析到 IPv6 `::1` 而 PostgreSQL 只监听 IPv4，导致集成测试莫名其妙连不上。
    """
    return AppSettings(
        start_date="2024-01-01",
        timezone="Asia/Shanghai",
        database=DatabaseSettings(
            host=os.environ.get("AFC_TEST_DB_HOST", "127.0.0.1"),
            port=int(os.environ.get("AFC_TEST_DB_PORT", "5432")),
            user=os.environ.get("AFC_TEST_DB_USER", "postgres"),
            password=os.environ.get("AFC_TEST_DB_PASSWORD") or os.environ.get("AFC_DATABASE__PASSWORD", ""),
            database=TEST_DB_NAME,
        ),
        watchlist=WatchlistSettings(
            stocks=["000001", "600519"],
            etfs=["510300"],
            funds=["110022"],
            indices=["000300", "000905"],
        ),
        data_sources=DataSourceSettings(
            priority=["akshare", "baostock", "efinance"],
            request_interval_seconds=0.0,  # 测试里不限流
            max_retries=1,
        ),
        strategy=StrategySettings(adjust="qfq", ma_fast=5, ma_slow=10),
        config_path=None,
    )


# ---------------------------------------------------------------------------
# 交易日历（离线固定值，避免测试依赖网络）
# ---------------------------------------------------------------------------


@pytest.fixture
def business_days() -> list[date]:
    """一段固定区间的「工作日」（用于日历相关的纯函数测试）。"""
    start, end = date(2024, 1, 1), date(2024, 1, 31)
    days: list[date] = []
    probe = start
    while probe <= end:
        if probe.weekday() < 5:
            days.append(probe)
        probe += timedelta(days=1)
    return days


@pytest.fixture
def calendar_with_days(business_days: list[date]):
    """用工作日构造的 TradingCalendar（不联网、不落库）。"""
    from app.data.calendar import TradingCalendar

    return TradingCalendar(business_days, source="test")


# ---------------------------------------------------------------------------
# SQLite 版幂等写入（验证 upsert 语义而不依赖 PostgreSQL）
# ---------------------------------------------------------------------------


@pytest.fixture
def sqlite_bars_table() -> Table:
    """与 daily_bars 主键语义一致的 SQLite 表。"""
    metadata = MetaData()
    return Table(
        "daily_bars",
        metadata,
        Column("code", String(32), primary_key=True),
        Column("trade_date", Date, primary_key=True),
        Column("adjust", String(8), primary_key=True),
        Column("asset_type", String(16)),
        Column("open", Numeric(20, 6)),
        Column("close", Numeric(20, 6)),
        Column("volume", Numeric(24, 2)),
        Column("source", String(32)),
        UniqueConstraint("code", "trade_date", "adjust", name="uq_test_bars"),
    )


@pytest.fixture
def sqlite_engine(sqlite_bars_table: Table):
    """内存 SQLite 引擎 + 建表。"""
    engine = create_engine("sqlite://")
    sqlite_bars_table.metadata.create_all(engine)
    yield engine
    engine.dispose()


def execute_upsert(
    engine: Any,
    table: Table,
    rows: list[dict[str, Any]],
    conflict_cols: list[str],
    update_cols: list[str],
) -> int:
    """在给定引擎上执行 SQLite 方言 upsert，返回影响行数。

    这是 `app.db.upsert`（PostgreSQL 方言）的对照实现，
    让「幂等写入」的语义可以在没有 PostgreSQL 的环境里被验证。
    """
    stmt = sqlite_insert(table).values(rows)
    if update_cols:
        stmt = stmt.on_conflict_do_update(
            index_elements=conflict_cols,
            set_={col: getattr(stmt.excluded, col) for col in update_cols},
        )
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=conflict_cols)
    with engine.begin() as conn:
        return conn.execute(stmt).rowcount or 0


# ---------------------------------------------------------------------------
# 假数据源（用于多源降级测试）
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_source_classes():
    """构造一组可控的数据源类：失败 / 空 / 成功 三种行为。"""
    from app.data.sources.base import BaseSource, DailyBar, FundNav

    class FailingSource(BaseSource):
        name = "failing"
        label = "总是失败"
        supported = ("stock", "etf", "index", "fund")
        calls = 0

        def is_available(self) -> bool:
            return True

        def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None):
            type(self).calls += 1
            raise ConnectionError("模拟网络中断：Remote end closed connection")

        def fetch_fund_nav(self, code, start, end):
            type(self).calls += 1
            raise ConnectionError("模拟网络中断")

    class EmptySource(BaseSource):
        name = "empty"
        label = "返回空"
        supported = ("stock", "etf", "index", "fund")
        calls = 0

        def is_available(self) -> bool:
            return True

        def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None):
            type(self).calls += 1
            return []  # 成功但没数据（停牌/未上市）

        def fetch_fund_nav(self, code, start, end):
            type(self).calls += 1
            return []

    class WorkingSource(BaseSource):
        name = "working"
        label = "可用"
        supported = ("stock", "etf", "index", "fund")
        calls = 0

        def is_available(self) -> bool:
            return True

        def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None):
            type(self).calls += 1
            return [
                DailyBar(
                    code=code,
                    trade_date=start + timedelta(days=i),
                    open=10.0 + i,
                    high=11.0 + i,
                    low=9.0 + i,
                    close=10.5 + i,
                    volume=1000.0 * (i + 1),
                    amount=10500.0 * (i + 1),
                    adjust=adjust or "qfq",
                    source=self.name,
                )
                for i in range(3)
            ]

        def fetch_fund_nav(self, code, start, end):
            type(self).calls += 1
            return [
                FundNav(code=code, nav_date=start + timedelta(days=i), unit_nav=1.0 + i * 0.01, source=self.name)
                for i in range(3)
            ]

    class UnavailableSource(BaseSource):
        name = "unavailable"
        label = "依赖未安装"
        supported = ("stock",)

        def is_available(self) -> bool:
            return False

        def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None):
            raise AssertionError("不可用的数据源不应该被调用")

    return {
        "FailingSource": FailingSource,
        "EmptySource": EmptySource,
        "WorkingSource": WorkingSource,
        "UnavailableSource": UnavailableSource,
    }
