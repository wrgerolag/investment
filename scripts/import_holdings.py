"""按持仓快照录入/更新持仓（适合从券商或基金 App 抄一份持仓过来）。

为什么需要它：
    `afc buy/sell` 记录的是**成交**（一笔一笔），而 App 上看到的往往是**当前持仓**
    （份额、市值、持有收益）。当你要把已有账户搬进来、或定期校准份额时，
    逐笔补录成本极高还容易算错。这个命令直接按快照覆盖持仓：

        市值 ÷ 净值 = 份额          （净值取「快照日期」当天的）
        市值 − 持有收益 = 成本金额
        成本金额 ÷ 份额 = 成本价

    这样录完之后，程序显示的市值与持有收益与你 App 上的一致，
    之后的净值更新会自动带来正确的盈亏变化。

用法::

    # 快照文件（JSON 数组），用 --snapshot 指定
    python scripts/import_holdings.py --snapshot holdings.json --date 2026-10-14
    python scripts/import_holdings.py --snapshot holdings.json --date 2026-10-14 --dry-run

快照文件格式（最小字段：code / value；gain 可选，缺省视为 0）::

    [
      {"code": "009267", "name": "广发双债添利债券E", "value": 101882.05, "gain": 731.63},
      {"code": "018846", "name": "华泰保兴尊睿6个月持有债券发起A", "value": 12268.83, "gain": -7.50}
    ]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_settings, normalize_code  # noqa: E402
from app.db import get_engine, read_df, transaction, upsert  # noqa: E402
from app.models import instruments, portfolio  # noqa: E402


def nav_on(engine, code: str, day: date) -> tuple[float, date] | None:
    """取某基金在指定日期（或之前最近一天）的单位净值。"""
    from sqlalchemy import text

    frame = read_df(
        text(
            """
            SELECT unit_nav, nav_date FROM fund_nav
            WHERE code = :code AND nav_date <= :day AND unit_nav IS NOT NULL
            ORDER BY nav_date DESC LIMIT 1
            """
        ),
        {"code": code, "day": day},
        engine=engine,
    )
    if frame.empty:
        return None
    nav = float(frame.iloc[0]["unit_nav"])
    nav_date = frame.iloc[0]["nav_date"]
    if hasattr(nav_date, "date"):
        nav_date = nav_date.date()
    return nav, nav_date


def display_nav(engine, code: str, day: date) -> tuple[float, date] | None:
    """取某基金最新净值（用于校验份额是否与实际相符）。"""
    from sqlalchemy import text

    frame = read_df(
        text(
            """
            SELECT unit_nav, nav_date FROM fund_nav
            WHERE code = :code AND unit_nav IS NOT NULL
            ORDER BY nav_date DESC LIMIT 1
            """
        ),
        {"code": code},
        engine=engine,
    )
    if frame.empty:
        return None
    nav = float(frame.iloc[0]["unit_nav"])
    nav_date = frame.iloc[0]["nav_date"]
    if hasattr(nav_date, "date"):
        nav_date = nav_date.date()
    return nav, nav_date


def market_of(code: str, asset_type: str) -> str:
    """按资产类型推导 instruments.market（H-7）。

    早先这里硬编码 "OF"（场外）——股票/ETF 快照会被写成场外基金，
    之后按 market 选数据源会全盘失败。与 `screener.register_candidates`
    保持同一套口径：ETF 按代码段判交易所，股票按代码段判 SH/SZ，
    基金一律 OF。
    """
    from app.data.etf_backfill import exchange_of

    if asset_type == "etf":
        return (exchange_of(code) or "SH").upper()
    if asset_type == "stock":
        return "SZ" if code.startswith(("00", "30")) else "SH"
    return "OF"


def main() -> int:
    parser = argparse.ArgumentParser(description="按持仓快照录入持仓")
    parser.add_argument("--snapshot", required=True, help="快照 JSON 文件路径")
    parser.add_argument("--date", required=True, help="快照日期 YYYY-MM-DD（用该日净值折算份额）")
    parser.add_argument("--target-weight", type=float, default=None, help="统一设置目标权重（可选）")
    parser.add_argument("--dry-run", action="store_true", help="只计算不写库")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="先清空 portfolio 与 trades（trades 只影响成交流水展示，删掉不影响净值口径的盈亏）",
    )
    args = parser.parse_args()

    snapshot_date = date.fromisoformat(args.date)
    rows = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not rows:
        print("快照文件应为非空 JSON 数组")
        return 1

    settings = load_settings()
    engine = get_engine(settings)

    print(f"快照日期：{snapshot_date}    条目数：{len(rows)}")
    print(f"{'代码':8s} {'名称':26s} {'市值':>10s} {'净值日':11s} {'净值':>8s} {'份额':>12s} {'成本价':>8s} {'校验市值':>10s}")
    print("-" * 116)

    payload: list[dict] = []
    for item in rows:
        code = normalize_code(item.get("code"))
        name = str(item.get("name") or code)
        value = float(item.get("value") or 0)
        gain = float(item.get("gain") or 0)
        if not code or value <= 0:
            print(f"  跳过无效条目：{item}")
            continue

        # 资产类型用项目 canonical 解析器（instruments -> 数据落在哪张表 ->
        # 指数名 -> config 自选池）。早先直接用 `asset_type_of`，它**查不到
        # 就返回 "stock"**——不在 config 四张列表里的场外基金会被登记成股票，
        # market 写错、之后按股票口径去同步日线，永远同步不到。
        from app.analysis.prices import resolve_asset_type

        asset_type = resolve_asset_type(settings, code)
        if asset_type not in ("fund", "etf", "stock", "index"):
            asset_type = "fund"

        found = nav_on(engine, code, snapshot_date)
        if found is None:
            print(f"{code:8s} {name[:24]:26s} 库里没有 {snapshot_date} 之前的净值，请先 sync 该基金")
            continue
        nav, nav_date = found
        shares = value / nav
        cost_price = (value - gain) / shares if shares else 0.0

        # 用当前最新净值反算市值，确认份额是否合理（帮用户发现抄错数字）
        latest = display_nav(engine, code, snapshot_date)
        check = shares * latest[0] if latest else 0.0

        print(
            f"{code:8s} {name[:24]:26s} {value:10.2f} {str(nav_date):11s} {nav:8.4f} "
            f"{shares:12.2f} {cost_price:8.4f} {check:10.2f}"
        )

        row: dict = {
            "code": code,
            "name": name,
            "asset_type": asset_type,
            "shares": round(shares, 4),
            "cost_price": round(cost_price, 6),
            "buy_date": None,
        }
        if item.get("target_weight") is not None:
            row["target_weight"] = float(item["target_weight"])
        if args.target_weight is not None:
            row["target_weight"] = args.target_weight
        if item.get("notes"):
            row["notes"] = str(item["notes"])
        payload.append(row)
        payload.append({"code": code})  # 占位，稍后合并同名条目

    # 同一代码可能重复出现，取最后一条
    merged: dict[str, dict] = {}
    for row in payload:
        if "asset_type" in row:
            merged[row["code"]] = row

    if not merged:
        print("\n没有可写入的条目")
        return 1

    print(f"\n准备写入 {len(merged)} 条持仓")
    if args.dry_run:
        print("dry-run：未写库")
        return 0

    with transaction(engine) as conn:
        if args.reset:
            from app.models import trades

            conn.execute(portfolio.delete())
            conn.execute(trades.delete())
            print("已清空原有 portfolio 与 trades 记录")
        upsert(portfolio, list(merged.values()), ["code", "asset_type"], conn=conn)
        # **冲突键必须是 (code, asset_type)**（H-7）：instruments 的复合主键
        # 就是这两列，只给 code 的话 PostgreSQL 直接报
        # `no unique or exclusion constraint matching the ON CONFLICT
        # specification`——而 portfolio 与 instruments 在同一个事务里，
        # 一条语句失败会让**整个导入回滚**，快照导入功能完全不可用。
        #
        # market 也不能硬编码 "OF"：股票/ETF 快照会被写成场外基金，
        # 之后按 market 选数据源会全盘失败。按资产类型推导，
        # 与 `screener.register_candidates` 保持同一套口径。
        upsert(
            instruments,
            [
                {
                    "code": r["code"],
                    "name": r["name"],
                    "asset_type": r["asset_type"],
                    "market": market_of(r["code"], r["asset_type"]),
                    "status": "active",
                }
                for r in merged.values()
            ],
            ["code", "asset_type"],
            ["name", "market", "status"],
            conn=conn,
        )

    print(f"已写入 {len(merged)} 条持仓")
    print("下一步： python -m app.cli portfolio     # 查看持仓与盈亏")
    print("        python -m app.cli advice        # 按市场温度生成调仓建议")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
