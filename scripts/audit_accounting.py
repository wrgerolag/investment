"""会计恒等式核查：cash + Σ(股数 × 当日价) 是否等于记录的 equity。

为什么必须自己重算：
    sim_equity 里的 equity 是所有收益/夏普/回撤的**唯一数据源**。
    如果这个数不对，那么"某账户 +18.2%"这类结论全都不成立。
    只看代码看不出问题，必须从 sim_trade 独立重算一遍再对账。

用法：
    python scripts/audit_accounting.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402


def main() -> int:
    settings = load_settings()
    engine = get_engine(settings)
    problems: list[str] = []

    accounts = read_df(
        text("SELECT id, name, strategy, initial_cash, cash FROM sim_account ORDER BY id"),
        engine=engine,
    )
    print("=== 账户 ===")
    print(accounts.to_string(index=False))

    # ---------------- 1) 现金流闭合 ----------------
    print()
    print("=== 1) 现金流闭合：initial - 买入 + 卖出 - 费用 == initial_cash ===")
    trades = read_df(
        text(
            """
            SELECT account_id,
                   count(*) AS 笔数,
                   sum(CASE WHEN side = 'buy'  THEN amount ELSE 0 END) AS 买入额,
                   sum(CASE WHEN side = 'sell' THEN amount ELSE 0 END) AS 卖出额,
                   sum(coalesce(total_fee, 0)) AS 费用合计
            FROM sim_trade GROUP BY account_id ORDER BY account_id
            """
        ),
        engine=engine,
    )
    print(trades.to_string(index=False))
    for row in accounts.to_dict("records"):
        acc = row["id"]
        tr = trades[trades["account_id"] == acc]
        if tr.empty:
            print(f"  {acc}: 无成交")
            continue
        t = tr.iloc[0]
        # 买入花掉 金额+费用；卖出得到 金额-费用
        expected_cash = float(row["initial_cash"]) - float(t["买入额"]) - float(t["费用合计"]) + float(t["卖出额"])
        actual_cash = float(row["cash"])
        diff = actual_cash - expected_cash
        flag = "OK " if abs(diff) < 1.0 else "!! "
        print(
            f"  {flag}{acc}: 推算现金 {expected_cash:12,.2f}  实际 {actual_cash:12,.2f}  差 {diff:+10,.2f}"
        )
        if abs(diff) >= 1.0:
            problems.append(f"{acc} 现金流不闭合，差 {diff:+,.2f}")

    # ---------------- 2) 费用明细求和 ----------------
    print()
    print("=== 2) 费用明细：fee 是否等于 commission + stamp_tax + transfer_fee ===")
    fee_rows = read_df(
        text(
            """
            SELECT account_id, code, side, amount,
                   coalesce(total_fee,0) AS total_fee,
                   coalesce(commission,0) AS commission,
                   coalesce(stamp_tax,0) AS stamp_tax,
                   coalesce(transfer_fee,0) AS transfer_fee
            FROM sim_trade ORDER BY account_id, trade_date LIMIT 400
            """
        ),
        engine=engine,
    )
    if fee_rows.empty:
        print("  无成交")
    else:
        fee_rows["明细合计"] = (
            fee_rows["commission"] + fee_rows["stamp_tax"] + fee_rows["transfer_fee"]
        )
        fee_rows["差"] = (fee_rows["total_fee"] - fee_rows["明细合计"]).abs()
        bad = fee_rows[fee_rows["差"] > 0.01]
        print(f"  检查 {len(fee_rows)} 笔，明细不符 {len(bad)} 笔")
        if not bad.empty:
            print(bad.head(10).to_string(index=False))
            problems.append(f"{len(bad)} 笔成交的费用明细与总额不符")
        # 抽样看几笔真实费用
        print()
        print("  抽样（前 5 笔）：")
        print(
            fee_rows.head(5)[
                ["account_id", "code", "side", "amount", "total_fee", "commission", "stamp_tax", "transfer_fee"]
            ].to_string(index=False)
        )

    # ---------------- 3) equity 是否等于 cash + 持仓市值 ----------------
    print()
    print("=== 3) equity 记录 vs 由成交重算（抽样每日核对）===")
    equity = read_df(
        text(
            """
            SELECT account_id, trade_date, cash, equity, market_value
            FROM sim_equity ORDER BY account_id, trade_date
            """
        ),
        engine=engine,
    )
    if equity.empty:
        print("  无权益记录")
    else:
        equity["推算"] = equity["cash"] + equity["market_value"]
        equity["差"] = (equity["equity"] - equity["推算"]).abs()
        worst = equity.loc[equity["差"].idxmax()]
        print(
            f"  共 {len(equity)} 行；最大偏差 {worst['差']:,.4f}"
            f"（{worst['account_id']} {worst['trade_date']}）"
        )
        bad = equity[equity["差"] > 0.01]
        print(f"  偏差 > 0.01 的行数：{len(bad)}")
        if not bad.empty:
            print(bad.head(10).to_string(index=False))
            problems.append(f"{len(bad)} 行 equity ≠ cash + 市值")
        neg_cash = equity[equity["cash"] < -0.01]
        print(f"  现金为负的行数：{len(neg_cash)}")
        if not neg_cash.empty:
            print(neg_cash.head(5).to_string(index=False))
            problems.append(f"{len(neg_cash)} 行现金为负（等于凭空加杠杆）")

    # ---------------- 4) 整手约束 ----------------
    # **场外基金不受整手约束**（按份额申赎，可以卖 3.7 份），
    # 所以只对交易所标的（股票/ETF）检查，否则会报出大量"假违规"。
    print()
    print("=== 4) A股整手约束：股票/ETF 的股数是否都是 100 的整数倍 ===")
    lots = read_df(
        text(
            """
            SELECT t.account_id, t.code, t.side, t.shares,
                   mod(t.shares, 100) AS 余数
            FROM sim_trade t
            JOIN instruments i ON i.code = t.code
            WHERE i.asset_type IN ('stock', 'etf') AND mod(t.shares, 100) <> 0
            ORDER BY t.account_id, t.code LIMIT 20
            """
        ),
        engine=engine,
    )
    fund_odd = read_df(
        text(
            """
            SELECT count(*) AS n FROM sim_trade t
            LEFT JOIN instruments i ON i.code = t.code
            WHERE i.asset_type = 'fund' AND mod(t.shares, 100) <> 0
            """
        ),
        engine=engine,
    )
    if lots.empty:
        print("  股票/ETF 全部是 100 的整数倍 ✓")
    else:
        print(f"  发现 {len(lots)} 笔非整手（股票/ETF 不该出现）：")
        print(lots.to_string(index=False))
        problems.append(f"{len(lots)} 笔股票/ETF 成交不是 100 的整数倍")
    n_fund_odd = int(fund_odd.iloc[0]["n"]) if not fund_odd.empty else 0
    print(f"  （另有 {n_fund_odd} 笔场外基金非整手——这是**正常**的，按份额申赎）")

    # ---------------- 5) 同日同标的买卖（T+1 违规）----------------
    print()
    print("=== 5) T+1：同一账户同一天是否既买又卖同一标的 ===")
    same_day = read_df(
        text(
            """
            SELECT account_id, code, trade_date,
                   sum(CASE WHEN side='buy' THEN 1 ELSE 0 END) AS 买,
                   sum(CASE WHEN side='sell' THEN 1 ELSE 0 END) AS 卖
            FROM sim_trade GROUP BY account_id, code, trade_date
            HAVING sum(CASE WHEN side='buy' THEN 1 ELSE 0 END) > 0
               AND sum(CASE WHEN side='sell' THEN 1 ELSE 0 END) > 0
            ORDER BY trade_date LIMIT 20
            """
        ),
        engine=engine,
    )
    if same_day.empty:
        print("  没有同日同标的对做 ✓")
    else:
        print(f"  发现 {len(same_day)} 组（T+1 可能被违反）：")
        print(same_day.to_string(index=False))
        problems.append(f"{len(same_day)} 组同日同标的买卖（疑 T+1 违规）")

    # ---------------- 6) 最后一期持仓与权益一致 ----------------
    print()
    print("=== 6) 最后一期：持仓股数 × 当日价 vs 记录市值 ===")
    # **必须用「权益快照那一天」的价格，不能用全库最新价。**
    # 快照是历史时点（模拟仓跑到 2026-10-15），而全库最新价可能已经到
    # 更晚的交易日。拿不同时点的价格去比，差额是**伪差异**——
    # 实测因此报出 A 差 -3.05、B 差 -5.44（都是 0.02% 量级），
    # 看着像账目不平，其实只是拿"今天的价"比"昨天的市值"。
    last = read_df(
        text(
            """
            SELECT DISTINCT ON (account_id) account_id, trade_date, cash, market_value, equity
            FROM sim_equity ORDER BY account_id, trade_date DESC
            """
        ),
        engine=engine,
    )
    pos = read_df(
        text(
            """
            SELECT p.account_id, p.code, p.name, p.asset_type, p.shares, p.cost_price,
                   e.trade_date AS 估值日,
                   coalesce(
                       (SELECT b.close FROM daily_bars b
                         WHERE b.code = p.code AND b.adjust = 'none'
                           AND b.asset_type = p.asset_type
                           AND b.trade_date <= e.trade_date
                         ORDER BY b.trade_date DESC LIMIT 1),
                       (SELECT n.unit_nav FROM fund_nav n
                         WHERE n.code = p.code AND n.nav_date <= e.trade_date
                         ORDER BY n.nav_date DESC LIMIT 1)
                   ) AS 当日价
            FROM sim_position p
            JOIN sim_equity e
              ON e.account_id = p.account_id
             AND e.trade_date = (SELECT max(trade_date) FROM sim_equity
                                  WHERE account_id = p.account_id)
            WHERE p.shares > 0
            ORDER BY p.account_id, p.code
            """
        ),
        engine=engine,
    )
    if pos.empty:
        print("  无持仓")
    else:
        pos["重算市值"] = pos["shares"].astype(float) * pos["当日价"].astype(float)
        print(pos.to_string(index=False))
        print()
        print("  各账户最后一次权益记录：")
        print(last.to_string(index=False))
        for acc in last.to_dict("records"):
            mine = pos[pos["account_id"] == acc["account_id"]]["重算市值"].sum()
            diff = float(acc["market_value"]) - float(mine)
            flag = "OK " if abs(diff) < 1.0 else "!! "
            print(
                f"    {flag}{acc['account_id']}: 记录市值 {float(acc['market_value']):12,.2f}"
                f"  重算 {mine:12,.2f}  差 {diff:+10,.2f}"
            )
            if abs(diff) >= 1.0:
                problems.append(f"{acc['account_id']} 期末持仓市值与记录不符，差 {diff:+,.2f}")

    # ---------------- 结论 ----------------
    print()
    print("=" * 70)
    if problems:
        print(f"发现 {len(problems)} 类问题：")
        for p in problems:
            print(f"  !! {p}")
        return 1
    print("会计恒等式全部通过 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
