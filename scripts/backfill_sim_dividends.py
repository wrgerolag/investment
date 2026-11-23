"""回填 `sim_equity.dividend_credited`（迁移 020 的历史数据）。

为什么要回填
------------
ADR-5 的「单位净值口径」= 权益 − **累计现金分红**，但回撤 / 波动 / 夏普
必须逐日算，不能拿一个分红总额去减。020 起引擎每个交易日自己写这一列；
在此之前的历史行是 0，直接拿来算会得出「单位净值口径 == 含分红口径」——
那不是"两口径一样"，是把分红当成了不存在。

回填口径（与引擎逐日路径同源）
------------------------------
* 分红只对**场外基金**入账：`resolve_asset_type == "fund"`。ETF / 股票走
  前复权价，分红已内含（再记一次现金会双计）。
* 每份分红用 `prices.detect_dividends()` 从 `fund_nav` 还原——与引擎
  `MarketData.add()` 调的是同一个函数，不另写一套公式。
* 持仓份额按**当日开盘前**算：引擎在 `step()` 里先 `_credit_dividends`
  再执行昨日决策，所以当天的成交不影响当天分红。
* 幂等：按 (account_id, trade_date) 覆盖写，可重复跑。

用法::

    py -3.12 scripts/backfill_sim_dividends.py --dry-run   # 只算不写
    py -3.12 scripts/backfill_sim_dividends.py             # 写库

验证锚点：A 账户持有 009267 期间应回填约 **458 元**（10 次分红、0.0897 元/份、
5107 份；见 `app/sim/engine.py::_credit_dividends` 的实测记录）。
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.analysis.prices import detect_dividends, resolve_asset_type  # noqa: E402
from app.config import load_settings, normalize_code  # noqa: E402
from app.db import get_engine, read_df, transaction  # noqa: E402


def _load_trades(engine: Any, account_id: str) -> list[dict[str, Any]]:
    frame = read_df(
        text(
            """
            SELECT trade_date, code, side, shares FROM sim_trade
            WHERE account_id = :aid ORDER BY trade_date, id
            """
        ),
        {"aid": account_id},
        engine=engine,
    )
    return frame.to_dict("records") if not frame.empty else []


def _load_equity_days(engine: Any, account_id: str) -> list[date]:
    frame = read_df(
        text(
            """
            SELECT trade_date FROM sim_equity
            WHERE account_id = :aid ORDER BY trade_date
            """
        ),
        {"aid": account_id},
        engine=engine,
    )
    if frame.empty:
        return []
    return [pd.Timestamp(value).date() for value in frame["trade_date"]]


def _dividend_calendar(
    settings: Any,
    engine: Any,
    code: str,
    start: date,
    end: date,
) -> dict[date, float]:
    """某只场外基金的「除息日 → 每份分红」；非基金 / 无日增长率返回空表。"""
    if resolve_asset_type(settings, code) != "fund":
        return {}
    frame = read_df(
        text(
            """
            SELECT nav_date, unit_nav, daily_return FROM fund_nav
            WHERE code = :code AND nav_date BETWEEN :start AND :end
              AND unit_nav IS NOT NULL
            ORDER BY nav_date
            """
        ),
        {"code": code, "start": start, "end": end},
        engine=engine,
    )
    if frame.empty:
        return {}
    series = detect_dividends(frame)
    out: dict[date, float] = {}
    for index, value in series.items():
        amount = float(value or 0.0)
        if amount <= 0:
            continue
        day = index.date() if hasattr(index, "date") else pd.Timestamp(index).date()
        out[day] = amount
    return out


def compute_account(
    settings: Any,
    engine: Any,
    account_id: str,
) -> tuple[dict[date, float], dict[str, Any]]:
    """返回 ({交易日: 当日分红入账}, 摘要)。"""
    days = _load_equity_days(engine, account_id)
    if not days:
        return {}, {"account": account_id, "days": 0, "total": 0.0, "funds": []}

    trades = _load_trades(engine, account_id)
    codes = sorted({normalize_code(str(row["code"])) for row in trades})
    start = days[0] - timedelta(days=40)
    end = days[-1] + timedelta(days=1)
    calendars: dict[str, dict[date, float]] = {}
    for code in codes:
        calendar = _dividend_calendar(settings, engine, code, start, end)
        if calendar:
            calendars[code] = calendar

    # 当日开盘前份额：把 trade_date < day 的成交按方向累加
    shares: dict[str, float] = defaultdict(float)
    trade_index = 0
    credited: dict[date, float] = {}
    for day in days:
        while trade_index < len(trades):
            row = trades[trade_index]
            trade_day = pd.Timestamp(row["trade_date"]).date()
            if trade_day >= day:
                break
            code = normalize_code(str(row["code"]))
            amount = float(row["shares"] or 0.0)
            shares[code] += amount if str(row["side"]).lower() == "buy" else -amount
            trade_index += 1

        day_total = 0.0
        for code, calendar in calendars.items():
            per_share = calendar.get(day, 0.0)
            held = shares.get(code, 0.0)
            if per_share > 0 and held > 0:
                day_total += per_share * held
        credited[day] = round(day_total, 4)

    total = round(sum(credited.values()), 2)
    return credited, {
        "account": account_id,
        "days": len(days),
        "total": total,
        "funds": sorted(calendars),
        "events": sum(1 for value in credited.values() if value > 0),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回填 sim_equity.dividend_credited（迁移 020）")
    parser.add_argument("--account", help="只处理某个账户（默认全部）")
    parser.add_argument("--dry-run", action="store_true", help="只计算并打印，不写库")
    args = parser.parse_args(argv)

    settings = load_settings()
    engine = get_engine(settings)
    accounts = read_df(text("SELECT id FROM sim_account ORDER BY id"), engine=engine)
    account_ids = [str(value) for value in accounts["id"]] if not accounts.empty else []
    if args.account:
        account_ids = [aid for aid in account_ids if aid == args.account]

    if not account_ids:
        print("没有需要处理的模拟账户。")
        return 0

    rows: list[dict[str, Any]] = []
    for account_id in account_ids:
        credited, summary = compute_account(settings, engine, account_id)
        print(
            f"{account_id}: {summary['days']} 个交易日、{summary['events']} 次分红、"
            f"合计 {summary['total']:,.2f} 元（基金 {', '.join(summary['funds']) or '无'}）"
        )
        for day, value in credited.items():
            rows.append({"aid": account_id, "day": day, "value": value})

    if args.dry_run:
        print(f"[dry-run] 将更新 {len(rows)} 行 sim_equity，未写库。")
        return 0

    with transaction(engine) as conn:
        conn.execute(
            text(
                """
                UPDATE sim_equity SET dividend_credited = :value
                WHERE account_id = :aid AND trade_date = :day
                """
            ),
            rows,
        )
    print(f"已更新 {len(rows)} 行 sim_equity.dividend_credited。")
    print("提示：改动需要重启 afc web 才会在页面上生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
