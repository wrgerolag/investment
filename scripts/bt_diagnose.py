"""回测诊断：把一次回测拆开看暴露、门槛、成本、执行、归因与选股能力。

为什么需要它
------------
回测报告只回答「赚了多少」。要回答「哪里该改」，需要把净值拆成可归因的零件：

* 钱有没有投出去（平均仓位、持仓只数、制度门槛）
* 换手花了多少钱（佣金/印花/过户/滑点，滑点常被报告漏掉）
* 成交价好不好（成交价相对当日开盘的偏离）
* 赚的钱来自哪些标的（FIFO 已实现盈亏）
* 打分有没有区分度（score 与前向收益的秩相关、分档收益）

成交价与行情都用回测面板的前复权价，保证与引擎内部同一价格体系；
比率类指标（偏离、前向收益）对复权锚点不敏感。

用法：
    python scripts/bt_diagnose.py --run-id <id> [--out-dir data/reports]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.bt.panel import load_panel  # noqa: E402
from app.bt.report import compute_metrics, load_run  # noqa: E402
from app.data.calendar import get_calendar  # noqa: E402
from app.db import get_engine, read_df  # noqa: E402

REPORT_DIR = ROOT / "data" / "reports"
FORWARD_DAYS = 20


def _pct(value: Any, digits: int = 2) -> str:
    if value is None or not isinstance(value, (int, float)) or value != value:
        return "-"
    return f"{float(value) * 100:.{digits}f}%"


def _num(value: Any, digits: int = 2) -> str:
    if value is None or not isinstance(value, (int, float)) or value != value:
        return "-"
    return f"{float(value):.{digits}f}"


def _bps(value: Any) -> str:
    if value is None or not isinstance(value, (int, float)) or value != value:
        return "-"
    return f"{float(value):.1f}bps"


# ---------------------------------------------------------------------------
# 面板价格附加
# ---------------------------------------------------------------------------


def attach_prices(panel, trades: pd.DataFrame) -> pd.DataFrame:
    """给成交附加面板内的开盘/收盘价，并计算前向 20 个交易日收益。"""
    if trades.empty:
        return trades
    dates = panel.dates
    last_pos = len(dates) - 1
    rows: list[dict[str, Any]] = []
    cache: dict[tuple[str, int], tuple[float | None, float | None]] = {}

    def _prices(code: str, pos: int) -> tuple[float | None, float | None]:
        key = (code, pos)
        if key not in cache:
            day = dates[pos]
            cache[key] = (panel.price(panel.open, day, code), panel.price(panel.close, day, code))
        return cache[key]

    for _, trade in trades.iterrows():
        code = str(trade["code"])
        day = trade["trade_date"]
        if isinstance(day, pd.Timestamp):
            day = day.date()
        elif isinstance(day, datetime):
            day = day.date()
        pos = panel.day_index.get(day)
        open_adj = close_adj = fwd_ret = fwd_close_ret = np.nan
        if pos is not None and code in panel.code_index:
            open_value, close_value = _prices(code, pos)
            open_adj = open_value if open_value is not None else np.nan
            close_adj = close_value if close_value is not None else np.nan
            future_pos = min(pos + FORWARD_DAYS, last_pos)
            future_close = panel.price(panel.close, dates[future_pos], code)
            price = float(trade["price"])
            if future_close is not None and price > 0:
                fwd_ret = future_close / price - 1.0
            if future_close is not None and close_adj == close_adj and close_adj > 0:
                fwd_close_ret = future_close / close_adj - 1.0
        rows.append(
            {
                "adj_open": open_adj,
                "adj_close": close_adj,
                "fwd_ret_20": fwd_ret,
                "fwd_close_ret_20": fwd_close_ret,
            }
        )
    extra = pd.DataFrame(rows, index=trades.index)
    return pd.concat([trades, extra], axis=1)


# ---------------------------------------------------------------------------
# 拆解
# ---------------------------------------------------------------------------


def order_stats(trades: pd.DataFrame) -> dict[str, Any]:
    filled = trades[trades["status"] == "filled"]
    rejected = trades[trades["status"] != "filled"]
    by_status = trades.groupby("status").size().sort_values(ascending=False).to_dict()
    by_side = filled.groupby("side").size().to_dict()
    failed_by_reason: dict[str, int] = {}
    if not rejected.empty:
        base = rejected["reason"].astype(str).str.split(":").str[0]
        failed_by_reason = base.value_counts().to_dict()
    lot = rejected[rejected["status"] == "below_lot"]
    return {
        "n_orders": int(len(trades)),
        "n_filled": int(len(filled)),
        "n_rejected": int(len(rejected)),
        "by_status": {str(k): int(v) for k, v in by_status.items()},
        "by_side": {str(k): int(v) for k, v in by_side.items()},
        "rejected_by_reason": {str(k): int(v) for k, v in failed_by_reason.items()},
        "below_lot_share": float(len(lot) / len(trades)) if len(trades) else 0.0,
        "fill_share": float(len(filled) / len(trades)) if len(trades) else 0.0,
    }


def cost_structure(trades: pd.DataFrame) -> dict[str, Any]:
    if trades.empty:
        return {}
    amount = float(pd.to_numeric(trades["amount"], errors="coerce").fillna(0).sum())
    columns = {
        "commission": float(pd.to_numeric(trades["commission"], errors="coerce").fillna(0).sum()),
        "stamp_tax": float(pd.to_numeric(trades["stamp_tax"], errors="coerce").fillna(0).sum()),
        "transfer_fee": float(pd.to_numeric(trades["transfer_fee"], errors="coerce").fillna(0).sum()),
        "slippage_cost": float(pd.to_numeric(trades["slippage_cost"], errors="coerce").fillna(0).sum()),
        "total_fee": float(pd.to_numeric(trades["total_fee"], errors="coerce").fillna(0).sum()),
    }
    embedded = columns["total_fee"] + columns["slippage_cost"]
    return {
        "amount": amount,
        **columns,
        "embedded_total": embedded,
        "fee_bps_of_amount": columns["total_fee"] / amount * 10000 if amount else 0.0,
        "slippage_bps_of_amount": columns["slippage_cost"] / amount * 10000 if amount else 0.0,
        "all_in_bps_of_amount": embedded / amount * 10000 if amount else 0.0,
    }


def cost_by_year(trades: pd.DataFrame) -> list[dict[str, Any]]:
    if trades.empty:
        return []
    frame = trades.copy()
    frame["year"] = pd.to_datetime(frame["trade_date"]).dt.year
    for column in ("amount", "total_fee", "slippage_cost"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce").fillna(0)
    rows: list[dict[str, Any]] = []
    for year, part in frame.groupby("year"):
        amount = float(part["amount"].sum())
        embedded = float(part["total_fee"].sum() + part["slippage_cost"].sum())
        rows.append(
            {
                "year": int(year),
                "n_fills": int((part["status"] == "filled").sum()),
                "amount": amount,
                "total_fee": float(part["total_fee"].sum()),
                "slippage_cost": float(part["slippage_cost"].sum()),
                "embedded_bps": embedded / amount * 10000 if amount else 0.0,
            }
        )
    return rows


def execution_quality(trades: pd.DataFrame) -> dict[str, Any]:
    filled = trades[(trades["status"] == "filled") & (trades["shares"] > 0)].copy()
    if filled.empty:
        return {}
    filled["gap"] = pd.to_numeric(filled["price"], errors="coerce") / filled["adj_open"] - 1.0
    filled = filled[np.isfinite(filled["gap"])]
    if filled.empty:
        return {}
    filled["year"] = pd.to_datetime(filled["trade_date"]).dt.year
    out: dict[str, Any] = {}
    for side, part in filled.groupby("side"):
        out[str(side)] = {
            "n": int(len(part)),
            "mean_bps": float(part["gap"].mean() * 10000),
            "median_bps": float(part["gap"].median() * 10000),
            "p90_bps": float(part["gap"].quantile(0.9) * 10000),
            "p10_bps": float(part["gap"].quantile(0.1) * 10000),
        }
    by_year: list[dict[str, Any]] = []
    for (year, side), part in filled.groupby(["year", "side"]):
        by_year.append(
            {
                "year": int(year),
                "side": str(side),
                "n": int(len(part)),
                "mean_bps": float(part["gap"].mean() * 10000),
            }
        )
    out["by_year"] = sorted(by_year, key=lambda row: (row["year"], row["side"]))
    return out


def fifo_attribution(trades: pd.DataFrame) -> dict[str, Any]:
    """按标的做 FIFO 配对，得到已实现盈亏与持有天数。"""
    lots: dict[tuple[str, str], deque] = defaultdict(deque)
    realized: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"pnl": 0.0, "n_lots": 0, "hold_days": [], "bought": 0.0, "sold": 0.0}
    )
    filled = trades[(trades["status"] == "filled") & (trades["shares"] > 0)].sort_values(
        ["trade_date", "seq"]
    )
    for _, trade in filled.iterrows():
        key = (str(trade["code"]), str(trade["asset_type"]))
        shares = float(trade["shares"])
        price = float(trade["price"])
        fee = float(trade["total_fee"] or 0.0)
        info = realized[key]
        if trade["side"] == "buy":
            lots[key].append(
                {"shares": shares, "price": price, "date": pd.Timestamp(trade["trade_date"])}
            )
            info["bought"] += shares * price
        else:
            remaining = shares
            while remaining > 1e-9 and lots[key]:
                lot = lots[key][0]
                take = min(remaining, lot["shares"])
                info["pnl"] += (price - lot["price"]) * take
                info["hold_days"].append((pd.Timestamp(trade["trade_date"]) - lot["date"]).days)
                info["n_lots"] += 1
                lot["shares"] -= take
                remaining -= take
                if lot["shares"] <= 1e-9:
                    lots[key].popleft()
            info["sold"] += shares * price
            info["pnl"] -= fee
    rows: list[dict[str, Any]] = []
    for (code, asset_type), info in realized.items():
        hold = info["hold_days"]
        rows.append(
            {
                "code": code,
                "asset_type": asset_type,
                "pnl": round(info["pnl"], 2),
                "n_lots": info["n_lots"],
                "bought": round(info["bought"], 2),
                "sold": round(info["sold"], 2),
                "avg_hold_days": round(float(np.mean(hold)), 1) if hold else None,
            }
        )
    rows.sort(key=lambda row: row["pnl"])
    by_type: dict[str, float] = defaultdict(float)
    for row in rows:
        by_type[row["asset_type"]] += row["pnl"]
    return {
        "trades": rows,
        "worst": rows[:10],
        "best": list(reversed(rows[-10:])),
        "by_asset_type": {k: round(v, 2) for k, v in by_type.items()},
        "n_codes": len(rows),
    }


def score_ic(trades: pd.DataFrame) -> dict[str, Any]:
    """买入委托的打分与前向 20 日收益：秩相关与五档收益。"""
    frame = trades[(trades["side"] == "buy") & (trades["status"] == "filled")].copy()
    if frame.empty:
        return {}
    frame["score"] = pd.to_numeric(frame["score"], errors="coerce")
    frame = frame[np.isfinite(frame["score"]) & np.isfinite(frame["fwd_ret_20"])]
    if len(frame) < 20:
        return {"n": int(len(frame)), "note": "样本不足 20 笔"}
    frame["year"] = pd.to_datetime(frame["trade_date"]).dt.year
    out: dict[str, Any] = {"n": int(len(frame))}
    out["overall_ic"] = float(frame["score"].corr(frame["fwd_ret_20"], method="spearman"))
    by_year: list[dict[str, Any]] = []
    for year, part in frame.groupby("year"):
        if len(part) < 10:
            continue
        by_year.append(
            {
                "year": int(year),
                "n": int(len(part)),
                "ic": float(part["score"].corr(part["fwd_ret_20"], method="spearman")),
                "mean_fwd": float(part["fwd_ret_20"].mean()),
            }
        )
    out["by_year"] = by_year
    try:
        frame["quintile"] = pd.qcut(frame["score"], 5, labels=False, duplicates="drop") + 1
    except ValueError:
        return out
    quintiles: list[dict[str, Any]] = []
    for bucket, part in frame.groupby("quintile"):
        quintiles.append(
            {
                "quintile": int(bucket),
                "n": int(len(part)),
                "mean_fwd": float(part["fwd_ret_20"].mean()),
                "hit_rate": float((part["fwd_ret_20"] > 0).mean()),
            }
        )
    out["quintiles"] = quintiles
    return out


def exposure_analysis(equity: pd.DataFrame) -> dict[str, Any]:
    if equity.empty:
        return {}
    frame = equity.copy()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    frame["equity"] = pd.to_numeric(frame["equity"], errors="coerce").astype(float)
    frame["cash"] = pd.to_numeric(frame["cash"], errors="coerce").astype(float)
    frame["exposure"] = 1.0 - frame["cash"] / frame["equity"].replace(0, np.nan)
    frame["year"] = frame["trade_date"].dt.year
    by_year: list[dict[str, Any]] = []
    for year, part in frame.groupby("year"):
        start_equity = float(part["equity"].iloc[0])
        end_equity = float(part["equity"].iloc[-1])
        by_year.append(
            {
                "year": int(year),
                "return": end_equity / start_equity - 1.0 if start_equity else 0.0,
                "avg_exposure": float(part["exposure"].mean()),
                "min_exposure": float(part["exposure"].min()),
                "max_exposure": float(part["exposure"].max()),
            }
        )
    drawdown = frame["equity"] / frame["equity"].cummax() - 1.0
    trough = int(drawdown.idxmin())
    peak_idx = int(frame["equity"].iloc[: trough + 1].idxmax())
    return {
        "avg_exposure": float(frame["exposure"].mean()),
        "full_in_share": float((frame["exposure"] > 0.9).mean()),
        "empty_share": float((frame["exposure"] < 0.1).mean()),
        "by_year": by_year,
        "max_drawdown": float(drawdown.min()),
        "mdd_peak": str(frame["trade_date"].iloc[peak_idx].date()),
        "mdd_trough": str(frame["trade_date"].iloc[trough].date()),
        "mdd_peak_equity": round(float(frame["equity"].iloc[peak_idx]), 2),
    }


def regime_stats(engine, run_id: str) -> dict[str, Any]:
    from sqlalchemy import text

    sql = text(
        "SELECT regime, count(*) n, avg(gross_target) gross, avg(n_targets) nt, "
        "avg(n_fills) fills, sum(turnover) turnover FROM bt_day WHERE run_id = :r GROUP BY regime"
    )
    frame = read_df(sql, {"r": run_id}, engine=engine)
    if frame.empty:
        return {}
    total = int(frame["n"].sum())
    rows = []
    for _, row in frame.sort_values("n", ascending=False).iterrows():
        regime = str(row["regime"] or "no_rebalance")
        rows.append(
            {
                "regime": regime,
                "days": int(row["n"]),
                "share": float(row["n"] / total),
                "avg_gross": float(row["gross"] or 0.0),
                "avg_targets": float(row["nt"] or 0.0),
                "avg_fills": float(row["fills"] or 0.0),
                "turnover": float(row["turnover"] or 0.0),
            }
        )
    return {"total_days": total, "rows": rows}


def holdings_concentration(holdings: pd.DataFrame) -> dict[str, Any]:
    if holdings.empty:
        return {}
    frame = holdings.copy()
    frame["weight"] = pd.to_numeric(frame["weight"], errors="coerce").astype(float)
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    counts = frame.groupby("trade_date").size()
    top1 = frame.sort_values("weight", ascending=False).groupby("trade_date")["weight"].head(1)
    hhi = frame.assign(w2=frame["weight"] ** 2).groupby("trade_date")["w2"].sum()
    return {
        "avg_positions": float(counts.mean()),
        "max_positions": int(counts.max()),
        "avg_top1_weight": float(top1.mean()),
        "avg_hhi": float(hhi.mean()),
    }


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


def _render(payload: dict[str, Any]) -> str:
    meta = payload["meta"]
    metrics = payload["metrics"]
    exposure = payload.get("exposure") or {}
    orders = payload.get("orders") or {}
    costs = payload.get("costs") or {}
    execu = payload.get("execution") or {}
    attrib = payload.get("attribution") or {}
    ic = payload.get("score_ic") or {}
    regime = payload.get("regime") or {}
    bench = metrics.get("benchmark") or {}
    line = [
        f"# 回测诊断 {meta.get('name') or meta.get('run_id')}",
        "",
        f"- 策略：{meta.get('policy')}  参数：{json.dumps(meta.get('params') or {}, ensure_ascii=False)}",
        f"- 区间：{meta.get('start_date')} ~ {meta.get('end_date')}  初始资金：{_num(meta.get('cash_start'), 0)}",
        f"- run_id：{meta.get('run_id')}",
        "",
        "## 核心指标",
        "",
        "| 累计 | CAGR | 波动 | 夏普 | 最大回撤 | 平均仓位 | 成交笔数 | 费用拖累 | 滑点拖累 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        "| {ret} | {cagr} | {vol} | {sharpe} | {mdd} | {exp} | {n} | {fee} | {slip} |".format(
            ret=_pct(metrics.get("total_return")),
            cagr=_pct(metrics.get("cagr")),
            vol=_pct(metrics.get("volatility")),
            sharpe=_num(metrics.get("sharpe")),
            mdd=_pct(metrics.get("max_drawdown")),
            exp=_pct(exposure.get("avg_exposure")),
            n=metrics.get("n_filled"),
            fee=_num(metrics.get("fee_bps"), 1),
            slip=_num(costs.get("slippage_bps_of_amount"), 1),
        ),
        "",
    ]
    yearly = metrics.get("yearly") or {}
    bench_yearly = bench.get("yearly") or {}
    fills_by_year = {row["year"]: row["n_fills"] for row in payload.get("cost_by_year") or []}
    if yearly:
        line += [
            "## 年度收益 vs 基准",
            "",
            "| 年度 | 策略 | 基准 | 超额 | 平均仓位 | 成交笔数 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for year in sorted(yearly):
            strategy = yearly[year]
            base = bench_yearly.get(year)
            excess = strategy - base if isinstance(base, (int, float)) else None
            row = next((r for r in exposure.get("by_year") or [] if r["year"] == year), {})
            line.append(
                f"| {year} | {_pct(strategy)} | {_pct(base)} | {_pct(excess)} |"
                f" {_pct(row.get('avg_exposure'))} | {fills_by_year.get(year, 0)} |"
            )
    line += [
        "",
        "## 暴露与空仓",
        "",
        f"- 平均仓位 {_pct(exposure.get('avg_exposure'))}，几乎满仓天数占比 {_pct(exposure.get('full_in_share'))}，"
        f"空仓天数占比 {_pct(exposure.get('empty_share'))}",
        f"- 最大回撤 {_pct(exposure.get('max_drawdown'))}：{exposure.get('mdd_peak')} 高点"
        f" {_num(exposure.get('mdd_peak_equity'), 0)} 到 {exposure.get('mdd_trough')}",
        "",
    ]
    if regime.get("rows"):
        line += [
            "## 制度与门槛",
            "",
            "| 制度 | 天数 | 占比 | 平均目标仓位 | 平均目标只数 | 平均成交笔数 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for row in regime["rows"]:
            line.append(
                f"| {row['regime']} | {row['days']} | {_pct(row['share'])} | {_num(row['avg_gross'], 3)} |"
                f" {_num(row['avg_targets'], 2)} | {_num(row['avg_fills'], 2)} |"
            )
        line.append("")
    line += [
        "## 订单与拒绝",
        "",
        f"- 委托 {orders.get('n_orders')} 笔：成交 {orders.get('n_filled')}、未成交 {orders.get('n_rejected')}"
        f"（成交率 {_pct(orders.get('fill_share'))}）",
        f"- 未成交构成：{json.dumps(orders.get('rejected_by_reason') or {}, ensure_ascii=False)}",
        f"- 不足一手（below_lot）占全部委托 {_pct(orders.get('below_lot_share'))}",
        "",
    ]
    if costs:
        line += [
            "## 成本结构",
            "",
            "| 佣金 | 印花税 | 过户费 | 滑点 | 账面费用 | 含滑点合计 |",
            "| --- | --- | --- | --- | --- | --- |",
            "| {c} | {s} | {t} | {sl} | {tf} | {all} |".format(
                c=_num(costs.get("commission"), 2),
                s=_num(costs.get("stamp_tax"), 2),
                t=_num(costs.get("transfer_fee"), 2),
                sl=_num(costs.get("slippage_cost"), 2),
                tf=_num(costs.get("total_fee"), 2),
                all=_num(costs.get("embedded_total"), 2),
            ),
            "",
            f"- 成交额 {_num(costs.get('amount'), 0)}：账面费率 {_num(costs.get('fee_bps_of_amount'), 2)}bps，"
            f"滑点 {_num(costs.get('slippage_bps_of_amount'), 2)}bps，全成本 {_num(costs.get('all_in_bps_of_amount'), 2)}bps",
            "",
            "| 年度 | 成交笔数 | 成交额 | 账面费用 | 滑点 | 全成本 bps |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for row in payload.get("cost_by_year") or []:
            line.append(
                f"| {row['year']} | {row['n_fills']} | {_num(row['amount'], 0)} | {_num(row['total_fee'], 2)} |"
                f" {_num(row['slippage_cost'], 2)} | {_num(row['embedded_bps'], 2)} |"
            )
        line.append("")
    if execu:
        line += [
            "## 执行质量（成交价相对当日前复权开盘）",
            "",
            "| 方向 | 笔数 | 均值 | 中位 | p10 | p90 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for side in ("buy", "sell"):
            part = execu.get(side) or {}
            if part:
                line.append(
                    f"| {side} | {part['n']} | {_bps(part['mean_bps'])} | {_bps(part['median_bps'])} |"
                    f" {_bps(part['p10_bps'])} | {_bps(part['p90_bps'])} |"
                )
        line.append("")
    if attrib:
        line += [
            "## 归因：FIFO 已实现盈亏",
            "",
            f"- 覆盖 {attrib.get('n_codes')} 只标的；按资产类型 {json.dumps(attrib.get('by_asset_type') or {}, ensure_ascii=False)}",
            "",
            "| 最差标的 | 类型 | 已实现盈亏 | 配对笔数 | 平均持有天 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for row in attrib.get("worst") or []:
            line.append(
                f"| {row['code']} | {row['asset_type']} | {_num(row['pnl'], 2)} | {row['n_lots']} |"
                f" {_num(row['avg_hold_days'], 1)} |"
            )
        line.append("")
        line.append("最好标的：")
        for row in attrib.get("best") or []:
            line.append(
                f"- {row['code']}({row['asset_type']}) {_num(row['pnl'], 2)}，配 {row['n_lots']} 笔，"
                f"平均持有 {_num(row['avg_hold_days'], 1)} 天"
            )
        line.append("")
    if ic:
        line += [
            "## 选股/选基能力（score 与前向 20 日收益）",
            "",
            f"- 样本 {ic.get('n')} 笔，整体秩相关 IC {_num(ic.get('overall_ic'), 3)}",
        ]
        if ic.get("by_year"):
            line += ["", "| 年度 | 样本 | IC | 平均前向收益 |", "| --- | --- | --- | --- |"]
            for row in ic["by_year"]:
                line.append(f"| {row['year']} | {row['n']} | {_num(row['ic'], 3)} | {_pct(row['mean_fwd'])} |")
        if ic.get("quintiles"):
            line += ["", "| 打分档 | 样本 | 平均前向收益 | 胜率 |", "| --- | --- | --- | --- |"]
            for row in ic["quintiles"]:
                line.append(
                    f"| Q{row['quintile']} | {row['n']} | {_pct(row['mean_fwd'])} | {_pct(row['hit_rate'])} |"
                )
        line.append("")
    conc = payload.get("concentration") or {}
    if conc:
        line += [
            "## 集中度",
            "",
            f"- 平均持仓 {_num(conc.get('avg_positions'), 1)} 只（最多 {conc.get('max_positions')}），"
            f"第一大权重均值 {_pct(conc.get('avg_top1_weight'))}，HHI {_num(conc.get('avg_hhi'), 3)}",
            "",
        ]
    line += [
        "## 数据口径",
        "",
        "- 成交价与行情均用回测面板的前复权价；成交价已含滑点，费用按历史印花税与佣金规则计提。",
        "- FIFO 已实现盈亏用前复权价配对，不含未平仓浮盈；报告的最后一行数字是已平仓部分。",
    ]
    return "\n".join(line)


def diagnose(engine, run_id: str) -> dict[str, Any]:
    meta, equity, trades, holdings = load_run(engine, run_id)
    asset_types = tuple(sorted({str(t) for t in trades["asset_type"].unique()})) or ("stock", "etf")
    start = meta["start_date"]
    end = meta["end_date"]
    if isinstance(start, str):
        start = datetime.strptime(start[:10], "%Y-%m-%d").date()
    if isinstance(end, str):
        end = datetime.strptime(end[:10], "%Y-%m-%d").date()
    cal = get_calendar(engine=engine, start=start, end=end + timedelta(days=60))
    days = cal.trading_days(start, end + timedelta(days=60))
    panel = load_panel(days, asset_types=asset_types, engine=engine)
    trades = attach_prices(panel, trades)
    metrics = compute_metrics(meta, equity, trades, holdings)
    payload: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "meta": {
            "run_id": meta.get("run_id"),
            "name": meta.get("name"),
            "policy": meta.get("policy"),
            "params": meta.get("params"),
            "start_date": str(meta.get("start_date")),
            "end_date": str(meta.get("end_date")),
            "cash_start": meta.get("cash_start"),
            "benchmark": meta.get("benchmark"),
            "code_version": meta.get("code_version"),
        },
        "panel": panel.summary(),
        "metrics": metrics,
        "exposure": exposure_analysis(equity),
        "regime": regime_stats(engine, run_id),
        "orders": order_stats(trades),
        "costs": cost_structure(trades),
        "cost_by_year": cost_by_year(trades),
        "execution": execution_quality(trades),
        "attribution": fifo_attribution(trades),
        "score_ic": score_ic(trades),
        "concentration": holdings_concentration(holdings),
    }
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="回测诊断：暴露、成本、执行、归因、选股能力")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--out-dir", default=str(REPORT_DIR))
    args = parser.parse_args()
    engine = get_engine()
    payload = diagnose(engine, args.run_id)
    directory = Path(args.out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = directory / f"bt_diagnosis_{args.run_id[:8]}_{stamp}"
    (base.with_suffix(".json")).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    markdown = _render(payload)
    (base.with_suffix(".md")).write_text(markdown + "\n", encoding="utf-8")
    print(markdown)
    print(f"\n已写入 {base.with_suffix('.md')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
