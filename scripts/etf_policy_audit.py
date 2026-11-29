"""固定口径比较 ETF 轮动与简单基线，结果标注为历史研究。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import text

from app.analysis import trials
from app.analysis.etf_plan import DEFAULT_PARAMS, DEFAULT_POLICY
from app.bt.engine import run_backtest
from app.bt.features import realized_vol
from app.bt.policy import BasePolicy, Candidate, EtfRotationDynamicPolicy, Plan, Sleeve
from app.bt.research import register_result, validate_request
from app.bt.rules import load_etf_rules
from app.config import load_settings
from app.db import get_engine, read_df


class AllocationBaseline(BasePolicy):
    name = "fixed_etf_allocation"
    default_asset_types = ("etf",)

    def __init__(self, weights: dict[str, float], *, target_vol: float | None = None, quarterly: bool = False):
        super().__init__()
        self.weights = weights
        self.target_vol = target_vol
        self.quarterly = quarterly

    def prepare(self, panel, universe, benchmark_close=None, *, themes=None):
        self.volatility = realized_vol(panel.close, 60)

    def is_rebalance_day(self, panel, i):
        if self.quarterly:
            return i > 0 and (panel.dates[i].month - 1) // 3 != (panel.dates[i-1].month - 1) // 3
        return EtfRotationDynamicPolicy.is_rebalance_day(self, panel, i)

    def plan(self, panel, universe, i, *, equity, positions=None):
        sleeves = []
        for code, fixed in self.weights.items():
            if code not in panel.code_index or not panel.close.iloc[i].get(code, 0) > 0:
                return Plan(sleeves=[], regime="missing", rebalance=False)
            sigma = float(self.volatility.iloc[i].get(code, 0))
            if self.target_vol and not sigma > 0:
                return Plan(sleeves=[], regime="warmup", rebalance=False)
            weight = min(fixed, self.target_vol / sigma) if self.target_vol else fixed
            sleeves.append(Sleeve(code, {"etf"}, [Candidate(code, 1.0, sigma if sigma > 0 else .20, "etf")],
                                  weight, 1, weight, min_weight=0))
        return Plan(sleeves=sleeves, regime="benchmark")


class FixedRepresentativePolicy(EtfRotationDynamicPolicy):
    """Use the lowest code eligible for each verified group, independent of score."""

    def _row_candidates(self, panel, universe, i, **kwargs):
        candidates = super()._row_candidates(panel, universe, i, **kwargs)
        day = panel.dates[i]
        eligible = universe.mask.iloc[i]
        representatives = {}
        membership = {}
        for code, intervals in sorted(self._etf_groups.items()):
            if not eligible.get(code, False):
                continue
            for start, end, _, _, group, *_ in intervals:
                if start <= day and (end is None or day < end):
                    membership[code] = group
                    representatives.setdefault(group, code)
                    break
        return [candidate for candidate in candidates
                if representatives.get(membership.get(candidate.code), candidate.code) == candidate.code]


def _relative_interval(equity, bench):
    if len(bench) < 41 or not np.all(np.isfinite(bench) & (bench > 0) & (equity > 0)):
        return None
    paired = np.diff(np.log(equity / bench))
    block_size = 20
    rng = np.random.default_rng(288)
    starts = rng.integers(0, len(paired), (3000, int(np.ceil(len(paired) / block_size)), 1))
    indices = ((starts + np.arange(block_size)) % len(paired)).reshape((len(starts), -1))
    estimates = np.expm1(252 * paired[indices[:, :len(paired)]].mean(axis=1))
    return np.quantile(estimates, [.025, .975]).tolist()


def reference_comparison(engine, run_id):
    result = read_df(text("SELECT equity, benchmark FROM bt_equity WHERE run_id = :rid ORDER BY trade_date"),
                     {"rid": run_id}, engine=engine)
    equity = pd.to_numeric(result["equity"]).to_numpy(dtype=float)
    bench = pd.to_numeric(result["benchmark"]).to_numpy(dtype=float)
    interval = _relative_interval(equity, bench)
    if interval is None:
        return {}
    bench_drawdown = bench / np.maximum.accumulate(bench) - 1
    return {
        "benchmark_cagr": float((bench[-1] / bench[0]) ** (252 / (len(bench) - 1)) - 1),
        "benchmark_max_drawdown": float(bench_drawdown.min()),
        "benchmark_volatility": float(np.diff(np.log(bench)).std(ddof=1) * np.sqrt(252)),
        "relative_return_95pct": interval,
    }


def monthly_records(engine, run_id, cash):
    nav = read_df(text("SELECT trade_date,equity FROM bt_equity WHERE run_id=:id ORDER BY trade_date"),
                  {"id": run_id}, engine=engine)
    orders = read_df(text("SELECT trade_date,shares,amount,total_fee,slippage_cost,status FROM bt_trade WHERE run_id=:id"),
                     {"id": run_id}, engine=engine)
    months = pd.to_datetime(nav.trade_date).dt.to_period("M")
    order_month = pd.to_datetime(orders.trade_date).dt.to_period("M")
    previous = cash
    results = {}
    for month, frame in nav.groupby(months):
        equity = pd.to_numeric(frame.equity)
        matched = orders.loc[order_month == month]
        filled = matched[matched.status == "filled"]
        peak = equity.cummax().clip(lower=previous)
        results[str(month)] = {
            "return": float(equity.iloc[-1] / previous - 1),
            "drawdown": float((equity / peak - 1).min()),
            "turnover": float(filled.amount.sum()) / float(equity.mean()),
            "fees": float(filled.total_fee.sum()),
            "slippage": float(filled.slippage_cost.sum()),
            "fills": len(filled), "unfilled": len(matched) - len(filled),
        }
        previous = float(equity.iloc[-1])
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2020, 1, 2))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2024, 12, 31))
    parser.add_argument("--cash", type=float, default=20_000)
    parser.add_argument("--etf-commission", type=float)
    parser.add_argument("--etf-min-commission", type=float)
    parser.add_argument("--fee-source", help="券商费率记录的出处，避免写入账号等敏感信息")
    parser.add_argument("--purpose", help="预先登记的冻结版前向查询用途")
    parser.add_argument("--monthly-output", type=Path)
    args = parser.parse_args()
    settings = load_settings()
    cost_options = {k: v for k, v in {"etf_commission_rate": args.etf_commission,
                                      "etf_min_commission": args.etf_min_commission}.items() if v is not None}
    if cost_options and (not args.fee_source or any(not math.isfinite(v) or v < 0 for v in cost_options.values())
                         or cost_options.get("etf_commission_rate", 0) > 1):
        parser.error("费率和最低佣金需为有效非负数，覆盖时须填写 --fee-source")
    costs = settings.trading.model_copy(update=cost_options).to_cost_settings()
    engine = get_engine(settings)
    no_gold = {**DEFAULT_PARAMS, "alt_weight": 0.0}
    no_timing = {**DEFAULT_PARAMS, "gate_mode": "breadth_unscaled"}
    arms = [
        ("510300 条件单持有", {"weights": {"510300": 1.0}}, AllocationBaseline({"510300": 1.0}), 1.0),
        ("宽基与现金", {"target_vol": .15}, AllocationBaseline({"510300": 1.0}, target_vol=.15), 1.0),
        ("宽基、现金与黄金", {"weights": {"510300": .40, "518880": .20}},
         AllocationBaseline({"510300": .40, "518880": .20}), 1.0),
        ("宽基、现金与黄金（季度）", {"weights": {"510300": .40, "518880": .20}, "quarterly": True},
         AllocationBaseline({"510300": .40, "518880": .20}, quarterly=True), 1.0),
        ("ETF 动态轮动", DEFAULT_PARAMS, EtfRotationDynamicPolicy(DEFAULT_PARAMS), 1.0),
        ("动态轮动·去黄金", no_gold, EtfRotationDynamicPolicy(no_gold), 1.0),
        ("动态轮动·去宽度择时", no_timing, EtfRotationDynamicPolicy(no_timing), 1.0),
        ("动态轮动·两倍滑点", DEFAULT_PARAMS, EtfRotationDynamicPolicy(DEFAULT_PARAMS), 2.0),
    ]
    group_members = {}
    for code, intervals in load_etf_rules(settings.etf_plan.exchange_rules_path).items():
        for start, end, _, _, group, *_ in intervals:
            if start <= args.end and (end is None or args.start < end):
                group_members.setdefault(group, set()).add(code)
    fixed_representative = any(len(members) > 1 for members in group_members.values())
    if fixed_representative:
        fixed_params = {**DEFAULT_PARAMS, "representative_selector": "lowest_eligible_code"}
        arms.append(("动态轮动·固定同指数代表", fixed_params, FixedRepresentativePolicy(fixed_params), 1.0))
    # Record the comparison design before any result is observed.
    access = validate_request(args.start, args.end, cash=args.cash, policy=DEFAULT_POLICY,
                              params={}, participation=.05, caller="ETF 固定历史对照",
                              allow_holdout=bool(args.purpose), purpose=args.purpose or "")
    trials.record_trial(script="ETF 固定历史对照", kind="preregistered_comparison",
                        family="bt:etf_rotation_dynamic", account="bt", strategy=DEFAULT_POLICY,
                        params={"cash": args.cash, "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                                "arms": [(label, params, slip) for label, params, _, slip in arms],
                                "fees": {"rate": costs.etf_commission_rate, "minimum": costs.etf_min_commission,
                                         "source": args.fee_source or "应用配置"},
                                "bootstrap": {"block_sessions": 20, "iterations": 3000, "seed": 288}},
                        window=[args.start.isoformat(), args.end.isoformat()],
                        metrics={}, n_obs=0, note="共同成交规则、费率及费用情景固定")
    monthly = {}
    for label, params, policy, slip in arms:
        result = run_backtest(
            settings, start=args.start, end=args.end, cash=args.cash, policy=policy.name, params=params,
            policy_obj=policy, costs=costs,
            conditional=True, slippage_multiplier=slip, name=f"ETF 固定对照 · {label}", engine=engine,
            codes=list(policy.weights) if isinstance(policy, AllocationBaseline) else None,
        )
        metric = result.summary
        register_result(result, policy.name, params, access, caller="ETF 固定历史对照")
        if args.monthly_output:
            monthly[label] = {"run_id": result.run_id, "audit": metric["data_audit"],
                              "months": monthly_records(engine, result.run_id, args.cash)}
        print(json.dumps({"arm": label, "run_id": result.run_id, "days": result.days,
                          "cagr": metric["cagr"], "max_drawdown": metric["max_drawdown"],
                          "volatility": metric["volatility"], "fills": metric["n_trades"],
                          "rejections": metric["n_rejected"],
                          "unverified_actions": len(metric["data_audit"]["missing_actions"]),
                          **reference_comparison(engine, result.run_id)},
                         ensure_ascii=False), flush=True)
    if not fixed_representative:
        print(json.dumps({"arm": "动态轮动·固定同指数代表", "status": "awaiting_verified_groups"},
                         ensure_ascii=False), flush=True)
    if args.monthly_output:
        fixed = monthly["宽基、现金与黄金（季度）"]
        for arm in monthly.values():
            paired = read_df(text("""
                SELECT a.equity AS model,b.equity AS fixed FROM bt_equity a JOIN bt_equity b USING (trade_date)
                WHERE a.run_id=:arm AND b.run_id=:base ORDER BY trade_date
            """), {"arm": arm["run_id"], "base": fixed["run_id"]}, engine=engine)
            arm["relative_vs_quarterly_95pct"] = _relative_interval(
                pd.to_numeric(paired["model"]).to_numpy(dtype=float), pd.to_numeric(paired["fixed"]).to_numpy(dtype=float)
            )
            for month, metrics in arm["months"].items():
                if month in fixed["months"]:
                    metrics["excess_vs_quarterly_allocation"] = metrics["return"] - fixed["months"][month]["return"]
        args.monthly_output.parent.mkdir(parents=True, exist_ok=True)
        args.monthly_output.write_text(json.dumps({"fee_source": args.fee_source or "应用配置", "arms": monthly},
                                                  ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
