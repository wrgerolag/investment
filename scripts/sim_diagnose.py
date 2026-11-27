"""模拟仓诊断：按年度与市场状态拆解收益、回撤、换手与费用。

回答的问题不是「赚了多少」，而是「哪一年、哪种行情下失效，失效是方向错、
换手太高、还是费用吃掉」。输出 markdown，可直接归档。

用法::

    python scripts/sim_diagnose.py
    python scripts/sim_diagnose.py --account C-dual-momentum --out data/reports/sim_diagnose.md
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import pandas as pd
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402

ACCOUNT_LABEL = {
    "A-trend-guard": "A 慢趋势",
    "B-inv-vol": "B 逆波动率",
    "C-dual-momentum": "C 双动量",
    "S-pool-stock": "S 股票池",
    "E-advice": "E 条件单跟单",
    "I-etf-plan": "I ETF 跟单",
    "F-pool-fund": "F 基金池（已冻结）",
}


def _load(engine, account: str | None) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    where = "WHERE account_id = :acc" if account else ""
    params = {"acc": account} if account else {}
    eq = read_df(
        text(f"SELECT account_id, trade_date, equity, cash, market_value, position_count "
             f"FROM sim_equity {where} ORDER BY account_id, trade_date"),
        params,
        engine=engine,
    )
    tr = read_df(
        text(f"SELECT account_id, trade_date, side, amount, total_fee "
             f"FROM sim_trade {where} ORDER BY account_id, trade_date"),
        params,
        engine=engine,
    )
    de = read_df(
        text(f"SELECT account_id, trade_date, regime FROM sim_decision {where} "
             f"ORDER BY account_id, trade_date"),
        params,
        engine=engine,
    )
    for frame in (eq, tr, de):
        if not frame.empty:
            frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    return eq, tr, de


def _year_table(eq: pd.DataFrame, tr: pd.DataFrame) -> pd.DataFrame:
    out = []
    for year, g in eq.groupby(eq["trade_date"].dt.year):
        g = g.sort_values("trade_date")
        prev = eq[eq["trade_date"] < g["trade_date"].iloc[0]]
        start_equity = float(prev["equity"].iloc[-1]) if not prev.empty else float(g["equity"].iloc[0])
        end_equity = float(g["equity"].iloc[-1])
        ret = end_equity / start_equity - 1.0 if start_equity > 0 else 0.0
        peak = g["equity"].cummax()
        mdd = float((g["equity"] / peak - 1.0).min()) if not g.empty else 0.0
        avg_equity = float(g["equity"].mean()) or 1.0
        tr_y = tr[tr["trade_date"].dt.year == year]
        turnover = float(tr_y["amount"].sum()) / avg_equity if avg_equity else 0.0
        fee_ratio = float(tr_y["total_fee"].sum()) / avg_equity if avg_equity else 0.0
        out.append(
            {
                "年份": int(year),
                "收益": ret,
                "最大回撤": mdd,
                "换手": turnover,
                "费用占比": fee_ratio,
                "成交笔数": len(tr_y),
                "日均持仓": float(g["position_count"].mean()) if "position_count" in g else 0.0,
            }
        )
    return pd.DataFrame(out)


def _regime_table(eq: pd.DataFrame, de: pd.DataFrame) -> pd.DataFrame:
    merged = eq.merge(de, on=["account_id", "trade_date"], how="left")
    merged = merged.sort_values("trade_date")
    merged["daily_ret"] = merged.groupby("account_id")["equity"].pct_change()
    merged = merged.dropna(subset=["daily_ret", "regime"])
    if merged.empty:
        return pd.DataFrame()
    rows = []
    for regime, g in merged.groupby("regime"):
        moved = g[g["daily_ret"].abs() > 1e-12]
        rows.append(
            {
                "市场状态": regime,
                "天数": len(g),
                "零收益天数": int((g["daily_ret"].abs() <= 1e-12).sum()),
                "日均收益(bp)": float(g["daily_ret"].mean() * 1e4),
                "年化": float((1.0 + g["daily_ret"].mean()) ** 244 - 1.0),
                # 胜率只在「权益真的动了」的日子上算：空仓/无交易日的 0 收益
                # 既不是赢也不是输，算进去会把趋势策略的胜率压到 13%，误导。
                "上涨日占比": float((moved["daily_ret"] > 0).mean()) if len(moved) else 0.0,
            }
        )
    return pd.DataFrame(rows).sort_values("天数", ascending=False)


def _fmt(df: pd.DataFrame, pct_cols: tuple[str, ...]) -> str:
    if df.empty:
        return "（无数据）"
    out = df.copy()
    for col in pct_cols:
        if col in out:
            out[col] = out[col].map(lambda v: f"{v:.2%}")
    if "日均收益(bp)" in out:
        out["日均收益(bp)"] = out["日均收益(bp)"].map(lambda v: f"{v:.1f}")
    if "日均持仓" in out:
        out["日均持仓"] = out["日均持仓"].map(lambda v: f"{v:.1f}")
    return out.to_markdown(index=False)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--account", default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    settings = load_settings()
    engine = get_engine(settings)
    eq, tr, de = _load(engine, args.account)
    if eq.empty:
        print("没有权益数据")
        return 1

    lines = [
        f"# 模拟仓诊断 · {date.today().isoformat()}",
        "",
        "> 口径：年度收益按日收益连乘；回撤按年内权益峰值；换手/费用按年内成交额与平均权益。",
        "> 样本：各账户自己的起点（A/B/C/E 从 2020-01-02，S/I 从 2026-10-16）。",
        "",
    ]
    for acc, g in eq.groupby("account_id"):
        label = ACCOUNT_LABEL.get(str(acc), str(acc))
        lines += [f"## {acc} · {label}", ""]
        lines += ["### 年度", "", _fmt(_year_table(g, tr[tr["account_id"] == acc]), ("收益", "最大回撤", "换手", "费用占比")), ""]
        lines += ["### 按市场状态", "", _fmt(_regime_table(g, de[de["account_id"] == acc]), ("年化", "上涨日占比")), ""]

    text_out = "\n".join(lines)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text_out, encoding="utf-8")
        print(f"已写入 {args.out}")
    else:
        print(text_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
