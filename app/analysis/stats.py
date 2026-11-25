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

#: 低于该年数的样本不算 DSR：年化夏普的标准误太大，DSR 会退化成"考试难度"
#: 而不是策略证据（1.7 年窗口的 DSR 理论上限只有 0.88，任何策略都过不了 0.95）。
MIN_DSR_YEARS = 5.0


def probabilistic_sharpe(
    sharpe: float,
    n_years: float,
    *,
    skew: float = 0.0,
    kurtosis: float = 3.0,
) -> float:
    """PSR：不校正多重试验时，真实夏普 > 0 的概率。

    与 DSR 同一分布假设（Bailey & Lopez de Prado），只是把 SR0 取 0。
    短样本上也照样计算，但只作为"这个窗口能不能看出正收益"的参考，
    不能替代 DSR。
    """
    if n_years <= 1:
        return 0.0
    variance_term = 1.0 - skew * sharpe + ((kurtosis - 1.0) / 4.0) * sharpe * sharpe
    if variance_term <= 0:
        return 0.0
    z = sharpe * math.sqrt(n_years - 1.0) / math.sqrt(variance_term)
    return NormalDist().cdf(z)


def max_attainable_dsr(n_years: float, *, kurtosis: float = 3.0) -> float:
    """给定样本年数，DSR 的理论上限（SR 趋于无穷时的极限）。

    正态收益下极限是 Phi(sqrt(2*(T-1))): T=1.7 年约 0.88，T=5 年约 0.99。
    用来先判断"这个窗口是否具备通过 0.95 的可能"，避免把一个不可能的门槛
    当成策略判决。
    """
    if n_years <= 1:
        return 0.0
    z = math.sqrt((n_years - 1.0) / ((kurtosis - 1.0) / 4.0))
    return NormalDist().cdf(z)

