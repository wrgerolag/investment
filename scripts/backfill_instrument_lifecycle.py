"""回填标的全生命周期状态（退市 / 清盘 / 未上市 / 未知）。

数据来源（按可信度排序）：
1. **交易所退市名录**（akshare `stock_info_sh_delist` / `stock_info_sz_delist`）
   → `delisted`，带终止上市日；名录同时落 `instrument_delistings`，
   即使该标的没有本地行情也留档。
2. **universe.data_status='unlisted'**（雪球确认有代码无行情）→ `unlisted`。
3. **行情缺失反推**：ETF 最后一根日线早于全市场最新交易日 120 天以上
   → `liquidated`（ETF 极少长期停牌，但仍是推断，source 会标明）。
4. **行情新鲜度**：最后一根日线在最近 10 个自然日内 → `active`。
5. 其余一律 `unknown`（**不默认 active**）。

用法::

    python scripts/backfill_instrument_lifecycle.py            # 联网抓退市名录
    python scripts/backfill_instrument_lifecycle.py --offline  # 只用手头数据

本脚本只写 instruments 生命周期字段与退市名录，不动日线、不动收益。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
from loguru import logger
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df, transaction  # noqa: E402

#: 最后一根日线早于全市场最新交易日这么多天 → 推断 ETF 已清盘
LIQUIDATED_DAYS = 120
#: 最后一根日线在最近这么多天内 → 视为仍在交易
ACTIVE_DAYS = 10


def fetch_delistings() -> pd.DataFrame:
    """抓沪深退市名录；失败返回空表（由调用方决定是否用库内旧数据）。"""
    import akshare as ak

    frames = []
    try:
        sh = ak.stock_info_sh_delist().rename(
            columns={
                "公司代码": "code",
                "公司简称": "name",
                "上市日期": "list_date",
                "暂停上市日期": "delist_date",
            }
        )
        sh["exchange"] = "SH"
        frames.append(sh)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[生命周期] 上交所退市名录抓取失败：{type(exc).__name__}: {exc}")
    try:
        sz = ak.stock_info_sz_delist().rename(
            columns={
                "证券代码": "code",
                "证券简称": "name",
                "上市日期": "list_date",
                "终止上市日期": "delist_date",
            }
        )
        sz["exchange"] = "SZ"
        frames.append(sz)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[生命周期] 深交所退市名录抓取失败：{type(exc).__name__}: {exc}")
    if not frames:
        return pd.DataFrame(columns=["code", "name", "exchange", "list_date", "delist_date"])
    out = pd.concat(frames, ignore_index=True)
    out["code"] = out["code"].astype(str).str.zfill(6)
    out["list_date"] = pd.to_datetime(out["list_date"], errors="coerce").dt.date
    out["delist_date"] = pd.to_datetime(out["delist_date"], errors="coerce").dt.date
    return out.drop_duplicates(subset=["code"])


def save_delistings(engine, listings: pd.DataFrame) -> int:
    if listings.empty:
        return 0
    rows = [
        {
            "code": row["code"],
            "name": row.get("name"),
            "exchange": row.get("exchange"),
            "list_date": row.get("list_date"),
            "delist_date": row.get("delist_date"),
            "source": "exchange_delist_list",
        }
        for _, row in listings.iterrows()
    ]
    with transaction(engine) as conn:
        conn.execute(
            text(
                """
                INSERT INTO instrument_delistings
                    (code, name, exchange, list_date, delist_date, source, fetched_at)
                VALUES (:code, :name, :exchange, :list_date, :delist_date, :source, now())
                ON CONFLICT (code) DO UPDATE SET
                    name = EXCLUDED.name,
                    exchange = EXCLUDED.exchange,
                    list_date = COALESCE(EXCLUDED.list_date, instrument_delistings.list_date),
                    delist_date = COALESCE(EXCLUDED.delist_date, instrument_delistings.delist_date),
                    source = EXCLUDED.source,
                    fetched_at = now()
                """
            ),
            rows,
        )
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true", help="不联网，只用库内退市名录")
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)

    if not args.offline:
        listings = fetch_delistings()
        saved = save_delistings(engine, listings)
        print(f"退市名录：抓取 {len(listings)} 条，写入 {saved} 条")
    else:
        listings = pd.DataFrame()
        print("离线模式：跳过退市名录抓取")

    stored = read_df(
        text("select code, list_date, delist_date from instrument_delistings"), engine=engine
    )
    delist_map = {
        str(row["code"]): row.to_dict() for _, row in stored.iterrows()
    }
    unlisted = {
        str(row["code"])
        for _, row in read_df(
            text("select code from universe where data_status = 'unlisted'"), engine=engine
        ).iterrows()
    }
    bars = read_df(
        text(
            "select code, min(trade_date) first_bar, max(trade_date) last_bar "
            "from daily_bars where adjust='qfq' group by code"
        ),
        engine=engine,
    )
    first_bar = {str(r["code"]): r["first_bar"] for _, r in bars.iterrows()}
    last_bar = {str(r["code"]): r["last_bar"] for _, r in bars.iterrows()}
    market_last = max(last_bar.values()) if last_bar else None
    logger.info(f"[生命周期] 全市场最新日线 {market_last}，退市名录 {len(delist_map)} 条")

    instruments = read_df(
        text("select code, asset_type from instruments"), engine=engine
    )
    now = datetime.now()
    updates = []
    counts: dict[str, int] = {}
    for _, row in instruments.iterrows():
        code, asset_type = str(row["code"]), str(row["asset_type"])
        last = last_bar.get(code)
        listing = delist_map.get(code)
        list_date = first_bar.get(code)

        if listing is not None and listing.get("delist_date") is not None:
            status, source = "delisted", "exchange_delist_list"
            delist_date = listing["delist_date"]
            list_date = listing.get("list_date") or list_date
        elif asset_type == "etf" and code in unlisted:
            status, source, delist_date = "unlisted", "unlisted", None
        elif (
            asset_type == "etf"
            and last is not None
            and market_last is not None
            and (market_last - last).days > LIQUIDATED_DAYS
        ):
            status, source, delist_date = "liquidated", "last_bar_inference", last
        elif last is not None and market_last is not None and (market_last - last).days <= ACTIVE_DAYS:
            status, source, delist_date = "active", "bar_recency", None
        else:
            status, source, delist_date = "unknown", "no_recent_bar", None

        counts[status] = counts.get(status, 0) + 1
        updates.append(
            {
                "code": code,
                "asset_type": asset_type,
                "lifecycle_status": status,
                "list_date": list_date,
                "delist_date": delist_date,
                "source": source,
                "checked_at": now,
            }
        )

    with transaction(engine) as conn:
        conn.execute(
            text(
                """
                UPDATE instruments SET
                    lifecycle_status = :lifecycle_status,
                    list_date = :list_date,
                    delist_date = :delist_date,
                    lifecycle_source = :source,
                    lifecycle_checked_at = :checked_at
                WHERE code = :code AND asset_type = :asset_type
                """
            ),
            updates,
        )

    with_bars = sum(1 for code in delist_map if code in last_bar)
    print("\n=== instruments 生命周期分布 ===")
    for status, count in sorted(counts.items(), key=lambda item: -item[1]):
        print(f"  {status:12s} {count:5d}")
    print(f"\n退市名录总数 {len(delist_map)}；其中有本地日线 {with_bars} 只")
    print(f"（其余 {len(delist_map) - with_bars} 只没有行情，是幸存者偏差的真实缺口）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
