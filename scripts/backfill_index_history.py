"""补齐基准指数的全历史日线（baostock，不复权）。

背景
-----
037 方案 A 之后 daily_bars 只存不复权价，指数本来就没有复权。库里目前只有
000300（2018-01-02 起）、000905（2005-01-04 起）与 1B0016（2018 起），
缺上证指数、缺 000300 的 2005-2017 → 2018 年前算不出超额收益。

口径
----
* asset_type='index'、adjust='none'、source='baostock:index'；
* 冲突键四列 (asset_type, code, trade_date, adjust)，可重复跑（幂等）；
* 同时登记 instruments（status=active），并把 sync_state 的 index_daily/none
  水位推到最新日，避免下一次 sync 从 2018 重新拉。

用法::

    python scripts/backfill_index_history.py --dry-run
    python scripts/backfill_index_history.py --apply
    python scripts/backfill_index_history.py --codes 000001,000300 --apply
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402
from app.data.sources.baostock_source import BaostockSource  # noqa: E402
from app.db import get_engine, upsert_batch  # noqa: E402
from app.models import CONFLICT_KEYS, daily_bars  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
AUDIT_DIR = ROOT / "data" / "audit"

#: 默认要补的基准（代码 -> 名称）。只补指数的「全历史」，已有更早日期的保留。
DEFAULT_CODES = {
    "000001": "上证指数",
    "000300": "沪深300",
    "000905": "中证500",
    "399001": "深证成指",
    "399006": "创业板指",
}
START = date(1990, 1, 1)
SOURCE = "baostock:index"
CONFLICT = list(CONFLICT_KEYS["daily_bars"])


def fetch(source: BaostockSource, code: str, end: date) -> list[Any]:
    bars = source.fetch_daily_bars(code, START, end, asset_type="index", adjust="none")
    return [bar for bar in bars if bar.close and bar.close > 0]


def bar_rows(code: str, bars: list[Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for bar in bars:
        row = bar.to_row()
        row.update({"asset_type": "index", "adjust": "none", "source": SOURCE, "code": code})
        rows.append(row)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="补齐基准指数全历史（baostock）")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--codes", default="", help="逗号分隔；默认补 5 个基准")
    parser.add_argument("--end", default="", help="截止日 YYYY-MM-DD（默认今天）")
    parser.add_argument("--apply", action="store_true", help="真正写库")
    args = parser.parse_args()

    settings = load_settings(args.config)
    engine = get_engine(settings)
    end = date.fromisoformat(args.end) if args.end else date.today()
    codes = {c.strip().zfill(6) for c in args.codes.split(",") if c.strip()} or set(DEFAULT_CODES)

    started = time.time()
    summary: dict[str, Any] = {"apply": args.apply, "end": str(end), "codes": {}}
    source = BaostockSource()
    try:
        source.login()
        for code in sorted(codes):
            name = DEFAULT_CODES.get(code, code)
            try:
                bars = fetch(source, code, end)
            except Exception as exc:  # noqa: BLE001 - 单个指数失败不影响其它
                summary["codes"][code] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
                logger.warning(f"{code} 取数失败：{exc}")
                continue
            if not bars:
                summary["codes"][code] = {"status": "no_bars"}
                continue

            first, last = bars[0].trade_date, bars[-1].trade_date
            written = 0
            if args.apply:
                written = upsert_batch(daily_bars, bar_rows(code, bars), conflict_cols=CONFLICT, engine=engine)
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "INSERT INTO instruments (code, name, asset_type, market, status, list_date) "
                            "VALUES (:code, :name, 'index', :market, 'active', :list_date) "
                            "ON CONFLICT (code, asset_type) DO UPDATE SET "
                            "name = EXCLUDED.name, status = 'active', "
                            "list_date = LEAST(instruments.list_date, EXCLUDED.list_date), "
                            "updated_at = CURRENT_TIMESTAMP"
                        ),
                        {"code": code, "name": name, "market": "sh" if not code.startswith("399") else "sz",
                         "list_date": first},
                    )
                    # 水位推到最新日：日更只需补 end 之后
                    conn.execute(
                        text(
                            "INSERT INTO sync_state (code, data_type, adjust, last_date) "
                            "VALUES (:code, 'index_daily', 'none', :last_date) "
                            "ON CONFLICT (code, data_type, adjust) DO UPDATE SET "
                            "last_date = GREATEST(COALESCE(sync_state.last_date, EXCLUDED.last_date), EXCLUDED.last_date), "
                            "updated_at = now()"
                        ),
                        {"code": code, "last_date": last},
                    )
            summary["codes"][code] = {
                "status": "done" if args.apply else "dry_run",
                "rows": len(bars),
                "written": written,
                "first": str(first),
                "last": str(last),
            }
            logger.info(f"{code} {summary['codes'][code]}")
    finally:
        source.logout()

    summary["elapsed_seconds"] = round(time.time() - started, 1)
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    out = AUDIT_DIR / f"backfill_index_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    import json

    out.write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    logger.info(f"完成：{out}")
    return 1 if any(v.get("status") == "failed" for v in summary["codes"].values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
