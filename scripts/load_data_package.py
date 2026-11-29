"""把 `export_data_package.py` 产出的压缩包导入本地库（幂等）。

给「另一台机器 / 云工作区」用：clone 仓库 → 跑迁移 → 导包 → 回测。
所有写入都用 `models.CONFLICT_KEYS` 里的真实唯一键做 `ON CONFLICT`，
键写错会直接报 42P10，不会静默失败。

导入全包使用一个事务，任一分片失败时回滚本次导入。

用法：
    py -3.12 scripts/load_data_package.py --from data/exports/afc_pkg_20261128
    py -3.12 scripts/load_data_package.py --from ... --verify   # 先校验 md5
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.models import CONFLICT_KEYS  # noqa: E402

CHUNK = 1 << 20

# 临时表列定义：显式写死，不用 LIKE——避免把 daily_bars.adjust 的默认值 'qfq' 带进来。
STAGE_BARS = """
CREATE TEMP TABLE {name} (
    code text, trade_date date,
    open numeric, high numeric, low numeric, close numeric, pre_close numeric,
    volume numeric, amount numeric, pct_chg numeric
)
"""
STAGE_FACTOR = "CREATE TEMP TABLE {name} (code text, trade_date date, hfq_factor numeric)"
STAGE_CAL = "CREATE TEMP TABLE {name} (trade_date date, is_open boolean)"
STAGE_INST = """
CREATE TEMP TABLE {name} (
    code text, name text, asset_type text, market text, status text,
    list_date date, delist_date date, tradable boolean, lifecycle_status text
)
"""


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def _load_gz(conn: Any, path: Path, copy_sql: str) -> None:  # noqa: ANN401
    with conn.cursor() as cur:
        with gzip.open(path, "rb") as fh:
            with cur.copy(copy_sql) as copy:
                for block in iter(lambda: fh.read(CHUNK), b""):
                    copy.write(block)


def _stage(conn: Any, ddl: str, path: Path, copy_sql: str, name: str) -> None:  # noqa: ANN401
    with conn.cursor() as cur:
        cur.execute(ddl.format(name=name))
    _load_gz(conn, path, copy_sql)


def _upsert(conn: Any, table: str, cols: str, select_sql: str, conflict: list[str]) -> int:  # noqa: ANN401
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO {table} ({cols}) {select_sql} "
            f"ON CONFLICT ({', '.join(conflict)}) DO NOTHING"
        )
        return cur.rowcount


def load(root: Path, *, verify: bool) -> dict[str, int]:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    required = {"calendar.csv.gz", "instruments.csv.gz", "etf_daily/etf.csv.gz",
                "index_daily/index.csv.gz", "factors/adj_step_etf.csv.gz"}
    files = manifest["files"]
    paths = [item["path"] for item in files]
    stocks = [path for path in paths if re.fullmatch(r"stock_daily/stock_(?:[0-9]{4}|all)\.csv\.gz", path)]
    expected = required.union(stocks)
    if stocks:
        expected.add("factors/adj_step_stock.csv.gz")
    if (manifest.get("schema_version") != 1 or len(set(paths)) != len(paths)
            or set(paths) != expected or ("stock_daily/stock_all.csv.gz" in stocks and len(stocks) > 1)):
        raise ValueError("行情包清单的版本、分片或必需文件有误")
    if verify:
        bad = [
            item["path"]
            for item in manifest["files"]
            if not (root / item["path"]).exists()
            or (root / item["path"]).stat().st_size != item["bytes"]
            or _md5(root / item["path"]) != item["md5"]
        ]
        if bad:
            raise RuntimeError(f"校验失败：{bad}")

    with psycopg.connect(load_settings().database.psycopg_dsn()) as conn:
        return _load_files(conn, root, manifest)


def _load_files(conn: Any, root: Path, manifest: dict) -> dict[str, int]:
    done: dict[str, int] = {}
    bar_files = [
        i for i in manifest["files"]
        if i["path"].startswith(("stock_daily/", "etf_daily/", "index_daily/"))
    ]

    # --- 日线 ---
    for idx, item in enumerate(bar_files):
        asset = item["path"].split("/")[0].replace("_daily", "")
        stage = f"_stage_bars_{idx}"
        _stage(
            conn,
            STAGE_BARS,
            root / item["path"],
            f"COPY {stage} (code, trade_date, open, high, low, close, pre_close, volume, "
            "amount, pct_chg) FROM STDIN WITH (FORMAT csv, HEADER true)",
            stage,
        )
        done[item["path"]] = _upsert(
            conn,
            "daily_bars",
            "asset_type, code, trade_date, adjust, open, high, low, close, "
            "pre_close, volume, amount, pct_chg",
            f"SELECT '{asset}', code, trade_date, 'none', open, high, low, close, "
            f"pre_close, volume, amount, pct_chg FROM {stage}",
            CONFLICT_KEYS["daily_bars"],
        )
        with conn.cursor() as cur:
            cur.execute(f"DROP TABLE {stage}")

    # --- 阶梯因子（按包内实际存在的资产类型处理：ETF-only 包没有股票因子）---
    for asset in ("stock", "etf"):
        path = f"factors/adj_step_{asset}.csv.gz"
        item = next((i for i in manifest["files"] if i["path"] == path), None)
        if item is None:
            continue
        stage = f"_stage_factor_{asset}"
        _stage(
            conn,
            STAGE_FACTOR,
            root / item["path"],
            f"COPY {stage} (code, trade_date, hfq_factor) FROM STDIN WITH (FORMAT csv, HEADER true)",
            stage,
        )
        done[item["path"]] = _upsert(
            conn,
            "adj_factor_step",
            "asset_type, code, trade_date, hfq_factor",
            f"SELECT '{asset}', code, trade_date, hfq_factor FROM {stage}",
            ["code", "asset_type", "trade_date"],
        )
        with conn.cursor() as cur:
            cur.execute(f"DROP TABLE {stage}")

    # --- 交易日历 ---
    item = next(i for i in manifest["files"] if i["path"] == "calendar.csv.gz")
    _stage(
        conn,
        STAGE_CAL,
        root / item["path"],
        "COPY _stage_cal (trade_date, is_open) FROM STDIN WITH (FORMAT csv, HEADER true)",
        "_stage_cal",
    )
    done[item["path"]] = _upsert(
        conn, "trade_calendar", "trade_date, is_open",
        "SELECT trade_date, is_open FROM _stage_cal", CONFLICT_KEYS["trade_calendar"],
    )
    with conn.cursor() as cur:
        cur.execute("DROP TABLE _stage_cal")

    # --- 标的表 ---
    item = next(i for i in manifest["files"] if i["path"] == "instruments.csv.gz")
    _stage(
        conn,
        STAGE_INST,
        root / item["path"],
        "COPY _stage_inst (code, name, asset_type, market, status, list_date, delist_date, "
        "tradable, lifecycle_status) FROM STDIN WITH (FORMAT csv, HEADER true)",
        "_stage_inst",
    )
    done[item["path"]] = _upsert(
        conn,
        "instruments",
        "code, name, asset_type, market, status, list_date, delist_date, tradable, lifecycle_status",
        "SELECT code, COALESCE(name, code), asset_type, market, status, list_date, delist_date, "
        "tradable, lifecycle_status FROM _stage_inst",
        CONFLICT_KEYS["instruments"],
    )
    with conn.cursor() as cur:
        cur.execute("DROP TABLE _stage_inst")

    return done


def main() -> int:
    parser = argparse.ArgumentParser(description="导入可移植行情数据包")
    parser.add_argument("--from", dest="root", type=Path, required=True)
    parser.add_argument("--verify", action="store_true", help="导入前校验 md5 与字节数")
    args = parser.parse_args()

    if not (args.root / "manifest.json").exists():
        print(f"找不到 {args.root / 'manifest.json'}")
        return 2

    done = load(args.root, verify=args.verify)
    print(f"导入完成：{args.root}")
    for path, n in done.items():
        print(f"  {path:<34} 新写入 {n:>10,} 行")
    print(f"合计新写入 {sum(done.values()):,} 行（已存在的按唯一键跳过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
