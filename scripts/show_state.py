"""查看同步水位与缺失情况（诊断用，输出为纯文本表格）。"""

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

    print("== sync_state 水位 ==")
    frame = read_df(
        text(
            """
            SELECT code, data_type AS dtype, adjust, last_date,
                   retry_count AS retry, last_success_at AS last_ok,
                   left(coalesce(last_error, ''), 60) AS err
            FROM sync_state ORDER BY data_type, code
            """
        ),
        engine=engine,
    )
    print(frame.to_string(index=False))

    print()
    print("== 各标的缺失的交易日总数（对比 trade_calendar）==")
    gaps = read_df(
        text(
            """
            WITH span AS (
                SELECT s.code, s.adjust, s.data_type,
                       min(b.trade_date) AS d0, max(b.trade_date) AS d1
                FROM sync_state s
                JOIN daily_bars b ON b.code = s.code AND b.adjust = s.adjust
                GROUP BY s.code, s.adjust, s.data_type
            )
            SELECT sp.code, sp.data_type AS dtype, sp.d0 AS first_day, sp.d1 AS last_day,
                   (SELECT count(*) FROM daily_bars b
                     WHERE b.code = sp.code AND b.adjust = sp.adjust) AS stored,
                   (SELECT count(*) FROM trade_calendar c
                     WHERE c.is_open AND c.trade_date BETWEEN sp.d0 AND sp.d1) AS expected
            FROM span sp ORDER BY sp.code
            """
        ),
        engine=engine,
    )
    if not gaps.empty:
        gaps["gap"] = gaps["expected"] - gaps["stored"]
        print(gaps.to_string(index=False))
        print(f"\n合计缺口：{int(gaps['gap'].sum())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
