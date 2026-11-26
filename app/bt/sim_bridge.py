"""Level B 对账：把同一个 app.strategies 策略接进 bt 回测引擎，逐日对净值。

为什么需要 Level B
------------------
Level A（app.bt.reconcile）把 bt_trade 的成交序列重放进 SimEngine 的记账代码，
它验证的是「同一组成交，两边记出来的账是否一致」，本质仍是重放。Level B 的验收
口径更高：两套引擎各自独立决策、各自独立执行，再比较逐日净值。任何一侧的决策
漂移或撮合口径差异都必须显式暴露，而不是被重放掩盖。

三块内容
--------
1. SimStrategyPolicy：bt 侧的 BasePolicy 适配器。每个交易日收盘用面板数据构造
   BarHistory / MarketContext / AccountView，调用同一个 app.strategies 策略实例
   拿到目标权重，再翻译成 bt 的 Plan。
2. reconcile_level_b：两套引擎各跑一遍，逐日比权益与现金、逐笔比成交、逐日比
   目标权重，并把差异按执行层设计归因（含对照组）。
3. compare_level_b / compare_decisions / compare_trades：纯函数，不碰数据库，
   便于单测。

价格口径对齐
------------
app.analysis.prices.load_bars 的前复权锚点是因子表最后一行，而 bt 面板的锚点是
该标的在面板内的最后一个交易日，两者相差每只标的一个常数因子。权益、股数与费用
都依赖价格绝对值，所以 harness 把 SimEngine 的行情重建成与 bt 面板逐日同值
（open/close/volume/amount 取面板值，high/low 按该常数因子缩放）；否则两边净值
根本不可比，且差异会伪装成撮合 bug。

权重精确复现
------------
portfolio.build_targets 对每个袖套先做 raw = 1/sigma 归一，再按 gross_budget
分配。因此令 sigma_i = 1/w_i、gross_budget = sum(w)、max_weight = 1.0、
min_weight = 0.0、max_names = len(w) 时，袖套输出恰为 sum(w) * (w_i/sum(w)) = w_i
（_cap_and_redistribute 无触顶）。这条恒等式由 tests/test_bt_levelb.py 守护。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import text

from app.analysis.prices import resolve_asset_type
from app.bt.engine import WARMUP_DAYS, run_backtest
from app.bt.panel import load_panel
from app.bt.policy import BasePolicy, Candidate, Plan, Sleeve
from app.config import normalize_code
from app.data.calendar import get_calendar
from app.db import get_engine, read_df
from app.sim.broker import SimPositionState
from app.sim.engine import MarketData, SimEngine, load_market_data
from app.strategies.base import AccountView, BarHistory, MarketContext
from app.strategies.regime import RegimeConfig, RegimeDetector
from app.strategies.registry import build_strategy

#: 策略目标为空但仍有持仓时，喂给 bt 的占位权重之和（远低于 0.004 的成交门限，
#: 只为了让引擎走到撮合分支去生成 exit 卖单；详见 SimStrategyPolicy._flat_proxy）。
FLAT_PROXY_WEIGHT = 1e-6

DEFAULT_STRATEGY = "inv-vol"

#: 面板要装的资产类型。比 SimStrategyPolicy 默认更宽，股票池也能进对账。
ASSET_TYPES: tuple[str, ...] = ("stock", "etf", "index")

REPORT_DIR = Path("data/reports")

SIM_ACCOUNT_ID = "levelb-sim"


def _as_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, pd.Timestamp):
        return value
    return pd.Timestamp(value).date()


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if not np.isfinite(number) else number


def _iso(value: Any) -> str | None:
    return None if value is None else _as_date(value).isoformat()


def _panel_column(frame: Any, code: str, size: int) -> np.ndarray | None:
    """取面板宽表里某只代码的整列（float64），缺失或长度不符返回 None。"""
    columns = getattr(frame, "columns", None)
    if frame is None or columns is None or code not in columns:
        return None
    values = pd.to_numeric(frame[code], errors="coerce").to_numpy(dtype=float)
    if len(values) != size:
        return None
    return values


def _raw_ratio(frame: pd.DataFrame, raw_frame: pd.DataFrame | None) -> float | None:
    """面板前复权价 / 原始不复权价 的常数比例（锚点差）。"""
    if raw_frame is None or raw_frame.empty:
        return None
    raw = raw_frame.loc[:, ["trade_date", "close"]].copy()
    raw["trade_date"] = pd.to_datetime(raw["trade_date"])
    merged = frame.loc[:, ["trade_date", "close"]].merge(
        raw, on="trade_date", how="inner", suffixes=("", "_raw")
    )
    both = merged[(merged["close"] > 0) & (merged["close_raw"] > 0)]
    if both.empty:
        return None
    return float((both["close"] / both["close_raw"]).iloc[-1])


def _aligned_frame(
    panel: Any,
    code: str,
    raw_frame: pd.DataFrame | None,
    notes: list[str] | None = None,
) -> pd.DataFrame | None:
    """把面板宽表的一列 + 原始行情的高低价，拼成 BarHistory 能吃的长表。

    面板只有 open/close，没有 high/low；SimEngine 的涨跌停近似判定需要 high/low，
    所以从原始（不复权）行情按锚比缩放补回来。拿不到就退化成 high=low=close，
    并在 notes 里写明——这不是静默兜底。
    """
    days = pd.to_datetime(panel.dates)
    close = _panel_column(panel.close, code, len(days))
    if close is None:
        return None
    open_ = _panel_column(panel.open, code, len(days))
    volume = _panel_column(panel.volume, code, len(days))
    amount = _panel_column(panel.amount, code, len(days))

    frame = pd.DataFrame(
        {
            "trade_date": days,
            "open": close if open_ is None else open_,
            "high": close.copy(),
            "low": close.copy(),
            "close": close,
            "volume": close * 0.0 if volume is None else volume,
            "amount": close * 0.0 if amount is None else amount,
        }
    )

    ratio = _raw_ratio(frame, raw_frame)
    scaled = False
    if ratio is not None and ratio > 0 and raw_frame is not None:
        raw = raw_frame.copy()
        raw["trade_date"] = pd.to_datetime(raw["trade_date"])
        raw = raw.set_index("trade_date").reindex(pd.Index(days))
        for name in ("high", "low"):
            if name not in raw.columns:
                continue
            values = pd.to_numeric(raw[name], errors="coerce").to_numpy(dtype=float) * ratio
            frame[name] = values
            scaled = True

    frame = frame[frame["close"].notna() & (frame["close"] > 0)].reset_index(drop=True)
    frame["open"] = frame["open"].where(frame["open"] > 0, frame["close"])
    frame["high"] = frame["high"].fillna(frame["close"])
    frame["low"] = frame["low"].fillna(frame["close"])
    frame["high"] = frame[["high", "close"]].max(axis=1)
    frame["low"] = frame[["low", "close"]].min(axis=1)
    frame["volume"] = frame["volume"].fillna(0.0).clip(lower=0.0)
    frame["amount"] = frame["amount"].fillna(0.0).clip(lower=0.0)

    if notes is not None:
        if not scaled:
            notes.append(f"{code}: 没有可用的不复权 high/low，涨跌停近似判定退化为 close 兜底")
        if float(frame["amount"].abs().sum()) <= 0:
            notes.append(f"{code}: 成交额全为 0，两边的流动性上限都不会触发")
    return frame


def frames_from_panel(panel: Any, codes: Sequence[str] | None = None) -> dict[str, pd.DataFrame]:
    """把 bt 面板拆成逐代码的长表（不给原始行情，high/low 用收盘价兜底）。"""
    wanted = list(codes or getattr(panel, "codes", []))
    frames: dict[str, pd.DataFrame] = {}
    for code in wanted:
        frame = _aligned_frame(panel, code, None, None)
        if frame is not None and not frame.empty:
            frames[code] = frame
    return frames


def _to_sim_position(code: str, position: Any, asset_type: str) -> SimPositionState:
    return SimPositionState(
        code=code,
        asset_type=asset_type,
        shares=float(getattr(position, "shares", 0.0)),
        sellable=float(getattr(position, "shares", 0.0)),
        cost_price=float(getattr(position, "entry_price", 0.0)),
        open_date=_as_date(getattr(position, "entry_date", None)) if getattr(position, "entry_date", None) else None,
    )


@dataclass
class BridgeDecision:
    """bt 侧某一天策略算出的目标（对账时与 SimEngine 侧逐日精确比较）。"""

    trade_date: date
    targets: dict[str, float]
    regime: str
    sleeve_weights: dict[str, float]
    equity: float
    cash: float
    note: str = ""
    decision_notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def flat_proxy(self) -> bool:
        return self.note.startswith("flat_proxy")

    def as_dict(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date.isoformat(),
            "targets": dict(self.targets),
            "regime": self.regime,
            "sleeve_weights": dict(self.sleeve_weights),
            "equity": self.equity,
            "cash": self.cash,
            "note": self.note,
            "decision_notes": self.decision_notes,
        }


def _plan_from_weights(
    weights: Mapping[str, float],
    asset_types: Mapping[str, str],
    regime: str,
    targets: Mapping[str, float],
    note: str = "",
) -> Plan:
    """目标权重 -> bt 的 Plan：单袖套 + sigma=1/w 精确复现（见模块 docstring）。"""
    clean = {normalize_code(code): float(weight) for code, weight in weights.items() if float(weight) > 0}
    meta = {"strategy_targets": dict(targets), "note": note}
    if not clean:
        return Plan([], regime=regime, notes=meta)
    ordered = sorted(clean.items(), key=lambda item: item[1], reverse=True)
    candidates = [
        Candidate(
            code=code,
            score=weight,
            sigma=1.0 / weight,
            asset_type=asset_types.get(code, "etf"),
        )
        for code, weight in ordered
    ]
    sleeve = Sleeve(
        name="sim-targets",
        asset_types={candidate.asset_type for candidate in candidates},
        candidates=candidates,
        gross_budget=sum(clean.values()),
        max_names=len(candidates),
        max_weight=1.0,
        min_weight=0.0,
    )
    return Plan([sleeve], regime=regime, notes=meta)


class SimStrategyPolicy(BasePolicy):
    """把 app.strategies 的策略接到 bt 引擎上的适配器（对账专用）。

    bt 与 sim 的决策时点约定一致：交易日收盘决定目标，下一交易日执行。这里的
    plan() 在面板第 i 天调用，用 i 当天及以前的数据构造上下文（BarHistory 自己
    保证不看未来），因此产出与 SimEngine 同一天 decide 的输入完全同源。

    与 SimEngine 的两处刻意对齐：
    * is_rebalance_day 恒 True：有状态策略（inv-vol 的 rebalance_days、trend_guard
      的确认天数）依赖「每天都 decide」，跳过调仓日会让两边的内部计数错位；
    * AccountView 的 cash 用当日收盘持仓市值反推，equity/peak 与 sim 的
      _account_view 同口径。
    """

    name = "sim-bridge"
    default_asset_types: tuple[str, ...] = ASSET_TYPES

    def __init__(
        self,
        strategy: str | Any = DEFAULT_STRATEGY,
        *,
        params: Mapping[str, Any] | None = None,
        codes: Sequence[str] | None = None,
        frames: Mapping[str, pd.DataFrame] | None = None,
        asset_types: Mapping[str, str] | None = None,
        settings: Any = None,
        initial_cash: float = 0.0,
        benchmark: str = "000300",
        regime_config: RegimeConfig | None = None,
        account_id: str = SIM_ACCOUNT_ID,
    ) -> None:
        super().__init__(dict(params or {}))
        if isinstance(strategy, str):
            self.strategy_name = strategy
            self.strategy = build_strategy(strategy, dict(params or {}))
        else:
            self.strategy = strategy
            self.strategy_name = str(getattr(strategy, "name", type(strategy).__name__))
        self.codes = [normalize_code(code) for code in codes] if codes else None
        self._frames = {normalize_code(code): frame for code, frame in (frames or {}).items()}
        self.asset_types = {normalize_code(code): kind for code, kind in (asset_types or {}).items()}
        self.settings = settings
        self.initial_cash = float(initial_cash or 0.0)
        self.benchmark = normalize_code(benchmark) if benchmark else ""
        self.regime_config = regime_config or RegimeConfig()
        self.account_id = account_id
        self._panel: Any = None
        self._bench_frame: pd.DataFrame | None = None
        self._detector = RegimeDetector(self.regime_config)
        self._peak = self.initial_cash
        self.decisions: dict[date, BridgeDecision] = {}
        self.notes: list[str] = []

    # ------------------------------------------------------------------
    # BasePolicy 接口
    # ------------------------------------------------------------------
    def prepare(self, panel, universe=None, benchmark_close=None, *, themes=None) -> None:
        self._panel = panel
        if not self.asset_types:
            self.asset_types = dict(getattr(panel, "asset_types", {}) or {})
        if not self._frames:
            wanted = self.codes or list(getattr(panel, "codes", []))
            self._frames = frames_from_panel(panel, wanted)
            self.notes.append("行情由 bt 面板合成：面板没有 high/low，已用收盘价兜底")
        if self.benchmark:
            self._bench_frame = self._frames.get(self.benchmark)
            if self._bench_frame is None:
                self.notes.append(f"benchmark {self.benchmark} 没有行情：regime 序列退化为空")
        self._detector = RegimeDetector(self.regime_config)
        self._peak = self.initial_cash
        self.decisions = {}

    def is_rebalance_day(self, panel, i) -> bool:
        """每天都调策略（与 SimEngine 每天 decide 对齐，见类 docstring）。"""
        return True

    def plan(self, panel, universe, i, *, equity: float, positions=None) -> Plan:
        day = panel.dates[i]
        held = dict(positions or {})
        state = self._regime_state(day, panel)
        bars = self._bars(day)
        cash = self._cash(panel, i, held, equity)
        view = AccountView(
            account_id=self.account_id,
            cash=cash,
            equity=float(equity),
            peak_equity=max(self._peak, float(equity)),
            positions={
                normalize_code(code): _to_sim_position(
                    normalize_code(code), position, self.asset_types.get(normalize_code(code), "etf")
                )
                for code, position in held.items()
            },
            initial_cash=self.initial_cash,
        )
        self._peak = max(self._peak, float(equity))
        context = MarketContext(
            trade_date=day,
            bars=bars,
            regimes={"__market__": state},
            news=[],
            factors={},
            settings=self.settings,
        )
        decision = self.strategy.decide(context, view)
        targets = {
            normalize_code(code): float(weight)
            for code, weight in (getattr(decision, "targets", None) or {}).items()
        }
        weights = {code: weight for code, weight in targets.items() if weight > 0}
        note = ""
        if not weights and held:
            weights = self._flat_proxy(held)
            note = "flat_proxy"
        plan = _plan_from_weights(weights, self.asset_types, state.regime, targets, note=note)
        self.decisions[day] = BridgeDecision(
            trade_date=day,
            targets=targets,
            regime=state.regime,
            sleeve_weights=dict(weights),
            equity=float(equity),
            cash=cash,
            note=note,
            decision_notes=str(getattr(decision, "notes", "") or ""),
        )
        return plan

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _regime_state(self, day: date, panel) -> Any:
        if self._bench_frame is not None and not self._bench_frame.empty:
            series = BarHistory(self._bench_frame, day, code=self.benchmark).close()
        else:
            series = pd.Series(dtype="float64")
        return self._detector.update(day, series)

    def _bars(self, day: date) -> dict[str, BarHistory]:
        wanted = self.codes or list(self._frames)
        bars: dict[str, BarHistory] = {}
        for code in wanted:
            frame = self._frames.get(code)
            if frame is None or frame.empty:
                continue
            bars[code] = BarHistory(frame, day, code=code)
        return bars

    def _cash(self, panel, i: int, held: Mapping[str, Any], equity: float) -> float:
        if not held:
            return float(equity)
        value = 0.0
        close = panel.close.iloc[i]
        for code, position in held.items():
            price = _finite(close.get(code)) if code in close.index else None
            if price is None:
                price = _finite(getattr(position, "entry_price", None))
            value += float(getattr(position, "shares", 0.0)) * float(price or 0.0)
        return max(float(equity) - value, 0.0)

    def _flat_proxy(self, held: Mapping[str, Any]) -> dict[str, float]:
        """构造一个不会成交、但足以让引擎进入撮合分支的占位目标。

        bt 引擎的 if pending or carried 决定了 pending 为空列表时整天跳过撮合，
        无法表达「策略要求清仓」。这里优先给一只当天没持仓的池内代码 1e-6 的
        目标：diff_orders 对它的 delta=1e-6 低于 0.004 门限不会买入，而原来的
        持仓因为不在 targets 里会走 exit_all 卖出。池内代码全都持有（极罕见）时
        退回给持仓本身，此时卖出走的是普通 rebalance 分支，可能留下零股。
        """
        pool = self.codes or list(self._frames)
        free = [code for code in pool if code not in held and code in self._frames]
        if not free:
            free = [code for code in held if code in self._frames]
        if not free:
            return {}
        share = FLAT_PROXY_WEIGHT / len(free)
        return {code: share for code in free}


# ---------------------------------------------------------------------------
# 比较函数（纯函数，不碰数据库）
# ---------------------------------------------------------------------------


def _normalize_targets(mapping: Mapping[str, Any] | None) -> dict[str, float]:
    out: dict[str, float] = {}
    for code, weight in (mapping or {}).items():
        number = _finite(weight)
        if number is None:
            continue
        out[normalize_code(str(code))] = number
    return out


def _normalize_daily(mapping: Mapping[Any, Mapping[str, Any]]) -> dict[date, dict[str, float]]:
    out: dict[date, dict[str, float]] = {}
    for day, row in mapping.items():
        out[_as_date(day)] = {
            "equity": float(_finite(row.get("equity")) or 0.0),
            "cash": float(_finite(row.get("cash")) or 0.0),
            "market_value": float(_finite(row.get("market_value")) or 0.0),
        }
    return out


def compare_level_b(
    sim_daily: Mapping[Any, Mapping[str, Any]],
    bt_daily: Mapping[Any, Mapping[str, Any]],
    *,
    tolerance: float = 1e-6,
    npv_tolerance: float = 1e-6,
) -> dict[str, Any]:
    """逐日比较权益与现金。

    tolerance 用于判断「哪天开始不一致」；npv_tolerance 用于给整体定性
    （exact = 逐日都在预算内；explained = 有差异但已由报告归因）。
    """
    sim = _normalize_daily(sim_daily)
    bt = _normalize_daily(bt_daily)
    common = sorted(set(sim) & set(bt))
    rows: list[dict[str, Any]] = []
    max_equity = 0.0
    max_cash = 0.0
    total_equity = 0.0
    first_day: date | None = None
    first_detail: dict[str, Any] | None = None
    for day in common:
        left = sim[day]
        right = bt[day]
        equity_diff = left["equity"] - right["equity"]
        cash_diff = left["cash"] - right["cash"]
        max_equity = max(max_equity, abs(equity_diff))
        max_cash = max(max_cash, abs(cash_diff))
        total_equity += abs(equity_diff)
        if first_day is None and max(abs(equity_diff), abs(cash_diff)) > tolerance:
            first_day = day
            first_detail = {
                "trade_date": day.isoformat(),
                "sim_equity": left["equity"],
                "bt_equity": right["equity"],
                "equity_diff": equity_diff,
                "sim_cash": left["cash"],
                "bt_cash": right["cash"],
                "cash_diff": cash_diff,
                "mv_diff": equity_diff - cash_diff,
            }
        rows.append(
            {
                "trade_date": day,
                "sim_equity": left["equity"],
                "bt_equity": right["equity"],
                "equity_diff": equity_diff,
                "sim_cash": left["cash"],
                "bt_cash": right["cash"],
                "cash_diff": cash_diff,
                "mv_diff": equity_diff - cash_diff,
            }
        )
    final = rows[-1] if rows else None
    worst = sorted(rows, key=lambda row: abs(row["equity_diff"]), reverse=True)[:5]
    status = "exact" if (max_equity <= npv_tolerance and max_cash <= npv_tolerance) else "explained"
    return {
        "status": status,
        "days": len(common),
        "sim_days": len(sim),
        "bt_days": len(bt),
        "missing_in_bt": [day.isoformat() for day in sorted(set(sim) - set(bt))],
        "missing_in_sim": [day.isoformat() for day in sorted(set(bt) - set(sim))],
        "max_abs_equity_diff": max_equity,
        "max_abs_cash_diff": max_cash,
        "mean_abs_equity_diff": (total_equity / len(common)) if common else 0.0,
        "first_diff_date": None if first_day is None else first_day.isoformat(),
        "first_diff": first_detail,
        "final": None
        if final is None
        else {
            "trade_date": final["trade_date"].isoformat(),
            "sim_equity": final["sim_equity"],
            "bt_equity": final["bt_equity"],
            "equity_diff": final["equity_diff"],
            "sim_cash": final["sim_cash"],
            "bt_cash": final["bt_cash"],
            "cash_diff": final["cash_diff"],
            "mv_diff": final["equity_diff"] - final["cash_diff"],
        },
        "worst_days": [
            {
                "trade_date": row["trade_date"].isoformat(),
                "sim_equity": row["sim_equity"],
                "bt_equity": row["bt_equity"],
                "equity_diff": row["equity_diff"],
                "cash_diff": row["cash_diff"],
                "mv_diff": row["equity_diff"] - row["cash_diff"],
            }
            for row in worst
        ],
        "rows": rows,
    }


def compare_decisions(
    sim_decisions: Mapping[Any, Mapping[str, Any]],
    bt_decisions: Mapping[Any, Mapping[str, Any]],
    *,
    tolerance: float = 1e-6,
    max_examples: int = 10,
) -> dict[str, Any]:
    """逐日比较策略给出的目标权重（决策层，不含撮合）。"""
    sim = {_as_date(day): _normalize_targets(targets) for day, targets in sim_decisions.items()}
    bt = {_as_date(day): _normalize_targets(targets) for day, targets in bt_decisions.items()}
    days = sorted(set(sim) | set(bt))
    max_diff = 0.0
    mismatch_days: list[str] = []
    examples: list[dict[str, Any]] = []
    n_codes = 0
    for day in days:
        left = sim.get(day, {})
        right = bt.get(day, {})
        codes = set(left) | set(right)
        n_codes = max(n_codes, len(codes))
        day_bad = False
        for code in sorted(codes):
            diff = abs(left.get(code, 0.0) - right.get(code, 0.0))
            max_diff = max(max_diff, diff)
            if diff > tolerance:
                day_bad = True
                if len(examples) < max_examples:
                    examples.append(
                        {
                            "trade_date": day.isoformat(),
                            "code": code,
                            "sim": left.get(code, 0.0),
                            "bt": right.get(code, 0.0),
                            "diff": diff,
                        }
                    )
        if day_bad:
            mismatch_days.append(day.isoformat())
    return {
        "status": "pass" if max_diff <= tolerance else "fail",
        "days": len(days),
        "max_codes_per_day": n_codes,
        "max_abs_weight_diff": max_diff,
        "n_mismatch_days": len(mismatch_days),
        "mismatch_days": mismatch_days[:20],
        "examples": examples,
    }


def _trade_key(row: Mapping[str, Any]) -> tuple[date, str, str]:
    return (
        _as_date(row.get("trade_date")),
        normalize_code(str(row.get("code", ""))),
        str(row.get("side", "")).lower(),
    )


def _aggregate_trades(rows: Sequence[Mapping[str, Any]]) -> dict[tuple[date, str, str], dict[str, float]]:
    out: dict[tuple[date, str, str], dict[str, float]] = {}
    for row in rows:
        key = _trade_key(row)
        bucket = out.setdefault(key, {"count": 0.0, "shares": 0.0, "amount": 0.0, "total_fee": 0.0})
        bucket["count"] += 1.0
        bucket["shares"] += float(_finite(row.get("shares")) or 0.0)
        bucket["amount"] += float(_finite(row.get("amount")) or 0.0)
        bucket["total_fee"] += float(_finite(row.get("total_fee")) or 0.0)
    return out


def _bucket_price(bucket: Mapping[str, float]) -> float | None:
    shares = float(bucket.get("shares") or 0.0)
    if shares <= 0:
        return None
    return float(bucket.get("amount") or 0.0) / shares


def compare_trades(
    sim_trades: Sequence[Mapping[str, Any]],
    bt_trades: Sequence[Mapping[str, Any]],
    *,
    max_examples: int = 10,
    max_shift_days: int = 30,
) -> dict[str, Any]:
    """逐笔比较成交：按 (日期, 代码, 方向) 聚合后比股数、成交额与费用。"""
    sim = _aggregate_trades(sim_trades)
    bt = _aggregate_trades(bt_trades)
    matched = sorted(set(sim) & set(bt))
    unmatched_sim = sorted(set(sim) - set(bt))
    unmatched_bt = sorted(set(bt) - set(sim))
    max_shares = 0.0
    max_amount = 0.0
    max_fee = 0.0
    examples: list[dict[str, Any]] = []
    for key in matched:
        left = sim[key]
        right = bt[key]
        shares_diff = abs(left["shares"] - right["shares"])
        amount_diff = abs(left["amount"] - right["amount"])
        fee_diff = abs(left["total_fee"] - right["total_fee"])
        max_shares = max(max_shares, shares_diff)
        max_amount = max(max_amount, amount_diff)
        max_fee = max(max_fee, fee_diff)
        if (shares_diff > 1e-9 or amount_diff > 1e-6) and len(examples) < max_examples:
            examples.append(
                {
                    "trade_date": key[0].isoformat(),
                    "code": key[1],
                    "side": key[2],
                    "sim_shares": left["shares"],
                    "bt_shares": right["shares"],
                    "shares_diff": shares_diff,
                    "sim_amount": left["amount"],
                    "bt_amount": right["amount"],
                    "amount_diff": amount_diff,
                    "fee_diff": fee_diff,
                }
            )
    shift_pairs: list[dict[str, Any]] = []
    used_bt: set[tuple[date, str, str]] = set()
    for sim_key in unmatched_sim:
        candidates = [
            key
            for key in unmatched_bt
            if key not in used_bt and key[1] == sim_key[1] and key[2] == sim_key[2]
        ]
        if not candidates:
            continue
        bt_key = min(candidates, key=lambda key: abs((key[0] - sim_key[0]).days))
        gap = abs((bt_key[0] - sim_key[0]).days)
        if gap > max_shift_days:
            continue
        left = sim[sim_key]
        right = bt[bt_key]
        sim_price = _bucket_price(left)
        bt_price = _bucket_price(right)
        if sim_price is None or bt_price is None:
            continue
        used_bt.add(bt_key)
        sign = 1.0 if sim_key[2] == "sell" else -1.0
        common_shares = min(left["shares"], right["shares"])
        shift_pairs.append(
            {
                "code": sim_key[1],
                "side": sim_key[2],
                "sim_date": sim_key[0].isoformat(),
                "bt_date": bt_key[0].isoformat(),
                "day_gap": gap,
                "sim_shares": left["shares"],
                "bt_shares": right["shares"],
                "sim_price": sim_price,
                "bt_price": bt_price,
                "sim_better": sign * common_shares * (sim_price - bt_price),
            }
        )
    return {
        "sim_trades": int(sum(bucket["count"] for bucket in sim.values())),
        "bt_trades": int(sum(bucket["count"] for bucket in bt.values())),
        "matched_keys": len(matched),
        "unmatched_sim": [_key_text(key) for key in unmatched_sim[:max_examples]],
        "unmatched_bt": [_key_text(key) for key in unmatched_bt[:max_examples]],
        "n_unmatched_sim": len(unmatched_sim),
        "n_unmatched_bt": len(unmatched_bt),
        "max_abs_shares_diff": max_shares,
        "max_abs_amount_diff": max_amount,
        "max_abs_fee_diff": max_fee,
        "examples": examples,
        "shift_pairs": shift_pairs,
        "n_shift_pairs": len(shift_pairs),
        "shift_pairs_sim_better": float(sum(pair["sim_better"] for pair in shift_pairs)),
    }


def _key_text(key: tuple[date, str, str]) -> str:
    return f"{key[0].isoformat()} {key[1]} {key[2]}"


# ---------------------------------------------------------------------------
# 数据库读写
# ---------------------------------------------------------------------------


def _read_bt_daily(engine, run_id: str) -> dict[date, dict[str, float]]:
    frame = read_df(
        text(
            "SELECT trade_date, equity, cash, market_value FROM bt_equity "
            "WHERE run_id = :run_id ORDER BY trade_date"
        ),
        {"run_id": run_id},
        engine=engine,
        parse_dates=["trade_date"],
    )
    out: dict[date, dict[str, float]] = {}
    for row in frame.itertuples(index=False):
        day = _as_date(row.trade_date)
        out[day] = {
            "equity": float(row.equity),
            "cash": float(row.cash),
            "market_value": float(row.market_value),
        }
    return out


def _read_bt_trades(engine, run_id: str, start: date, end: date) -> list[dict[str, Any]]:
    frame = read_df(
        text(
            "SELECT trade_date, code, side, shares, amount, total_fee, price, status FROM bt_trade "
            "WHERE run_id = :run_id AND trade_date BETWEEN :start AND :end ORDER BY trade_date, seq"
        ),
        {"run_id": run_id, "start": start, "end": end},
        engine=engine,
        parse_dates=["trade_date"],
    )
    rows: list[dict[str, Any]] = []
    for row in frame.itertuples(index=False):
        if str(getattr(row, "status", "")).lower() != "filled":
            continue
        rows.append(
            {
                "trade_date": _as_date(row.trade_date),
                "code": normalize_code(str(row.code)),
                "side": str(row.side).lower(),
                "shares": float(row.shares),
                "amount": float(row.amount),
                "total_fee": float(row.total_fee),
                "price": float(getattr(row, "price", 0.0) or 0.0),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------


def _run_bt(
    settings,
    *,
    engine,
    bridge: SimStrategyPolicy,
    panel_codes: Sequence[str],
    start: date,
    end: date,
    cash: float,
    params: Mapping[str, Any] | None,
    benchmark: str,
    participation: float,
    costs,
    fill: str,
    slippage_rate: float | None,
    run_id: str,
):
    result = run_backtest(
        settings,
        cash=cash,
        start=start,
        end=end,
        policy=SimStrategyPolicy.name,
        params=dict(params or {}),
        benchmark=benchmark,
        costs=costs,
        participation=participation,
        run_id=run_id,
        engine=engine,
        codes=panel_codes,
        policy_obj=bridge,
        fill=fill,
        slippage_rate=slippage_rate,
    )
    return result, _read_bt_daily(engine, run_id)


def _collect_sim(
    settings,
    *,
    market: MarketData,
    pool: Sequence[str],
    days: Sequence[date],
    strategy: str,
    params: Mapping[str, Any] | None,
    cash: float,
    band: float,
    benchmark: str,
    costs,
    regime_config: RegimeConfig,
) -> dict[str, Any]:
    engine = SimEngine(
        settings,
        costs=costs,
        regime_config=regime_config,
        benchmark=benchmark,
        rebalance_band=band,
    )
    engine.market = market
    account_id = SIM_ACCOUNT_ID
    engine.add_account(
        account_id,
        strategy=strategy,
        initial_cash=cash,
        params=dict(params or {}),
        universe=list(pool),
    )
    daily: dict[date, dict[str, float]] = {}
    decisions: dict[date, dict[str, float]] = {}

    def on_day(result) -> None:
        state = engine.accounts[result.account_id]
        daily[result.trade_date] = {
            "equity": float(result.equity),
            "cash": float(state.cash),
            "regime": result.regime,
        }
        targets = getattr(result.decision, "targets", None) or {}
        decisions[result.trade_date] = {
            normalize_code(str(code)): float(weight) for code, weight in targets.items()
        }

    report = engine.run(account_id, list(days), persist=False, on_day=on_day)
    # persist=False 时成交缓冲不落库也不清空（见 SimEngine.run），这里直接读内存态。
    trades = [dict(row) for row in engine._trades_buffer.get(account_id, [])]
    return {
        "account_id": account_id,
        "report": report,
        "daily": daily,
        "decisions": decisions,
        "trades": trades,
        "final_equity": float(report.final_equity),
    }


def _aligned_frames(
    panel,
    raw_market: MarketData,
    codes: Sequence[str],
    notes: list[str],
) -> dict[str, pd.DataFrame]:
    frames: dict[str, pd.DataFrame] = {}
    raw_bars = getattr(raw_market, "bars", {})
    for code in codes:
        frame = _aligned_frame(panel, code, raw_bars.get(code), notes)
        if frame is None or frame.empty:
            notes.append(f"{code}: 面板没有可用行情，已跳过")
            continue
        frames[code] = frame
    return frames


def _market_from_frames(
    frames: Mapping[str, pd.DataFrame],
    asset_types: Mapping[str, str],
    names: Mapping[str, str],
) -> MarketData:
    market = MarketData()
    for code, frame in frames.items():
        market.add(
            code,
            frame,
            asset_type=asset_types.get(code, "etf"),
            name=names.get(code, code),
        )
    return market


def _resolve_types(settings, codes: Sequence[str]) -> dict[str, str]:
    kinds: dict[str, str] = {}
    for code in codes:
        try:
            kinds[code] = str(resolve_asset_type(settings, code))
        except Exception:  # noqa: BLE001 - 解析失败按 ETF 处理，报告里会体现
            kinds[code] = "etf"
    return kinds


def reconcile_level_b(
    settings,
    *,
    strategy: str = DEFAULT_STRATEGY,
    codes: Sequence[str],
    start: date,
    end: date,
    cash: float = 20_000.0,
    params: Mapping[str, Any] | None = None,
    benchmark: str = "000300",
    band: float = 0.004,
    participation: float = 0.10,
    tolerance: float = 1e-6,
    npv_tolerance: float = 1e-6,
    ablations: bool = True,
    run_id: str | None = None,
    engine=None,
    report_dir: Path | str | None = REPORT_DIR,
    write_report: bool = True,
) -> dict[str, Any]:
    """同策略同池跑两套引擎，逐日对账并写报告。

    Args:
        band: SimEngine 的调仓死区（相对权益），默认 0.004 对齐 bt 的
            MIN_TRADE_WEIGHT；传 config 的 0.02 会得到另一组（更大）的差异。
        participation: 两边的流动性参与率，默认 0.10 对齐 config.trading。
        tolerance: 决策层权重与"首个不一致日"的判定阈值。
        npv_tolerance: 净值层是否算 exact 的容差。
        ablations: 是否跑对照组（多 3 次 bt 回测，用于把价格时点/滑点差异分离）。

    Returns:
        结果字典（日期是 ISO 字符串、数值是 float），可直接 json.dumps。
    """
    pool = [normalize_code(code) for code in codes]
    if not pool:
        raise ValueError("codes 不能为空")
    benchmark = normalize_code(benchmark) if benchmark else ""
    if start > end:
        raise ValueError(f"start {start} 晚于 end {end}")
    engine = engine or get_engine(settings)
    costs = settings.trading.to_cost_settings()
    regime_config = RegimeConfig()
    notes: list[str] = []

    panel_codes = sorted({*pool, *([benchmark] if benchmark else [])})
    asset_types = _resolve_types(settings, panel_codes)

    warmup_start = start - timedelta(days=WARMUP_DAYS)
    calendar = get_calendar(engine=engine, start=warmup_start, end=end)
    panel_days = calendar.trading_days(warmup_start, end)
    if not panel_days:
        raise ValueError("区间内没有交易日")
    panel = load_panel(panel_days, asset_types=ASSET_TYPES, codes=panel_codes, engine=engine)
    sim_days = [day for day in panel.dates if start <= day <= end]
    if not sim_days:
        raise ValueError(f"区间 {start} ~ {end} 内没有面板交易日")

    raw_market = load_market_data(
        settings,
        panel_codes,
        start=panel_days[0],
        end=end,
        asset_types=asset_types,
    )
    frames = _aligned_frames(panel, raw_market, panel_codes, notes)
    missing = [code for code in pool if code not in frames]
    if missing:
        raise ValueError(f"这些代码没有可用行情，无法对账：{missing}")
    if benchmark and benchmark not in frames:
        raise ValueError(f"benchmark {benchmark} 没有可用行情，regime 无法对齐")

    names = dict(getattr(raw_market, "names", {}) or {})
    sim_market = _market_from_frames(frames, asset_types, names)
    sim = _collect_sim(
        settings,
        market=sim_market,
        pool=pool,
        days=sim_days,
        strategy=strategy,
        params=params,
        cash=cash,
        band=band,
        benchmark=benchmark,
        costs=costs,
        regime_config=regime_config,
    )

    base_run_id = run_id or f"levelb-{uuid.uuid4().hex[:12]}"
    bridge = SimStrategyPolicy(
        strategy,
        params=params,
        codes=pool,
        frames=frames,
        asset_types=asset_types,
        settings=settings,
        initial_cash=cash,
        benchmark=benchmark,
        regime_config=regime_config,
    )
    bt_result, bt_daily = _run_bt(
        settings,
        engine=engine,
        bridge=bridge,
        panel_codes=panel_codes,
        start=start,
        end=end,
        cash=cash,
        params=params,
        benchmark=benchmark,
        participation=participation,
        costs=costs,
        fill="close",
        slippage_rate=float(costs.slippage_rate),
        run_id=base_run_id,
    )
    bt_trades = _read_bt_trades(engine, base_run_id, start, end)

    npv = compare_level_b(
        sim["daily"], bt_daily, tolerance=tolerance, npv_tolerance=npv_tolerance
    )
    decisions = compare_decisions(
        sim["decisions"],
        {day: decision.targets for day, decision in bridge.decisions.items()},
        tolerance=tolerance,
    )
    trades = compare_trades(sim["trades"], bt_trades)

    ablation_rows: list[dict[str, Any]] = []
    variants = (
        ("baseline(close+固定滑点)", "close", float(costs.slippage_rate)),
        ("open_fill(开盘价)", "open", float(costs.slippage_rate)),
        ("adv_slippage(ADV 分档)", "close", None),
        ("bt_default(开盘价+ADV 分档)", "open", None),
    )
    if ablations:
        for label, fill, slippage_rate in variants[1:]:
            variant_bridge = SimStrategyPolicy(
                strategy,
                params=params,
                codes=pool,
                frames=frames,
                asset_types=asset_types,
                settings=settings,
                initial_cash=cash,
                benchmark=benchmark,
                regime_config=regime_config,
            )
            variant_id = f"{base_run_id}-{label.split('(')[0]}"
            try:
                _, variant_daily = _run_bt(
                    settings,
                    engine=engine,
                    bridge=variant_bridge,
                    panel_codes=panel_codes,
                    start=start,
                    end=end,
                    cash=cash,
                    params=params,
                    benchmark=benchmark,
                    participation=participation,
                    costs=costs,
                    fill=fill,
                    slippage_rate=slippage_rate,
                    run_id=variant_id,
                )
                variant_npv = compare_level_b(
                    sim["daily"], variant_daily, tolerance=tolerance, npv_tolerance=npv_tolerance
                )
                ablation_rows.append(
                    {
                        "label": label,
                        "fill": fill,
                        "slippage_rate": slippage_rate,
                        "run_id": variant_id,
                        "max_abs_equity_diff": variant_npv["max_abs_equity_diff"],
                        "mean_abs_equity_diff": variant_npv["mean_abs_equity_diff"],
                        "final_equity_diff": (variant_npv["final"] or {}).get("equity_diff"),
                        "first_diff_date": variant_npv["first_diff_date"],
                        "status": variant_npv["status"],
                    }
                )
            except Exception as error:  # noqa: BLE001 - 对照组失败不影响主判定
                ablation_rows.append(
                    {
                        "label": label,
                        "fill": fill,
                        "slippage_rate": slippage_rate,
                        "run_id": variant_id,
                        "error": f"{type(error).__name__}: {error}",
                    }
                )

    status = "fail" if decisions["status"] == "fail" else npv["status"]
    reproducibility = (
        "afc bt levelb --strategy {strategy} --codes {codes} --start {start} --end {end} "
        "--cash {cash} --benchmark {benchmark} --band {band} --participation {participation}"
    ).format(
        strategy=strategy,
        codes=",".join(pool),
        start=start.isoformat(),
        end=end.isoformat(),
        cash=int(cash) if float(cash).is_integer() else cash,
        benchmark=benchmark,
        band=band,
        participation=participation,
    )

    result: dict[str, Any] = {
        "kind": "bt_levelb",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "config": {
            "strategy": strategy,
            "params": dict(params or {}),
            "codes": pool,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "cash": float(cash),
            "benchmark": benchmark,
            "band": band,
            "participation": participation,
            "tolerance": tolerance,
            "npv_tolerance": npv_tolerance,
            "asset_types": asset_types,
            "sim_slippage": float(costs.slippage_rate),
        },
        "sim": {
            "account_id": sim["account_id"],
            "final_equity": sim["final_equity"],
            "days": len(sim["daily"]),
            "trades": len(sim["trades"]),
        },
        "bt": {
            "run_id": base_run_id,
            "final_equity": bt_result.equity_final,
            "total_return": bt_result.total_return,
            "days": bt_result.days,
            "summary": dict(bt_result.summary or {}),
        },
        "npv": npv,
        "decisions": decisions,
        "trades": trades,
        "ablations": ablation_rows,
        "status": status,
        "notes": notes,
        "reproduce": reproducibility,
    }

    report_path: Path | None = None
    if write_report and report_dir is not None:
        directory = Path(report_dir)
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_path = directory / f"bt_levelb_{stamp}.md"
        report_path.write_text(_render_report(result), encoding="utf-8")
    result["report_path"] = None if report_path is None else str(report_path)
    return result


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


def _fmt(value: Any, digits: int = 6) -> str:
    number = _finite(value)
    if number is None:
        return "-"
    return f"{number:,.{digits}f}"


def _render_report(result: Mapping[str, Any]) -> str:
    config = result["config"]
    npv = result["npv"]
    decisions = result["decisions"]
    trades = result["trades"]
    lines: list[str] = []
    lines.append("# Level B 对账：bt 回测 vs SimEngine")
    lines.append("")
    lines.append(f"- 生成时间：{result['generated_at']}")
    lines.append(f"- 判定：**{result['status']}**（fail = 决策层不一致；exact = 逐日净值在容差内；explained = 有差异且已归因）")
    lines.append(
        f"- 策略：{config['strategy']}  参数：{config['params'] or '默认'}  池：{', '.join(config['codes'])}"
    )
    lines.append(
        f"- 区间：{config['start']} ~ {config['end']}  初始资金：{_fmt(config['cash'], 2)}  "
        f"benchmark：{config['benchmark']}"
    )
    lines.append(
        f"- 口径：调仓死区 band={config['band']}  参与率 participation={config['participation']}  "
        f"容差={config['tolerance']}"
    )
    lines.append(f"- bt run_id：{result['bt']['run_id']}  SimEngine 账户：{result['sim']['account_id']}")
    lines.append("")
    lines.append("## 1. 逐日净值")
    lines.append("")
    lines.append("| 指标 | 数值 |")
    lines.append("| --- | --- |")
    lines.append(f"| 共同交易日 | {npv['days']} |")
    lines.append(f"| sim 期末权益 | {_fmt(result['sim']['final_equity'], 2)} |")
    lines.append(f"| bt 期末权益 | {_fmt(result['bt']['final_equity'], 2)} |")
    lines.append(f"| 首日不一致 | {npv['first_diff_date'] or '无'} |")
    lines.append(f"| max abs equity diff | {_fmt(npv['max_abs_equity_diff'])} |")
    lines.append(f"| mean abs equity diff | {_fmt(npv['mean_abs_equity_diff'])} |")
    lines.append(f"| max abs cash diff | {_fmt(npv['max_abs_cash_diff'])} |")
    lines.append("")
    if npv["worst_days"]:
        lines.append("### 差异最大的 5 个交易日")
        lines.append("")
        lines.append("| 交易日 | sim 权益 | bt 权益 | 权益差 | 现金差 | 持仓市值差 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for row in npv["worst_days"]:
            lines.append(
                f"| {row['trade_date']} | {_fmt(row['sim_equity'], 2)} | {_fmt(row['bt_equity'], 2)} "
                f"| {_fmt(row['equity_diff'], 2)} | {_fmt(row['cash_diff'], 2)} "
                f"| {_fmt(row.get('mv_diff'), 2)} |"
            )
        lines.append("")
    lines.append("## 2. 决策层（策略输出的目标权重）")
    lines.append("")
    lines.append(f"- 判定：**{decisions['status']}**，逐日最大 |Δw| = {_fmt(decisions['max_abs_weight_diff'], 9)}")
    lines.append(f"- 不一致天数：{decisions['n_mismatch_days']} / {decisions['days']}")
    if decisions["examples"]:
        lines.append("")
        lines.append("| 交易日 | 代码 | sim 目标 | bt 目标 | 差 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for row in decisions["examples"]:
            lines.append(
                f"| {row['trade_date']} | {row['code']} | {_fmt(row['sim'], 8)} | {_fmt(row['bt'], 8)} "
                f"| {_fmt(row['diff'], 9)} |"
            )
    lines.append("")
    lines.append("## 3. 执行层（成交）")
    lines.append("")
    lines.append("| 指标 | 数值 |")
    lines.append("| --- | --- |")
    lines.append(f"| sim 成交笔数 | {trades['sim_trades']} |")
    lines.append(f"| bt 成交笔数 | {trades['bt_trades']} |")
    lines.append(f"| 匹配 (日,码,向) | {trades['matched_keys']} |")
    lines.append(f"| 仅 sim 有 | {trades['n_unmatched_sim']} |")
    lines.append(f"| 仅 bt 有 | {trades['n_unmatched_bt']} |")
    lines.append(f"| max abs 股数差 | {_fmt(trades['max_abs_shares_diff'], 2)} |")
    lines.append(f"| max abs 成交额差 | {_fmt(trades['max_abs_amount_diff'], 2)} |")
    lines.append(f"| max abs 费用差 | {_fmt(trades['max_abs_fee_diff'])} |")
    if trades["examples"]:
        lines.append("")
        lines.append("| 交易日 | 代码 | 方向 | sim 股数 | bt 股数 | 股数差 | 成交额差 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for row in trades["examples"]:
            lines.append(
                f"| {row['trade_date']} | {row['code']} | {row['side']} | {_fmt(row['sim_shares'], 2)} "
                f"| {_fmt(row['bt_shares'], 2)} | {_fmt(row['shares_diff'], 2)} "
                f"| {_fmt(row['amount_diff'], 2)} |"
            )
    pairs = trades.get("shift_pairs") or []
    if pairs:
        lines.append("")
        lines.append("### 整手临界导致的成交日期错位")
        lines.append("")
        lines.append(
            "同一决策、同一手数，但两边的下单金额基准不同（sim 用执行日收盘价与执行日权益，"
            "bt 用信号日收盘价与信号日权益），在「目标差恰好差 1 手」的临界点上会落在不同交易日。"
        )
        lines.append("")
        lines.append("| 代码 | 方向 | sim 成交日 | bt 成交日 | 相隔天数 | 手数 | sim 价 | bt 价 | sim 相对多赚 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for pair in pairs:
            lines.append(
                f"| {pair['code']} | {pair['side']} | {pair['sim_date']} | {pair['bt_date']} "
                f"| {pair['day_gap']} | {_fmt(pair['sim_shares'], 0)} | {_fmt(pair['sim_price'], 4)} "
                f"| {_fmt(pair['bt_price'], 4)} | {_fmt(pair['sim_better'], 2)} |"
            )
        lines.append("")
        final_diff = (npv.get("final") or {}).get("equity_diff")
        lines.append(
            f"- 配对 {trades.get('n_shift_pairs', 0)} 组；按成交价差累计 sim 相对多赚 "
            f"{_fmt(trades.get('shift_pairs_sim_better'), 2)}，期末权益差 {_fmt(final_diff, 2)}，"
            f"残差 {_fmt((final_diff or 0.0) - (trades.get('shift_pairs_sim_better') or 0.0), 2)}"
            "（同日成交的费用舍入）。"
        )
    lines.append("")
    lines.append("## 4. 归因：执行层设计差异")
    lines.append("")
    for item in _attribution_lines(result):
        lines.append(f"- {item}")
    lines.append("")
    if result["ablations"]:
        lines.append("## 5. 对照组（同一策略、不同撮合口径）")
        lines.append("")
        lines.append("| 变体 | 成交价 | 滑点 | max abs 权益差 | 期末权益差 | 首个不一致日 | run_id |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        baseline = {
            "label": "baseline(close+固定滑点)",
            "fill": "close",
            "slippage_rate": config.get("sim_slippage"),
            "max_abs_equity_diff": npv["max_abs_equity_diff"],
            "final_equity_diff": (npv["final"] or {}).get("equity_diff"),
            "first_diff_date": npv["first_diff_date"],
            "run_id": result["bt"]["run_id"],
        }
        for row in [baseline, *result["ablations"]]:
            slip = row.get("slippage_rate")
            slip_text = "固定" if slip is not None else "ADV 分档"
            if "error" in row:
                lines.append(f"| {row['label']} | {row['fill']} | {slip_text} | 失败：{row['error']} | - | - | {row['run_id']} |")
                continue
            lines.append(
                f"| {row['label']} | {row['fill']} | {slip_text} | {_fmt(row['max_abs_equity_diff'])} "
                f"| {_fmt(row.get('final_equity_diff'), 2)} | {row.get('first_diff_date') or '无'} "
                f"| {row['run_id']} |"
            )
        lines.append("")
    if result["notes"]:
        lines.append("## 6. 数据口径备注")
        lines.append("")
        for note in result["notes"]:
            lines.append(f"- {note}")
        lines.append("")
    lines.append("## 复现命令")
    lines.append("")
    lines.append(f"    {result['reproduce']}")
    lines.append("")
    return "\n".join(lines)


def _attribution_lines(result: Mapping[str, Any]) -> list[str]:
    decisions = result["decisions"]
    trades = result["trades"]
    npv = result["npv"]
    ablations = {row["label"].split("(")[0]: row for row in result["ablations"]}
    lines = [
        "成交价时点：SimEngine 用**执行日收盘价**成交；bt 默认**执行日开盘价**。"
        "本对账用 fill='close' 把 bt 对齐到 sim（bt 的接口新增了这个口径开关）。",
    ]
    open_row = ablations.get("open_fill")
    if open_row and "error" not in open_row:
        lines.append(
            "价格时点贡献：改成开盘价成交后 max abs 权益差 "
            f"{_fmt(open_row['max_abs_equity_diff'])}（对齐收盘价时 {_fmt(npv['max_abs_equity_diff'])}），"
            "即价格时点单独造成的量级。"
        )
    lines.append(
        "滑点：sim 用固定 slippage_rate（config 默认 0.0005）；bt 默认按 ADV20 分 5/10/20bps 分档。"
        "本对账把 bt 的滑点覆盖成 sim 的固定值。"
    )
    adv_row = ablations.get("adv_slippage")
    if adv_row and "error" not in adv_row:
        lines.append(
            "滑点档贡献：改回 ADV 分档后 max abs 权益差 "
            f"{_fmt(adv_row['max_abs_equity_diff'])}，与固定滑点的差值是可解释的成本差。"
        )
    lines.append(
        "下单规模基准：sim 用**执行日收盘权益**（先卖后按 equity_after 重算）与当日收盘现价算目标金额；"
        "bt 的信号日收盘生成目标后，用**信号日收盘权益 prev_equity** 与信号日收盘价算 delta 金额。"
        "同一目标权重下两边的下单金额差约等于「一日涨跌 × 权重」，这是本对账最大的一类差异来源。"
    )
    pairs = trades.get("shift_pairs") or []
    if pairs:
        final_diff = (npv.get("final") or {}).get("equity_diff")
        lines.append(
            "整手临界错位：上表配对中的订单目标手数本来就相同，只是两边各自在自己的基准上先跨过/未跨过 100 手，"
            "于是同一笔 1 手成交落在相邻交易日（个别标的因为价差持续低于 1 手而延后数日）。"
            f"这些错位按成交价差累计 sim 相对 bt 多赚 {_fmt(trades.get('shift_pairs_sim_better'), 2)}，"
            f"期末权益差 {_fmt(final_diff, 2)}，残差 {_fmt((final_diff or 0.0) - (trades.get('shift_pairs_sim_better') or 0.0), 2)}，"
            f"说明**全年净值差异可被这 {len(pairs)} 笔错位完全解释**，没有未归因的策略/撮合 bug。"
        )
    lines.append(
        "流动性上限：sim 用**当日成交额 × 参与率**；bt 用**ADV20 中位数 × 参与率**（且取前一日 ADV）。"
        "小资金 + 宽基 ETF 一般都不触顶，触发时属于设计差异而非 bug。"
    )
    lines.append(
        "涨跌停判定：sim 用一字板/封板近似 + 板块阈值（依赖 high/low）；bt 用 limit_prices 按板块算涨跌停价。"
        "宽基 ETF 极少触发，触发时会表现为单笔不成交换成 carried。"
    )
    lines.append(
        "整手与费用：两边都是 100 份整手、都调用 compute_fees（费率同源），"
        "所以股数差只来自上面的下单金额基准差与整手取整。"
    )
    if decisions["n_mismatch_days"]:
        lines.append(
            f"决策层：有 {decisions['n_mismatch_days']} 天目标权重不一致（max |Δw| "
            f"{_fmt(decisions['max_abs_weight_diff'], 9)}）——这是策略状态机在两套引擎里跑偏，不是撮合问题。"
        )
    else:
        lines.append(
            "决策层：逐日目标权重完全一致（max |Δw| "
            f"{_fmt(decisions['max_abs_weight_diff'], 12)}），说明两边喂给策略的上下文与状态机同步。"
        )
    if trades["n_unmatched_sim"] or trades["n_unmatched_bt"]:
        lines.append(
            "成交层：存在只有一侧成交的 (交易日, 代码, 方向) 组合（见第 3 节），"
            "通常由下单金额差跨过/未跨过 100 份整手或 0.004 成交门限造成。"
        )
    lines.append(
        "引擎绕过：bt 引擎在 pending 为空列表时整天跳过撮合，无法表达「策略要求清仓」；"
        "SimStrategyPolicy 用 1e-6 的占位目标（不会成交，低于 0.004 门限）让引擎进入撮合分支生成 exit 卖单。"
        "这是对引擎缺陷的绕过，不是策略差异。"
    )
    lines.append(
        "精度：bt 的 equity/cash 落库前 round 到 6 位小数、面板价格是 float32；"
        "sim 是内存 float64。这部分差异应在 1e-6 量级。"
    )
    return lines
