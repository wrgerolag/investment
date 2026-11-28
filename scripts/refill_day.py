"""定向补齐某一天的**全池覆盖**（只写不复权）。

为什么不用 `afc data-fill`：它硬限制「只能补当天」（`resolve_day`），
周末补不了上一个交易日。
为什么不用 `afc sync`：它的水位（`sync_state.last_date`）可能已经被推进到目标日，
于是直接判「已是最新」跳过——2026-11-27 的 ETF 缺口就是这么产生的：
15:34 那次补数写了 1,231 只不复权、383 只**退回雪球写成了 qfq**、463 只什么都没写，
但水位照样推到 11-27，之后 sync 再也不看这些标的。

因此本脚本做三件事：
1. **按库里的事实**找缺口（上一交易日有行、目标日没有不复权行），不看水位；
2. 逐只向上游要 `adjust='none'`，**只写上游真的返回了目标日、且口径确实是
   none 的行**——停牌股上游没有行，就不写（停牌日无行是正确状态，补了就是假 K 线）；
3. 补完后把受影响的 `sync_state.last_date` **回退到库里真实的最大日期**，
   让后续 `afc sync` 能自己发现并补（否则水位会一直撒谎）。

用法：
    py -3.12 scripts/refill_day.py --date 2026-11-27 --dry-run
    py -3.12 scripts/refill_day.py --date 2026-11-27
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.data.sources import build_registry  # noqa: E402
from app.db import get_engine, upsert  # noqa: E402
from app.models import CONFLICT_KEYS, daily_bars  # noqa: E402


def prev_trading_day(engine: Any, day: date) -> date | None:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT max(trade_date) FROM trade_calendar "
                "WHERE is_open AND trade_date < :d"
            ),
            {"d": day},
        ).scalar()


def find_gaps(engine: Any, target: date, prev: date, assets: tuple[str, ...]) -> list[tuple[str, str]]:
    """上一交易日有、目标日没有不复权行的标的。"""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT DISTINCT a.code, a.asset_type
                FROM daily_bars a
                WHERE a.trade_date = :prev AND a.adjust = 'none'
                  AND a.asset_type = ANY(:assets)
                  AND NOT EXISTS (
                      SELECT 1 FROM daily_bars b
                      WHERE b.code = a.code AND b.asset_type = a.asset_type
                        AND b.adjust = 'none' AND b.trade_date = :target
                  )
                ORDER BY a.asset_type, a.code
                """
            ),
            {"prev": prev, "target": target, "assets": list(assets)},
        ).fetchall()
    return [(r[0], r[1]) for r in rows]


def repair_watermark(engine: Any, pairs: list[tuple[str, str]]) -> int:
    """把 sync_state 的 none 水位回退到库里真实的最大日期。"""
    if not pairs:
        return 0
    fixed = 0
    with engine.begin() as conn:
        for code, asset_type in pairs:
            actual = conn.execute(
                text(
                    "SELECT max(trade_date) FROM daily_bars "
                    "WHERE code = :c AND asset_type = :a AND adjust = 'none'"
                ),
                {"c": code, "a": asset_type},
            ).scalar()
            if actual is None:
                continue
            result = conn.execute(
                text(
                    "UPDATE sync_state SET last_date = :d "
                    "WHERE code = :c AND adjust = 'none' AND last_date IS DISTINCT FROM :d"
                ),
                {"d": actual, "c": code},
            )
            fixed += int(result.rowcount or 0)
    return fixed


def main() -> int:
    parser = argparse.ArgumentParser(description="定向补齐某一天的全池覆盖（只写不复权）")
    parser.add_argument("--date", required=True, help="目标交易日 YYYY-MM-DD")
    parser.add_argument("--asset", default="etf,stock", help="逗号分隔：etf,stock,index")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 只（调试用）")
    parser.add_argument("--dry-run", action="store_true", help="只探测不写库")
    args = parser.parse_args()

    target = date.fromisoformat(args.date)
    assets = tuple(a.strip() for a in args.asset.split(",") if a.strip())
    settings = load_settings()
    engine = get_engine(settings)

    prev = prev_trading_day(engine, target)
    if prev is None:
        print(f"交易日历里找不到 {target} 之前的交易日")
        return 2

    gaps = find_gaps(engine, target, prev, assets)
    if args.limit:
        gaps = gaps[: args.limit]
    print(f"目标日 {target}，上一交易日 {prev}，缺口 {len(gaps)} 只")
    if not gaps:
        return 0

    registry = build_registry(adjust="none", timeout=20)
    stats: Counter[str] = Counter()
    filled: list[tuple[str, str]] = []
    problems: list[str] = []

    for index, (code, asset_type) in enumerate(gaps, start=1):
        start = target - timedelta(days=10)
        try:
            result = registry.fetch_daily_bars(
                code, start, target, asset_type=asset_type, adjust="none"
            )
        except Exception as exc:  # noqa: BLE001 - 单只失败不该中断整批
            stats["fetch_error"] += 1
            problems.append(f"{code} 拉取异常：{type(exc).__name__}: {exc}")
            continue

        # 只认「目标日 + 口径确实是 none」的行：请求 none 却拿到 qfq 的源，
        # 写进去就是口径欺诈，宁可留缺口。
        bars = [
            b for b in result.bars
            if b.trade_date == target and (b.adjust or "none") == "none"
        ]
        if not bars:
            if result.no_data:
                stats["no_upstream"] += 1  # 多半是停牌/未上市，正确状态
            else:
                stats["no_target_row"] += 1
                problems.append(f"{code} 有数据但没有 {target} 这一行（源 {result.source}）")
            continue

        if args.dry_run:
            stats["would_fill"] += 1
            print(f"  [dry] {code} {asset_type} 源={result.source} 收盘={bars[0].close}")
            continue

        rows = []
        for bar in bars:
            row = bar.to_row()
            row.update({"code": code, "asset_type": asset_type, "adjust": "none"})
            if not row.get("source"):
                row["source"] = result.source
            rows.append(row)
        upsert(daily_bars, rows, list(CONFLICT_KEYS["daily_bars"]), engine=engine)
        stats["filled"] += 1
        filled.append((code, asset_type))
        if index % 50 == 0:
            print(f"  进度 {index}/{len(gaps)}：已补 {stats['filled']}，无数据 {stats['no_upstream']}")

    if not args.dry_run and filled:
        fixed = repair_watermark(engine, filled)
        print(f"水位修复：{fixed} 条 sync_state 回退到真实日期")

    print("\n=== 结果 ===")
    for key in ("filled", "no_upstream", "no_target_row", "fetch_error", "would_fill"):
        if stats.get(key):
            print(f"  {key}: {stats[key]}")
    if problems:
        print(f"\n需要注意 {len(problems)} 条（前 10）：")
        for line in problems[:10]:
            print("  ", line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
