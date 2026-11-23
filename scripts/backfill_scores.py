"""回填历史市场温度评分（让仪表盘的趋势图有内容）。

用途：
    程序刚上线时 `market_score` 表里只有当天一条，温度趋势图几乎是空的。
    本脚本利用**本地已有的历史日线**逐日重算温度评分（不联网、幂等 upsert），
    一次性把最近 N 个交易日补上。

用法::

    python scripts/backfill_scores.py                 # 最近 120 个交易日，每 2 天一算
    python scripts/backfill_scores.py --days 250 --step 1
    python scripts/backfill_scores.py --dry-run       # 只统计要算多少天，不写库
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.analysis.market_score import compute_market_score  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402
from app.utils.logger import setup_logger  # noqa: E402


def recent_trade_dates(engine, limit: int, step: int) -> list[date]:
    """本地库中最近 limit 个交易日，按 step 抽样（越近越密不影响单点计算）。"""
    frame = read_df(
        text(
            """
            SELECT DISTINCT trade_date FROM daily_bars
            WHERE adjust = 'none' OR adjust = 'qfq'
            ORDER BY trade_date DESC LIMIT :limit
            """
        ),
        {"limit": limit},
        engine=engine,
    )
    if frame.empty:
        return []
    days = [row.date() if hasattr(row, "date") else row for row in frame["trade_date"]]
    days = sorted(days)
    return days[:: max(1, step)]


def main() -> int:
    parser = argparse.ArgumentParser(description="回填历史市场温度评分")
    parser.add_argument("--days", type=int, default=120, help="回看多少个交易日（默认 120）")
    parser.add_argument("--step", type=int, default=2, help="每隔几天算一次（默认 2）")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    parser.add_argument("--quiet", action="store_true", help="只输出汇总")
    args = parser.parse_args()

    settings = load_settings()
    setup_logger(settings.logs_dir, "WARNING" if args.quiet else "INFO")
    engine = get_engine(settings)

    targets = recent_trade_dates(engine, args.days * max(1, args.step), args.step)
    if not targets:
        print("本地没有日线数据，请先运行： python -m app.cli sync")
        return 1

    print(f"将回填 {len(targets)} 个交易日的市场温度（{targets[0]} ~ {targets[-1]}）")
    if args.dry_run:
        print("dry-run：未写库")
        return 0

    started = time.time()
    ok = 0
    skipped = 0
    for index, day in enumerate(targets, start=1):
        result = compute_market_score(settings, trade_date=day, persist=True, days=120)
        if result is None:
            skipped += 1
        else:
            ok += 1
            if not args.quiet:
                print(f"  [{index}/{len(targets)}] {day} -> {result.total_score:.1f} ({result.position_advice})")

    print(f"完成：成功 {ok} 天，跳过 {skipped} 天，耗时 {time.time() - started:.1f}s")
    print("查看效果： python -m app.cli web  →  「市场温度」页面")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
