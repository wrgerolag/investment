"""多重检验准入所需的统计函数。

只做纯计算，不读文件、不碰数据库，便于单测与复用。

口径约定
--------
* ``sharpe`` 一律为**年化**夏普；
* ``n_years`` 为同一口径下的样本年数（年化夏普 × 年数 与 日频夏普 × 日数 等价）；
* 偏度/峰度使用日收益的三阶/四阶矩（正态峰度=3）。
"""

from __future__ import annotations

import math
from statistics import NormalDist

#: Euler-Mascheroni 常数，Deflated Sharpe 的期望最大值公式会用到。
EULER_GAMMA = 0.5772156649015329


def sharpe_standard_error(sharpe: float, n_years: float) -> float:
    """年化夏普的标准误（Lo 2002 近似）。

    ``SE(SR) ≈ sqrt((1 + SR^2 / 2) / T)``。T=3 年、SR=0.35 时约 0.59。
    """
    if n_years <= 0:
        return float("inf")
    return math.sqrt((1.0 + 0.5 * sharpe * sharpe) / n_years)


def min_detectable_sharpe(n_years: float, alpha: float = 0.05) -> float:
    """给定样本年数，双侧 ``alpha`` 下可检测的最小夏普（近似）。

    用 ``SE ≈ 1/sqrt(T)`` 的一阶近似，结果偏保守；样本越短，门槛越高。
    """
    if n_years <= 0:
        return float("inf")
    z = NormalDist().inv_cdf(1.0 - alpha / 2.0)
    return z / math.sqrt(n_years)


def expected_max_sharpe(sharpe_sd: float, n_trials: int) -> float:
    """零真实技能下，N 个独立试验的最大夏普期望值（SR0）。

    Bailey & López de Prado (2014) 的期望最大值近似：

    ``SR0 = sd(SR) * [(1-γ)·Φ⁻¹(1-1/N) + γ·Φ⁻¹(1-1/(N·e))]``
    """
    if n_trials < 2:
        return 0.0
    if sharpe_sd <= 0:
        return 0.0
    z = NormalDist().inv_cdf
    return sharpe_sd * (
        (1.0 - EULER_GAMMA) * z(1.0 - 1.0 / n_trials)
        + EULER_GAMMA * z(1.0 - 1.0 / (n_trials * math.e))
    )


def deflated_sharpe_probability(
    sharpe: float,
    sharpe_sd: float,
    n_trials: int,
    n_years: float,
    *,
    skew: float = 0.0,
    kurtosis: float = 3.0,
) -> float:
    """Deflated Sharpe 概率：候选夏普超过"多重试验噪声基准"的概率。

    返回 ``P(SR > SR0)``；``>= 0.95`` 才视为通过。公式：

    ``Z = (SR - SR0) * sqrt(T-1) / sqrt(1 - γ3·SR + ((γ4-1)/4)·SR^2)``

    其中 T 用年数、SR 用年化值，两者同频。
    """
    if n_years <= 1 or sharpe_sd <= 0 or n_trials < 2:
        return 0.0
    sr0 = expected_max_sharpe(sharpe_sd, n_trials)
    variance_term = 1.0 - skew * sharpe + ((kurtosis - 1.0) / 4.0) * sharpe * sharpe
    if variance_term <= 0:
        return 0.0
    z = (sharpe - sr0) * math.sqrt(n_years - 1.0) / math.sqrt(variance_term)
    return NormalDist().cdf(z)
