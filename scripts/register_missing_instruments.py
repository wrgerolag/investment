"""把 `daily_bars` / `fund_nav` 里已有行情、但**未登记**的标的补进 `instruments`。

为什么需要
----------
`instruments` 是「这个标的是什么」的唯一权威来源，读路径靠它解析
资产类型与复权口径（见 `app/analysis/prices.resolve_asset_type`）。

但它可能落后于行情表——数据是通过别的路径进来的（例如 ETF 补数脚本、
手工导入、或更早版本的同步逻辑没登记），于是出现：

    行情有 300 只股票，instruments 里只有 2 只
    -> 情绪因子只统计到这 2 只 -> 样本不足 -> 退回中性分 50 -> 因子实效

这既是**数据完整性问题**，也是上一轮"量能因子假样本"的同一个坑：
行情在，元数据不在，因子就静默退化。

用法：
    python scripts/register_missing_instruments.py
    python scripts/register_missing_instruments.py --dry-run
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.config import adjust_for_asset, load_settings, normalize_code  # noqa: E402
from app.db import get_engine, read_df, transaction, upsert  # noqa: E402
from app.models import instruments  # noqa: E402


def _infer_type(code: str, adjust: str, universe_types: dict[str, str]) -> str:
    """推断资产类型：universe 表最权威，其次按代码规则，最后看复权口径。"""
    if code in universe_types:
        return universe_types[code]
    if code.startswith(("15", "16", "18", "50", "51", "52", "56", "58")):
        return "etf"
    if code.startswith("000") and adjust == "none" and len(code) == 6:
        # 000300/000905 这类是指数；000001 是平安银行（股票）
        return "index" if code in {"000300", "000905", "000016", "000852", "399006"} else "stock"
    if code.startswith(("60", "68", "00", "30", "8", "4")):
        return "stock"
    return "stock"


def main() -> int:
    parser = argparse.ArgumentParser(description="补登记缺失的 instruments 记录")
    parser.add_argument("--dry-run", action="store_true", help="只列出，不写库")
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)

    # universe 表里已经分类好的类型（ETF 补数脚本会写这里）
    uni = read_df(
        text("SELECT code, max(asset_type) AS asset_type FROM universe GROUP BY code"),
        engine=engine,
    )
    universe_types = {
        str(r["code"]): str(r["asset_type"])
        for r in uni.to_dict("records")
        if r.get("asset_type")
    }

    known = read_df(text("SELECT code FROM instruments"), engine=engine)
    known_codes = {str(c) for c in known["code"].tolist()} if not known.empty else set()

    # 行情表里出现过的所有标的 + 它们的复权口径
    bars = read_df(
        text(
            """
            SELECT code, min(adjust) AS adjust, count(*) AS n
            FROM daily_bars GROUP BY code
            """
        ),
        engine=engine,
    )
    navs = read_df(text("SELECT DISTINCT code FROM fund_nav"), engine=engine)

    candidates: dict[str, dict] = {}
    for r in bars.to_dict("records"):
        code = normalize_code(str(r["code"]))
        if code in known_codes:
            continue
        candidates[code] = {
            "code": code,
            "asset_type": _infer_type(code, str(r["adjust"]), universe_types),
            "rows": int(r["n"]),
        }
    for r in navs.to_dict("records"):
        code = normalize_code(str(r["code"]))
        if code in known_codes or code in candidates:
            continue
        candidates[code] = {"code": code, "asset_type": "fund", "rows": 0}

    if not candidates:
        print(f"没有缺失：instruments 已登记 {len(known_codes)} 个标的，行情表里的都已覆盖 ✓")
        return 0

    print(f"instruments 已登记 {len(known_codes)} 个；发现 {len(candidates)} 个缺失：")
    by_type: dict[str, int] = {}
    for item in candidates.values():
        by_type[item["asset_type"]] = by_type.get(item["asset_type"], 0) + 1
    for kind, count in sorted(by_type.items()):
        print(f"  {kind:6s} {count:4d} 个")

    if args.dry_run:
        print("\n[dry-run] 未写入任何数据。")
        return 0

    rows = []
    for item in candidates.values():
        code = item["code"]
        kind = item["asset_type"]
        # 名称：universe 表里有就用（中文名对可读性很重要）
        name = ""
        try:
            frame = read_df(
                text("SELECT name FROM universe WHERE code = :c AND name IS NOT NULL LIMIT 1"),
                {"c": code},
                engine=engine,
            )
            if not frame.empty:
                name = str(frame.iloc[0]["name"])
        except Exception:  # noqa: BLE001 - 名称非必需
            pass
        rows.append(
            {
                "code": code,
                "name": name,
                "asset_type": kind,
                "market": ("SH" if code.startswith(("5", "6", "9")) else "SZ"),
                "status": "active",
            }
        )

    with transaction(engine) as conn:
        upsert(instruments, rows, ["code"], ["name", "asset_type", "market"], conn=conn)

    after = read_df(text("SELECT count(*) n FROM instruments"), engine=engine)
    print(f"\n已登记 {len(rows)} 个标的；instruments 现有 {int(after.iloc[0]['n'])} 条")
    print("注意：复权口径仍由行情表的实际值决定（见 adjust_for_asset），此处只补类型与名称。")
    _ = adjust_for_asset  # 保留引用，说明口径来源
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
