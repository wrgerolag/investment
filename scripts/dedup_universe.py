"""清理 universe 表的重复行（保留每个 code+asset_type 最新的一行）。

为什么会有重复
--------------
`universe` 的唯一约束是 (code, asset_type)。早期版本用 `upsert()`
写入，而它的返回值口径是**受影响行数**，一度被读成"写了 0 行像失败"；
实际上重复插入是**不可能**发生的（唯一约束会挡住）。

不过实测确实看到了同码多行 —— 原因是**唯一约束是后加的**
（003 迁移建表时就有，但更早的 002 手写建表没有），或者手工插入过。
本脚本按"保留 id 最大的一行"清理，并报告清理了多少。

用法：
    python scripts/dedup_universe.py --dry-run
    python scripts/dedup_universe.py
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


def main() -> int:
    parser = argparse.ArgumentParser(description="清理 universe 重复行")
    parser.add_argument("--dry-run", action="store_true", help="只报告不删除")
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)

    dup = read_df(
        text(
            """
            SELECT code, asset_type, count(*) AS n,
                   string_agg(DISTINCT category, '/') AS categories,
                   string_agg(DISTINCT source, ' + ') AS sources
            FROM universe
            GROUP BY code, asset_type HAVING count(*) > 1
            ORDER BY n DESC, code
            """
        ),
        engine=engine,
    )
    total = read_df(text("SELECT count(*) AS n FROM universe"), engine=engine)
    print(f"universe 总行数：{int(total.iloc[0]['n']):,d}")

    if dup.empty:
        print("没有重复行 ✓")
        return 0

    print(f"\n发现 {len(dup)} 组重复（涉及 {int(dup['n'].sum())} 行）：")
    for row in dup.head(15).to_dict("records"):
        print(
            f"  {row['code']:8s} {row['asset_type']:6s} ×{row['n']}  "
            f"类别={row['categories']}  来源={str(row['sources'])[:60]}"
        )
    if len(dup) > 15:
        print(f"  …… 另有 {len(dup) - 15} 组")

    if args.dry_run:
        print("\n--dry-run：未删除任何行")
        return 0

    with engine.begin() as conn:
        # 保留每组 id 最大的一行
        result = conn.execute(
            text(
                """
                DELETE FROM universe u
                USING universe keep
                WHERE u.code = keep.code
                  AND u.asset_type = keep.asset_type
                  AND u.id < keep.id
                """
            )
        )
        removed = result.rowcount or 0

    after = read_df(text("SELECT count(*) AS n FROM universe"), engine=engine)
    print(f"\n已删除 {removed} 行；现在总行数 {int(after.iloc[0]['n']):,d}")
    print("提示：类别是按合并后的类型/名称重算的，建议重新跑一次")
    print("      python -m app.cli pick refresh")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
