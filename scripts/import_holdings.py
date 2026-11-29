"""按持仓快照录入/更新持仓（适合从券商或基金 App 抄一份持仓过来）。

为什么需要它：
    `afc buy/sell` 记录的是**成交**（一笔一笔），而 App 上看到的往往是**当前持仓**
    （份额、市值、持有收益）。当你要把已有账户搬进来、或定期校准份额时，
    逐笔补录成本极高还容易算错。这个命令直接按快照覆盖持仓：

        市值 ÷ 收盘价 = 份额        （收盘价取「快照日期」当天或之前最近一天）
        市值 − 持有收益 = 成本金额
        成本金额 ÷ 份额 = 成本价

    这样录完之后，程序显示的市值与持有收益与你 App 上的一致，
    之后的行情更新会自动带来正确的盈亏变化。

    ETF-only 后场外基金已停用：资产类型只解析为 stock / etf / index，
    解析成 fund 或取不到日线收盘价的条目一律跳过（不再读 fund_nav）。

用法::

    # 快照文件（JSON 数组），用 --snapshot 指定
    python scripts/import_holdings.py --snapshot holdings.json --date 2026-10-14
    python scripts/import_holdings.py --snapshot holdings.json --date 2026-10-14 --dry-run

快照文件格式（最小字段：code / value；gain 可选，缺省视为 0）::

    [
      {"code": "510300", "name": "沪深300ETF", "value": 101882.05, "gain": 731.63},
      {"code": "600519", "name": "贵州茅台", "value": 12268.83, "gain": -7.50}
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


def close_on(
    engine, code: str, day: date, asset_type: str
) -> tuple[float, date] | None:
    """取某标的在指定日期（或之前最近一天）的日线收盘价。

    **必须带 asset_type 过滤**：同一代码可以是股票也可以是指数/ETF
    （000905 的 none 是指数、qfq 是厦门港务股票），只按 code 取会把两套
    价格混在一起。口径不限 adjust：快照期的任何复权价都能折算份额，
    但同一代码不同 adjust 只取一条最新行。
    """
    from sqlalchemy import text

    frame = read_df(
        text(
            """
            SELECT close, trade_date FROM daily_bars
            WHERE code = :code AND asset_type = :asset_type
              AND trade_date <= :day AND close IS NOT NULL
            ORDER BY trade_date DESC LIMIT 1
            """
        ),
        {"code": code, "asset_type": asset_type, "day": day},
        engine=engine,
    )
    if frame.empty:
        return None
    price = float(frame.iloc[0]["close"])
    trade_date = frame.iloc[0]["trade_date"]
    if hasattr(trade_date, "date"):
        trade_date = trade_date.date()
    return price, trade_date


def latest_close(engine, code: str, asset_type: str) -> tuple[float, date] | None:
    """取某标的最新日线收盘价（用于校验份额是否与实际相符）。"""
    from sqlalchemy import text

    frame = read_df(
        text(
            """
            SELECT close, trade_date FROM daily_bars
            WHERE code = :code AND asset_type = :asset_type AND close IS NOT NULL
            ORDER BY trade_date DESC LIMIT 1
            """
        ),
        {"code": code, "asset_type": asset_type},
        engine=engine,
    )
    if frame.empty:
        return None
    price = float(frame.iloc[0]["close"])
    trade_date = frame.iloc[0]["trade_date"]
    if hasattr(trade_date, "date"):
        trade_date = trade_date.date()
    return price, trade_date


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
    parser.add_argument("--date", required=True, help="快照日期 YYYY-MM-DD（用该日收盘价折算份额）")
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
    print(f"{'代码':8s} {'名称':26s} {'市值':>10s} {'价格日':11s} {'收盘价':>8s} {'份额':>12s} {'成本价':>8s} {'校验市值':>10s}")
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

        # 资产类型用项目 canonical 解析器（instruments -> daily_bars 探测 ->
        # 指数名 -> config 自选池）。ETF-only 后解析器只认场内资产：场外基金
        # （fund）已停用，直接跳过，不再读 fund_nav 折算份额。
        from app.analysis.prices import resolve_asset_type

        asset_type = resolve_asset_type(settings, code)
        if asset_type == "fund":
            print(f"{code:8s} {name[:24]:26s} 场外基金已停用（ETF-only），跳过")
            continue
        if asset_type not in ("etf", "stock", "index"):
            print(f"{code:8s} {name[:24]:26s} 无法判定资产类型（{asset_type}），跳过")
            continue

        found = close_on(engine, code, snapshot_date, asset_type)
        if found is None:
            print(
                f"{code:8s} {name[:24]:26s} 库里没有 {snapshot_date} 之前的日线收盘价"
                f"（asset_type={asset_type}），请先 sync 该标的"
            )
            continue
        price, price_date = found
        shares = value / price
        cost_price = (value - gain) / shares if shares else 0.0

        # 用最新收盘价反算市值，确认份额是否合理（帮用户发现抄错数字）
        latest = latest_close(engine, code, asset_type)
        check = shares * latest[0] if latest else 0.0

        print(
            f"{code:8s} {name[:24]:26s} {value:10.2f} {str(price_date):11s} {price:8.4f} "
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

    from app.analysis.real_account import lock_account

    with transaction(engine) as conn:
        if lock_account(conn) is not None:
            raise SystemExit("真实账本已启用，请通过持仓校准进行调整")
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
