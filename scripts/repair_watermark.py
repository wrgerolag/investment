"""重置某个标的的水位到最后一条真实数据处，让水位领先的"空洞"能被重新补齐。

背景：
    早期版本在「数据源无数据」时一律推进水位，可能把仍未披露的交易日跳过
    （水位 > 库里实际最后一天）。修复后新出现的情况不再发生，但**历史遗留的
    领先水位**不会自己回退。本脚本把它拉回真实数据处，下一次 sync 就会重试。

用法::

    python scripts/repair_watermark.py                 # 检查所有标的，修正领先的水位
    python scripts/repair_watermark.py --dry-run       # 只报告不修改
    python scripts/repair_watermark.py --code 110022   # 只处理指定标的
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402


def load_pairs(engine, code: str | None) -> list[dict]:
    """列出每个 (code, data_type, adjust) 的水位与实际数据最新日期。"""
    where = "WHERE s.code = :code" if code else ""
    params = {"code": code} if code else {}
    frame = read_df(
        text(
            f"""
            SELECT
                s.code, s.data_type, s.adjust, s.last_date,
                CASE WHEN s.data_type = 'fund_nav'
                     THEN (SELECT max(n.nav_date) FROM fund_nav n WHERE n.code = s.code)
                     ELSE (SELECT max(b.trade_date) FROM daily_bars b
                            WHERE b.code = s.code AND b.adjust = s.adjust)
                END AS data_last
            FROM sync_state s
            {where}
            ORDER BY s.code
            """
        ),
        params,
        engine=engine,
    )
    return frame.to_dict("records") if not frame.empty else []


def main() -> int:
    parser = argparse.ArgumentParser(description="修正领先于真实数据的水位")
    parser.add_argument("--code", default=None, help="只处理指定标的")
    parser.add_argument("--dry-run", action="store_true", help="只报告不修改")
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)
    rows = load_pairs(engine, args.code)
    if not rows:
        print("没有同步记录，无需修复")
        return 0

    fixed = 0
    for row in rows:
        last_date = row["last_date"]
        data_last = row["data_last"]
        if data_last is None:
            print(f"  {row['code']:8s} {row['data_type']:12s} 库里没有任何数据，跳过")
            continue
        if last_date is not None and last_date > data_last:
            ahead = "领先"
            print(
                f"  {row['code']:8s} {row['data_type']:12s} 水位 {last_date} {ahead} 实际数据 {data_last}"
                f" -> 回退到 {data_last}"
            )
            if not args.dry_run:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            """
                            UPDATE sync_state
                               SET last_date = :last_date,
                                   last_error = :err,
                                   updated_at = now()
                             WHERE code = :code AND data_type = :data_type AND adjust = :adjust
                            """
                        ),
                        {
                            "last_date": data_last,
                            "err": (
                                f"水位曾领先于实际数据（{last_date} > {data_last}），"
                                "已由 repair_watermark.py 回退，下次同步会重试该区间"
                            ),
                            "code": row["code"],
                            "data_type": row["data_type"],
                            "adjust": row["adjust"],
                        },
                    )
            fixed += 1
        else:
            print(f"  {row['code']:8s} {row['data_type']:12s} 水位 {last_date} 实际数据 {data_last} —— 正常")

    print()
    if fixed:
        print(f"共 {'发现' if args.dry_run else '修正'} {fixed} 条领先水位")
        if not args.dry_run:
            print("下一步： python -m app.cli sync    # 会重试被跳过的交易日")
    else:
        print("没有发现领先的水位，无需修复 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
