"""把回测结果接进准入门槛（DSR / 三态判定）。

为什么不让回测自己造一套显著性
------------------------------
项目里已经有一份 admission.three_state：它按累计试验族规模构造 SR0（噪声基准），
用 deflated Sharpe 给出 DSR，并在样本不足时明确说「underpowered」。回测报告里
如果另算一套阈值，同一个策略在页面和准入报告里会给出两个结论。这里只做两件事：
把 bt_equity 换成三态判定需要的输入；把判定结果登记为一条 evaluation 记录
（evaluation 不计入族规模，否则评估本身会抬高门槛）。

族规模与离散度的口径
--------------------
* n_trials 默认取 trials.cumulative_family_size()['n_total']——累计口径，包含历史
  补登记的估计族；单轮扫描的 27 组不是真实自由度。
* sharpe_sd 取所有已登记试验（含本次）的夏普标准差；只有 1 条时给 0，三态判定
  会返回 insufficient 而不是硬算一个假 DSR。
"""

from __future__ import annotations

import math
import statistics
from typing import Any

from app.analysis import admission, trials

TRADING_DAYS_PER_YEAR = 252


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _dispersion(sharpes: list[float]) -> tuple[float, int]:
    """跨试验夏普标准差（样本标准差）；不足 2 条时返回 0。"""
    if len(sharpes) < 2:
        return 0.0, len(sharpes)
    return float(statistics.stdev(sharpes)), len(sharpes)


def _daily_stats(equity) -> dict[str, float | None]:
    """日收益均值/t 值/偏度/峰度（三态判定用）。"""
    series = equity["equity"].astype(float)
    returns = series.pct_change().dropna()
    n = len(returns)
    if n < 2:
        return {"mean": None, "t_stat": None, "skew": 0.0, "kurtosis": 3.0, "days": float(n)}
    mean = float(returns.mean())
    std = float(returns.std(ddof=1))
    t_stat = None if std <= 0 else mean / (std / math.sqrt(n))
    skew = float(returns.skew()) if n > 2 else 0.0
    kurt = float(returns.kurtosis()) + 3.0 if n > 3 else 3.0
    return {
        "mean": mean,
        "t_stat": t_stat,
        "skew": 0.0 if math.isnan(skew) else skew,
        "kurtosis": 3.0 if math.isnan(kurt) else kurt,
        "days": float(n),
    }


def _family_sharpes(family: str | None) -> tuple[list[float], int]:
    """取样跨试验夏普。

    bt: 前缀的族之间共享同一批数据与同一套指标口径，参数不同的试验本来就是
    同一族的自由度（对比 8 个策略族时若只取单族，sd 会小到把 DSR 抬高）。
    所以 bt 口径下按前缀取全体；显式传入非 bt 族时仍精确匹配。
    """
    rows = trials.load_trials()
    sharpes: list[float] = []
    matched = 0
    group = family or ""
    prefix_scope = group.startswith("bt:")
    for row in rows:
        row_family = str(row.get("family") or "")
        if family:
            if prefix_scope:
                if not row_family.startswith("bt:"):
                    continue
            elif row_family != family:
                continue
        matched += 1
        value = _num((row.get("metrics") or {}).get("sharpe"))
        if value is not None:
            sharpes.append(value)
    return sharpes, matched


def evaluate_run(
    run_id: str,
    settings=None,
    *,
    family: str | None = None,
    n_trials: int | None = None,
    record: bool = False,
    engine=None,
) -> dict[str, Any]:
    """对一次已完成的回测运行做三态准入判定。

    Args:
        settings: AppSettings；engine 为空时用来建连接。
        run_id: bt_run.run_id。
        family: 试验族名（默认按策略拼出 bt:<policy>）；只影响离散度取样与登记。
        n_trials: 覆盖族规模；默认累计族规模。
        record: 是否把判定结果追加到 data/trials.jsonl（kind=evaluation）。
    """
    from app.bt import report as bt_report
    from app.db import get_engine

    eng = engine or get_engine(settings)
    meta, equity, trades, holdings = bt_report.load_run(eng, run_id)
    if equity is None or equity.empty:
        raise ValueError(f"运行 {run_id} 没有净值曲线，无法判定")
    metrics = bt_report.compute_metrics(meta, equity, trades, holdings)
    policy = str(meta.get("policy") or "")
    family_name = family or (f"bt:{policy}" if policy else "bt:unknown")

    stats = _daily_stats(equity)
    n_years = float(metrics.get("years") or (len(equity) / TRADING_DAYS_PER_YEAR))
    if n_years <= 0:
        n_years = len(equity) / TRADING_DAYS_PER_YEAR

    cumulative = trials.cumulative_family_size()
    size = int(n_trials) if n_trials is not None else int(cumulative.get("n_total") or 0)
    family_sharpes, family_rows = _family_sharpes(family_name)
    sharpe = _num(metrics.get("sharpe"))
    if sharpe is not None:
        family_sharpes = [*family_sharpes, sharpe]
    sharpe_sd, n_dispersion = _dispersion(family_sharpes)

    state = admission.three_state(
        sharpe=sharpe,
        sharpe_sd=sharpe_sd,
        n_trials=max(2, size),
        n_years=n_years,
        t_stat=stats["t_stat"],
        mean_return=stats["mean"],
        skew=float(stats["skew"] or 0.0),
        kurtosis=float(stats["kurtosis"] or 3.0),
    )

    result: dict[str, Any] = {
        "run_id": run_id,
        "name": meta.get("name"),
        "policy": policy,
        "status": meta.get("status"),
        "start": str(metrics.get("start")),
        "end": str(metrics.get("end")),
        "days": int(metrics.get("days") or 0),
        "n_years": round(n_years, 4),
        "total_return": metrics.get("total_return"),
        "cagr": metrics.get("cagr"),
        "volatility": metrics.get("volatility"),
        "sharpe": sharpe,
        "max_drawdown": metrics.get("max_drawdown"),
        "benchmark": metrics.get("benchmark"),
        "family": family_name,
        "family_rows": family_rows,
        "n_trials": size,
        "n_trials_source": "override" if n_trials is not None else "cumulative",
        "sharpe_sd": round(sharpe_sd, 6),
        "n_dispersion": n_dispersion,
        "daily_mean": stats["mean"],
        "daily_t_stat": stats["t_stat"],
        "verdict": state.get("verdict"),
        "verdict_label": state.get("verdict_label"),
        "reasons": state.get("reasons"),
        "dsr": state.get("dsr"),
        "sr0": state.get("sr0"),
        "thresholds": state.get("thresholds"),
        "power": state.get("power"),
        "cumulative": {
            "n_enumerated": cumulative.get("n_enumerated"),
            "n_estimated_only": cumulative.get("n_estimated_only"),
            "n_total": cumulative.get("n_total"),
        },
    }

    if record:
        row, created = trials.record_trial(
            script="afc bt admit",
            kind=trials.KIND_EVALUATION,
            family=family_name,
            account="bt",
            strategy=policy,
            params=meta.get("params") or {},
            window=[str(metrics.get("start")), str(metrics.get("end"))],
            metrics={
                "sharpe": sharpe,
                "cagr": metrics.get("cagr"),
                "total_return": metrics.get("total_return"),
                "max_drawdown": metrics.get("max_drawdown"),
                "dsr": state.get("dsr"),
                "sr0": state.get("sr0"),
            },
            n_obs=int(metrics.get("days") or 0),
            note=f"verdict={state.get('verdict')}; dsr={state.get('dsr')}; n_trials={size}",
        )
        result["trial"] = {"trial_id": row.get("trial_id"), "created": created}

    return result


__all__ = ["evaluate_run"]
