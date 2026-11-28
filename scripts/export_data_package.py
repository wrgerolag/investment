"""导出可移植的数据包：不复权日线 + 阶梯复权因子 + 交易日历。

用途：把本地 PostgreSQL 里的行情导成「另一台机器/云工作区」能直接吃进去的
压缩 CSV（每行一条记录），避免搬运 84GB 的厂商原始包（其中绝大部分是分钟线）。

口径与项目读层一致：
- `daily_bars` 只导 `adjust='none'`（不复权原始价），前复权由阶梯因子现算。
- `adj_factor_step` 是 baostock 除权事件阶梯因子（稀疏，仅公司行动日有行）。
  某代码没有阶梯 = 无除权事件，因子恒为 1.0。
- 首条阶梯之前的日期，取**首条因子值**（不是 1.0），与 `prices.factor_for` 一致。

用法：
    py -3.12 scripts/export_data_package.py --out data/exports/afc_pkg_20261128
    py -3.12 scripts/export_data_package.py --out ... --since 2015-01-01   # 只要近年
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402
from app.db import get_engine  # noqa: E402

# 导出列：只保留回测/指标真正要用的，去掉 updated_at/source 等机器本地字段。
BAR_COLS = "code, trade_date, open, high, low, close, pre_close, volume, amount, pct_chg"
FACTOR_COLS = "code, trade_date, hfq_factor"

CHUNK_HINT = 1 << 20  # 1MB


def _raw_conn(settings) -> Any:  # noqa: ANN001 - psycopg 连接，避免顶层依赖
    engine = get_engine(settings)
    return engine.raw_connection().driver_connection


def _copy_to_gzip(conn: Any, sql: str, path: Path) -> int:  # noqa: ANN401
    """流式 COPY 到 gzip，返回写入的原始字节数（用于粗估压缩比）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with gzip.open(path, "wb", compresslevel=6) as fh:
        with conn.cursor() as cur:
            with cur.copy(sql) as copy:
                for block in copy:
                    if isinstance(block, memoryview):
                        block = block.tobytes()
                    fh.write(block)
                    written += len(block)
    return written


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(CHUNK_HINT), b""):
            h.update(block)
    return h.hexdigest()


def _count(conn: Any, sql: str) -> int:  # noqa: ANN401
    with conn.cursor() as cur:
        cur.execute(sql)
        row = cur.fetchone()
    return int(row[0]) if row else 0


def _date_range(conn: Any, table: str, extra: str = "") -> list[str | None]:  # noqa: ANN401
    sql = f"SELECT min(trade_date)::text, max(trade_date)::text FROM {table} {extra}"
    with conn.cursor() as cur:
        cur.execute(sql)
        row = cur.fetchone()
    return [row[0], row[1]] if row else [None, None]


def export(out: Path, *, since: date | None, split_year: bool) -> dict[str, Any]:
    settings = load_settings()
    conn = _raw_conn(settings)
    conn.autocommit = True  # 长 COPY 不需要事务，避免长事务卡 vacuum

    manifest: dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "local postgres ashare_fund",
        "schema_version": 1,
        "note": "不复权日线 + 阶梯复权因子；前复权 = close * factor / factor_latest，需自行现算",
        "files": [],
    }

    since_sql = f" AND trade_date >= '{since.isoformat()}'" if since else ""
    if since:
        manifest["since"] = since.isoformat()

    # ---- 交易日历 ----
    cal = out / "calendar.csv.gz"
    _copy_to_gzip(
        conn,
        "COPY (SELECT trade_date, is_open FROM trade_calendar ORDER BY trade_date) "
        "TO STDOUT WITH (FORMAT csv, HEADER true)",
        cal,
    )
    manifest["files"].append({"path": cal.name, "rows": _count(conn, "SELECT count(*) FROM trade_calendar")})

    # ---- 标的表：回测的标的池与上市/退市日都读它，缺了会跑出空池 ----
    inst = out / "instruments.csv.gz"
    _copy_to_gzip(
        conn,
        "COPY (SELECT code, name, asset_type, market, status, list_date, delist_date, "
        "tradable, lifecycle_status FROM instruments ORDER BY asset_type, code) "
        "TO STDOUT WITH (FORMAT csv, HEADER true)",
        inst,
    )
    manifest["files"].append({"path": inst.name, "rows": _count(conn, "SELECT count(*) FROM instruments")})

    # ---- 股票日线：按年分片，单文件小、便于增量拉取 ----
    years: list[int] = []
    if split_year:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT extract(year FROM trade_date)::int AS y FROM daily_bars "
                f"WHERE asset_type='stock' AND adjust='none'{since_sql} ORDER BY y"
            )
            years = [int(r[0]) for r in cur.fetchall()]

    if years:
        for y in years:
            path = out / "stock_daily" / f"stock_{y}.csv.gz"
            sql = (
                f"COPY (SELECT {BAR_COLS} FROM daily_bars "
                f"WHERE asset_type='stock' AND adjust='none' "
                f"AND trade_date >= '{y}-01-01' AND trade_date < '{y + 1}-01-01' "
                "ORDER BY code, trade_date) TO STDOUT WITH (FORMAT csv, HEADER true)"
            )
            _copy_to_gzip(conn, sql, path)
            rows = _count(
                conn,
                "SELECT count(*) FROM daily_bars WHERE asset_type='stock' AND adjust='none' "
                f"AND trade_date >= '{y}-01-01' AND trade_date < '{y + 1}-01-01'",
            )
            manifest["files"].append({"path": f"stock_daily/{path.name}", "rows": rows, "year": y})
    else:
        path = out / "stock_daily" / "stock_all.csv.gz"
        _copy_to_gzip(
            conn,
            f"COPY (SELECT {BAR_COLS} FROM daily_bars WHERE asset_type='stock' "
            f"AND adjust='none'{since_sql} ORDER BY code, trade_date) "
            "TO STDOUT WITH (FORMAT csv, HEADER true)",
            path,
        )
        manifest["files"].append({"path": f"stock_daily/{path.name}", "rows": _count(conn, f"SELECT count(*) FROM daily_bars WHERE asset_type='stock' AND adjust='none'{since_sql}")})

    # ---- ETF / 指数日线（体量小，单文件） ----
    for asset, folder in (("etf", "etf_daily"), ("index", "index_daily")):
        path = out / folder / f"{asset}.csv.gz"
        _copy_to_gzip(
            conn,
            f"COPY (SELECT {BAR_COLS} FROM daily_bars WHERE asset_type='{asset}' "
            f"AND adjust='none'{since_sql} ORDER BY code, trade_date) "
            "TO STDOUT WITH (FORMAT csv, HEADER true)",
            path,
        )
        manifest["files"].append(
            {
                "path": f"{folder}/{path.name}",
                "rows": _count(conn, f"SELECT count(*) FROM daily_bars WHERE asset_type='{asset}' AND adjust='none'{since_sql}"),
            }
        )

    # ---- 阶梯复权因子 ----
    for asset in ("stock", "etf"):
        path = out / "factors" / f"adj_step_{asset}.csv.gz"
        _copy_to_gzip(
            conn,
            f"COPY (SELECT {FACTOR_COLS} FROM adj_factor_step WHERE asset_type='{asset}' "
            "ORDER BY code, trade_date) TO STDOUT WITH (FORMAT csv, HEADER true)",
            path,
        )
        manifest["files"].append(
            {
                "path": f"factors/{path.name}",
                "rows": _count(conn, f"SELECT count(*) FROM adj_factor_step WHERE asset_type='{asset}'"),
            }
        )

    # ---- 汇总 ----
    for item in manifest["files"]:
        f = out / item["path"]
        item["bytes"] = f.stat().st_size
        item["md5"] = _md5(f)

    manifest["coverage"] = {
        "stock_raw": {"rows": _count(conn, "SELECT count(*) FROM daily_bars WHERE asset_type='stock' AND adjust='none'"), "range": _date_range(conn, "daily_bars", "WHERE asset_type='stock' AND adjust='none'")},
        "etf_raw": {"rows": _count(conn, "SELECT count(*) FROM daily_bars WHERE asset_type='etf' AND adjust='none'"), "range": _date_range(conn, "daily_bars", "WHERE asset_type='etf' AND adjust='none'")},
        "index_raw": {"rows": _count(conn, "SELECT count(*) FROM daily_bars WHERE asset_type='index' AND adjust='none'"), "range": _date_range(conn, "daily_bars", "WHERE asset_type='index' AND adjust='none'")},
        "adj_step_stock": _count(conn, "SELECT count(*) FROM adj_factor_step WHERE asset_type='stock'"),
        "adj_step_etf": _count(conn, "SELECT count(*) FROM adj_factor_step WHERE asset_type='etf'"),
    }
    manifest["total_bytes"] = sum(i["bytes"] for i in manifest["files"])
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="导出可移植行情数据包")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--since", type=str, default=None, help="起始日期，默认全历史")
    parser.add_argument("--no-split-year", action="store_true", help="股票日线不分年")
    args = parser.parse_args()

    since = date.fromisoformat(args.since) if args.since else None
    manifest = export(args.out, since=since, split_year=not args.no_split_year)

    path = args.out / "manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    mb = manifest["total_bytes"] / 1048576
    print(f"导出完成：{args.out}")
    print(f"文件 {len(manifest['files'])} 个，合计 {mb:.1f} MB")
    for item in manifest["files"]:
        print(f"  {item['path']:<34} {item['rows']:>10,} 行  {item['bytes'] / 1048576:>7.2f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
