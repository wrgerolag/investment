"""037 双读比对：同一段历史，用旧 qfq 与「原始价 × 后复权因子」各算一遍指标。

设计 §8 第 2 步（docs/design/data-package-import.md）：抽 50 只票、近 3 年，
跑 20 日动量 / 60 日波动 / MACD，输出差异分布。差异应只来自复权口径。

用法：
    python scripts/adj_basis_compare.py
    python scripts/adj_basis_compare.py --sample 20 --years 3
    python scripts/adj_basis_compare.py --json

输出：
    data/reports/adj_basis_diff_metrics_<YYYYMMDD>.csv   逐票逐指标
    data/reports/adj_basis_diff_metrics_<YYYYMMDD>.json  分布摘要

只读数据库；不写 daily_bars、不改读路径（切读是第 3 步，需单独决策）。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.data.import_pkg.basis import (  # noqa: E402
    METRIC_KEYS,
    MIN_POINTS,
    compare_series,
    summarize,
)
from app.data.import_pkg.verify import DIFF_SAMPLE_CODES, REPORT_DIR  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402

SAMPLE_SQL = text(
    """
    SELECT DISTINCT code FROM daily_bars
    WHERE adjust = 'qfq' AND asset_type = 'stock'
    ORDER BY code
    LIMIT :n
    """
)

QFQ_SQL = text(
    """
    SELECT trade_date, close FROM daily_bars
    WHERE asset_type = 'stock' AND code = :code AND adjust = 'qfq'
      AND trade_date >= :start
    ORDER BY trade_date
    """
)

RAW_SQL = text(
    """
    SELECT b.trade_date, b.close AS raw_close, f.hfq_factor AS factor
    FROM daily_bars b
    LEFT JOIN adj_factor f
           ON f.asset_type = b.asset_type AND f.code = b.code
          AND f.trade_date = b.trade_date
    WHERE b.asset_type = 'stock' AND b.code = :code AND b.adjust = 'none'
      AND b.trade_date >= :start
    ORDER BY b.trade_date
    """
)


def _series(frame: pd.DataFrame, column: str) -> pd.Series:
    if frame.empty or column not in frame.columns:
        return pd.Series(dtype="float64")
    return pd.Series(
        pd.to_numeric(frame[column], errors="coerce").to_numpy(),
        index=pd.DatetimeIndex(frame["trade_date"]),
    ).dropna()


def compare_one(engine: Any, code: str, start: date) -> dict[str, Any]:
    params = {"code": code, "start": start}
    qfq = read_df(QFQ_SQL, params, engine=engine, parse_dates=["trade_date"])
    raw = read_df(RAW_SQL, params, engine=engine, parse_dates=["trade_date"])
    result = compare_series(
        _series(qfq, "close"),
        _series(raw, "raw_close"),
        _series(raw, "factor"),
    )
    result["code"] = code
    if result["n_new"] < MIN_POINTS:
        result["skip_reason"] = (
            "no_pkg_bars" if result["n_new"] == 0 else f"too_few_points:{result['n_new']}"
        )
    else:
        result["skip_reason"] = None
    return result


def write_reports(rows: list[dict[str, Any]], summary: dict[str, Any], *, sample: int, years: int) -> tuple[Path, Path]:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = f"{date.today():%Y%m%d}"
    csv_path = REPORT_DIR / f"adj_basis_diff_metrics_{stamp}.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["code", "metric", "old", "new", "rel_diff", "n_old", "n_new", "n_common", "skip_reason"]
        )
        for row in rows:
            for key in METRIC_KEYS:
                writer.writerow(
                    [
                        row["code"],
                        key,
                        _fmt(row.get(f"{key}_old")),
                        _fmt(row.get(f"{key}_new")),
                        _fmt(row.get(f"{key}_rel")),
                        row["n_old"],
                        row["n_new"],
                        row["n_common"],
                        row["skip_reason"] or "",
                    ]
                )
    json_path = REPORT_DIR / f"adj_basis_diff_metrics_{stamp}.json"
    payload = {
        "generated_at": pd.Timestamp.now().isoformat(timespec="seconds"),
        "sample_requested": sample,
        "years": years,
        "summary": summary,
        "skipped": [
            {"code": row["code"], "reason": row["skip_reason"], "n_new": row["n_new"]}
            for row in rows
            if row["skip_reason"]
        ],
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return csv_path, json_path


def _fmt(value: Any) -> str:
    if value is None:
        return ""
    return f"{float(value):.6f}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="037 双读比对（旧 qfq vs 原始价×后复权因子）")
    parser.add_argument("--sample", type=int, default=DIFF_SAMPLE_CODES, help="抽样只数（默认 50）")
    parser.add_argument("--years", type=int, default=3, help="回看年数（默认 3）")
    parser.add_argument("--json", action="store_true", help="只打印摘要 JSON")
    args = parser.parse_args(argv)

    settings = load_settings("config.yaml")
    engine = get_engine(settings)
    start = date.today() - timedelta(days=365 * args.years + 7)

    codes = [row["code"] for row in read_df(SAMPLE_SQL, {"n": args.sample}, engine=engine).to_dict("records")]
    if not codes:
        print("库里没有 qfq 股票日线，无法比对")
        return 2

    rows = [compare_one(engine, code, start) for code in codes]
    summary = summarize(rows)
    csv_path, json_path = write_reports(rows, summary, sample=args.sample, years=args.years)

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"样本 {len(rows)} 只，近 {args.years} 年，起点 {start}")
        for key in METRIC_KEYS:
            stats = summary["metrics"][key]
            print(
                f"  {key:12s} n={stats['n']:2d} missing={stats['missing']:2d} "
                f"mean_abs={_fmt(stats['mean_abs']) or '-'} median_abs={_fmt(stats['median_abs']) or '-'} "
                f"p90_abs={_fmt(stats['p90_abs']) or '-'} max_abs={_fmt(stats['max_abs']) or '-'} "
                f">1%={stats['n_over_1pct']} >10%={stats['n_over_10pct']}"
            )
        skipped = [row for row in rows if row["skip_reason"]]
        if skipped:
            print(f"  跳过 {len(skipped)} 只：" + ", ".join(f"{row['code']}({row['skip_reason']})" for row in skipped[:10]))
        print(f"报告：{csv_path}")
        print(f"摘要：{json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
