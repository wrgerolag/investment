"""回填 `daily_bars.pct_chg`（涨跌幅）——从相邻收盘价精确重算。

为什么需要
----------
`pct_chg` 的列映射曾经漏了 baostock 的驼峰写法 `pctChg`，而 baostock 是
数据源第一优先级。于是**全库 46636 行 `pct_chg` 全是 NULL**：

    市场温度里的「情绪因子」（权重 0.15）统计涨跌家数，
    拿到 0 行 -> 每次退回中性分 50 -> **该因子结构性失效**。

修复映射只对**今后写入**生效（`ON CONFLICT DO UPDATE` 会覆盖，
但不会主动去把老行重算一遍）。要真正救活这个因子，必须回填历史。

为什么不重新同步一遍
--------------------
1. 要拉 17 个标的 × 6.8 年，慢且吃限流额度；
2. **没必要**——涨跌幅就是相邻收盘价的变化率，本地就能精确算出：

       pct_chg = (close / prev_close - 1) × 100

   对 `adjust='none'` 与官方口径**完全一致**（就是原始收盘价）。
   对复权序列，涨跌幅本来也不该用复权价算，但本库每个 code 只有唯一
   一种 `adjust`，且 qfq 序列的比例变化与 none 序列相同，
   所以按 (code, adjust) 分组算出的结果同样正确。

用法：
    python scripts/backfill_pct_chg.py            # 只回填 NULL 的行
    python scripts/backfill_pct_chg.py --all      # 全部重算（覆盖已有值）
    python scripts/backfill_pct_chg.py --dry-run  # 只看会改多少行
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

#: 回填语句。用窗口函数取同一 (code, adjust) 的上一行收盘价。
#: **必须在窗口里带 adjust**：否则 qfq 与 none 两个序列会互相串行，
#: 算出跨口径的假涨跌幅（本库现在没有这种 code，但换个库就会踩）。
_FILL = """
WITH ordered AS (
    SELECT code, trade_date, adjust,
           close,
           lag(close) OVER (PARTITION BY code, adjust ORDER BY trade_date) AS prev_close
    FROM daily_bars
    WHERE close IS NOT NULL
),
computed AS (
    SELECT code, trade_date, adjust,
           round(((close / prev_close - 1) * 100)::numeric, 4) AS pct
    FROM ordered
    WHERE prev_close IS NOT NULL AND prev_close <> 0
)
UPDATE daily_bars b
SET pct_chg = c.pct
FROM computed c
WHERE b.code = c.code AND b.trade_date = c.trade_date AND b.adjust = c.adjust
  AND ({scope})
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="回填 daily_bars.pct_chg")
    parser.add_argument("--all", action="store_true", help="全部重算（默认只填 NULL 的行）")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)

    before = read_df(
        text("SELECT count(*) n, count(pct_chg) has_pct FROM daily_bars"), engine=engine
    )
    total = int(before.iloc[0]["n"])
    filled = int(before.iloc[0]["has_pct"])
    print(f"回填前：{total} 行，其中 {filled} 行有 pct_chg（{filled / max(1, total):.1%}）")

    scope = "TRUE" if args.all else "b.pct_chg IS NULL"
    if args.dry_run:
        pending = read_df(
            text(f"SELECT count(*) n FROM daily_bars b WHERE {scope}"), engine=engine
        )
        print(f"[dry-run] 将尝试回填 {int(pending.iloc[0]['n'])} 行；未写入任何数据。")
        return 0

    with engine.begin() as conn:
        result = conn.execute(text(_FILL.format(scope=scope)))
        changed = result.rowcount

    after = read_df(
        text("SELECT count(*) n, count(pct_chg) has_pct FROM daily_bars"), engine=engine
    )
    filled_after = int(after.iloc[0]["has_pct"])
    print(f"回填后：{filled_after} 行有 pct_chg（{filled_after / max(1, total):.1%}）")
    print(f"本次更新 {changed} 行")

    # 首行没有前收盘价，天然算不出来——明确说明，避免被当成漏填
    missing = total - filled_after
    if missing:
        print(
            f"仍有 {missing} 行没有涨跌幅：这些是每个 (代码,复权) 序列的**首行**，"
            "没有前收盘价，无法计算（这是正常的）。"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
