"""清点本地数据：哪些标的、多长历史、哪些复权口径。

用途：判断某个策略在这套数据上是否**可回测**。
例如「国债 ETF + 红利低波」的哑铃配置需要债券类标的的日线，
如果没有，那个策略就只能标注"当前不可回测"。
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

    print("== daily_bars（股票/ETF/指数日线）==")
    bars = read_df(
        text(
            """
            SELECT b.code, i.name, i.asset_type, b.adjust,
                   count(*) AS n, min(b.trade_date) AS d0, max(b.trade_date) AS d1,
                   count(*) FILTER (WHERE b.amount IS NULL) AS no_amount
            FROM daily_bars b
            LEFT JOIN instruments i ON i.code = b.code
            GROUP BY b.code, i.name, i.asset_type, b.adjust
            ORDER BY i.asset_type NULLS LAST, b.code
            """
        ),
        engine=engine,
    )
    print(bars.to_string(index=False))

    print()
    print("== fund_nav（场外基金净值）==")
    navs = read_df(
        text(
            """
            SELECT n.code, i.name, count(*) AS n,
                   min(n.nav_date) AS d0, max(n.nav_date) AS d1
            FROM fund_nav n
            LEFT JOIN instruments i ON i.code = n.code
            GROUP BY n.code, i.name ORDER BY n.code
            """
        ),
        engine=engine,
    )
    print(navs.to_string(index=False))

    print()
    print("== 自选池 ==")
    print(f"  stocks : {settings.watchlist.stocks}")
    print(f"  etfs   : {settings.watchlist.etfs}")
    print(f"  funds  : {settings.watchlist.funds}")
    print(f"  indices: {settings.watchlist.indices}")

    print()
    print("== 关键判定：有没有债券类标的（哑铃/风险平价的防守腿）==")
    has_bond = read_df(
        text(
            """
            SELECT count(*) AS bond_like FROM instruments
            WHERE name LIKE '%债%' OR name LIKE '%国债%' OR name LIKE '%货币%'
            """
        ),
        engine=engine,
    )
    print(has_bond.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
