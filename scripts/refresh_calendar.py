"""把交易日历刷进数据库（`trade_calendar` 表），覆盖配置的起始年份到今天。

为什么需要它：
    `trade_calendar` 表是增量补全与数据质量检查的**判定依据**。
    如果它只覆盖最近几年，那么更早的行情数据就「没有日历可比对」，
    缺口检查会退化成 0（假安全）。所以导入历史行情后应当把日历补全。

用法::

    python scripts/refresh_calendar.py                 # 用配置的 start_date
    python scripts/refresh_calendar.py --from-year 2015
    python scripts/refresh_calendar.py --end-year 2027  # 顺带覆盖下一年
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.data.calendar import TradingCalendar  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402

#: 数据源（sina）返回的日历是从哪一年开始的；早于此年份只能按工作日推算
DATA_SOURCE_START_YEAR = 1990


def calendar_range(engine) -> tuple[date | None, int]:
    """库里日历已有的最小日期与天数。"""
    frame = read_df(
        text("SELECT min(trade_date) AS first_day, count(*) AS rows FROM trade_calendar"),
        engine=engine,
    )
    if frame.empty or frame.iloc[0]["first_day"] is None:
        return None, 0
    first = frame.iloc[0]["first_day"]
    if hasattr(first, "date"):
        first = first.date()
    return first, int(frame.iloc[0]["rows"])


def main() -> int:
    parser = argparse.ArgumentParser(description="刷新 trade_calendar 表")
    parser.add_argument("--from-year", type=int, default=None, help="起始年份（默认取配置 start_date 的年份）")
    parser.add_argument("--end-year", type=int, default=None, help="结束年份（默认今年 + 1）")
    parser.add_argument("--dry-run", action="store_true", help="只显示将要写入的区间")
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)

    before_first, before_rows = calendar_range(engine)
    print(f"当前日历：{before_rows} 行，起始 {before_first}")

    start = date(args.from_year or settings.start.year, 1, 1)
    end_year = args.end_year or (date.today().year + 1)
    end = date(end_year, 12, 31)

    if before_first is not None and before_first <= start and end <= date.today() + timedelta(days=400):
        print("已覆盖目标区间，无需刷新（如需强制刷新请指定更早的 --from-year）")
        return 0

    print(f"目标区间：{start} ~ {end}")

    # 从数据源拿全量交易日（open_days），这是权威日历
    try:
        calendar = TradingCalendar.from_first_available()
        print(f"已获取权威日历：{len(calendar)} 个交易日，{calendar.min_date} ~ {calendar.max_date}（来源 {calendar.source}）")
    except Exception as exc:  # noqa: BLE001
        print(f"数据源不可用（{type(exc).__name__}: {exc}），改用离线缓存/工作日推算")
        calendar = TradingCalendar()

    if args.dry_run:
        print("dry-run：未写库")
        return 0

    written = calendar.persist(start, end, engine=engine)
    after_first, after_rows = calendar_range(engine)
    print(f"已写入 {written} 行；现在共 {after_rows} 行，起始 {after_first}")

    # 顺带报告区间内的开市日数量，便于与行情覆盖对比
    stats = read_df(
        text(
            """
            SELECT count(*) FILTER (WHERE is_open) AS open_days,
                   count(*) FILTER (WHERE NOT is_open) AS closed_days
            FROM trade_calendar WHERE trade_date BETWEEN :start AND :end
            """
        ),
        {"start": start, "end": end},
        engine=engine,
    )
    print(f"区间内：开市 {int(stats.iloc[0]['open_days'])} 天，休市 {int(stats.iloc[0]['closed_days'])} 天")
    print("下一步： python scripts/check_coverage.py   # 用新日历重新核对行情缺口")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
