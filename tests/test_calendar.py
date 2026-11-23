"""交易日计算测试（对应验收「单元测试至少覆盖：交易日计算」）。

覆盖点：
1. 周末不是交易日
2. 区间交易日计数 / 枚举
3. 上一/下一交易日（跨越周末）
4. 非交易日取最近交易日
5. 数据源失败时退化为「周一至周五」估计（不阻断主流程）
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.data.calendar import (
    TradingCalendar,
    iter_days,
    last_trading_day,
    next_trading_day,
    trading_days_between,
)


class TestWeekendHandling:
    def test_saturday_sunday_not_trading(self) -> None:
        saturday = date(2024, 1, 6)
        sunday = date(2024, 1, 7)
        assert saturday.weekday() == 5
        assert sunday.weekday() == 6
        assert not trading_days_between(saturday, saturday)
        assert not trading_days_between(sunday, sunday)

    def test_weekday_is_trading_when_no_calendar(self) -> None:
        friday = date(2024, 1, 5)
        assert trading_days_between(friday, friday) == [friday]

    def test_empty_when_start_after_end(self) -> None:
        assert trading_days_between(date(2024, 2, 1), date(2024, 1, 1)) == []


class TestTradingDayRange:
    def test_count_one_week(self) -> None:
        # 2024-01-01(周一) ~ 2024-01-07(周日) -> 5 个工作日
        days = trading_days_between(date(2024, 1, 1), date(2024, 1, 7))
        assert len(days) == 5
        assert days[0] == date(2024, 1, 1)
        assert days[-1] == date(2024, 1, 5)

    def test_calendar_uses_known_open_days(self, calendar_with_days: TradingCalendar) -> None:
        # 日历里只有工作日 -> 与纯函数结果一致
        days = calendar_with_days.trading_days(date(2024, 1, 1), date(2024, 1, 14))
        assert len(days) == 10
        assert date(2024, 1, 6) not in days  # 周六
        assert date(2024, 1, 7) not in days  # 周日

    def test_calendar_honours_holiday(self) -> None:
        """交易日历里被标记为休市的工作日不应算作交易日（模拟春节/国庆）。

        注意：区间内的日期判定是权威的；区间**之外**的日期只能按工作日估计
        （`is_known()` 会返回 False，调用方据此知道这是估计值）。
        """
        open_days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        closed = [date(2024, 1, 1), date(2024, 1, 5)]  # 元旦休市 + 区间外显式标记
        calendar = TradingCalendar(open_days, closed_known=closed, source="test")
        days = calendar.trading_days(date(2024, 1, 1), date(2024, 1, 5))
        assert date(2024, 1, 1) not in days, "被标记为休市的日期必须排除"
        assert days == [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
        assert calendar.is_known(date(2024, 1, 3)) is True
        assert calendar.is_known(date(2024, 1, 1)) is True

    def test_dates_inside_coverage_but_unlisted_are_closed(self) -> None:
        """已覆盖区间内「查不到」= 休市（因为覆盖时把每一天都写进了日历）。"""
        calendar = TradingCalendar([date(2024, 1, 2), date(2024, 1, 4)], source="test")
        assert calendar.is_trading_day(date(2024, 1, 3)) is False  # 区间内的工作日但未列出
        assert calendar.is_known(date(2024, 1, 3)) is True

    def test_dates_beyond_coverage_fall_back_to_weekday(self) -> None:
        """区间之外只能估计：is_known=False，但方法仍要给出可用答案。"""
        calendar = TradingCalendar([date(2024, 1, 2)], source="test")
        beyond = date(2024, 1, 12)  # 周五，超出已覆盖区间
        assert calendar.is_known(beyond) is False
        assert calendar.is_trading_day(beyond) is True
        assert calendar.is_trading_day(date(2024, 1, 13)) is False  # 周六


class TestPrevNextTradingDay:
    def test_prev_skips_weekend(self, calendar_with_days: TradingCalendar) -> None:
        # 2024-01-08 是周一，上一交易日应为 2024-01-05（周五）
        assert calendar_with_days.prev_trading_day(date(2024, 1, 8)) == date(2024, 1, 5)

    def test_next_skips_weekend(self, calendar_with_days: TradingCalendar) -> None:
        # 2024-01-05 是周五，下一交易日应为 2024-01-08（周一）
        assert calendar_with_days.next_trading_day(date(2024, 1, 5)) == date(2024, 1, 8)

    def test_latest_open_on_or_before_weekend(self, calendar_with_days: TradingCalendar) -> None:
        # 周六 -> 取周五
        assert calendar_with_days.latest_open_on_or_before(date(2024, 1, 6)) == date(2024, 1, 5)
        # 周三 -> 就是自己
        assert calendar_with_days.latest_open_on_or_before(date(2024, 1, 3)) == date(2024, 1, 3)

    def test_module_level_helpers_without_calendar(self) -> None:
        # 纯函数版本（无日历）：周六 -> 上一个交易日是周五
        assert last_trading_day(date(2024, 1, 6)) == date(2024, 1, 5)
        assert next_trading_day(date(2024, 1, 5)) == date(2024, 1, 8)


class TestIterDays:
    def test_inclusive_range(self) -> None:
        days = iter_days(date(2024, 1, 1), date(2024, 1, 3))
        assert days == [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]

    def test_single_day(self) -> None:
        assert iter_days(date(2024, 1, 1), date(2024, 1, 1)) == [date(2024, 1, 1)]

    def test_reversed_range(self) -> None:
        assert iter_days(date(2024, 1, 3), date(2024, 1, 1)) == []


class TestCalendarFallback:
    def test_fetch_failure_falls_back_to_weekdays(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """所有日历来源都失败时，必须退化为工作日估计而不是抛异常。"""
        from app.data import calendar as calendar_module

        def boom() -> list[date]:
            raise ConnectionError("模拟数据源不可达")

        monkeypatch.setitem(calendar_module.CALENDAR_FETCHERS, "akshare", boom)
        monkeypatch.setitem(calendar_module.CALENDAR_FETCHERS, "local", boom)

        calendar = TradingCalendar()
        calendar.ensure_coverage(date(2024, 1, 1), date(2024, 1, 7), persist=False)
        assert calendar.is_complete is False
        # 兜底：工作日算交易日，周末不算
        assert calendar.is_trading_day(date(2024, 1, 5)) is True
        assert calendar.is_trading_day(date(2024, 1, 6)) is False

    def test_local_file_fetcher_reads_cache(self) -> None:
        """离线日历缓存文件可被读取（首次生成后即可断网运行）。"""
        from app.data.calendar import LOCAL_CALENDAR_FILE, fetch_trade_calendar_local

        if not LOCAL_CALENDAR_FILE.is_file():
            pytest.skip("离线日历缓存尚未生成：python scripts/build_calendar_cache.py")
        days = fetch_trade_calendar_local()
        assert len(days) > 1000
        assert days == sorted(days)
        assert all(isinstance(d, date) for d in days)

    def test_add_open_and_closed_days(self) -> None:
        calendar = TradingCalendar()
        calendar.add_open_days([date(2024, 1, 1)])
        assert calendar.is_trading_day(date(2024, 1, 1))
        calendar.add_closed_days([date(2024, 1, 1)])
        assert not calendar.is_trading_day(date(2024, 1, 1))

    def test_trading_days_ignores_closed_weekday(self) -> None:
        """工作日但被标记休市 -> 不算交易日（春节场景）。"""
        calendar = TradingCalendar([date(2024, 2, 8)], closed_known=[date(2024, 2, 9), date(2024, 2, 12)])
        days = calendar.trading_days(date(2024, 2, 8), date(2024, 2, 13))
        assert date(2024, 2, 9) not in days
        assert date(2024, 2, 12) not in days
        assert date(2024, 2, 13) in days

    def test_calendar_count_matches_list(self, calendar_with_days: TradingCalendar) -> None:
        start, end = date(2024, 1, 1), date(2024, 1, 31)
        assert calendar_with_days.count(start, end) == len(calendar_with_days.trading_days(start, end))
        assert calendar_with_days.count(start, end) == 23  # 2024 年 1 月的工作日数

    def test_next_trading_day_from_far_future(self, calendar_with_days: TradingCalendar) -> None:
        """日历覆盖范围之外的日期也要能给出答案（用工作日回退推算）。"""
        far = date(2024, 1, 31) + timedelta(days=1)
        result = next_trading_day(far)
        assert result.weekday() < 5
