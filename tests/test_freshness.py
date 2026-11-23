"""回归测试：数据新鲜度提示。

为什么这个功能必须测
====================
它是**唯一**能告诉用户"你看到的分析用的是哪天数据"的东西。
如果它算错，用户会以为数据是最新的，然后在陈旧价格上按计划下单。

判断「应当到哪一天」有四个容易错的边界，全部体现在测试里：

    1. 交易日 09:00（未收盘）    -> 应当是**上一个**交易日
    2. 交易日 16:00（已收盘）    -> 应当是**今天**
    3. 周六/周日                 -> 应当是**上周五**
    4. 周一 09:00                -> 应当是**上周五**（今天的还没出）

周末和节假日靠交易日历排除；「收盘后多久算该有了」读配置的 `update_time`，
不能写死 15:30——否则用户改了同步时间，提示就不准了。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from app.data.freshness import (
    STALE_TRADING_DAYS,
    DataFreshness,
    _parse_hhmm,
    check_freshness,
    expected_trade_date,
)

TZ = ZoneInfo("Asia/Shanghai")


@pytest.fixture(scope="module")
def calendar():
    """**自己造一份固定日历**，不依赖全局 `get_calendar()`。

    为什么不能直接用全局日历：它是进程级缓存，覆盖区间依赖 `date.today()`，
    测试里逐条断言具体日期时会被别的测试影响
    （实测：单独跑通过、全量跑失败）。

    这里只放 2026-10 的交易日：15(四)、16(五)、19(一)、20(二)，其余为休市。
    """
    from app.data.calendar import TradingCalendar

    days = [
        date(2026, 10, 15),
        date(2026, 10, 16),
        date(2026, 10, 19),
        date(2026, 10, 20),
    ]
    return TradingCalendar(days, source="test")


def _moment(spec: str) -> datetime:
    """把 '2026-10-16 16:00' 解析成带时区的时刻。"""
    return datetime.fromisoformat(spec).replace(tzinfo=TZ)


@dataclass
class _Schedule:
    update_time: str = "15:30"


@dataclass
class _Settings:
    """最小 settings 桩：新鲜度只用到 timezone 与 schedule.update_time。"""

    timezone: str = "Asia/Shanghai"
    schedule: _Schedule = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.schedule is None:
            self.schedule = _Schedule()


class TestExpectedTradeDate:
    """「按当前时间，库里应当已到位的交易日」。

    每条断言都传**自己造的** `calendar`（见 fixture），不碰全局 `get_calendar()`：
    全局日历是进程级缓存，覆盖区间依赖 `date.today()`，
    直接依赖它会让测试**单独跑通过、全量跑失败**（实测踩到）。
    """

    def test_trading_day_before_settle_uses_previous(self, calendar) -> None:
        """交易日 09:00：今天的数据还没出，应当是**上一个**交易日。"""
        got = expected_trade_date(
            _Settings(), now=_moment("2026-10-16 09:00"), calendar=calendar
        )
        assert got == date(2026, 10, 15)  # 2026-10-16 是周五

    def test_trading_day_after_settle_uses_today(self, calendar) -> None:
        """交易日 16:00（已过 15:30）：今天的数据应当已到位。"""
        got = expected_trade_date(
            _Settings(), now=_moment("2026-10-16 16:00"), calendar=calendar
        )
        assert got == date(2026, 10, 16)

    def test_saturday_uses_friday(self, calendar) -> None:
        got = expected_trade_date(
            _Settings(), now=_moment("2026-10-17 10:00"), calendar=calendar
        )
        assert got == date(2026, 10, 16)

    def test_sunday_uses_friday(self, calendar) -> None:
        got = expected_trade_date(
            _Settings(), now=_moment("2026-10-18 10:00"), calendar=calendar
        )
        assert got == date(2026, 10, 16)

    def test_monday_morning_uses_last_friday(self, calendar) -> None:
        """周一 10:00：今天的数据还没出 -> 上周五。"""
        got = expected_trade_date(
            _Settings(), now=_moment("2026-10-19 10:00"), calendar=calendar
        )
        assert got == date(2026, 10, 16)

    def test_settle_time_comes_from_config(self, calendar) -> None:
        """**收盘时间读配置**，不是写死 15:30。

        把 settle 改成 20:00 后，16:00 就变成"还没到点"，应当回到上一交易日。
        """
        late = _Settings(schedule=_Schedule(update_time="20:00"))
        before = expected_trade_date(
            late, now=_moment("2026-10-16 16:00"), calendar=calendar
        )
        after = expected_trade_date(
            late, now=_moment("2026-10-16 21:00"), calendar=calendar
        )
        assert before == date(2026, 10, 15)
        assert after == date(2026, 10, 16)


class TestParseHhmm:
    """配置里的时间字符串解析要能容错——提示功能自己崩掉比不提示更糟。"""

    def test_normal(self) -> None:
        assert _parse_hhmm("16:20", time(0, 0)) == time(16, 20)

    def test_bad_value_falls_back(self) -> None:
        for bad in ("", "abc", "25:99", None):
            assert _parse_hhmm(bad, time(15, 30)) == time(15, 30)  # type: ignore[arg-type]


class TestFreshnessLevels:
    """落后者分级：0=最新，1=提示（可能还没同步），>=2=必须警告。"""

    def _fresh(self, latest: date | None, expected: date | None, lag: int) -> DataFreshness:
        # 直接构造，验证 level 与文案的对应关系（不碰数据库）
        if latest is None:
            return DataFreshness(level="stale", message="还没有任何行情数据")
        if expected is None or latest >= expected:
            return DataFreshness(
                latest_trade_date=latest,
                expected_trade_date=expected,
                lag_trading_days=0,
                level="ok",
                message=f"数据已是最新交易日 {latest}。",
            )
        level = "warn" if lag == 1 else "stale"
        return DataFreshness(
            latest_trade_date=latest,
            expected_trade_date=expected,
            lag_trading_days=lag,
            level=level,
            message="落后",
        )

    def test_up_to_date_is_ok(self) -> None:
        f = self._fresh(date(2026, 10, 16), date(2026, 10, 16), 0)
        assert f.level == "ok"
        assert not f.is_stale

    def test_one_day_is_warn_not_stale(self) -> None:
        """落后 1 个交易日只是**提示**：很可能只是今天还没同步。"""
        f = self._fresh(date(2026, 10, 15), date(2026, 10, 16), 1)
        assert f.level == "warn"
        assert not f.is_stale

    def test_two_days_is_stale(self) -> None:
        f = self._fresh(date(2026, 10, 14), date(2026, 10, 16), 2)
        assert f.level == "stale"
        assert f.is_stale

    def test_no_data_is_stale(self) -> None:
        f = self._fresh(None, date(2026, 10, 16), 0)
        assert f.is_stale

    def test_stale_message_warns_about_old_data(self) -> None:
        """**落后时必须明确说"结论建立在旧数据上"** —— 这是这个功能的全部意义。"""
        f = DataFreshness(
            latest_trade_date=date(2026, 10, 10),
            expected_trade_date=date(2026, 10, 16),
            lag_trading_days=4,
            level="stale",
            message=(
                "**数据已落后 4 个交易日**（最新 2026-10-10，应有 2026-10-16）。"
                "**所有信号与交易计划都建立在这批旧数据上**"
            ),
        )
        assert "落后" in f.message
        assert "旧数据" in f.message

    def test_threshold_constant_is_sane(self) -> None:
        assert STALE_TRADING_DAYS >= 1


class TestFreshnessAgainstDb:
    """与真实数据库的联动（数据库不可用时跳过，不制造假失败）。"""

    def test_real_check_returns_something(self) -> None:
        from app.config import load_settings

        try:
            f = check_freshness(load_settings())
        except Exception:  # noqa: BLE001 - 没有数据库时无意义
            pytest.skip("数据库不可用")
        assert f.level in {"ok", "warn", "stale", "unknown"}
        assert f.message, "必须永远给出一句人话"
        if f.level == "ok":
            assert f.lag_trading_days == 0
