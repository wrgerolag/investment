"""尾部风险画像：历史 VaR/CVaR、自举蒙特卡洛、历史情景压力测试。

设计口径
--------
* **历史模拟优先**：VaR/CVaR 直接取自经验分布的分位数与尾均值，不假设正态。
  A 股日收益常见超额峰度与左偏，参数法正态 VaR 会系统性低估尾部。
* **蒙特卡洛用 i.i.d. 自举（bootstrap）**：从经验日收益中有放回抽样，
  保留偏度/峰度，避免「正态假设把极端行情抹平」。代价是不建模波动聚集
  （GARCH 效应），因此只作为分布基线，不作为唯一结论。
* **情景压力测试**：固定历史窗口（2018/2020/2022/2024/2015），逐情景给出
  复制组合收益。数据起点晚于窗口时**如实标不可用**，绝不用短窗口冒充全窗口。
* **压力期相关性**：正常期 vs 组合最差 10% 交易日的平均两两相关。
  危机时相关性跃升是分散化失效的核心来源，必须单独披露。

本模块只读收益率矩阵，不写库、不下单、不改变仓位。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注，避免与 portfolio 循环导入
    from app.analysis.portfolio import PortfolioReturnMatrix

#: 当前风险窗口（最近一个交易年）。
CURRENT_WINDOW_DAYS = 252
#: 蒙特卡洛路径数与持有期（约一个交易年）。
MC_PATHS = 10_000
MC_HORIZON_DAYS = 244
#: 固定种子：同一份数据每次得到同一分布，报告可复现。
MC_SEED = 20261120
#: 压力情景窗口（历史事件）。
SCENARIOS: tuple[tuple[str, str, str], ...] = (
    ("2015 股灾", "2015-06-12", "2015-08-26"),
    ("2018 贸易摩擦", "2018-01-02", "2018-12-28"),
    ("2020 疫情冲击", "2020-01-20", "2020-03-23"),
    ("2022 熊市", "2022-01-04", "2022-12-30"),
    ("2024 年初流动性冲击", "2024-01-02", "2024-02-05"),
)
#: 情景窗口实际起点晚于名义起点超过该天数 → 视为「数据不覆盖」，不可用。
SCENARIO_START_TOLERANCE_DAYS = 45


def historical_var_cvar(
    returns: pd.Series, level: float = 0.95
) -> tuple[float | None, float | None]:
    """历史模拟 VaR / CVaR（日频，负值表示亏损）。

    Args:
        returns: 组合日收益序列。
        level: 置信度（0.95 / 0.99）。

    Returns:
        ``(var, cvar)``；样本少于 20 天返回 ``(None, None)``，不猜。
    """
    clean = pd.to_numeric(returns, errors="coerce").dropna()
    if len(clean) < 20:
        return None, None
    var = float(clean.quantile(1.0 - level))
    tail = clean[clean <= var]
    cvar = float(tail.mean()) if len(tail) else var
    return var, cvar


def distribution_stats(returns: pd.Series) -> dict[str, float | None]:
    """偏度与**超额**峰度（正态为 0）。样本不足返回 None。"""
    clean = pd.to_numeric(returns, errors="coerce").dropna()
    if len(clean) < 20:
        return {"skew": None, "excess_kurtosis": None}
    return {
        "skew": float(clean.skew()),
        "excess_kurtosis": float(clean.kurt()),
    }


def bootstrap_terminal_distribution(
    returns: pd.Series,
    *,
    paths: int = MC_PATHS,
    horizon: int = MC_HORIZON_DAYS,
    seed: int = MC_SEED,
) -> dict[str, Any] | None:
    """i.i.d. 自举模拟持有 ``horizon`` 个交易日的终端收益分布。

    从经验日收益中有放回抽样，保留偏度/峰度；不建模波动聚集。
    """
    clean = pd.to_numeric(returns, errors="coerce").dropna().to_numpy(dtype=float)
    if len(clean) < 60:
        return None
    rng = np.random.default_rng(seed)
    draws = rng.choice(clean, size=(int(paths), int(horizon)), replace=True)
    terminal = np.prod(1.0 + draws, axis=1) - 1.0
    percentiles = {
        f"p{q}": float(np.percentile(terminal, q))
        for q in (1, 5, 25, 50, 75, 95, 99)
    }
    return {
        "method": "bootstrap_iid",
        "paths": int(paths),
        "horizon_days": int(horizon),
        "seed": int(seed),
        "percentiles": percentiles,
        "prob_loss_gt_15pct": float((terminal <= -0.15).mean()),
        "prob_loss_gt_30pct": float((terminal <= -0.30).mean()),
    }


def _average_pairwise_correlation(frame: pd.DataFrame) -> float | None:
    """平均两两相关系数（忽略 NaN 与自身）。"""
    if frame.shape[1] < 2:
        return None
    corr = frame.corr().to_numpy(dtype=float)
    n = corr.shape[0]
    if n < 2:
        return None
    mask = ~np.eye(n, dtype=bool)
    values = corr[mask]
    values = values[np.isfinite(values)]
    if values.size == 0:
        return None
    return float(values.mean())


def stress_correlation(
    returns: pd.DataFrame,
    weights: dict[str, float],
    *,
    tail_quantile: float = 0.10,
    window_days: int = 504,
) -> dict[str, Any] | None:
    """正常期 vs 压力期的平均两两相关（分散化是否失效）。

    压力期定义为复制组合日收益最差 ``tail_quantile`` 的交易日。
    只取最近 ``window_days``（默认 2 年）——8 年前的相关性结构对今天
    的组合参考价值有限，混在一起会把「当前分散化程度」稀释掉。
    样本不足（<20 个压力日或 <2 只标的）返回 None。
    """
    if returns.shape[1] < 2 or not weights:
        return None
    recent = returns.tail(int(window_days))
    weight_series = pd.Series(weights).reindex(recent.columns).fillna(0.0)
    portfolio = recent.mul(weight_series, axis=1).sum(axis=1, min_count=1).dropna()
    if len(portfolio) < 60:
        return None
    threshold = float(portfolio.quantile(tail_quantile))
    stress_days = portfolio[portfolio <= threshold].index
    if len(stress_days) < 20:
        return None
    normal = _average_pairwise_correlation(recent)
    stress = _average_pairwise_correlation(recent.loc[stress_days])
    if normal is None or stress is None:
        return None
    return {
        "normal_avg": normal,
        "stress_avg": stress,
        "delta": stress - normal,
        "stress_days": int(len(stress_days)),
        "window_days": int(len(portfolio)),
        "tail_quantile": float(tail_quantile),
    }


def scenario_returns(
    returns: pd.DataFrame, weights: dict[str, float]
) -> list[dict[str, Any]]:
    """逐历史情景计算复制组合收益；窗口不被数据覆盖时如实标不可用。"""
    results: list[dict[str, Any]] = []
    for name, start, end in SCENARIOS:
        window = returns.loc[start:end]
        actual_start = None if window.empty else window.index[0].date().isoformat()
        actual_end = None if window.empty else window.index[-1].date().isoformat()
        nominal_start = pd.Timestamp(start)

        if window.empty:
            results.append(
                {
                    "name": name,
                    "window": f"{start}~{end}",
                    "available": False,
                    "reason": "行情数据不覆盖该窗口",
                    "return": None,
                }
            )
            continue
        lag_days = (window.index[0] - nominal_start).days
        if lag_days > SCENARIO_START_TOLERANCE_DAYS:
            results.append(
                {
                    "name": name,
                    "window": f"{start}~{end}",
                    "actual_window": f"{actual_start}~{actual_end}",
                    "available": False,
                    "reason": f"数据实际起点晚于窗口起点 {lag_days} 天，不用短窗口冒充",
                    "return": None,
                }
            )
            continue

        asset_returns: dict[str, float] = {}
        for code in window.columns:
            column = window[code].dropna()
            if len(column) < 5:
                continue
            asset_returns[code] = float((1.0 + column).prod() - 1.0)
        covered_weight = sum(weights.get(code, 0.0) for code in asset_returns)
        if covered_weight < 0.8:
            results.append(
                {
                    "name": name,
                    "window": f"{start}~{end}",
                    "actual_window": f"{actual_start}~{actual_end}",
                    "available": False,
                    "reason": f"窗口内有效标的覆盖仅 {covered_weight:.0%}（<80%）",
                    "return": None,
                }
            )
            continue
        portfolio_return = (
            sum(weights.get(code, 0.0) * value for code, value in asset_returns.items())
            / covered_weight
        )
        results.append(
            {
                "name": name,
                "window": f"{start}~{end}",
                "actual_window": f"{actual_start}~{actual_end}",
                "available": True,
                "return": float(portfolio_return),
                "covered_weight": float(covered_weight),
            }
        )
    return results


def build_tail_risk(matrix: PortfolioReturnMatrix | None) -> dict[str, Any] | None:
    """从收益率矩阵构建完整尾部风险画像（只读）。"""
    if matrix is None or matrix.returns.empty or not matrix.weights:
        return None

    current = matrix.returns.tail(CURRENT_WINDOW_DAYS)
    portfolio_returns = matrix.portfolio_returns().tail(CURRENT_WINDOW_DAYS).dropna()

    var_95, cvar_95 = historical_var_cvar(portfolio_returns, 0.95)
    var_99, cvar_99 = historical_var_cvar(portfolio_returns, 0.99)
    stats = distribution_stats(portfolio_returns)
    mc = bootstrap_terminal_distribution(portfolio_returns)

    last_date = None
    if not current.empty:
        last_date = current.index[-1].date().isoformat()

    notes = [
        "VaR/CVaR 为历史模拟口径（不做正态假设）；负值表示亏损。",
        "蒙特卡洛为 i.i.d. 自举，保留经验分布的偏度/峰度，但不建模波动聚集。",
        "情景压力只覆盖有数据的区间；2015 年行情起点晚于本项目数据起点，"
        "按「不可用」处理，不用短窗口冒充。",
    ]
    if mc is None:
        notes.append("有效收益不足 60 天，蒙特卡洛不估计。")

    payload: dict[str, Any] = {
        "as_of": last_date,
        "window_days": int(len(current)),
        "observations": int(len(portfolio_returns)),
        "coverage": float(matrix.coverage),
        "var_95_daily": var_95,
        "cvar_95_daily": cvar_95,
        "var_99_daily": var_99,
        "cvar_99_daily": cvar_99,
        "distribution": stats,
        "monte_carlo": mc,
        "stress": scenario_returns(matrix.returns, matrix.weights),
        "stress_correlation": stress_correlation(matrix.returns, matrix.weights),
        "notes": notes,
    }
    return payload
