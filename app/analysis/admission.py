"""准入判定：三态结论、边界/平台解识别、selected_params 与生产配置一致性检查。

三条硬规则
----------
1. **三态**：``pass`` / ``insufficient`` / ``reject``。
   只有"显著为负"才是否决；样本不足一律落到 ``insufficient``，
   不允许把"测不出来"当成"策略无效"。
2. **族规模**用累计试验数（见 ``app.analysis.trials``），不是单轮 27。
3. **无内部最优**必须显式标注：中选值落在网格端点（边界解），
   或多档结果完全相同（平台解）。

本模块只读配置，**绝不写 config.yaml**。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

from app.analysis.stats import (
    MIN_DSR_YEARS,
    deflated_sharpe_probability,
    expected_max_sharpe,
    max_attainable_dsr,
    min_detectable_sharpe,
    probabilistic_sharpe,
    sharpe_standard_error,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = ROOT / "config.yaml"

ACCEPT_DSR = 0.95
REJECT_T = -1.645  # 单侧 5%
ALPHA = 0.05

VERDICT_LABELS = {
    "pass": "通过：超过多重检验噪声基准",
    "insufficient": "证据不足：不晋级，可进入前向跟踪",
    "reject": "否决：显著为负",
}


def three_state(
    *,
    sharpe: float | None,
    sharpe_sd: float,
    n_trials: int,
    n_years: float,
    t_stat: float | None = None,
    mean_return: float | None = None,
    skew: float = 0.0,
    kurtosis: float = 3.0,
    min_years_for_dsr: float = MIN_DSR_YEARS,
) -> dict[str, Any]:
    """给出三态判定与理由；阈值写在返回值里，便于审计。

    DSR 只在样本 >= min_years_for_dsr 年时计算：短窗口的年化夏普标准误太大，
    DSR 会变成"考试太难"而不是"策略不行"（1.7 年窗口的理论上限只有 0.883）。
    短样本返回 dsr=None 与 psr，避免把不可能通过的门槛当成否决。
    """
    sr0 = expected_max_sharpe(sharpe_sd, n_trials)
    dsr: float | None = None
    reasons: list[str] = []
    psr = (
        None
        if sharpe is None
        else probabilistic_sharpe(sharpe, n_years, skew=skew, kurtosis=kurtosis)
    )
    ceiling = max_attainable_dsr(n_years)
    dsr_applicable = n_years >= min_years_for_dsr

    def _payload(verdict: str) -> dict[str, Any]:
        return {
            "verdict": verdict,
            "verdict_label": VERDICT_LABELS[verdict],
            "reasons": reasons,
            "thresholds": _thresholds(),
            "sr0": round(sr0, 4),
            "dsr": None if dsr is None else round(dsr, 4),
            "psr": None if psr is None else round(psr, 4),
            "dsr_applicable": dsr_applicable,
            "max_dsr": round(ceiling, 4),
            "power": _power(sharpe, n_years),
        }

    if t_stat is not None and mean_return is not None and mean_return < 0 and t_stat <= REJECT_T:
        reasons.append(f"收益显著为负：t={t_stat:.3f} <= {REJECT_T}")
        return _payload("reject")

    if sharpe is None:
        reasons.append("缺少夏普，无法判定")
        return _payload("insufficient")
    if not dsr_applicable:
        reasons.append(
            f"样本 {n_years:.1f} 年 < {min_years_for_dsr:.0f} 年，DSR 不适用；"
            f"该窗口 DSR 理论上限 {ceiling:.3f}"
            + ("" if psr is None else f"，PSR={psr:.3f}")
        )
        return _payload("insufficient")
    if sharpe_sd <= 0 or n_trials < 2:
        reasons.append("试验间无方差或族规模不足，无法构造噪声基准")
        return _payload("insufficient")

    dsr = deflated_sharpe_probability(
        sharpe, sharpe_sd, n_trials, n_years, skew=skew, kurtosis=kurtosis
    )
    if sharpe > sr0 and dsr >= ACCEPT_DSR:
        verdict = "pass"
        reasons.append(f"夏普 {sharpe:.3f} > 噪声基准 {sr0:.3f}，DSR={dsr:.3f} >= {ACCEPT_DSR}")
    else:
        verdict = "insufficient"
        if sharpe <= sr0:
            reasons.append(f"夏普 {sharpe:.3f} 未超过噪声基准 {sr0:.3f}")
        else:
            reasons.append(f"DSR={dsr:.3f} < {ACCEPT_DSR}（超过基准但不够确定）")

    power = _power(sharpe, n_years)
    if power["underpowered"]:
        reasons.append(
            f"样本只有 {n_years:.1f} 年，可检测夏普下限约 {power['min_detectable_sharpe']:.2f}；"
            "当前结果不足以区分能力与噪声"
        )
    return _payload(verdict)


def _thresholds() -> dict[str, Any]:
    return {
        "accept_dsr": ACCEPT_DSR,
        "reject_t_one_sided": REJECT_T,
        "alpha": ALPHA,
        "multiple_testing": "deflated_sharpe",
    }


def _power(sharpe: float | None, n_years: float) -> dict[str, Any]:
    floor = min_detectable_sharpe(n_years, ALPHA)
    se = None if sharpe is None else round(sharpe_standard_error(sharpe, n_years), 4)
    return {
        "n_years": round(n_years, 2),
        "min_detectable_sharpe": round(floor, 3),
        "sharpe_standard_error": se,
        "underpowered": sharpe is None or floor > abs(sharpe),
    }


# ---------------------------------------------------------------------------
# 边界解 / 平台解
# ---------------------------------------------------------------------------


def boundary_platform(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """识别「无内部最优」：网格端点取胜（边界解）或多档结果完全相同（平台解）。"""
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in records:
        grouped.setdefault((str(item["account"]), str(item["param"])), []).append(item)

    out: list[dict[str, Any]] = []
    for (account, param), group in grouped.items():
        if not group:
            continue
        ordered = sorted(group, key=lambda r: (float(r["value"]), str(r["value"])))
        values = [r["value"] for r in ordered]
        returns = [float(r["total_return"]) for r in ordered]
        winner = max(ordered, key=lambda r: float(r["total_return"]))
        spread = max(returns) - min(returns)
        platform = spread <= 1e-12
        at_edge = not platform and winner["value"] in (values[0], values[-1])
        if platform:
            label = "无内部最优（平台解：多档结果完全相同）"
        elif at_edge:
            label = "无内部最优（边界解：最优点落在网格端点）"
        else:
            label = "存在内部极值"
        out.append(
            {
                "account": account,
                "param": param,
                "grid": values,
                "winner": winner["value"],
                "winner_total_return": round(float(winner["total_return"]), 4),
                "spread_total_return": round(spread, 4),
                "platform": platform,
                "winner_at_edge": at_edge,
                "internal_optimum": not platform and not at_edge,
                "label": label,
            }
        )
    return sorted(out, key=lambda r: (r["account"], r["param"]))


# ---------------------------------------------------------------------------
# selected_params 与生产配置一致性（只读）
# ---------------------------------------------------------------------------


def selected_vs_config(
    selected_params: dict[str, dict[str, Any]],
    config_path: Path | str = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """比对 ``selected_params.json`` 与 ``config.yaml`` 的账户参数。

    只读配置；返回 ``rows``/``mismatches``/``warning``，调用方负责展示或告警，
    **不要**据此自动改写生产配置。
    """
    try:
        import yaml
    except ModuleNotFoundError as exc:  # pragma: no cover - 依赖缺失时才触发
        raise RuntimeError("需要 PyYAML 才能比对 config.yaml") from exc

    data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    accounts = {
        str(item.get("id")): (item.get("params") or {})
        for item in (data.get("simulation") or {}).get("accounts") or []
        if item.get("id")
    }

    rows: list[dict[str, Any]] = []
    for account, params in (selected_params or {}).items():
        production = accounts.get(account)
        if production is None:
            rows.append(
                {
                    "account": account,
                    "param": "*",
                    "selected": None,
                    "config": None,
                    "in_config": False,
                    "in_effect": False,
                    "note": "账户不在 config.yaml 的 simulation.accounts 中",
                }
            )
            continue
        for param, selected_value in (params or {}).items():
            if param not in production:
                rows.append(
                    {
                        "account": account,
                        "param": param,
                        "selected": selected_value,
                        "config": None,
                        "in_config": False,
                        "in_effect": None,
                        "note": "生产配置未显式设置该参数（可能取策略默认值）",
                    }
                )
                continue
            config_value = production[param]
            rows.append(
                {
                    "account": account,
                    "param": param,
                    "selected": selected_value,
                    "config": config_value,
                    "in_config": True,
                    "in_effect": selected_value == config_value,
                    "note": "",
                }
            )

    mismatches = [r for r in rows if r["in_config"] and not r["in_effect"]]
    warning = ""
    if mismatches:
        detail = "；".join(
            f"{r['account']}.{r['param']}: selected={r['selected']} config={r['config']}"
            for r in mismatches
        )
        warning = f"被验证参数未在生产生效（{len(mismatches)} 处）：{detail}"

    return {
        "config_path": str(config_path),
        "rows": rows,
        "mismatches": mismatches,
        "warning": warning,
        "all_in_effect": not mismatches,
    }


# ---------------------------------------------------------------------------
# 汇总报告
# ---------------------------------------------------------------------------


def build_report(
    *,
    sensitivity_records: list[dict[str, Any]],
    selected_params: dict[str, dict[str, Any]],
    n_trials: int,
    n_years: float,
    window: tuple[date, date] | None = None,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """组装可落盘的准入报告（不写文件，由调用方决定路径）。"""
    sharpes = [
        float(r["sharpe"]) for r in sensitivity_records if r.get("sharpe") is not None
    ]
    winner = max(
        (r for r in sensitivity_records if r.get("sharpe") is not None),
        key=lambda r: float(r["total_return"]),
        default=None,
    )
    if len(sharpes) >= 2:
        import statistics

        sharpe_sd = statistics.stdev(sharpes)
    else:
        sharpe_sd = 0.0

    verdict = three_state(
        sharpe=None if winner is None else float(winner["sharpe"]),
        sharpe_sd=sharpe_sd,
        n_trials=max(int(n_trials), 1),
        n_years=n_years,
    )
    consistency = selected_vs_config(selected_params, config_path)
    return {
        "generated_at": date.today().isoformat(),
        "family_size": {
            "n_trials": int(n_trials),
            "note": "累计试验数（含历史扫描与族估计），不是单轮 27",
        },
        "window": None if window is None else [window[0].isoformat(), window[1].isoformat()],
        "winning_trial": None
        if winner is None
        else {
            "account": winner["account"],
            "param": winner["param"],
            "value": winner["value"],
            "total_return": winner["total_return"],
            "sharpe": winner["sharpe"],
            "max_drawdown": winner.get("max_drawdown"),
        },
        "admission": verdict,
        "no_internal_optimum": boundary_platform(sensitivity_records),
        "selected_vs_config": consistency,
        "extra": extra or {},
    }
