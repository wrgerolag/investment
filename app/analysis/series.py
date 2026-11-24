"""价格/净值序列的风险收益指标（纯函数，无数据库访问）。

为什么单独成模块
----------------
这些函数原先住在 `app/analysis/fund.py`（场外基金模块），但它们算的是**任意
价格序列**的指标——ETF 的 qfq 收盘价序列也走同一套。2026-11-23 的 ETF-only
迁移把场外基金撤出主链路，这些指标必须留下，因此上移到本模块：

* `price_metrics(series)`：年化、夏普、回撤、波动（原 `fund_metrics`，行为不变）
* `window_return(series, months)`：近 N 个月收益（不足返回 None）

场外基金模块现在只剩兼容 shim，其中 `fund_metrics = price_metrics` 的别名
仍保留给历史调用方；新代码请直接用本模块的名字。
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from app.analysis.prices import RISK_FREE_RATE, TRADING_DAYS_PER_YEAR

#: 年化收益/夏普的**最少样本天数**。
#:
#: 为什么必须有这个门槛（这是一个真实的数据错误）：
#:   把真实净值序列截成 5 条去算年化，`(末/首)^(244/5)-1` 会输出
#:   **+74,754,175%** 这种数字；截成 70 条也会输出 +531%。
#:   刚成立不久的新基金正好就是这种情况（库里大量 2024 年后成立的基金），
#:   看板与 CLI 会直接把这种数字展示给用户。
#:   样本不足时应当明确说"数据不足"，而不是给一个看起来精确的荒谬值。
#: 与 `app/sim/metrics.py::MIN_DAYS_FOR_ANNUALIZED` 保持一致（同为 60）。
MIN_DAYS_FOR_ANNUALIZED: int = 60

#: 算指标的最少点数（少于 5 个点直接返回空指标）
MIN_POINTS_FOR_METRICS: int = 5


def price_metrics(series: pd.Series) -> dict[str, Any]:
    """由价格/净值序列算风险收益指标（纯函数，可单测）。

    Note:
        样本不足 `MIN_DAYS_FOR_ANNUALIZED` 时，`annual_return` 与 `sharpe`
        返回 **None**（而不是 0，也不是照常年化）——调用方必须处理 None。
        `total_return`、`max_drawdown`、`volatility` 仍然给出（它们不需要年化）。
    """
    if series is None or len(series) < MIN_POINTS_FOR_METRICS:
        return {
            "days": 0,
            "total_return": 0.0,
            "annual_return": None,
            "max_drawdown": 0.0,
            "volatility": 0.0,
            "sharpe": None,
            "start_date": None,
            "end_date": None,
        }

    series = series.astype(float)
    values = series.values
    n = len(values)
    total_return = float(values[-1] / values[0] - 1.0)
    years = n / TRADING_DAYS_PER_YEAR

    enough = n >= MIN_DAYS_FOR_ANNUALIZED
    # 样本不足就不年化——宁可给 None（界面显示"数据不足"），
    # 也不要给一个会把用户吓到或骗到的荒谬年化值。
    annual_return = (
        float((values[-1] / values[0]) ** (1 / years) - 1)
        if enough and years > 0 and values[0] > 0
        else None
    )

    returns = series.pct_change().dropna()
    volatility = (
        float(returns.std(ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR))
        if len(returns) > 1
        else 0.0
    )
    # 夏普用**算术日收益均值**年化后减无风险利率，再除以年化波动。
    # 早先用几何 CAGR 当分子，会与算术标准差口径不匹配，
    # 系统性低估夏普、甚至**反号**（实测 000001/000300/110022/011609 四只反号），
    # 而筛选器里有 `<0 扣 8 分` 的硬阈值，反号会直接把候选排序弄反。
    if enough and volatility > 0:
        excess_daily = float(returns.mean()) - RISK_FREE_RATE / TRADING_DAYS_PER_YEAR
        sharpe = float(excess_daily * TRADING_DAYS_PER_YEAR / volatility)
    else:
        sharpe = None

    running_max = series.cummax()
    drawdown = series / running_max - 1.0
    # 统一符号：负数（0 ~ -1），与 sim/metrics、screener 阈值一致。
    max_drawdown = float(drawdown.min())

    return {
        "days": int(n),
        "total_return": round(total_return, 6),
        "annual_return": round(annual_return, 6) if annual_return is not None else None,
        "max_drawdown": round(max_drawdown, 6),
        "volatility": round(volatility, 6),
        "sharpe": round(sharpe, 4) if sharpe is not None else None,
        "start_date": series.index[0].date(),
        "end_date": series.index[-1].date(),
    }


def window_return(series: pd.Series, months: int) -> float | None:
    """近 N 个月的收益率；成立时间不足时返回 None。

    L-17：早先允许"成立日比目标日晚 15 天"也算满窗口，短历史基金的
    窗口口径会漂移（例如 11.5 个月的收益被当成 12 个月）。现在严格
    要求序列起点不晚于目标日；差一天就是不足，返回 None。
    """
    if series is None or len(series) < 2:
        return None
    end_date = series.index[-1]
    target = end_date - pd.DateOffset(months=months)
    if series.index[0] > target:
        return None  # 成立时间不足
    past = series[series.index <= target]
    if past.empty:
        return None
    start_value = float(past.iloc[-1])
    if start_value <= 0:
        return None
    return float(series.iloc[-1] / start_value - 1.0)


#: 兼容旧名字（`app.analysis.fund` shim 与部分历史调用方仍写 `fund_metrics`）
fund_metrics = price_metrics
