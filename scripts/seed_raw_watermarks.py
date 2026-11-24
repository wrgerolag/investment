"""把同步水位从 qfq 迁到 none（方案 A 切读前的一次性种子）。

方案 A 之后同步只写不复权价（`adjust='none'`），而存量水位键是 qfq：
不种子的话，`missing_days` 找不到 none 行，会按配置的 start_date（2018）
给每只标的从头重抓一遍——5,500 只 × 8 年，几小时起步。

这里按 daily_bars 里真实存在的不复权行补一条 none 水位：
last_date = 该标的 raw 的最大交易日。qfq 水位行保留不删（回滚用）。

    python scripts/seed_raw_watermarks.py            # 只统计
    python scripts/seed_raw_watermarks.py --apply    # 写库
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # noqa: E402

from sqlalchemy import text  # noqa: E402
from sqlalchemy.dialects.postgresql import insert as pg_insert  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.data.sources.base import data_type_of  # noqa: E402
from app.db import get_engine  # noqa: E402
from app.models import sync_state  # noqa: E402

#: 只统计真正会被同步的资产类型（场外基金已停用）
ASSET_TYPES = ("stock", "etf", "index")

MAX_DATE_SQL = text(
    "SELECT code, asset_type, MAX(trade_date) AS last_date FROM daily_bars "
    "WHERE adjust = 'none' AND asset_type IN ('stock', 'etf', 'index') "
    "GROUP BY code, asset_type ORDER BY asset_type, code"
)


def _chunks(rows: list[dict[str, Any]], size: int = 500) -> list[list[dict[str, Any]]]:
    return [rows[index : index + size] for index in range(0, len(rows), size)]


def main() -> int:
    parser = argparse.ArgumentParser(description="把 sync_state 水位从 qfq 种子到 none")
    parser.add_argument("--config", "-c", default="config.yaml", help="配置文件路径")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只统计）")
    parser.add_argument(
        "--factor-watermark",
        default=None,
        help="同时把复权因子日更水位设到该日期 YYYY-MM-DD（全量重建完成后用）",
    )
    args = parser.parse_args()

    settings = load_settings(args.config)
    engine = get_engine(settings)
    with engine.connect() as conn:
        rows = conn.execute(MAX_DATE_SQL).mappings().all()

    payload = [
        {
            "code": str(row["code"]),
            "data_type": data_type_of(str(row["asset_type"])),
            # 必须显式写 none：sync_state.adjust 的 server_default 是 'qfq'，
            # 漏掉就会插进 qfq 键（或被 ON CONFLICT 吞掉），水位等于没种。
            "adjust": "none",
            "last_date": row["last_date"],
        }
        for row in rows
    ]
    counts = Counter(str(row["asset_type"]) for row in rows)
    print(f"可种子标的：{len(payload)} 只（{dict(counts)}）")
    if not payload:
        return 0
    if not args.apply:
        print("未加 --apply，只统计。")
        return 0

    with engine.begin() as conn:
        for chunk in _chunks(payload):
            ins = pg_insert(sync_state).values(chunk)
            ins = ins.on_conflict_do_update(
                index_elements=["code", "data_type", "adjust"],
                set_={
                    # 只进不退：已有 none 水位比 raw 最大日更新的保持不动
                    "last_date": text(
                        "GREATEST(COALESCE(sync_state.last_date, EXCLUDED.last_date), "
                        "EXCLUDED.last_date)"
                    ),
                    "updated_at": text("now()"),
                },
            )
            conn.execute(ins)
    print(f"已写入 {len(payload)} 条 adjust='none' 水位")

    if args.factor_watermark:
        from datetime import date

        from app.data.factor import save_sync_day

        day = date.fromisoformat(args.factor_watermark)
        save_sync_day(engine, day)
        print(f"复权因子日更水位已设为 {day}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
