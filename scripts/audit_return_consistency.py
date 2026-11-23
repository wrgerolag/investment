"""交叉验证：标的池里的区间收益 vs 用净值独立算出的收益。

为什么必须做这个：
    `universe.ret_*` 来自基金排行接口（外部数据，本项目未复现）。
    如果它与"用真实净值算出来的收益"系统性不一致，那么筛选、排名、
    最终推荐都会建立在错误数字上——**用户照着买就会亏**。
    之前只做了单边质量闸门（超限值置空），没做双边交叉验证。

用法：
    python scripts/audit_return_consistency.py
    python scripts/audit_return_consistency.py --limit 40
"""

from __future__ import annotations

import argparse
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.analysis.fund import load_nav_series  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402


def nav_return(series: pd.Series, days: int) -> float | None:
    """按自然日回看算区间收益（与 etf_backfill 口径一致）。"""
    if series is None or len(series) < 5:
        return None
    s = series.copy()
    s.index = pd.to_datetime(s.index)
    s = s.sort_index()
    end = s.index[-1].date()
    start = end - timedelta(days=days)
    window = s[s.index.date >= start]
    if len(window) < 5:
        return None
    base = float(window.iloc[0])
    return (float(window.iloc[-1]) / base - 1.0) if base > 0 else None


def main() -> int:
    parser = argparse.ArgumentParser(description="区间收益交叉验证")
    parser.add_argument("--limit", type=int, default=30, help="最多检查多少只")
    parser.add_argument("--tolerance", type=float, default=0.15,
                        help="相对偏差超过多少算不一致（默认 15%）")
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)

    # 只查"库里已有净值"的基金——否则没有独立数据可对
    codes = read_df(
        text(
            """
            SELECT u.code, u.name, u.category,
                   u.ret_1m, u.ret_3m, u.ret_6m, u.ret_1y
            FROM universe u
            WHERE EXISTS (SELECT 1 FROM fund_nav n WHERE n.code = u.code)
              AND u.ret_1y IS NOT NULL
            ORDER BY u.code
            LIMIT :limit
            """
        ),
        {"limit": args.limit},
        engine=engine,
    )
    if codes.empty:
        print("没有可交叉验证的标的（库里没有对应的基金净值）")
        print("提示：先对入围候选跑一次 `pick screen`（会补净值），再跑本检查")
        return 0

    print(f"交叉验证 {len(codes)} 只（库里有净值、且池里有区间收益）")
    print()
    print(f"{'代码':8s} {'名称':22s} {'窗口':6s} {'池里':>9s} {'净值重算':>9s} {'偏差':>9s}")
    print("-" * 78)

    mismatches = 0
    compared = 0
    windows = [("ret_1m", 30), ("ret_3m", 91), ("ret_6m", 182), ("ret_1y", 365)]

    for row in codes.to_dict("records"):
        code = str(row["code"])
        try:
            series = load_nav_series(settings, code)
        except Exception as exc:  # noqa: BLE001
            print(f"{code:8s} 读取净值失败：{exc}")
            continue
        if series is None or len(series) < 20:
            continue

        for field_name, days in windows:
            pool_value = row.get(field_name)
            if pool_value is None or pd.isna(pool_value):
                continue
            mine = nav_return(series, days)
            if mine is None:
                continue
            compared += 1
            diff = float(pool_value) - mine
            # 相对偏差按绝对值算（收益可能为负，不能用比值）
            big = abs(diff) > args.tolerance
            flag = "  <<<" if big else ""
            if big:
                mismatches += 1
            print(
                f"{code:8s} {str(row['name'])[:20]:22s} {field_name:6s} "
                f"{float(pool_value):+9.2%} {mine:+9.2%} {diff:+9.2%}{flag}"
            )

    print()
    print(f"对比了 {compared} 个 (标的, 窗口) 组合；偏差超过 {args.tolerance:.0%} 的：{mismatches}")
    if mismatches:
        print()
        print("注意：两边口径不完全相同——")
        print("  · 池里的收益来自排行接口，可能是**交易日**窗口")
        print("  · 本脚本用**自然日**回看（与 etf_backfill 一致）")
        print("  因此小幅差异是预期的。但如果偏差达到几十个百分点，")
        print("  就不是口径问题，而是**数据错误**，会让筛选与推荐建立在错数字上。")
    else:
        print("两边口径基本一致 ✓（考虑交易日/自然日的口径差异后）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
