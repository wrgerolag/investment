"""回测报告：指标计算与三件套导出（设计稿 §12）。

输入是 bt_* 表里落库的回测结果，输出 JSON / CSV / Markdown 三件套。
指标口径与 app/analysis/metrics.py 保持一致（252 交易日、无风险利率 0），
基准取 bt_equity.benchmark（引擎已把它归一化到同一初始资金）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import text

from app.db import read_df

REPORT_DIR = Path("data/reports")
TRADING_DAYS = 252

DATA_BIAS_NOTE = """\
本报告基于本地库回测，存在以下已知偏差，解读时请一并考虑：

1. 退市股行情覆盖不完整（2020 年后退市 244 只，回补脚本仍在补齐），存在幸存者偏差；
2. ST 状态按当前名称判断，历史 ST 期间不可知，可能高估早期收益；
3. 涨跌停/停牌按制度规则表近似，北交所标的不参与交易；
4. 分红现金流未计入（前复权价格已含除权调整，但现金分红再投资未单独建模）；
5. 容量按 20 日成交额中位数与单日参与率估算，未建模冲击成本的凸性；
6. ETF 份额折算已按检测结果补记因子阶梯，仍可能有未识别的折算；
7. 参数与区间经过多次试验时存在多重检验偏差，本项目 data/trials.jsonl 记录试验次数。
"""


def _to_date(value) -> pd.Timestamp | None:
    if value is None or value == "":
        return None
    return pd.Timestamp(value)


def _as_float(value) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(out) else out


def _json_load(raw) -> dict:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        out = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def load_run(engine, run_id: str) -> tuple[dict, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """读取一次回测的元信息、净值曲线、成交与持仓。"""
    run = read_df(
        text("SELECT * FROM bt_run WHERE run_id = :rid"),
        {"rid": run_id},
        engine=engine,
    )
    if run.empty:
        raise KeyError(f"没有找到回测 {run_id}")
    meta = run.iloc[0].to_dict()
    meta["params"] = _json_load(meta.get("params"))
    meta["universe_spec"] = _json_load(meta.get("universe_spec"))
    meta["summary"] = _json_load(meta.get("summary"))
    equity = read_df(
        text("SELECT * FROM bt_equity WHERE run_id = :rid ORDER BY trade_date"),
        {"rid": run_id},
        engine=engine,
    )
    trades = read_df(
        text("SELECT * FROM bt_trade WHERE run_id = :rid ORDER BY trade_date, seq"),
        {"rid": run_id},
        engine=engine,
    )
    holdings = read_df(
        text("SELECT * FROM bt_holding WHERE run_id = :rid ORDER BY trade_date, code"),
        {"rid": run_id},
        engine=engine,
    )
    for frame in (equity, trades, holdings):
        if "trade_date" in frame.columns:
            frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    return meta, equity, trades, holdings


def _annual_returns(series: pd.Series, start_value: float) -> pd.Series:
    """把净值序列折算成年收益（首年相对初始资金）。"""
    if series.empty:
        return pd.Series(dtype=float)
    first_day = series.index[0] - pd.Timedelta(days=1)
    padded = pd.concat([pd.Series([start_value], index=[first_day]), series]).sort_index()
    year_end = padded.resample("YE").last().dropna()
    if year_end.empty:
        return pd.Series(dtype=float)
    out = year_end.pct_change()
    out.iloc[0] = year_end.iloc[0] / start_value - 1.0
    out.index = [ts.year for ts in out.index]
    return out



def _holding_stats(trades: pd.DataFrame) -> dict:
    filled = trades[trades["status"] == "filled"] if "status" in trades else trades
    samples: list[float] = []
    weights: list[float] = []
    for (_code, _asset_type), group in filled.groupby(["code", "asset_type"], sort=False):
        queue: list[list] = []
        for row in group.sort_values("trade_date").itertuples():
            shares = float(row.shares)
            if row.side == "buy":
                queue.append([row.trade_date, shares])
                continue
            remain = shares
            while remain > 1e-9 and queue:
                entry_date, entry_shares = queue[0]
                take = min(remain, entry_shares)
                samples.append((row.trade_date - entry_date).days)
                weights.append(take)
                remain -= take
                entry_shares -= take
                if entry_shares <= 1e-9:
                    queue.pop(0)
                else:
                    queue[0][1] = entry_shares
    if not samples:
        return {"avg_holding_days": None, "median_holding_days": None}
    values = np.array(samples, dtype=float)
    weights_arr = np.array(weights, dtype=float)
    return {
        "avg_holding_days": round(float(np.average(values, weights=weights_arr)), 2),
        "median_holding_days": round(float(np.median(values)), 2),
        "n_closed_lots": int(len(values)),
    }


def compute_metrics(meta: dict, equity: pd.DataFrame, trades: pd.DataFrame, holdings: pd.DataFrame) -> dict:
    if equity.empty:
        raise ValueError("净值曲线为空，无法生成报告")
    eq = equity.sort_values("trade_date").reset_index(drop=True)
    start_equity = _as_float(meta.get("cash_start")) or float(eq["equity"].iloc[0])
    last = float(eq["equity"].iloc[-1])
    total_return = last / start_equity - 1.0
    n_days = len(eq)
    years = n_days / TRADING_DAYS
    cagr = (1.0 + total_return) ** (1.0 / years) - 1.0 if years > 0 and last > 0 else None
    rets = eq["equity"].pct_change().dropna()
    vol = float(rets.std(ddof=1) * np.sqrt(TRADING_DAYS)) if len(rets) > 1 else None
    sharpe = (
        float(rets.mean() / rets.std(ddof=1) * np.sqrt(TRADING_DAYS))
        if len(rets) > 1 and rets.std(ddof=1) > 0
        else None
    )
    downside = rets[rets < 0]
    sortino = (
        float(rets.mean() * TRADING_DAYS / (downside.std(ddof=1) * np.sqrt(TRADING_DAYS)))
        if len(downside) > 1 and downside.std(ddof=1) > 0
        else None
    )
    curve = eq["equity"].astype(float)
    drawdown = curve / curve.cummax() - 1.0
    max_drawdown = float(drawdown.min())
    calmar = cagr / abs(max_drawdown) if cagr is not None and max_drawdown < 0 else None
    curve_idx = pd.Series(curve.to_numpy(), index=pd.DatetimeIndex(eq["trade_date"]))
    monthly = curve_idx.resample("ME").last().pct_change().dropna()
    monthly_win = float((monthly > 0).mean()) if len(monthly) else None
    yearly = _annual_returns(curve_idx, start_equity)

    bench_series = eq["benchmark"].astype(float) if "benchmark" in eq.columns else pd.Series(dtype=float)
    bench = {}
    if bench_series.notna().sum() > 2:
        bench_valid = bench_series.dropna().reset_index(drop=True)
        bench_dates = eq.loc[bench_series.notna(), "trade_date"].reset_index(drop=True)
        bench_total = float(bench_valid.iloc[-1] / bench_valid.iloc[0] - 1.0)
        bench_years = len(bench_valid) / TRADING_DAYS
        bench_cagr = (1.0 + bench_total) ** (1.0 / bench_years) - 1.0 if bench_years > 0 else None
        bench_curve = pd.Series(bench_valid.to_numpy(), index=bench_dates)
        bench_yearly = _annual_returns(bench_curve, float(bench_valid.iloc[0]))
        bench_rets = bench_curve.pct_change().dropna()
        joined = pd.concat(
            [curve_idx.pct_change().rename("p"), bench_curve.pct_change().rename("b")],
            axis=1,
        ).dropna()
        beta = alpha = ir = corr = te = None
        if len(joined) > 2 and joined["b"].var() > 0:
            cov = float(np.cov(joined["p"], joined["b"], ddof=1)[0, 1])
            beta = cov / float(joined["b"].var(ddof=1))
            alpha = float((joined["p"].mean() - beta * joined["b"].mean()) * TRADING_DAYS)
            corr = float(joined["p"].corr(joined["b"]))
            active = joined["p"] - joined["b"]
            te = float(active.std(ddof=1) * np.sqrt(TRADING_DAYS)) if len(active) > 1 else None
            ir = float(active.mean() * TRADING_DAYS / te) if te and te > 0 else None
        bench = {
            "total_return": bench_total,
            "cagr": bench_cagr,
            "volatility": float(bench_rets.std(ddof=1) * np.sqrt(TRADING_DAYS)) if len(bench_rets) > 1 else None,
            "beta": beta,
            "alpha": alpha,
            "correlation": corr,
            "tracking_error": te,
            "information_ratio": ir,
            "excess_return": total_return - bench_total,
            "yearly": {int(k): float(v) for k, v in bench_yearly.items()},
            "start": str(bench_dates.iloc[0].date()),
            "end": str(bench_dates.iloc[-1].date()),
        }

    filled = trades[trades["status"] == "filled"] if "status" in trades else trades
    n_orders = int(len(trades))
    n_filled = int(len(filled))
    gross_amount = float(filled["amount"].sum()) if n_filled else 0.0
    total_fee = float(filled["total_fee"].sum()) if n_filled else 0.0
    avg_equity = float(curve.mean())
    turnover = gross_amount / avg_equity / years if avg_equity and years > 0 else None
    # fee_bps 是成本拖累（总费用 / 平均权益，与引擎 summary 同口径）；
    # fee_bps_turnover 是成交额费率（总费用 / 成交金额），两者不要混用。
    fee_bps = total_fee / avg_equity * 10000.0 if avg_equity else None
    fee_bps_turnover = total_fee / gross_amount * 10000.0 if gross_amount else None
    exposure = float((eq["market_value"] / eq["equity"]).mean()) if "market_value" in eq else None
    n_positions = float(holdings.groupby("trade_date").size().mean()) if not holdings.empty else None
    sides = filled["side"].value_counts().to_dict() if n_filled else {}
    hold = _holding_stats(trades)

    return {
        "start": str(eq["trade_date"].iloc[0].date()),
        "end": str(eq["trade_date"].iloc[-1].date()),
        "days": n_days,
        "years": round(years, 3),
        "cash_start": start_equity,
        "equity_final": last,
        "total_return": total_return,
        "cagr": cagr,
        "volatility": vol,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown": max_drawdown,
        "calmar": calmar,
        "monthly_win_rate": monthly_win,
        "n_months": int(len(monthly)),
        "turnover_annual": turnover,
        "avg_positions": n_positions,
        "avg_exposure": exposure,
        "n_orders": n_orders,
        "n_filled": n_filled,
        "n_rejected": n_orders - n_filled,
        "n_buy": int(sides.get("buy", 0)),
        "n_sell": int(sides.get("sell", 0)),
        "gross_amount": gross_amount,
        "total_fee": total_fee,
        "fee_bps": fee_bps,
        "fee_bps_turnover": fee_bps_turnover,
        "avg_trade_amount": gross_amount / n_filled if n_filled else None,
        "avg_holding_days": hold.get("avg_holding_days"),
        "median_holding_days": hold.get("median_holding_days"),
        "n_closed_lots": hold.get("n_closed_lots"),
        "yearly": {int(k): float(v) for k, v in yearly.items()},
        "benchmark": bench,
    }


def _pct(value, digits: int = 2) -> str:
    return "—" if value is None else f"{value * 100:.{digits}f}%"


def _num(value, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def _render_markdown(meta: dict, metrics: dict) -> str:
    bench = metrics.get("benchmark") or {}
    audit = (meta.get("summary") or {}).get("data_audit") or {}
    yearly = metrics.get("yearly") or {}
    bench_yearly = bench.get("yearly") or {}
    lines = [
        f"# 回测报告：{meta.get('name') or meta.get('run_id')}",
        "",
        f"- 运行 ID：{meta.get('run_id')}",
        f"- 策略：{meta.get('policy')}  参数：{json.dumps(meta.get('params'), ensure_ascii=False)}",
        f"- 区间：{metrics['start']} ~ {metrics['end']}（{metrics['days']} 个交易日，约 {metrics['years']} 年）",
        f"- 初始资金：{metrics['cash_start']:,.2f}  期末权益：{metrics['equity_final']:,.2f}",
        f"- 基准：{meta.get('benchmark') or '无'}  代码版本：{meta.get('code_version')}",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "## 核心指标",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 累计收益 | {_pct(metrics['total_return'])} |",
        f"| 年化收益（CAGR） | {_pct(metrics['cagr'])} |",
        f"| 年化波动 | {_pct(metrics['volatility'])} |",
        f"| 夏普比率 | {_num(metrics['sharpe'])} |",
        f"| 索提诺比率 | {_num(metrics['sortino'])} |",
        f"| 最大回撤 | {_pct(metrics['max_drawdown'])} |",
        f"| 卡玛比率 | {_num(metrics['calmar'])} |",
        f"| 月胜率 | {_pct(metrics['monthly_win_rate'])}（{metrics['n_months']} 个月） |",
        f"| 年化换手 | {_num(metrics['turnover_annual'])} 倍 |",
        f"| 平均持仓数 | {_num(metrics['avg_positions'], 1)} |",
        f"| 平均仓位 | {_pct(metrics['avg_exposure'])} |",
        "",
    ]
    if audit:
        lines.extend([
            "", "## 运行口径", "",
            f"- 成交方式 {audit.get('execution_mode')}，价格口径 {audit.get('price_basis')}。",
            f"- 实际行情截止 {audit.get('effective_end')}，本次记录的市场数据版本 {audit.get('market_data') or '未提供'}。",
            f"- 未核实公司行动涉及持仓 {len(audit.get('missing_actions', []))} 项，持仓缺收盘价 {len(audit.get('missing_marks', []))} 项。",
            "- 基准使用历史复权收盘序列。实盘净值依券商核对快照。",
        ])
        if audit.get("execution_mode") == "conditional_conservative":
            lines.append("- 条件单保守回放仅统计开盘已达触发且限价可接的委托。日内路径无法确定的委托单独记录。")
    else:
        lines.extend(["", "此历史运行未记录当前成交与数据版本。"])
    lines += ["", "## 基准对照", ""]
    if bench:
        lines += [
            "| 指标 | 策略 | 基准 | 差值 |",
            "| --- | --- | --- | --- |",
            f"| 累计收益 | {_pct(metrics['total_return'])} | {_pct(bench.get('total_return'))} | {_pct(bench.get('excess_return'))} |",
            f"| 年化收益 | {_pct(metrics['cagr'])} | {_pct(bench.get('cagr'))} | {_pct(None if metrics['cagr'] is None or bench.get('cagr') is None else metrics['cagr'] - bench['cagr'])} |",
            f"| 年化波动 | {_pct(metrics['volatility'])} | {_pct(bench.get('volatility'))} | — |",
            f"| Beta | — | — | {_num(bench.get('beta'))} |",
            f"| Alpha（年化） | — | — | {_pct(bench.get('alpha'))} |",
            f"| 信息比率 | — | — | {_num(bench.get('information_ratio'))} |",
            f"| 跟踪误差 | — | — | {_pct(bench.get('tracking_error'))} |",
            "",
        ]
    else:
        lines += ["本次运行没有可用基准。", ""]
    lines += ["## 年度收益", "", "| 年份 | 策略 | 基准 |", "| --- | --- | --- |"]
    for year in sorted(yearly):
        lines.append(f"| {year} | {_pct(yearly[year])} | {_pct(bench_yearly.get(year))} |")
    lines += [
        "",
        "## 交易与成本",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 成交笔数 | {metrics['n_filled']}（买 {metrics['n_buy']} / 卖 {metrics['n_sell']}） |",
        f"| 未成交委托 | {metrics['n_rejected']} |",
        f"| 成交金额 | {metrics['gross_amount']:,.2f} |",
        f"| 总费用 | {metrics['total_fee']:,.2f} |",
        f"| 费用拖累（总费用/平均权益） | {_num(metrics['fee_bps'], 2)} bps |",
        f"| 成交额费率（总费用/成交额） | {_num(metrics['fee_bps_turnover'], 2)} bps |",
        f"| 平均单笔金额 | {_num(metrics['avg_trade_amount'], 0)} |",
        f"| 平均持有天数 | {_num(metrics['avg_holding_days'], 1)}（中位 {_num(metrics['median_holding_days'], 1)}） |",
        "",
        "## 数据偏差声明",
        "",
        DATA_BIAS_NOTE,
        "",
    ]
    return "\n".join(lines)


@dataclass
class ReportBundle:
    meta: dict
    metrics: dict
    equity: pd.DataFrame
    trades: pd.DataFrame


def build_report(engine, run_id: str) -> ReportBundle:
    meta, equity, trades, holdings = load_run(engine, run_id)
    metrics = compute_metrics(meta, equity, trades, holdings)
    return ReportBundle(meta=meta, metrics=metrics, equity=equity, trades=trades)


def write_report(
    engine,
    run_id: str,
    *,
    out_dir: Path | str = REPORT_DIR,
    json_only: bool = False,
) -> dict:
    """写 bt_<run>_<stamp>.{json,csv,md}，返回文件路径。"""
    bundle = build_report(engine, run_id)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = out / f"bt_{run_id[:8]}_{stamp}"
    payload = {
        "run": {k: v for k, v in bundle.meta.items() if k != "summary"},
        "metrics": bundle.metrics,
        "summary": bundle.meta.get("summary"),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
    json_path = base.with_suffix(".json")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    files = {"json": str(json_path)}
    if json_only:
        return files
    equity_path = base.with_name(base.name + "_equity.csv")
    trades_path = base.with_name(base.name + "_trades.csv")
    bundle.equity.to_csv(equity_path, index=False, encoding="utf-8-sig")
    bundle.trades.to_csv(trades_path, index=False, encoding="utf-8-sig")
    md_path = base.with_suffix(".md")
    md_path.write_text(_render_markdown(bundle.meta, bundle.metrics), encoding="utf-8")
    files.update({"equity_csv": str(equity_path), "trades_csv": str(trades_path), "markdown": str(md_path)})
    return files


def list_runs(engine, limit: int = 20) -> pd.DataFrame:
    frame = read_df(
        text("SELECT * FROM bt_run ORDER BY created_at DESC LIMIT :limit"),
        {"limit": limit},
        engine=engine,
    )
    if frame.empty:
        return frame
    frame["summary"] = frame["summary"].map(_json_load)
    return frame


def compare_runs(engine, run_ids: list[str] | None = None, *, limit: int = 8) -> pd.DataFrame:
    # 把若干次运行的 summary 拼成对比表
    if run_ids:
        rows = [load_run(engine, rid)[0] for rid in run_ids]
    else:
        frame = list_runs(engine, limit=limit)
        rows = frame.to_dict("records") if not frame.empty else []
    records = []
    for meta in rows:
        summary = meta.get("summary") or {}
        records.append(
            {
                "run_id": meta.get("run_id"),
                "name": meta.get("name"),
                "policy": meta.get("policy"),
                "start": meta.get("start_date"),
                "end": meta.get("end_date"),
                "status": meta.get("status"),
                "cash": _as_float(meta.get("cash_start")),
                "final_equity": summary.get("final_equity"),
                "total_return": summary.get("total_return"),
                "cagr": summary.get("cagr"),
                "sharpe": summary.get("sharpe"),
                "max_drawdown": summary.get("max_drawdown"),
                "n_trades": summary.get("n_trades"),
                "fee_bps": summary.get("fee_bps"),
            }
        )
    return pd.DataFrame(records)
