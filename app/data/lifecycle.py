"""标的全生命周期状态的刷新（退市 / 清盘 / 未上市 / 未知）。

数据来源（按可信度排序）：

1. **交易所退市名录**（akshare `stock_info_sh_delist` / `stock_info_sz_delist`）
   → `delisted`，带终止上市日；名录同时落 `instrument_delistings`，
   即使该标的没有本地行情也留档（量化幸存者偏差用）。
2. **universe.data_status='unlisted'**（有代码无行情）→ `unlisted`。
3. **行情缺失反推**：ETF 最后一根日线早于全市场最新交易日 120 天以上
   → `liquidated`（ETF 极少长期停牌，但仍是推断，source 会标明）。
4. **行情新鲜度**：最后一根日线在最近 10 个自然日内 → `active`。
5. 其余一律 `unknown`（**不默认 active**）。

行情口径：只读 `daily_bars.adjust='none'`（方案 A 后库里只存不复权），
且必须按 `(asset_type, code)` 分组——同一个 6 位代码可以是股票又是指数
（`000001` 既是平安银行又是上证指数），只按 code 分组会把两者混成一行。

刷新频率：交易所名录每天只变几条，但抓取只有 2 个请求，成本可忽略；
`is_due` 默认 7 天内不重复刷，由 `fill_day` 每日调用时自带去重。
"""

from __future__ import annotations

import time
from datetime import date, datetime
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import text

from app.db import read_df, transaction

#: 最后一根日线早于全市场最新交易日这么多天 → 推断 ETF 已清盘
LIQUIDATED_DAYS = 120
#: 最后一根日线在最近这么多天内 → 视为仍在交易
ACTIVE_DAYS = 10
#: 生命周期刷新间隔（天）
DUE_DAYS = 7
#: 交易所名录来源标识（写入 instrument_delistings.source / lifecycle_source）
DELIST_SOURCE = "exchange_delist_list"


def fetch_delistings() -> pd.DataFrame:
    """抓沪深退市名录；单个交易所失败只告警，两个都失败返回空表。"""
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
    except Exception as exc:  # noqa: BLE001 - 交易所接口偶发失败不该中断流程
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


def save_delistings(engine: Any, listings: pd.DataFrame, *, fetched_at: datetime | None = None) -> int:
    """写入退市名录（主键 code 幂等覆盖；日期用 COALESCE 只补不清）。"""
    if listings.empty:
        return 0
    fetched_at = fetched_at or datetime.now()
    rows = [
        {
            "code": row["code"],
            "name": row.get("name"),
            "exchange": row.get("exchange"),
            "list_date": row.get("list_date"),
            "delist_date": row.get("delist_date"),
            "source": DELIST_SOURCE,
            "fetched_at": fetched_at,
        }
        for _, row in listings.iterrows()
    ]
    with transaction(engine) as conn:
        conn.execute(
            text(
                """
                INSERT INTO instrument_delistings
                    (code, name, exchange, list_date, delist_date, source, fetched_at)
                VALUES (:code, :name, :exchange, :list_date, :delist_date, :source, :fetched_at)
                ON CONFLICT (code) DO UPDATE SET
                    name = EXCLUDED.name,
                    exchange = EXCLUDED.exchange,
                    list_date = COALESCE(EXCLUDED.list_date, instrument_delistings.list_date),
                    delist_date = COALESCE(EXCLUDED.delist_date, instrument_delistings.delist_date),
                    source = EXCLUDED.source,
                    fetched_at = EXCLUDED.fetched_at
                """
            ),
            rows,
        )
    return len(rows)


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    stamp = pd.Timestamp(value)
    return None if pd.isna(stamp) else stamp.date()


def classify(
    *,
    asset_type: str,
    listing_delist_date: Any = None,
    is_unlisted: bool = False,
    last_bar: Any = None,
    market_last: Any = None,
) -> tuple[str, str, date | None]:
    """把单只标的的可用证据映射成 (lifecycle_status, source, delist_date)。

    纯函数，便于单测；调用方负责准备证据（交易所名录、universe、最后一根日线）。
    """
    last = _as_date(last_bar)
    market = _as_date(market_last)
    delist = _as_date(listing_delist_date)
    if delist is not None:
        return "delisted", DELIST_SOURCE, delist
    if asset_type == "etf" and is_unlisted:
        return "unlisted", "unlisted", None
    if asset_type == "etf" and last and market and (market - last).days > LIQUIDATED_DAYS:
        return "liquidated", "last_bar_inference", last
    if last and market and (market - last).days <= ACTIVE_DAYS:
        return "active", "bar_recency", None
    return "unknown", "no_recent_bar", None


def _last_checked(engine: Any) -> datetime | None:
    frame = read_df(
        text("select max(lifecycle_checked_at) as last_checked from instruments"), engine=engine
    )
    if frame.empty or pd.isna(frame.iloc[0]["last_checked"]):
        return None
    return pd.Timestamp(frame.iloc[0]["last_checked"]).to_pydatetime()


def is_due(
    engine: Any, *, today: date | None = None, days: int = DUE_DAYS
) -> tuple[bool, datetime | None]:
    """离上次刷新是否已超过 days 天；从未刷新过视为到期。"""
    checked = _last_checked(engine)
    if checked is None:
        return True, None
    today = today or date.today()
    return (today - checked.date()).days >= days, checked


def _bar_span(engine: Any) -> tuple[dict[tuple[str, str], date], dict[tuple[str, str], date], dict[str, date]]:
    """按 (asset_type, code) 取首末交易日；同时返回各资产类型的最新交易日。"""
    frame = read_df(
        text(
            "select asset_type, code, min(trade_date) as first_bar, max(trade_date) as last_bar "
            "from daily_bars where adjust = 'none' group by asset_type, code"
        ),
        engine=engine,
    )
    first: dict[tuple[str, str], date] = {}
    last: dict[tuple[str, str], date] = {}
    market_last: dict[str, date] = {}
    for _, row in frame.iterrows():
        key = (str(row["asset_type"]), str(row["code"]))
        first[key] = _as_date(row["first_bar"])
        last[key] = _as_date(row["last_bar"])
        asset_type = key[0]
        if last[key] and (asset_type not in market_last or last[key] > market_last[asset_type]):
            market_last[asset_type] = last[key]
    return first, last, market_last


def refresh_lifecycle(
    engine: Any,
    *,
    offline: bool = False,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """刷新 instruments 生命周期字段；未到期且 force=False 时直接跳过。"""
    started = time.perf_counter()
    now = now or datetime.now()

    due, checked = is_due(engine, today=now.date())
    if not due and not force:
        return {
            "status": "skipped",
            "note": f"上次刷新 {checked:%Y-%m-%d %H:%M}，未到 {DUE_DAYS} 天",
            "last_checked": checked.isoformat(timespec="seconds") if checked else None,
        }

    summary: dict[str, Any] = {"status": "ok", "saved": 0, "counts": {}, "errors": []}

    if not offline:
        try:
            listings = fetch_delistings()
            summary["saved"] = save_delistings(engine, listings, fetched_at=now)
        except Exception as exc:  # noqa: BLE001 - 名录抓不到仍可用库内旧数据继续
            summary["errors"].append(f"退市名录刷新失败：{exc}")
            logger.warning(f"退市名录刷新失败：{exc}")
    else:
        summary["saved"] = 0

    stored = read_df(
        text("select code, name, list_date, delist_date from instrument_delistings"), engine=engine
    )
    delist_map = {str(row["code"]): row.to_dict() for _, row in stored.iterrows()}
    unlisted = {
        str(row["code"])
        for _, row in read_df(
            text("select code from universe where data_status = 'unlisted'"), engine=engine
        ).iterrows()
    }
    first_bar, last_bar, market_last = _bar_span(engine)

    instruments = read_df(text("select code, asset_type from instruments"), engine=engine)
    updates = []
    counts: dict[str, int] = {}
    for _, row in instruments.iterrows():
        code, asset_type = str(row["code"]), str(row["asset_type"])
        key = (asset_type, code)
        listing = delist_map.get(code) or {}
        status, source, delist_date = classify(
            asset_type=asset_type,
            listing_delist_date=listing.get("delist_date"),
            is_unlisted=code in unlisted,
            last_bar=last_bar.get(key),
            market_last=market_last.get(asset_type),
        )
        list_date = _as_date(listing.get("list_date")) or first_bar.get(key)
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

    if updates:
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

    summary.update(
        {
            "counts": counts,
            "instruments": len(updates),
            "market_last": {k: v.isoformat() for k, v in market_last.items()},
            "elapsed_seconds": round(time.perf_counter() - started, 1),
        }
    )
    if summary["errors"]:
        summary["status"] = "partial"
    logger.info(f"生命周期刷新：{counts}，耗时 {summary['elapsed_seconds']}s")
    return summary


def listing_gap(engine: Any) -> dict[str, int]:
    """退市名录与实际行情的覆盖差：多少只退市标的没有任何日线。"""
    frame = read_df(
        text(
            """
            select count(*) as total,
                   count(case when exists (
                       select 1 from daily_bars b where b.code = d.code
                   ) then 1 end) as with_bars
            from instrument_delistings d
            """
        ),
        engine=engine,
    )
    total = int(frame.iloc[0]["total"] or 0)
    with_bars = int(frame.iloc[0]["with_bars"] or 0)
    return {"total": total, "with_bars": with_bars, "missing": total - with_bars}


__all__ = [
    "ACTIVE_DAYS",
    "DELIST_SOURCE",
    "DUE_DAYS",
    "LIQUIDATED_DAYS",
    "classify",
    "fetch_delistings",
    "is_due",
    "listing_gap",
    "refresh_lifecycle",
    "save_delistings",
]
