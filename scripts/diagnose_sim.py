"""诊断模拟仓：换手来源、现金拖累、按年表现。

用来回答"为什么收益这么低"——是市场问题还是实现问题。
"""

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

    print("== 按年成交笔数与费用 ==")
    frame = read_df(
        text(
            """
            SELECT account_id, extract(year FROM trade_date)::int AS yr,
                   count(*) AS trades,
                   sum(total_fee) AS fees,
                   sum(CASE WHEN side='buy' THEN amount ELSE 0 END) AS bought,
                   sum(CASE WHEN side='sell' THEN amount ELSE 0 END) AS sold
            FROM sim_trade GROUP BY account_id, yr ORDER BY account_id, yr
            """
        ),
        engine=engine,
    )
    if not frame.empty:
        print(frame.to_string(index=False))

    print()
    print("== 现金占比（现金拖累）==")
    cash = read_df(
        text(
            """
            SELECT account_id,
                   avg(cash / nullif(equity,0)) AS avg_cash_ratio,
                   min(cash / nullif(equity,0)) AS min_cash_ratio,
                   max(cash / nullif(equity,0)) AS max_cash_ratio,
                   avg(position_count) AS avg_positions
            FROM sim_equity GROUP BY account_id ORDER BY account_id
            """
        ),
        engine=engine,
    )
    print(cash.to_string(index=False))

    print()
    print("== 市场状态分布（决策台账）==")
    regime = read_df(
        text(
            """
            SELECT account_id, regime, count(*) AS days
            FROM sim_decision GROUP BY account_id, regime ORDER BY account_id, days DESC
            """
        ),
        engine=engine,
    )
    print(regime.to_string(index=False))

    print()
    print("== 每年末权益 ==")
    equity = read_df(
        text(
            """
            SELECT account_id, extract(year FROM trade_date)::int AS yr,
                   max(equity) AS year_high, min(equity) AS year_low,
                   (array_agg(equity ORDER BY trade_date DESC))[1] AS year_end
            FROM sim_equity GROUP BY account_id, yr ORDER BY account_id, yr
            """
        ),
        engine=engine,
    )
    print(equity.to_string(index=False))

    print()
    print("== 基准对照：同期 510300 / 008163 的买入持有 ==")
    bench = read_df(
        text(
            """
            WITH s AS (
                SELECT b.code, min(b.trade_date) AS d0, max(b.trade_date) AS d1
                FROM daily_bars b WHERE b.code IN ('510300','510500')
                  AND b.adjust='none' AND b.trade_date >= DATE '2020-01-02'
                GROUP BY b.code
            )
            SELECT s.code,
                   (SELECT close FROM daily_bars x WHERE x.code=s.code AND x.adjust='none'
                     AND x.trade_date=s.d0) AS p0,
                   (SELECT close FROM daily_bars x WHERE x.code=s.code AND x.adjust='none'
                     AND x.trade_date=s.d1) AS p1
            FROM s
            """
        ),
        engine=engine,
    )
    if not bench.empty:
        bench["buy_hold_pct"] = (bench["p1"] / bench["p0"] - 1) * 100
        print(bench.to_string(index=False))

    nav = read_df(
        text(
            """
            SELECT (SELECT unit_nav FROM fund_nav WHERE code='008163' ORDER BY nav_date LIMIT 1) AS n0,
                   (SELECT unit_nav FROM fund_nav WHERE code='008163' ORDER BY nav_date DESC LIMIT 1) AS n1,
                   (SELECT min(nav_date) FROM fund_nav WHERE code='008163') AS d0,
                   (SELECT max(nav_date) FROM fund_nav WHERE code='008163') AS d1
            """
        ),
        engine=engine,
    )
    if not nav.empty:
        row = nav.iloc[0]
        print(
            f"008163 红利低波联接 {row['d0']}~{row['d1']}: "
            f"{row['n0']} -> {row['n1']} = {(row['n1'] / row['n0'] - 1) * 100:+.2f}%"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
