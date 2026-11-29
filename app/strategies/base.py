"""策略基类与数据契约。

接口稳定性约定
--------------
`BaseStrategy` 与 `MarketContext` / `BarHistory` 是**契约**：
后续所有策略都继承它，回测引擎与实时模拟仓都只依赖这套接口。
子类只需实现 `decide()`，不要覆盖 `__init__` 之外的引擎调用点。

无未来函数的**硬防护**
----------------------
`BarHistory` 自带"决策日"边界：一旦策略试图读取决策日之后的数据，
会**直接抛 `LookaheadError`**，而不是悄悄给出好看的回测结果。
这是刻意的设计——未来函数是回测里最难自查的错误，
靠"我写的时候注意了"是不可靠的，必须让代码自己拒绝。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from app.sim.broker import MarketSnapshot, SimPositionState, TradingCostSettings
from app.utils.numbers import TRADING_DAYS_PER_YEAR


class LookaheadError(RuntimeError):
    """策略试图读取决策日之后的数据。"""


class BarHistory:
    """带决策日边界的行情视图（无未来函数的关键实现）。

    内部保存完整序列，但所有访问方法都会把 `decision_day` 之后的数据裁掉；
    若调用方显式索取未来数据，抛 `LookaheadError`。
    """

    def __init__(self, frame: pd.DataFrame, decision_day: date, code: str = "") -> None:
        """
        Args:
            frame: 完整行情，需含 trade_date / open / high / low / close 列，按日期升序。
            decision_day: 决策日——策略只能看到 <= 该日的数据。
            code: 标的代码（仅用于报错信息）。
        """
        self.code = code
        self.decision_day = decision_day
        if frame is None or frame.empty:
            self._frame = pd.DataFrame(columns=["trade_date", "close"])
        else:
            data = frame.copy()
            if not pd.api.types.is_datetime64_any_dtype(data["trade_date"]):
                data["trade_date"] = pd.to_datetime(data["trade_date"])
            self._frame = data.sort_values("trade_date").reset_index(drop=True)

        # 可用区间 = 决策日及之前
        self._visible_end = int(
            (self._frame["trade_date"] <= pd.Timestamp(decision_day)).sum()
        ) if not self._frame.empty else 0

    # -- 边界 ---------------------------------------------------------------

    @property
    def available_days(self) -> int:
        """决策日当天及之前共有多少根 K 线。"""
        return self._visible_end

    @property
    def has_future(self) -> bool:
        """数据里是否存在决策日之后的部分（回测时正常，实盘时应为 False）。"""
        return self._visible_end < len(self._frame)

    def _slice(self, tail: int | None = None, *, allow_future: bool = False) -> pd.DataFrame:
        if allow_future:
            raise LookaheadError(
                f"[{self.code}] 禁止访问决策日 {self.decision_day} 之后的数据："
                "策略只能使用已发生的信息（T 日决策、T+1 成交）"
            )
        visible = self._frame.iloc[: self._visible_end]
        if tail is not None:
            visible = visible.tail(tail)
        return visible

    # -- 只读访问 -----------------------------------------------------------

    def close(self, tail: int | None = None) -> pd.Series:
        """收盘价序列（索引为日期），最多到决策日。"""
        data = self._slice(tail)
        return pd.Series(
            pd.to_numeric(data["close"], errors="coerce").values,
            index=pd.to_datetime(data["trade_date"]),
        ).dropna()

    def ohlc(self, tail: int | None = None) -> pd.DataFrame:
        """OHLCV 子表，最多到决策日。"""
        return self._slice(tail).copy()

    def latest(self) -> MarketSnapshot | None:
        """决策日当天的行情快照（若当天无行情则返回 None，代表停牌/未上市）。"""
        if self._visible_end == 0:
            return None
        row = self._frame.iloc[self._visible_end - 1]
        prev_close = None
        if self._visible_end >= 2:
            prev_close = float(self._frame.iloc[self._visible_end - 2]["close"])
        day = row["trade_date"]
        return MarketSnapshot(
            code=self.code,
            trade_date=day.date() if hasattr(day, "date") else day,
            open=_f(row.get("open")),
            high=_f(row.get("high")),
            low=_f(row.get("low")),
            close=_f(row.get("close")),
            volume=_f(row.get("volume")),
            prev_close=prev_close,
        )

    def price_on(self, day: date) -> float | None:
        """取指定日期的收盘价；若该日期晚于决策日则抛错。"""
        if pd.Timestamp(day) > pd.Timestamp(self.decision_day):
            raise LookaheadError(f"[{self.code}] 请求了未来日期 {day} 的价格（决策日 {self.decision_day}）")
        data = self._slice()
        hit = data[data["trade_date"] == pd.Timestamp(day)]
        if hit.empty:
            return None
        return _f(hit.iloc[0]["close"])

    def realized_vol(self, window: int = 20) -> float:
        """决策日为止的年化已实现波动率。"""
        series = self.close()
        if len(series) < window + 1:
            return 0.0
        returns = series.pct_change().dropna().tail(window)
        if len(returns) < 2:
            return 0.0
        vol = float(returns.std(ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR))
        return vol if np.isfinite(vol) else 0.0

    def momentum(self, window: int) -> float:
        """决策日为止的窗口动量（收益率）。"""
        series = self.close()
        if len(series) < window + 1:
            return float("-inf")  # 数据不足视为"没有动量"，不参与排序
        return float(series.iloc[-1] / series.iloc[-1 - window] - 1.0)

    def moving_average(self, window: int) -> float | None:
        """决策日的均线值。"""
        series = self.close()
        if len(series) < window:
            return None
        value = float(series.tail(window).mean())
        return value if np.isfinite(value) else None


def _f(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if np.isfinite(result) else None


# ---------------------------------------------------------------------------
# 决策上下文
# ---------------------------------------------------------------------------


@dataclass
class AccountView:
    """策略眼中的账户状态（只读）。"""

    account_id: str = ""
    cash: float = 0.0
    equity: float = 0.0
    peak_equity: float = 0.0
    positions: dict[str, SimPositionState] = field(default_factory=dict)
    initial_cash: float = 0.0

    @property
    def drawdown(self) -> float:
        """当前回撤（相对历史峰值），负数。"""
        if self.peak_equity <= 0:
            return 0.0
        return self.equity / self.peak_equity - 1.0

    @property
    def invested_weight(self) -> float:
        if self.equity <= 0:
            return 0.0
        return 1.0 - self.cash / self.equity


@dataclass
class MarketContext:
    """策略决策所需的一切输入。

    注意：`bars` 里的每个 `BarHistory` 都已经按 `decision_day` 裁好，
    策略不可能从这里拿到未来数据。
    """

    trade_date: date
    bars: dict[str, BarHistory] = field(default_factory=dict)
    regimes: dict[str, Any] = field(default_factory=dict)
    news: list[dict[str, Any]] = field(default_factory=list)
    #: 数值因子快照（如事件因子 `market_dir`）。**只含决策日当天（含抽取
    #: 流水线固有的 1 天回溯窗口）有值的因子**：没有数据就是没有这个 key，
    #: 绝不填 0——"没数据"不是"中性"。窗口由
    #: `simulation.factor_max_age_days` 控制（默认 1，M-27）。
    factors: dict[str, float] = field(default_factory=dict)
    settings: Any = None  # AppSettings，避免循环导入用 Any

    def history(self, code: str) -> BarHistory | None:
        return self.bars.get(code)

    def snapshot(self, code: str) -> MarketSnapshot | None:
        bar = self.bars.get(code)
        return bar.latest() if bar else None

    def regime_of(self, code: str = "") -> str:
        """取市场状态；未注册时返回 range（中性）。"""
        state = self.regimes.get(code) or self.regimes.get("__market__")
        if state is None:
            return "range"
        return getattr(state, "regime", str(state))

    def regime_state(self, code: str = "") -> Any:
        return self.regimes.get(code) or self.regimes.get("__market__")


# ---------------------------------------------------------------------------
# 决策输出
# ---------------------------------------------------------------------------


@dataclass
class OrderIntent:
    """策略的目标仓位意图（还没经过约束裁剪）。"""

    code: str
    target_weight: float
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "target_weight": round(self.target_weight, 6), "reason": self.reason}


@dataclass
class StrategyDecision:
    """策略对某一天的完整决策。"""

    trade_date: date
    targets: dict[str, float] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    #: 本次决策中因市场状态而调整的参数（写进台账，可审计）
    adaptations: dict[str, Any] = field(default_factory=dict)
    #: 人类可读的决策说明
    notes: str = ""
    #: 是否强制清仓（危机模式）
    force_flat: bool = False
    rebalance: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date.isoformat(),
            "targets": {k: round(v, 6) for k, v in self.targets.items()},
            "reasons": self.reasons,
            "adaptations": self.adaptations,
            "notes": self.notes,
            "force_flat": self.force_flat,
            "rebalance": self.rebalance,
        }


# ---------------------------------------------------------------------------
# 基类
# ---------------------------------------------------------------------------


class BaseStrategy(ABC):
    """所有策略的基类。

    子类必须实现 `decide()`；可选实现 `on_regime_change()`。
    **不允许**修改本基类的公开接口签名——回测引擎与模拟仓都依赖它。
    """

    #: 策略标识（注册表 key）
    name: str = "base"
    #: 中文名
    label: str = "基础策略"
    #: 说明（写进 README 与看板）
    description: str = ""
    #: 灵感来源（诚实标注，不复制受版权保护的代码）
    source_note: str = ""
    #: 默认参数（会被配置覆盖）
    default_params: dict[str, Any] = {}

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        self.params: dict[str, Any] = {**self.default_params, **(params or {})}
        self.cost_settings = TradingCostSettings()

    # -- 子类实现 -----------------------------------------------------------

    @abstractmethod
    def decide(self, ctx: MarketContext, account: AccountView) -> StrategyDecision:
        """给出当天的目标仓位。

        约定：
        * 只使用 `ctx` 里 <= `ctx.trade_date` 的数据；
        * 返回**目标权重**（0-1，相对总权益），不是"买卖指令"；
          由引擎负责翻译成订单、按 A 股约束裁剪并成交（T+1）。
        * `targets` 里没有的标的，引擎视为目标 0（即需要卖出）。
        """

    def on_regime_change(self, old: str, new: str, ctx: MarketContext) -> dict[str, Any]:
        """市场状态切换时的可选钩子。

        Returns:
            本次因切换而做的参数调整（会写进决策台账的 adaptations）。
        """
        return {}

    # -- 通用工具（子类可直接用） -------------------------------------------

    @staticmethod
    def normalize_weights(targets: dict[str, float], *, cap: float = 1.0) -> dict[str, float]:
        """把权重裁剪到 [0, cap] 并归一化到不超过 cap。

        避免策略因为计算误差给出 >100% 的仓位（会让引擎买爆账户）。
        """
        cleaned = {k: max(0.0, float(v)) for k, v in targets.items() if float(v) > 1e-9}
        total = sum(cleaned.values())
        if total <= cap or total <= 0:
            return cleaned
        scale = cap / total
        return {k: v * scale for k, v in cleaned.items()}

    @staticmethod
    def vol_target_scale(
        realized_vol: float,
        target_vol: float,
        *,
        min_scale: float = 0.0,
        max_scale: float = 1.0,
    ) -> float:
        """波动率目标法的缩放系数。

        直觉：已实现波动高于目标 -> 降仓；低于目标 -> 可以加仓。
        上限默认 1.0（不加杠杆），这与"保守"的定位一致。
        """
        if realized_vol <= 1e-9 or target_vol <= 0:
            return max_scale
        scale = target_vol / realized_vol
        return float(min(max_scale, max(min_scale, scale)))

    def describe(self) -> dict[str, Any]:
        """策略自述（看板/README 用）。"""
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "params": self.params,
            "source_note": self.source_note,
        }

    def __repr__(self) -> str:  # pragma: no cover
        return f"<{type(self).__name__} name={self.name} params={self.params}>"


__all__ = [
    "LookaheadError",
    "BarHistory",
    "AccountView",
    "MarketContext",
    "OrderIntent",
    "StrategyDecision",
    "BaseStrategy",
]
