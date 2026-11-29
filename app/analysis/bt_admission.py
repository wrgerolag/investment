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


def _family_sharpes(
    family: str | None,
    *,
    policy: str = "",
    window: tuple[str, str] | None = None,
    scope: str = "auto",
) -> dict[str, Any]:
    """按口径取样跨试验夏普。

    三种口径（DSR 的噪声基准取决于"我到底做了多少次独立尝试"）：

    * ``window``：同族且同起止窗口的试验——最接近真实预登记的自由度；
    * ``family``：同族全部窗口（策略名 + 参数网格）；
    * ``cumulative``：全部已登记试验（历史累计口径，最保守也最容易被短样本拖住）。

    ``auto`` 先取同窗同族，样本不足 3 条时退到同族，再不足退到累计口径。
    """
    rows = trials.load_trials()
    base = family or (f"bt:{policy}" if policy else "bt:unknown")

    def _matches_family(row_family: str) -> bool:
        if not base:
            return True
        return row_family == base or row_family.startswith(base + ":")

    def _matches_window(row: dict[str, Any]) -> bool:
        if window is None:
            return True
        row_window = row.get("window") or []
        if len(row_window) != 2:
            return False
        return str(row_window[0]) == window[0] and str(row_window[1]) == window[1]

    def _collect(rows_in: list[dict[str, Any]]) -> tuple[list[float], int]:
        sharpes: list[float] = []
        for row in rows_in:
            value = _num((row.get("metrics") or {}).get("sharpe"))
            if value is not None:
                sharpes.append(value)
        return sharpes, len(rows_in)

    if scope == "cumulative":
        sharpes, matched = _collect(rows)
        return {"sharpes": sharpes, "matched": matched, "scope": "cumulative",
                "note": "全部已登记试验（历史累计口径）"}

    family_rows = [r for r in rows if _matches_family(str(r.get("family") or ""))]
    if scope in ("auto", "window"):
        window_rows = [r for r in family_rows if _matches_window(r)]
        sharpes, matched = _collect(window_rows)
        if scope == "window" or matched >= 3:
            return {"sharpes": sharpes, "matched": matched, "scope": "window",
                    "note": "同族同窗口试验（预登记自由度）"}

    sharpes, matched = _collect(family_rows)
    if scope == "family" or matched >= 3:
        return {"sharpes": sharpes, "matched": matched, "scope": "family",
                "note": "同族全部窗口试验"}

    all_sharpes, all_matched = _collect(rows)
    return {"sharpes": all_sharpes, "matched": all_matched, "scope": "cumulative",
            "note": "同族试验不足，退回全部已登记试验"}


def evaluate_run(
    run_id: str,
    settings=None,
    *,
    family: str | None = None,
    n_trials: int | None = None,
    family_scope: str = "auto",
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
    start_s = str(metrics.get("start"))
    end_s = str(metrics.get("end"))
    sharpe = _num(metrics.get("sharpe"))
    sampling = _family_sharpes(
        family_name,
        policy=policy,
        window=(start_s, end_s),
        scope=family_scope,
    )
    family_sharpes = list(sampling["sharpes"])
    if sharpe is not None:
        family_sharpes.append(sharpe)
    sharpe_sd, n_dispersion = _dispersion(family_sharpes)
    if n_trials is not None:
        size = int(n_trials)
        n_trials_source = "override"
    elif sampling["scope"] == "cumulative":
        size = int(cumulative.get("n_total") or 0)
        n_trials_source = "cumulative"
    else:
        size = max(2, int(sampling["matched"]) + (1 if sharpe is not None else 0))
        n_trials_source = str(sampling["scope"])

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
        "family_rows": int(sampling["matched"]),
        "family_scope": str(sampling["scope"]),
        "family_note": str(sampling["note"]),
        "n_trials": size,
        "n_trials_source": n_trials_source,
        "sharpe_sd": round(sharpe_sd, 6),
        "n_dispersion": n_dispersion,
        "daily_mean": stats["mean"],
        "daily_t_stat": stats["t_stat"],
        "verdict": state.get("verdict"),
        "verdict_label": state.get("verdict_label"),
        "reasons": state.get("reasons"),
        "dsr": state.get("dsr"),
        "psr": state.get("psr"),
        "dsr_applicable": state.get("dsr_applicable"),
        "max_dsr": state.get("max_dsr"),
        "sr0": state.get("sr0"),
        "thresholds": state.get("thresholds"),
        "power": state.get("power"),
        "cumulative": {
            "n_enumerated": cumulative.get("n_enumerated"),
            "n_estimated_only": cumulative.get("n_estimated_only"),
            "n_total": cumulative.get("n_total"),
        },
    }

    audit = (meta.get("summary") or {}).get("data_audit") or {}
    evidence = []
    if audit.get("price_basis") != "raw" or audit.get("execution_mode") != "conditional_conservative":
        evidence.append("缺少当前不复权单日限价成交口径的回放")
    if not audit.get("verified_action_file") or audit.get("missing_actions") or audit.get("missing_marks"):
        evidence.append("公司行动或持仓行情尚待核实")
    evidence.append("仍需用冻结版本进行独立前向验证")
    result["execution_evidence"] = evidence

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
