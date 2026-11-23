"""全标的覆盖核对：与交易日历比对，确认每个标的在区间内没有缺失交易日。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402


def main() -> int:
    settings = load_settings()
    engine = get_engine(settings)

    print("== 行情覆盖 ==")
    bars = read_df(
        text(
            """
            SELECT b.code, b.adjust,
                   count(*) AS stored,
                   min(b.trade_date) AS first_day,
                   max(b.trade_date) AS last_day,
                   (SELECT count(*) FROM trade_calendar c
                     WHERE c.is_open AND c.trade_date BETWEEN min(b.trade_date) AND max(b.trade_date))
                   AS calendar_days,
                   (SELECT count(*) FROM trade_calendar c
                     WHERE c.is_open AND c.trade_date BETWEEN min(b.trade_date) AND max(b.trade_date)
                       AND NOT EXISTS (SELECT 1 FROM daily_bars d
                                        WHERE d.code = b.code AND d.adjust = b.adjust
                                          AND d.trade_date = c.trade_date)) AS missing
            FROM daily_bars b
            GROUP BY b.code, b.adjust
            ORDER BY b.code
            """
        ),
        engine=engine,
    )
    print(bars.to_string(index=False))

    print()
    print("== 基金净值覆盖 ==")
    navs = read_df(
        text(
            """
            SELECT n.code, count(*) AS stored, min(n.nav_date) AS first_day, max(n.nav_date) AS last_day
            FROM fund_nav n GROUP BY n.code ORDER BY n.code
            """
        ),
        engine=engine,
    )
    print(navs.to_string(index=False))

    total_missing = int(bars["missing"].sum()) if not bars.empty else 0

    # 区分「数据源缺口」与「停牌日」：
    #   连续 ≥2 天缺失 -> 更像数据源中断或同步没跑（应当修）
    #   孤立的单天缺失 -> 更像当天停牌/无成交（数据源本来就没有，不该硬报错）
    # 不区分的话，几只长期 ETF 的历史停牌日会永远让"检查不通过"，
    # 于是这个检查会被人忽略——那才是真正的风险。
    isolated = read_df(
        text(
            """
            WITH cal AS (
                SELECT trade_date FROM trade_calendar
                WHERE is_open AND trade_date BETWEEN DATE '2018-01-01' AND DATE '2026-10-15'
            ),
            sp AS (
                SELECT code, min(trade_date) AS d0, max(trade_date) AS d1
                FROM daily_bars WHERE adjust = 'none' AND trade_date >= DATE '2018-01-01'
                GROUP BY code
            ),
            gaps AS (
                SELECT sp.code, c.trade_date
                FROM sp JOIN cal c ON c.trade_date BETWEEN sp.d0 AND sp.d1
                WHERE NOT EXISTS (
                    SELECT 1 FROM daily_bars b
                    WHERE b.code = sp.code AND b.adjust = 'none' AND b.trade_date = c.trade_date
                )
            )
            SELECT code, trade_date,
                   (trade_date - lag(trade_date) OVER (PARTITION BY code ORDER BY trade_date))
                       AS 距上一天
            FROM gaps ORDER BY code, trade_date
            """
        ),
        engine=engine,
    )

    print()
    if isolated.empty:
        print(f"合计缺失交易日：{total_missing}")
        print("结论：全部标的无缺口 ✓")
        return 0

    # 区分「数据源缺口」与「停牌日」，判据是**连续缺失的交易日个数**：
    #   连续 ≥2 个交易日缺失 -> 更像数据源中断或同步没跑（应当排查）
    #   孤立的单日缺失       -> 更像当天停牌/无成交（数据源本来就没有）
    #
    # 注意：不能用"与上一个缺失日的间隔"来判断——那个间隔衡量的是
    # 两个缺口相距多远，与缺口本身有多长完全无关。
    # 实测 159972 在 2026-09-28 缺一天，距上一个缺口 1868 天，
    # 但那只是一个孤立的单日缺口。判据用错了会把停牌日报成数据中断。
    isolated = read_df(
        text(
            """
            WITH cal AS (
                SELECT trade_date FROM trade_calendar
                WHERE is_open AND trade_date BETWEEN DATE '2018-01-01' AND DATE '2026-10-15'
            ),
            sp AS (
                SELECT code, min(trade_date) AS d0, max(trade_date) AS d1
                FROM daily_bars WHERE adjust = 'none' AND trade_date >= DATE '2018-01-01'
                GROUP BY code
            )
            SELECT sp.code, c.trade_date
            FROM sp JOIN cal c ON c.trade_date BETWEEN sp.d0 AND sp.d1
            WHERE NOT EXISTS (
                SELECT 1 FROM daily_bars b
                WHERE b.code = sp.code AND b.adjust = 'none' AND b.trade_date = c.trade_date
            )
            ORDER BY sp.code, c.trade_date
            """
        ),
        engine=engine,
    )

    print()
    if isolated.empty:
        print(f"合计缺失交易日：{total_missing}")
        print("结论：全部标的无缺口 ✓")
        return 0

    # 按标的统计"最长连续缺失交易日数"
    from collections import defaultdict

    by_code: dict[str, list] = defaultdict(list)
    for row in isolated.to_dict("records"):
        day = row["trade_date"]
        # 统一成 date（read_df 可能给 Timestamp 或 date）
        by_code[str(row["code"])].append(day.date() if hasattr(day, "date") else day)

    # 用交易日历的位置差判断是否连续（相邻两个缺失日在日历上紧挨着 = 连续）
    calendar_days = read_df(
        text(
            """
            SELECT trade_date FROM trade_calendar
            WHERE is_open AND trade_date BETWEEN DATE '2018-01-01' AND DATE '2026-10-15'
            ORDER BY trade_date
            """
        ),
        engine=engine,
    )
    index_of = {
        (r.date() if hasattr(r, "date") else r): i
        for i, r in enumerate(calendar_days["trade_date"].tolist())
    }

    print("== 缺失日明细 ==")
    bad: list[str] = []
    lone_days = 0
    for code, days in sorted(by_code.items()):
        days_sorted = sorted(days)
        run = 1
        max_run = 1
        for prev, cur in zip(days_sorted, days_sorted[1:], strict=False):
            if index_of.get(cur, -99) - index_of.get(prev, -99) == 1:
                run += 1
                max_run = max(max_run, run)
            else:
                run = 1
        kind = "连续缺失（需排查）" if max_run >= 2 else "孤立单日（疑停牌）"
        if max_run >= 2:
            bad.append(code)
        else:
            lone_days += len(days_sorted)
        print(f"  {code:8s} 缺失 {len(days_sorted):2d} 天，最长连续 {max_run} 天  {kind}")
        print(f"           {', '.join(str(d) for d in days_sorted)}")

    print()
    print(f"合计缺失交易日：{total_missing}")
    print(f"  孤立单日（疑停牌/无成交）：{lone_days}")
    print(f"  存在连续缺失的标的：{len(bad)} 个 {bad if bad else ''}")
    if bad:
        print("结论：存在连续缺口，请再跑一次 sync 或检查数据源")
        return 1
    print("结论：仅有孤立单日缺口，符合长期 ETF 的停牌特征，无需处理 ✓")
    print("       （这是一个**判断**，不是证明；请人工核对上面列出的日期）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
