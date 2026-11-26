
"""只读探针：统计退市股 raw（不复权）日线缺口，供回补前后对比。

两个口径都报（并说明差异）：

* instruments.lifecycle_status='delisted' —— 需求里写的口径；但被整体排除在
  instruments 之外的退市代码不在此表里（实测这 108 只全都不在）。
* instrument_delistings —— 脚本 backfill_delisted_raw.py 真正用的口径。

用法::

    python scripts/probe_delisted_remaining.py            # 人看
    python scripts/probe_delisted_remaining.py --quiet     # 只打印一行 REMAINING ...
输出另存 data/audit/probe_delisted_remaining_<stamp>.json。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "data" / "audit"
PROGRESS_PATH = ROOT / "data" / "repairs" / "delisted_raw_progress.json"

# B 股（200xxx/900xxx）与北交所（4xxxxx/8xxxxx/920xxx）整体不补
EXCL = (
    "NOT LIKE '2%' AND code NOT LIKE '9%' AND code NOT LIKE '4%' "
    "AND code NOT LIKE '8%' AND code NOT LIKE '920%'"
)

NO_RAW = """
NOT EXISTS (
    SELECT 1 FROM daily_bars b
    WHERE b.code = t.code AND b.asset_type = 'stock' AND b.adjust = 'none'
)
"""


def rows(engine, sql: str) -> list[dict]:
    return read_df(text(sql), engine=engine).to_dict("records")


def main() -> int:
    parser = argparse.ArgumentParser(description="退市股 raw 日线缺口探针")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--quiet", action="store_true", help="只打印一行 REMAINING ...")
    args = parser.parse_args()

    engine = get_engine(load_settings(args.config))

    # 口径 A：instruments.lifecycle_status='delisted'（不含 B 股/北交所）
    a = rows(
        engine,
        f"""
SELECT count(*) AS total,
       count(*) FILTER (WHERE EXISTS (
           SELECT 1 FROM daily_bars b
           WHERE b.code = i.code AND b.asset_type = 'stock' AND b.adjust = 'none'
       )) AS with_raw
FROM instruments i
WHERE i.asset_type = 'stock' AND i.lifecycle_status = 'delisted' AND i.code {EXCL}
""",
    )[0]

    # 口径 B：instrument_delistings（脚本实际使用的退市全集）
    b = rows(
        engine,
        f"""
SELECT count(*) AS total,
       count(*) FILTER (WHERE EXISTS (
           SELECT 1 FROM daily_bars b
           WHERE b.code = t.code AND b.asset_type = 'stock' AND b.adjust = 'none'
       )) AS with_raw
FROM instrument_delistings t WHERE t.code {EXCL}
""",
    )[0]

    missing = rows(
        engine,
        f"""
SELECT t.code, t.delist_date
FROM instrument_delistings t
WHERE t.code {EXCL} AND {NO_RAW}
ORDER BY t.code
""",
    )
    agg = rows(
        engine,
        f"""
SELECT count(DISTINCT b.code) AS codes, count(*) AS rows
FROM daily_bars b
WHERE b.asset_type = 'stock' AND b.adjust = 'none'
  AND b.code IN (SELECT t.code FROM instrument_delistings t WHERE t.code {EXCL})
""",
    )[0]
    src = rows(
        engine,
        f"""
SELECT b.source, count(DISTINCT b.code) AS codes, count(*) AS rows
FROM daily_bars b
WHERE b.asset_type = 'stock' AND b.adjust = 'none'
  AND b.code IN (SELECT t.code FROM instrument_delistings t WHERE t.code {EXCL})
GROUP BY b.source ORDER BY rows DESC
""",
    )

    progress = json.loads(PROGRESS_PATH.read_text(encoding="utf-8")) if PROGRESS_PATH.exists() else {}
    pstat = Counter((v or {}).get("status", "<none>") for v in progress.values())
    failed = {c: v for c, v in progress.items() if (v or {}).get("status") == "failed"}
    missing_codes = [m["code"] for m in missing]
    unreached = [c for c in missing_codes if c not in progress]

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "universe_instruments": {
            "total": int(a["total"]),
            "with_raw": int(a["with_raw"]),
            "missing": int(a["total"]) - int(a["with_raw"]),
        },
        "universe_delistings": {
            "total": int(b["total"]),
            "with_raw": int(b["with_raw"]),
            "missing": int(b["total"]) - int(b["with_raw"]),
        },
        "raw_rows_for_delisted": int(agg["rows"] or 0),
        "raw_codes_for_delisted": int(agg["codes"] or 0),
        "source_dist": src,
        "progress_entries": len(progress),
        "progress_status": dict(pstat),
        "progress_failed": {c: v for c, v in list(failed.items())[:50]},
        "missing_codes": missing_codes,
        "missing_not_in_progress": unreached,
        "missing_detail": missing,
    }
    AUDIT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = AUDIT / f"probe_delisted_remaining_{stamp}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")

    if args.quiet:
        print(
            f"REMAINING {len(missing_codes)} RAWCODES {report['raw_codes_for_delisted']}"
            f" RAWROWS {report['raw_rows_for_delisted']}"
        )
        return 0

    keys = (
        "universe_instruments",
        "universe_delistings",
        "raw_rows_for_delisted",
        "raw_codes_for_delisted",
        "source_dist",
        "progress_entries",
        "progress_status",
    )
    print(json.dumps({k: report[k] for k in keys}, ensure_ascii=False, indent=1, default=str))
    print(f"missing={len(missing_codes)}  (not in progress: {len(unreached)})")
    if failed:
        print("progress failed sample:", json.dumps(dict(list(failed.items())[:5]), ensure_ascii=False, default=str))
    print("OUT", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
