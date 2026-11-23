"""市场状态识别（regime detection）—— "与时俱进"的实现核心。

为什么需要它
------------
用户明确要求「策略要可以随着市场变化适当调整，不要死板执行过时操作」。
静态参数策略的问题不是参数不对，而是**同一个参数在不同市场状态下含义不同**：
MA60 在趋势市是有效的过滤器，在震荡市就是一台"高买低卖"机器。

因此本模块只做一件事：**用当下数据判断现在是什么市场**，
然后让策略据此调整自己的行为（是否开仓、止损松紧、目标波动）。
每次状态切换都会写进 `sim_decision` 台账，可审计、可复盘。

判定维度（全部只用当日及之前数据，无未来函数）
--------------------------------------------
1. **趋势**：指数收盘价 vs MA(n)，以及 MA(n) 自身的斜率
2. **波动**：近 20 日已实现波动率在近 2 年中的分位（高波动往往伴随危机）
3. **回撤**：指数相对近 1 年高点的回撤幅度
4. **广度**（可选）：多个标的站上均线的比例——**仅记录在指标与理由里，
   不参与状态判定**（L-28：文档曾宣称它是判定维度，实际代码只用前三维；
   在没有可靠历史广度数据前，把它写进判定等于引入未经验证的输入）

四个状态
--------
======================  ====================================================
状态                    含义与策略应有的反应
======================  ====================================================
``uptrend`` 上升趋势     可以正常开仓/加仓，止损可放宽松
``range`` 震荡           降低仓位、收紧买入条件、宁可空仓；均值回归更适用
``downtrend`` 下降趋势   停止开新仓，只减不加，止损收紧
``crisis`` 危机（急跌高波动） 强制降仓甚至清仓，任何反弹都不参与
======================  ====================================================

状态之间带**滞后（hysteresis）**：必须连续 N 天确认才切换。
没有滞后的话，状态会在边界反复横跳，导致策略频繁调整参数——那比不调整更糟。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from app.utils.numbers import TRADING_DAYS_PER_YEAR

#: 四个市场状态
REGIMES = ("uptrend", "range", "downtrend", "crisis")

#: 中文名（展示用）
REGIME_LABELS: dict[str, str] = {
    "uptrend": "上升趋势",
    "range": "震荡",
    "downtrend": "下降趋势",
    "crisis": "危机",
}


@dataclass
class RegimeConfig:
    """状态识别参数（默认值刻意取得很"钝"，避免频繁切换）。"""

    #: 趋势判定用的均线周期
    ma_window: int = 120
    #: 均线斜率回看天数
    slope_window: int = 20
    #: 波动率分位窗口
    vol_window: int = 20
    vol_percentile_window: int = 480  # 约 2 年交易日
    #: 高波动判定：波动率分位超过该值算高波动
    high_vol_percentile: float = 0.85
    #: 危机判定：从近一年高点回撤超过该幅度
    crisis_drawdown: float = -0.15
    #: 下降趋势判定：低于均线且均线向下
    downtrend_below_ma: float = -0.02
    #: 上升趋势判定：高于均线该幅度且均线向上
    uptrend_above_ma: float = 0.02
    #: 状态切换需要连续确认的天数（滞后，防抖）
    confirm_days: int = 3

    def to_dict(self) -> dict[str, Any]:
        return {
            "ma_window": self.ma_window,
            "slope_window": self.slope_window,
            "vol_window": self.vol_window,
            "vol_percentile_window": self.vol_percentile_window,
            "high_vol_percentile": self.high_vol_percentile,
            "crisis_drawdown": self.crisis_drawdown,
            "confirm_days": self.confirm_days,
        }


@dataclass
class RegimeState:
    """某一交易日的市场状态判定结果。"""

    trade_date: date
    regime: str = "range"
    raw_regime: str = "range"
    above_ma: float = 0.0  # 收盘价相对均线的偏离
    ma_slope: float = 0.0  # 均线斜率（相对值）
    volatility: float = 0.0  # 年化已实现波动
    vol_percentile: float = 0.5
    drawdown: float = 0.0  # 相对近一年高点
    breadth: float | None = None  # 站上均线的标的比例
    confirm_progress: int = 0
    reasons: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return REGIME_LABELS.get(self.regime, self.regime)

    def to_row(self) -> dict[str, Any]:
        """转成可落库/可 JSON 的字典。"""
        return {
            "trade_date": self.trade_date.isoformat(),
            "regime": self.regime,
            "regime_label": self.label,
            "raw_regime": self.raw_regime,
            "above_ma": round(self.above_ma, 6),
            "ma_slope": round(self.ma_slope, 6),
            "volatility": round(self.volatility, 6),
            "vol_percentile": round(self.vol_percentile, 4),
            "drawdown": round(self.drawdown, 6),
            "breadth": None if self.breadth is None else round(self.breadth, 4),
            "reasons": self.reasons,
        }


class RegimeDetector:
    """市场状态识别器。

    使用方式（关键：**必须按时间顺序喂数据**，保证无未来函数）::

        detector = RegimeDetector(RegimeConfig())
        for day in trading_days:
            state = detector.update(day, benchmark_close_history, breadth=...)
            # state.regime 就是"截至今天收盘"能判断出的状态
    """

    def __init__(self, config: RegimeConfig | None = None) -> None:
        self.config = config or RegimeConfig()
        self._current: str = "range"
        self._pending: str | None = None
        self._pending_days: int = 0
        self._history: list[RegimeState] = []

    def restore(
        self,
        current: str,
        pending: str | None = None,
        pending_days: int = 0,
    ) -> None:
        """从持久化状态恢复（断点续跑 / 跨进程接力）。

        为什么必须恢复（H-2，一个真实的功能性缺陷）
        ------------------------------------------
        日常运行模式是「每个交易日一个新进程跑一天」。滞后确认
        （`_apply_hysteresis` 要求连续 `confirm_days=3` 天）是**纯内存
        状态**，新进程里 `_pending_days` 从 0 开始数，于是：

            * 单进程回测（连跑 1642 天）：滞后正常生效，危机能确认；
            * 日常增量（每天一个进程）：原始判定 crisis 时 pending 最多到 1，
              **永远到不了 3**——「危机→强制清仓」在用户实际运行模式下
              不可达，策略永远按"震荡"参数跑。

        更糟的是回测结果因此**系统性地包含了实盘模拟不会执行的风控**。

        恢复策略：`current` 必须恢复（它就是跨进程累积的确认结果）；
        `pending`/`pending_days` 有持久化则一起恢复（本项目的
        `sim_account.regime` 只存了确认态，pending 每天重新计数——
        连续 3 个交易日仍能凑齐确认，方向不倒退）。

        Args:
            current: 已确认的当前状态（非法值按 "range" 兜底）。
            pending: 恢复中的候选状态（没有可传 None）。
            pending_days: 候选状态已连续确认的天数。
        """
        self._current = current if current in REGIMES else "range"
        self._pending = pending if pending in REGIMES else None
        self._pending_days = max(0, int(pending_days)) if self._pending else 0

    # -- 核心 ---------------------------------------------------------------

    def classify(
        self,
        closes: pd.Series,
        *,
        breadth: float | None = None,
    ) -> tuple[str, dict[str, float], list[str]]:
        """根据截至最后一个点的收盘价序列判定"原始状态"（未加滞后）。

        Args:
            closes: 基准指数收盘价序列，**升序，最后一个是当天**。
            breadth: 可选，站上均线的标的比例（0-1）。只写入指标与理由，
                **不改变判定结果**（见模块文档第 4 条）。

        Returns:
            (原始状态, 指标字典, 判定理由列表)
        """
        cfg = self.config
        reasons: list[str] = []
        metrics = {
            "above_ma": 0.0,
            "ma_slope": 0.0,
            "volatility": 0.0,
            "vol_percentile": 0.5,
            "drawdown": 0.0,
        }
        if closes is None or len(closes) < cfg.ma_window + cfg.slope_window + 5:
            reasons.append(f"数据不足（需 {cfg.ma_window + cfg.slope_window + 5} 根，实得 {0 if closes is None else len(closes)}），按震荡处理")
            return "range", metrics, reasons

        series = closes.astype(float)
        ma = series.rolling(cfg.ma_window).mean()
        current = float(series.iloc[-1])
        ma_now = float(ma.iloc[-1])
        ma_prev = float(ma.iloc[-1 - cfg.slope_window])
        if not np.isfinite(ma_now) or ma_now <= 0 or not np.isfinite(ma_prev) or ma_prev <= 0:
            reasons.append("均线尚未形成，按震荡处理")
            return "range", metrics, reasons

        above_ma = current / ma_now - 1.0
        ma_slope = ma_now / ma_prev - 1.0
        metrics["above_ma"] = above_ma
        metrics["ma_slope"] = ma_slope

        # 波动率与分位
        returns = series.pct_change()
        vol = returns.rolling(cfg.vol_window).std(ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR)
        vol_now = float(vol.iloc[-1]) if np.isfinite(vol.iloc[-1]) else 0.0
        metrics["volatility"] = vol_now
        vol_hist = vol.dropna().tail(cfg.vol_percentile_window)
        if len(vol_hist) >= 60 and np.isfinite(vol_now):
            metrics["vol_percentile"] = float((vol_hist <= vol_now).mean())
        else:
            metrics["vol_percentile"] = 0.5
            reasons.append("波动率样本不足，分位按 0.5 中性处理")

        # 回撤（相对近一年高点）
        year_window = series.tail(TRADING_DAYS_PER_YEAR)
        peak = float(year_window.max()) if len(year_window) else current
        drawdown = current / peak - 1.0 if peak > 0 else 0.0
        metrics["drawdown"] = drawdown

        # ---------------- 判定优先级：危机 > 下降 > 上升 > 震荡 -------------
        high_vol = metrics["vol_percentile"] >= cfg.high_vol_percentile

        if drawdown <= cfg.crisis_drawdown and high_vol:
            reasons.append(
                f"回撤 {drawdown * 100:.1f}%（阈值 {cfg.crisis_drawdown * 100:.0f}%）"
                f"且波动分位 {metrics['vol_percentile'] * 100:.0f}% 处于高位 -> 危机"
            )
            return "crisis", metrics, reasons

        if above_ma < cfg.downtrend_below_ma and ma_slope < 0:
            reasons.append(
                f"收盘低于 MA{cfg.ma_window} {above_ma * 100:.1f}%，"
                f"且均线斜率 {ma_slope * 100:.2f}% 向下 -> 下降趋势"
            )
            return "downtrend", metrics, reasons

        if above_ma > cfg.uptrend_above_ma and ma_slope > 0:
            reasons.append(
                f"收盘高于 MA{cfg.ma_window} {above_ma * 100:.1f}%，"
                f"且均线斜率 {ma_slope * 100:.2f}% 向上 -> 上升趋势"
            )
            return "uptrend", metrics, reasons

        reasons.append(
            f"价格与均线关系不明（偏离 {above_ma * 100:.1f}%，斜率 {ma_slope * 100:.2f}%）-> 震荡"
        )
        if high_vol:
            reasons.append(f"但波动分位 {metrics['vol_percentile'] * 100:.0f}% 偏高，震荡中需降低仓位")
        if breadth is not None:
            metrics["breadth"] = breadth
            reasons.append(f"市场广度（站上均线比例）{breadth * 100:.0f}%")
        return "range", metrics, reasons

    def update(
        self,
        trade_date: date,
        closes: pd.Series,
        *,
        breadth: float | None = None,
    ) -> RegimeState:
        """更新并返回加了滞后确认的状态。"""
        raw, metrics, reasons = self.classify(closes, breadth=breadth)
        confirmed = self._apply_hysteresis(raw)

        state = RegimeState(
            trade_date=trade_date,
            regime=confirmed,
            raw_regime=raw,
            above_ma=metrics.get("above_ma", 0.0),
            ma_slope=metrics.get("ma_slope", 0.0),
            volatility=metrics.get("volatility", 0.0),
            vol_percentile=metrics.get("vol_percentile", 0.5),
            drawdown=metrics.get("drawdown", 0.0),
            breadth=metrics.get("breadth"),
            confirm_progress=self._pending_days,
            reasons=reasons,
        )
        if raw != confirmed:
            state.reasons.append(
                f"原始判定为「{REGIME_LABELS.get(raw, raw)}」，"
                f"需连续 {self.config.confirm_days} 天确认才切换"
                f"（已连续 {self._pending_days}/{self.config.confirm_days} 天），暂维持「{state.label}」"
            )
        self._history.append(state)
        return state

    def _apply_hysteresis(self, raw: str) -> str:
        """滞后确认：状态必须连续 N 天出现才真正切换。"""
        if raw == self._current:
            self._pending = None
            self._pending_days = 0
            return self._current

        if raw == self._pending:
            self._pending_days += 1
        else:
            self._pending = raw
            self._pending_days = 1

        if self._pending_days >= self.config.confirm_days:
            self._current = raw
            self._pending = None
            self._pending_days = 0
        return self._current

    # -- 只读 ---------------------------------------------------------------

    @property
    def current(self) -> str:
        return self._current

    @property
    def history(self) -> list[RegimeState]:
        return list(self._history)

    def switched_on(self, trade_date: date) -> bool:
        """指定日期是否发生了状态切换（用于把切换写进决策台账）。"""
        for i, state in enumerate(self._history):
            if state.trade_date == trade_date:
                if i == 0:
                    return True
                return self._history[i - 1].regime != state.regime
        return False


def detect_series(
    closes: pd.Series,
    *,
    config: RegimeConfig | None = None,
    breadth_by_date: dict[date, float] | None = None,
) -> list[RegimeState]:
    """对整条序列一次性识别（回测用，仍严格按时间推进，无未来函数）。

    Args:
        closes: 基准指数收盘价序列，索引为日期，升序。
        breadth_by_date: 可选，{日期: 广度}。
    """
    detector = RegimeDetector(config)
    out: list[RegimeState] = []
    for i in range(len(closes)):
        day = closes.index[i]
        d = day.date() if hasattr(day, "date") else day
        window = closes.iloc[: i + 1]
        breadth = (breadth_by_date or {}).get(d)
        out.append(detector.update(d, window, breadth=breadth))
    return out


__all__ = [
    "REGIMES",
    "REGIME_LABELS",
    "RegimeConfig",
    "RegimeState",
    "RegimeDetector",
    "detect_series",
]
