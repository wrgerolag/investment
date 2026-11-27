"""策略受控迭代：每轮只改一个维度，跑全量回测，记录，最后恢复基线。

为什么不是「自动调参」：
    2025-01-01~2026-10-15 是已消耗的 holdout，2020-2024 只能生成假设。
    轮数越多 = 多重比较越多 = DSR 越假。这里固定 4 轮，每轮只动一个开关，
    跑完只记录、不自动选最优，最后由人决定是否预注册。

用法::

    python scripts/iterate_strategies.py
    python scripts/iterate_strategies.py --start 2020-01-02 --end 2026-11-26
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date
from pathlib import Path

import pandas as pd
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from loguru import logger  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402
from app.sim.runner import SimRunner  # noqa: E402

ACCOUNTS = ["A-trend-guard", "B-inv-vol", "C-dual-momentum", "E-advice"]

ITERATIONS: list[tuple[str, str, dict[str, dict]]] = [
    ("iter0_baseline", "基线：C 下降趋势上限 25%、A 震荡可开仓", {}),
    (
        "iter1_c_exit",
        "C 状态转空立即清仓（downtrend_gross_cap=0）",
        {"C-dual-momentum": {"downtrend_gross_cap": 0.0}},
    ),
    (
        "iter2_a_range",
        "A 震荡市禁止开仓（range_allow_entry=False）",
        {"A-trend-guard": {"range_allow_entry": False}},
    ),
    (
        "iter3_both",
        "两者合并",
        {
            "C-dual-momentum": {"downtrend_gross_cap": 0.0},
            "A-trend-guard": {"range_allow_entry": False},
        },
    ),
]


def _metrics(engine, account_id: str) -> dict:
    eq = read_df(
        text(
            "SELECT trade_date, equity FROM sim_equity "
            "WHERE account_id = :a ORDER BY trade_date"
        ),
        {"a": account_id},
        engine=engine,
    )
    if eq.empty:
        return {"account": account_id, "return": 0.0, "mdd": 0.0, "sharpe": 0.0, "trades": 0}
    eq["daily"] = eq["equity"].pct_change()
    std = float(eq["daily"].std() or 0.0)
    sharpe = float(eq["daily"].mean() / std * math.sqrt(244)) if std > 0 else 0.0
    eq["year"] = pd.to_datetime(eq["trade_date"]).dt.year
    yearly: dict[str, float] = {}
    for year, g in eq.groupby("year"):
        start_eq = float(g["equity"].iloc[0])
        yearly[str(int(year))] = float(g["equity"].iloc[-1] / start_eq - 1.0) if start_eq > 0 else 0.0
    trades = read_df(
        text("SELECT count(*) AS n FROM sim_trade WHERE account_id = :a"),
        {"a": account_id},
        engine=engine,
    )
    return {
        "account": account_id,
        "return": float(eq["equity"].iloc[-1] / eq["equity"].iloc[0] - 1.0),
        "mdd": float((eq["equity"] / eq["equity"].cummax() - 1.0).min()),
        "sharpe": round(sharpe, 3),
        "trades": int(trades["n"].iloc[0]) if not trades.empty else 0,
        "yearly": yearly,
    }


def _run_once(overrides: dict[str, dict], start: date, end: date) -> dict[str, dict]:
    settings = load_settings()
    for account in settings.simulation.accounts:
        if account.id in overrides:
            merged = dict(account.params or {})
            merged.update(overrides[account.id])
            account.params = merged
    runner = SimRunner(settings)
    runner.run_backtest(start=start, end=end, reset=True, account_ids=ACCOUNTS)
    engine = get_engine(settings)
    return {acc: _metrics(engine, acc) for acc in ACCOUNTS}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2020-01-02")
    parser.add_argument("--end", default=str(date.today()))
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--only", default=None, help="只跑指定轮次，逗号分隔")
    args = parser.parse_args()
    logger.remove()  # 回测日志太多，迭代只看结果

    selected = {part.strip() for part in args.only.split(",")} if args.only else None

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    records: list[dict] = []
    for iter_id, desc, overrides in ITERATIONS:
        if selected and iter_id not in selected:
            continue
        print(f"\n[迭代] {iter_id}：{desc}")
        metrics = _run_once(overrides, start, end)
        records.append({"iteration": iter_id, "desc": desc, "overrides": overrides, "metrics": metrics})
        print(f"\n=== {iter_id} · {desc} ===")
        for acc in ACCOUNTS:
            m = metrics[acc]
            print(
                f"  {acc:<18s} 收益 {m['return']:>7.2%}  回撤 {m['mdd']:>7.2%}  "
                f"夏普 {m['sharpe']:>6.2f}  成交 {m['trades']:>3d}"
            )

    # 恢复基线：不把「回测最优」直接留在生产账户里。
    print("\n[迭代] 恢复基线")
    _run_once({}, start, end)

    out = args.out or Path(f"data/iterations/iter_{date.today().strftime('%Y%m%d')}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n迭代记录：{out}")

    # 对比表：以基线为参照，看每轮改动的边际效果
    base = {r["iteration"]: r for r in records}["iter0_baseline"]["metrics"]
    print("\n相对基线的变化（C / A）")
    print(f"{'轮次':<20s} {'C收益':>9s} {'C回撤':>9s} {'C夏普':>8s} {'A收益':>9s} {'A回撤':>9s} {'A夏普':>8s}")
    for rec in records:
        m = rec["metrics"]
        c, a = m["C-dual-momentum"], m["A-trend-guard"]
        bc, ba = base["C-dual-momentum"], base["A-trend-guard"]
        print(
            f"{rec['iteration']:<20s} "
            f"{c['return'] - bc['return']:>+9.2%} {c['mdd'] - bc['mdd']:>+9.2%} {c['sharpe'] - bc['sharpe']:>+8.2f} "
            f"{a['return'] - ba['return']:>+9.2%} {a['mdd'] - ba['mdd']:>+9.2%} {a['sharpe'] - ba['sharpe']:>+8.2f}"
        )

    # C 的分年度：判断改善是「每年都略好」还是「靠某一年躲跌」
    print("\nC 分年度收益")
    years = sorted(base["C-dual-momentum"]["yearly"])
    header = "轮次".ljust(20) + "".join(f"{y:>9s}" for y in years)
    print(header)
    for rec in records:
        c = rec["metrics"]["C-dual-momentum"]
        row = rec["iteration"].ljust(20)
        row += "".join(f"{c['yearly'].get(y, 0.0):>+9.2%}" for y in years)
        print(row)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
