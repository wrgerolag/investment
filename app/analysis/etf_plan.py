"""ETF 轮动组合的条件单计划：把回测策略翻译成可以照着挂单的报告。

设计约束：

1. 目标权重直接来自 `app.bt.policy`（与回测同一份代码），不允许"回测 K=5、
   实盘手填 K=3"的口径漂移。
2. 只出报告和条件单参数，**不自动下单**：动作、目标权重、整手股数、触发价、
   限价、止损价都写清楚，由用户在自己的券商终端挂单。
3. 模型组合状态存 `data/etf/model_state.json`（权益、现金、持仓、建仓日/价）。
   只有 `--commit` 才把本次目标写成新状态，不加只预览。
4. `--save` 把可执行动作写 `trade_plan(kind="etf")`，与股票计划共用台账，
   Web 与 `afc track` 都能看到。

口径提醒：信号用决策日收盘，成交按**次日开盘**（回测与实盘同一假设），所以
报告里的"限价"是次日挂单价，不是当日价。
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
from loguru import logger

from app.analysis.indicators import atr_latest
from app.analysis.prices import load_bars
from app.bt.panel import load_panel
from app.bt.policy import make_policy
from app.bt.portfolio import build_targets
from app.bt.rules import limit_pct
from app.bt.universe import UniverseSpec, load_instruments, pit_universe
from app.config import AppSettings, load_settings
from app.data.calendar import get_calendar
from app.db import get_engine, transaction, upsert
from app.models import trade_plan

PLAN_KIND = "etf"
ETF_LOT = 100
PLAN_TTL_DAYS = 7
DEFAULT_STOP_MULTIPLE = 1.5
ATR_PERIOD = 14
CASH_BUFFER = 0.002
STATE_PATH = Path("data/etf/model_state.json")
DEFAULT_POLICY = "etf_rotation_dynamic"
DEFAULT_BENCHMARK = "510300"
DEFAULT_MODEL_EQUITY = 100_000.0
# 余额宝/货币基金的参考年化：防御腿（国债 ETF）一手装不下时，空闲现金按这个口径计息。
DEFAULT_CASH_YIELD = 0.015
# 一手金额太大、买不起就该直接当现金的国债/短债 ETF。
DEFENSIVE_CODES: frozenset[str] = frozenset(
    {"511010", "511260", "511360", "511090", "511520"}
)
# 默认参数 = 2026-11-25 严格验证后的结构（见 data/reports/bt_dsr_upgrade_20261125.md）：
# 动态 K + weekly 调仓 + breadth 闸门（全市场宽度替代单指数 MA200）+ 国债防御腿 + 黄金 sleeve。
# alt_weight 取预登记选参得到的 0.20；权重敏感性曲线表明更高权重在样本内夏普更高，
# 但那主要由 2015-2024 黄金牛市贡献，不作为默认值。
DEFAULT_PARAMS: dict[str, Any] = {
    "buffer_mult": 1.5,
    "min_hold_days": 5,
    "swap_gap": 1.2,
    "vol_target": 0.15,
    "gate_mode": "breadth",
    "breadth_lo": 0.35,
    "breadth_hi": 0.65,
    "defensive_code": "511010",
    "defensive_weight": 0.8,
    #: bond = 闸门转空时买国债 ETF；cash = 防御腿放余额宝（不买国债）。
    #: 2 万账户买 1 手 511010 就占 70%，现金腿可精确按 80% 配置、且无整手约束。
    "defensive_mode": "cash",
    "alt_code": "518880",
    "alt_weight": 0.20,
}
# 场外替代：场内 1 手装不下目标金额时的退路。联接基金/场外指数基金 10 元起购，
# 但不能挂场内条件单、没有日线数据，所以只出现在报告建议里，不写进 trade_plan，
# 模拟仓也只跟场内成交（用 ETF 收盘价给联接基金估值会凭空造出可交易性）。
OTC_FALLBACKS: dict[str, dict[str, Any]] = {
    "511010": {
        "code": "001512",
        "name": "易方达中债3-5年期国债指数",
        "min_amount": 10.0,
        "note": "国债ETF国泰没有场外联接基金，用同类的场外国债指数基金替代（3-5 年久期）",
    },
    "511260": {
        "code": "001512",
        "name": "易方达中债3-5年期国债指数",
        "min_amount": 10.0,
        "note": "十年国债ETF国泰没有联接基金，用场外国债指数基金替代（久期更短）",
    },
    "511360": {
        "code": "007116",
        "name": "华宝政金债债券A",
        "min_amount": 10.0,
        "note": "短融ETF海富通没有联接基金，用场外短债/政金债指数基金替代",
    },
    "518880": {
        "code": "000216",
        "name": "华安黄金ETF联接A",
        "min_amount": 10.0,
        "note": "黄金ETF华安的场外联接基金，10 元起购",
    },
}


def _round_tick(price: float, tick: float = 0.001) -> float:
    """按 ETF 最小变动单位取整（场内 ETF/LOF 是 0.001 元）。"""
    if not math.isfinite(price) or price <= 0:
        return 0.0
    return round(price / tick) * tick


def _lot_shares(weight: float, equity: float, price: float, *, lot: int = ETF_LOT) -> int:
    """按目标权重算整手股数（向下取整，宁少不多）。"""
    if weight <= 0 or equity <= 0 or price <= 0:
        return 0
    raw = weight * equity / price
    return int(max(0, math.floor(raw / lot) * lot))


@dataclass
class ModelHolding:
    code: str
    shares: int
    entry_date: date
    entry_price: float
    score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "shares": self.shares,
            "entry_date": self.entry_date.isoformat(),
            "entry_price": round(self.entry_price, 4),
            "score": round(self.score, 4),
        }

    @classmethod
    def from_dict(cls, code: str, data: dict[str, Any]) -> ModelHolding:
        raw_date = data.get("entry_date")
        entry = date.fromisoformat(raw_date) if raw_date else date.today()
        return cls(
            code=code,
            shares=int(data.get("shares") or 0),
            entry_date=entry,
            entry_price=float(data.get("entry_price") or 0.0),
            score=float(data.get("score") or 0.0),
        )


@dataclass
class ModelState:
    """模型组合的账本（不是券商真实持仓）。"""

    equity: float = 0.0
    cash: float = 0.0
    as_of: date | None = None
    updated_at: str | None = None
    holdings: dict[str, ModelHolding] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "equity": round(self.equity, 2),
            "cash": round(self.cash, 2),
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "updated_at": self.updated_at,
            "holdings": {code: h.to_dict() for code, h in sorted(self.holdings.items())},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ModelState:
        raw_date = data.get("as_of")
        as_of = date.fromisoformat(raw_date) if raw_date else None
        holdings = {
            code: ModelHolding.from_dict(code, item)
            for code, item in (data.get("holdings") or {}).items()
        }
        return cls(
            equity=float(data.get("equity") or 0.0),
            cash=float(data.get("cash") or 0.0),
            as_of=as_of,
            updated_at=data.get("updated_at"),
            holdings=holdings,
        )

    @classmethod
    def load(cls, path: Path | str = STATE_PATH) -> ModelState:
        p = Path(path)
        if not p.exists():
            return cls()
        try:
            return cls.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as exc:  # 状态文件坏了不能当成空仓
            raise ValueError(f"模型组合状态文件无法解析：{p}（{exc}）") from exc

    def save(self, path: Path | str = STATE_PATH) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.updated_at = datetime.now().isoformat(timespec="seconds")
        p.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return p


def effective_equity(
    settings: AppSettings | None = None, *, state_path: Path | str | None = None
) -> float:
    """模型组合的记账权益：**有状态用状态，没有才用预算**。

    为什么不能永远用预算：模型组合一旦 `--commit` 过，`state.equity` 就是它自己的
    权益（含浮亏与已实现损益）。继续用预算会让报告里的可用现金被高估，
    并与模拟仓/实际账户分叉——用户看到「权益 20,000」而账户只有 19,410。

    首次运行（还没有状态文件）才回落到设置页的 ETF 预算，避免按默认 10 万
    算出买不起的整手股数（那正是 2026-11-25 修过的另一个坑）。
    """
    state = ModelState.load(state_path or STATE_PATH)
    if (state.equity or 0.0) > 0:
        return float(state.equity)
    if settings is not None:
        budget = float(getattr(settings.budget, "effective_etf_equity", 0.0) or 0.0)
        if budget > 0:
            return budget
    return DEFAULT_MODEL_EQUITY


@dataclass
class EtfAction:
    """一条可挂单的动作。"""

    code: str
    name: str
    action: str  # buy/add/reduce/exit/hold
    current_shares: int
    target_shares: int
    weight: float
    score: float
    ref_price: float
    prev_close: float
    entry_trigger: float
    entry_limit: float
    stop_price: float
    stop_basis: str
    atr: float | None = None
    atr_pct: float | None = None
    reasons: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    blocked: str = ""
    fallback: dict[str, Any] | None = None

    @property
    def delta_shares(self) -> int:
        return int(self.target_shares - self.current_shares)

    @property
    def shares_to_trade(self) -> int:
        return abs(self.delta_shares)

    @property
    def amount(self) -> float:
        return round(self.shares_to_trade * self.ref_price, 2)

    @property
    def tradable(self) -> bool:
        return not self.blocked and self.action in ("buy", "add", "reduce", "exit") and self.delta_shares != 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "action": self.action,
            "current_shares": self.current_shares,
            "target_shares": self.target_shares,
            "delta_shares": self.delta_shares,
            "weight": round(self.weight, 4),
            "score": round(self.score, 3),
            "ref_price": round(self.ref_price, 4),
            "prev_close": round(self.prev_close, 4),
            "entry_trigger": round(self.entry_trigger, 4),
            "entry_limit": round(self.entry_limit, 4),
            "stop_price": round(self.stop_price, 4),
            "stop_basis": self.stop_basis,
            "atr": round(self.atr, 4) if self.atr else None,
            "atr_pct": round(self.atr_pct, 4) if self.atr_pct else None,
            "amount": self.amount,
            "reasons": self.reasons,
            "risks": self.risks,
            "blocked": self.blocked,
            "fallback": self.fallback,
        }


@dataclass
class EtfPlanReport:
    as_of: date
    policy: str
    equity: float
    cash: float
    gate: str
    regime: str
    gross: float
    k_target: int | None
    universe_size: int
    actions: list[EtfAction]
    notes: list[str] = field(default_factory=list)
    state_path: str = str(STATE_PATH)
    state_existed: bool = False
    rebalance_day: bool = True
    next_rebalance: date | None = None
    daily: bool = False
    cash_parking: dict[str, Any] | None = None
    #: 防御腿里被改成现金（余额宝）的权重；0 = 仍持有国债 ETF。
    defensive_cash_weight: float = 0.0

    @property
    def buys(self) -> list[EtfAction]:
        return [a for a in self.actions if a.action in ("buy", "add")]

    @property
    def sells(self) -> list[EtfAction]:
        return [a for a in self.actions if a.action in ("reduce", "exit")]

    @property
    def holds(self) -> list[EtfAction]:
        return [a for a in self.actions if a.action == "hold"]

    @property
    def no_action_today(self) -> bool:
        return not self.buys and not self.sells

    @property
    def fallbacks(self) -> list[EtfAction]:
        # 想买但场内一手装不下、报告里给了场外替代的动作。
        return [a for a in self.actions if a.fallback]

    @property
    def fallback_amount(self) -> float:
        return sum(
            float(a.fallback.get("amount") or 0.0) for a in self.fallbacks if a.fallback
        )

    @property
    def headline(self) -> str:
        parts: list[str] = []
        if self.sells:
            parts.append(f"卖出 {len(self.sells)} 笔")
        if self.buys:
            parts.append(f"买入/加仓 {len(self.buys)} 笔")
        if self.fallbacks:
            parts.append(
                f"场外替代 {len(self.fallbacks)} 笔（约 {self.fallback_amount:,.0f} 元）"
            )
        if not parts:
            # 无买卖不等于空仓：非调仓日会继续持有。标题必须说清楚，
            # 否则「今日无操作 + 闲置现金计息」会被读成「已经清仓」。
            holding = [a for a in self.actions if a.target_shares > 0]
            bits: list[str] = []
            if holding:
                bits.append(f"继续持有 {len(holding)} 只")
            if self.cash_parking and float(self.cash_parking.get("amount") or 0.0) > 0:
                bits.append("闲置现金按余额宝/货币基金计息")
            if bits:
                return "今日无操作：" + "，".join(bits)
            return "今日无操作"
        if self.sells or self.buys:
            return "今日操作：" + "，".join(parts)
        return "今日无场内操作：" + "，".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "policy": self.policy,
            "equity": round(self.equity, 2),
            "cash": round(self.cash, 2),
            "cash_parking": self.cash_parking,
            "defensive_cash_weight": round(self.defensive_cash_weight, 4),
            "fallbacks": [
                {
                    "code": a.code,
                    "fallback_code": (a.fallback or {}).get("code"),
                    "fallback_name": (a.fallback or {}).get("name"),
                    "amount": (a.fallback or {}).get("amount"),
                }
                for a in self.fallbacks
            ],
            "fallback_amount": round(self.fallback_amount, 2),
            "gate": self.gate,
            "regime": self.regime,
            "gross": round(self.gross, 4),
            "k_target": self.k_target,
            "universe_size": self.universe_size,
            "holdings_after": {
                a.code: a.target_shares for a in self.actions if a.target_shares > 0
            },
            "actions": [a.to_dict() for a in self.actions],
            "notes": self.notes,
            "state_path": self.state_path,
            "state_existed": self.state_existed,
            "rebalance_day": self.rebalance_day,
            "next_rebalance": self.next_rebalance.isoformat() if self.next_rebalance else None,
            "daily": self.daily,
            "no_action_today": self.no_action_today,
            "headline": self.headline,
        }


def _clamp_stop(stop: float, ref_price: float, code: str, as_of: date) -> float:
    """止损不能低于当日跌停价，否则条件单永远不可能触发。"""
    pct = limit_pct(code, "etf", as_of)
    if pct <= 0:
        return _round_tick(stop)
    lower = ref_price * (1.0 - pct)
    return _round_tick(max(stop, lower * 1.001))


def resolve_daily_mode(
    policy_obj: Any,
    panel: Any,
    i: int,
    *,
    upcoming: Sequence[date] | None = None,
) -> tuple[bool, date | None]:
    """判断决策日是否调仓日，并给出下一次调仓日（每日报告用）。

    panel 通常截止到决策日，而周频/月频策略靠“下一天是否同一周/月”判断，
    最后一天会被误判成调仓日。传入 upcoming（决策日之后的交易日）即可修正。
    """
    checker = getattr(policy_obj, "is_rebalance_day", None)
    dates = list(getattr(panel, "dates", []))
    if not callable(checker):
        return True, None
    future = [d for d in (upcoming or []) if not dates or d > dates[-1]]
    all_dates = dates + future
    probe = SimpleNamespace(dates=all_dates)
    try:
        is_rebalance = bool(checker(probe, i))
        for j in range(i + 1, len(all_dates)):
            if bool(checker(probe, j)):
                return is_rebalance, all_dates[j]
        return is_rebalance, None
    except Exception:  # noqa: BLE001 - 自定义策略可能依赖 panel 其他字段
        is_rebalance = bool(checker(panel, i))
        for j in range(i + 1, len(dates)):
            if bool(checker(panel, j)):
                return is_rebalance, dates[j]
        return is_rebalance, None


def _policy_state(policy_obj: Any, i: int) -> tuple[float, str]:
    """读策略当日闸门与制度标签（非调仓日也要披露，便于判断风险）。"""
    gate_arr = getattr(policy_obj, "_gate", None)
    gate = float(gate_arr[i]) if gate_arr is not None and i < len(gate_arr) else 0.0
    reasons = getattr(policy_obj, "_gate_reason", None)
    regime = str(reasons[i]) if reasons is not None and i < len(reasons) else ""
    return gate, regime


def build_hold_actions(
    *,
    as_of: date,
    holdings: dict[str, int],
    prices: dict[str, float],
    prev_prices: dict[str, float],
    names: dict[str, str],
    scores: dict[str, float],
    atrs: dict[str, float | None],
    equity: float,
    stop_multiple: float = DEFAULT_STOP_MULTIPLE,
) -> list[EtfAction]:
    """非调仓日：只维护现有持仓与保护止损，绝不产生买卖。"""
    rows: list[EtfAction] = []
    for code in sorted(holdings):
        shares = int(holdings.get(code) or 0)
        if shares <= 0:
            continue
        ref = float(prices.get(code) or 0.0)
        prev = float(prev_prices.get(code) or ref)
        atr = atrs.get(code)
        risks: list[str] = []
        if ref <= 0:
            weight = 0.0
            stop = 0.0
            basis = "缺少决策日收盘价，无法给止损"
            risks.append("缺价：请手动核对该标的的止损位")
        else:
            weight = shares * ref / equity if equity > 0 else 0.0
            if atr:
                stop = _clamp_stop(ref - stop_multiple * atr, ref, code, as_of)
                basis = f"持仓保护止损：ATR({ATR_PERIOD})x{stop_multiple:g}"
            else:
                stop = _round_tick(ref * 0.93)
                basis = "持仓保护止损：缺少 ATR，按 -7% 兜底"
                risks.append("ATR 不可用，止损用 -7% 兜底，波动大的品种要手动放宽")
        rows.append(
            EtfAction(
                code=code,
                name=names.get(code, code),
                action="hold",
                current_shares=shares,
                target_shares=shares,
                weight=float(weight),
                score=float(scores.get(code) or 0.0),
                ref_price=ref,
                prev_close=prev,
                entry_trigger=_round_tick(ref),
                entry_limit=_round_tick(ref),
                stop_price=stop,
                stop_basis=basis,
                atr=atr,
                atr_pct=(atr / ref) if (atr and ref > 0) else None,
                reasons=["非调仓日：维持现有持仓，只更新保护止损"],
                risks=risks,
            )
        )
    return rows



def _otc_fallback(
    code: str,
    weight: float,
    equity: float,
    *,
    lot_cost: float,
    reason: str,
) -> dict[str, Any] | None:
    """场内一手买不起时给场外替代建议（10 元起购，不能挂场内条件单）。"""
    spec = OTC_FALLBACKS.get(code)
    if not spec or weight <= 0 or equity <= 0:
        return None
    amount = round(weight * equity, 2)
    min_amount = float(spec.get("min_amount") or 10.0)
    if amount < min_amount:
        return None
    return {
        "code": spec["code"],
        "name": spec["name"],
        "amount": amount,
        "min_amount": min_amount,
        "note": spec.get("note", ""),
        "reason": reason,
        "lot_cost": round(lot_cost, 2),
    }

def cash_parking_summary(
    equity: float,
    actions: Sequence[EtfAction],
    yield_rate: float = DEFAULT_CASH_YIELD,
    *,
    defensive_cash: bool = False,
) -> dict[str, Any] | None:
    # 空闲现金按余额宝/货币基金计息的口径摘要（回测收益里没有这部分）。
    invested = sum(
        a.target_shares * a.ref_price
        for a in actions
        if a.target_shares > 0 and a.ref_price > 0
    )
    idle = max(0.0, float(equity) - invested)
    if idle < 1.0:
        return None
    blocked_defensive = [a.code for a in actions if a.blocked and a.code in DEFENSIVE_CODES]
    if defensive_cash:
        note = (
            "防御腿按余额宝/货币基金计息（主动选择现金腿，不买场内国债 ETF）；"
            "回测没有计入这笔收益，实盘会略高于回测。"
        )
    elif blocked_defensive:
        note = (
            "防御腿（国债 ETF）一手装不下，这部分现金按余额宝/货币基金计息，"
            "不再强求买场内国债 ETF。回测没有计入这笔收益，实盘会略高于回测。"
        )
    else:
        note = (
            "空闲现金按余额宝/货币基金计息（T+0 可取）。回测没有计入这笔收益，"
            "实盘会略高于回测。"
        )
    rate = float(yield_rate)
    return {
        "amount": round(idle, 2),
        "annual_yield": round(rate, 6),
        "daily_income": round(idle * rate / 365.0, 2),
        "monthly_income": round(idle * rate / 12.0, 2),
        "blocked_defensive": blocked_defensive,
        "note": note,
    }


def build_actions(
    *,
    as_of: date,
    targets: list[Any],
    holdings: dict[str, int],
    prices: dict[str, float],
    prev_prices: dict[str, float],
    names: dict[str, str],
    scores: dict[str, float],
    atrs: dict[str, float | None],
    adv20: dict[str, float | None],
    equity: float,
    cash: float,
    participation: float = 0.05,
    stop_multiple: float = DEFAULT_STOP_MULTIPLE,
    lot: int = ETF_LOT,
    cash_yield: float = DEFAULT_CASH_YIELD,
) -> list[EtfAction]:
    """把目标权重翻成整手股数与条件单价格（纯函数，便于单测）。

    现金约束按"先卖后买"处理：卖出的回款计入可用现金，买入按权重从大到小
    分配；不足一手的买入直接记为 blocked，不硬凑。
    """
    desired: dict[str, float] = {}
    for t in targets:
        desired[str(t.code)] = max(desired.get(str(t.code), 0.0), float(t.weight))

    codes = sorted(set(desired) | set(holdings))
    rows: list[EtfAction] = []
    for code in codes:
        ref = float(prices.get(code) or 0.0)
        prev = float(prev_prices.get(code) or ref)
        weight = float(desired.get(code, 0.0))
        current = int(holdings.get(code) or 0)
        name = names.get(code, code)
        score = float(scores.get(code) or 0.0)
        atr = atrs.get(code)
        risks: list[str] = []
        reasons: list[str] = []
        blocked = ""
        fallback: dict[str, Any] | None = None

        if ref <= 0:
            blocked = "缺少决策日收盘价，无法计算股数"
            target_shares = current
        else:
            target_shares = _lot_shares(weight, equity, ref, lot=lot)
            cap_amount = adv20.get(code)
            if target_shares > 0 and cap_amount and cap_amount > 0:
                cap_shares = int((participation * float(cap_amount)) // (ref * lot) * lot)
                if cap_shares < target_shares:
                    risks.append(
                        f"容量上限：按 5% ADV20 最多 {cap_shares} 股"
                        f"（目标 {target_shares} 股），已削减"
                    )
                    target_shares = max(0, cap_shares)
            if target_shares == 0 and weight > 0 and current == 0:
                # 目标金额低于 1 手（如 1 万本金的 80% 国债 = 8,000 元 < 1 手 14,141 元）
                blocked = (
                    f"目标权重 {weight:.1%} 约 {weight * equity:,.0f} 元，"
                    f"不足 1 手（约 {ref * lot:,.0f} 元）"
                )
                if code in DEFENSIVE_CODES:
                    # 防御腿整手装不下时不强推场外债基：这部分现金按余额宝/货币基金计息。
                    blocked += f"；按余额宝/货币基金现金计息（参考年化 {cash_yield:.2%}）"
                else:
                    fallback = _otc_fallback(
                        code, weight, equity, lot_cost=ref * lot, reason=blocked
                    )
        # 卖出先回款
        if target_shares < current and ref > 0:
            cash += (current - target_shares) * ref

        rows.append(
            EtfAction(
                code=code,
                name=name,
                action="hold",
                current_shares=current,
                target_shares=target_shares,
                weight=weight,
                score=score,
                ref_price=ref,
                prev_close=prev,
                entry_trigger=0.0,
                entry_limit=0.0,
                stop_price=0.0,
                stop_basis="",
                atr=atr,
                atr_pct=(atr / ref) if (atr and ref > 0) else None,
                reasons=reasons,
                risks=risks,
                blocked=blocked,
                fallback=fallback,
            )
        )

    # 买入按目标权重大到小分配现金
    for row in sorted(rows, key=lambda r: r.weight, reverse=True):
        delta = row.target_shares - row.current_shares
        if delta <= 0:
            continue
        if row.blocked:
            row.target_shares = row.current_shares
            continue
        limit = _round_tick(row.ref_price * 1.003)
        unit_cost = limit * (1.0 + CASH_BUFFER)
        affordable = int(cash // (unit_cost * ETF_LOT) * ETF_LOT) if unit_cost > 0 else 0
        if affordable < delta:
            row.target_shares = row.current_shares + max(0, affordable)
            if row.target_shares <= row.current_shares:
                row.blocked = f"可用现金 {cash:,.0f} 元不足 1 手（约 {unit_cost * ETF_LOT:,.0f} 元）"
                row.fallback = _otc_fallback(
                    row.code, row.weight, equity,
                    lot_cost=unit_cost * ETF_LOT, reason=row.blocked,
                )
                row.target_shares = row.current_shares
                continue
            row.risks.append("受可用现金约束，已按能买得起的整手数削减")
        cash -= (row.target_shares - row.current_shares) * unit_cost

    # 动作与条件单价格
    for row in rows:
        if row.blocked:
            row.action = "hold"
            continue
        delta = row.target_shares - row.current_shares
        if row.ref_price <= 0:
            row.action = "hold"
            continue
        if delta > 0:
            row.action = "buy" if row.current_shares == 0 else "add"
            row.entry_trigger = _round_tick(row.ref_price)
            row.entry_limit = _round_tick(row.ref_price * 1.003)
            if row.atr:
                stop = row.entry_limit - stop_multiple * row.atr
                row.stop_basis = f"ATR({ATR_PERIOD})×{stop_multiple:g}（买入价下方）"
            else:
                stop = row.entry_limit * 0.95
                row.stop_basis = "缺少 ATR，按买入价 −5% 兜底"
                row.risks.append("ATR 不可用，止损用 5% 固定比例，波动大的品种要手动放宽")
            row.stop_price = _clamp_stop(stop, row.ref_price, row.code, as_of)
            row.reasons.append("策略目标权重进入组合（信号见同目录回测报告）")
        elif delta < 0:
            row.action = "exit" if row.target_shares <= 0 else "reduce"
            row.entry_trigger = _round_tick(row.ref_price * 0.997)
            row.entry_limit = _round_tick(row.ref_price * 0.99)
            row.stop_price = 0.0
            row.stop_basis = "卖出计划不适用买入止损/止盈"
            row.reasons.append(
                "掉出目标组合" if row.target_shares <= 0 else "目标权重下调，按差额减仓"
            )
        else:
            row.action = "hold"
            row.entry_trigger = _round_tick(row.ref_price)
            row.entry_limit = _round_tick(row.ref_price)
            if row.atr:
                row.stop_price = _clamp_stop(
                    row.ref_price - stop_multiple * row.atr, row.ref_price, row.code, as_of
                )
                row.stop_basis = f"持仓保护止损：ATR({ATR_PERIOD})×{stop_multiple:g}"
            else:
                row.stop_price = _round_tick(row.ref_price * 0.93)
                row.stop_basis = "持仓保护止损：缺少 ATR，按 −7% 兜底"

    order = {"exit": 0, "reduce": 1, "buy": 2, "add": 3, "hold": 4}
    return sorted(rows, key=lambda r: (order.get(r.action, 9), -r.weight, r.code))


def _benchmark_close(panel: Any) -> pd.Series | None:
    try:
        if DEFAULT_BENCHMARK in panel.close.columns:
            series = panel.close[DEFAULT_BENCHMARK].dropna()
            return series if len(series) else None
    except (AttributeError, KeyError):
        return None
    return None


def _load_atr(settings: AppSettings, code: str, as_of: date) -> tuple[float | None, Any]:
    """取单只 ETF 的 ATR（面板只有收盘价，必须回库拿日内高低点）。"""
    start = as_of - timedelta(days=120)
    try:
        bars, _meta = load_bars(
            code, "etf", start=start, end=as_of, adjust="none", engine=get_engine(settings)
        )
    except Exception as exc:  # 个券取不到不能拖垮整张计划
        logger.warning(f"[ETF 计划] {code} 行情读取失败：{exc}")
        return None, None
    if bars is None or len(bars) < 20 or "high" not in bars.columns or "low" not in bars.columns:
        return None, bars
    value = atr_latest(bars["high"], bars["low"], bars["close"], ATR_PERIOD)
    return value, bars


def build_etf_plan(
    settings: AppSettings | None = None,
    *,
    as_of: date | None = None,
    equity: float | None = None,
    cash: float | None = None,
    policy: str = DEFAULT_POLICY,
    params: dict[str, Any] | None = None,
    state_path: Path | str | None = None,
    participation: float = 0.05,
    stop_multiple: float = DEFAULT_STOP_MULTIPLE,
    cash_yield: float | None = None,
    daily: bool = False,
    engine: Any = None,
) -> EtfPlanReport:
    """生成决策日的 ETF 组合条件单计划。

    daily=True 时按回测口径区分调仓日/非调仓日：非调仓日不产生买卖，
    只输出现有持仓与保护止损（避免把"今天没到调仓日"误读成"清仓"）。
    """
    settings = settings or load_settings()
    engine = engine or get_engine(settings)
    if cash_yield is None:
        cash_yield = float(getattr(settings.etf_plan, "cash_yield", DEFAULT_CASH_YIELD))
    today = date.today()
    calendar = get_calendar(
        engine,
        start=(as_of or today) - timedelta(days=40),
        end=(as_of or today) + timedelta(days=20),
    )
    if as_of is None:
        days = [d for d in calendar.trading_days(today - timedelta(days=40), today) if d <= today]
        if not days:
            raise ValueError("最近 40 天没有交易日，无法生成计划")
        as_of = days[-1]
    if not calendar.is_trading_day(as_of):
        raise ValueError(f"{as_of} 不是交易日，请指定最近的交易日")

    start = as_of - timedelta(days=800)
    days = calendar.trading_days(start, as_of)
    panel = load_panel(days, asset_types=("etf",), engine=engine)
    if not len(panel.dates):
        raise ValueError("ETF 面板为空：先跑 afc data-fill / afc sync")
    last = panel.dates[-1]
    if last < as_of:
        raise ValueError(
            f"ETF 面板最新只到 {last}，落后决策日 {as_of}："
            "先补齐行情（afc data-fill / afc sync）再生成计划"
        )
    i = panel.day_index[as_of]

    instruments = load_instruments(("etf",), engine=engine)
    universe = pit_universe(panel, instruments, UniverseSpec(), anomalies=None)
    if policy == DEFAULT_POLICY:
        params = {**DEFAULT_PARAMS, **(params or {})}
    policy_obj = make_policy(policy, params)
    policy_obj.prepare(panel, universe, _benchmark_close(panel), themes=None)

    state_file = Path(state_path) if state_path else STATE_PATH
    state = ModelState.load(state_file)
    used_default_equity = False
    if equity is None:
        equity = state.equity if (state.equity or 0.0) > 0 else None
    if equity is None:
        equity = DEFAULT_MODEL_EQUITY
        used_default_equity = True
    if equity <= 0:
        raise ValueError("组合权益必须大于 0（--equity）")

    raw_row = panel.raw_close.iloc[i]
    prev_row = panel.raw_close.iloc[i - 1]
    prices = {str(c): float(raw_row.get(c)) for c in panel.codes if pd.notna(raw_row.get(c))}
    prev_prices = {str(c): float(prev_row.get(c)) for c in panel.codes if pd.notna(prev_row.get(c))}
    names = {
        str(row.code): str(row.name or row.code)
        for row in instruments.itertuples(index=False)
        if getattr(row, "code", None)
    }
    holdings = {code: int(h.shares) for code, h in state.holdings.items() if h.shares > 0}
    if cash is None:
        mv = sum(shares * prices.get(code, 0.0) for code, shares in holdings.items())
        cash = max(0.0, equity - mv)
        if state.holdings and state.cash > 0 and abs(state.equity - equity) < 1.0:
            cash = state.cash

    positions = {
        code: SimpleNamespace(
            code=code,
            shares=float(shares),
            entry_date=state.holdings[code].entry_date if code in state.holdings else as_of,
            entry_price=state.holdings[code].entry_price if code in state.holdings else prices.get(code, 0.0),
            asset_type="etf",
            score=state.holdings[code].score if code in state.holdings else 0.0,
        )
        for code, shares in holdings.items()
    }

    upcoming = calendar.trading_days(as_of + timedelta(days=1), as_of + timedelta(days=20))
    is_rebalance, next_rebalance = resolve_daily_mode(
        policy_obj, panel, i, upcoming=upcoming
    )
    universe_size = int(universe.on(as_of).sum()) if hasattr(universe, "on") else 0

    if daily and not is_rebalance:
        gate_value, regime = _policy_state(policy_obj, i)
        hold_atrs: dict[str, float | None] = {}
        for code in holdings:
            hold_atrs[code], _bars = _load_atr(settings, code, as_of)
        actions = build_hold_actions(
            as_of=as_of,
            holdings=holdings,
            prices=prices,
            prev_prices=prev_prices,
            names=names,
            scores={
                code: float(state.holdings[code].score) if code in state.holdings else 0.0
                for code in holdings
            },
            atrs=hold_atrs,
            equity=equity,
            stop_multiple=stop_multiple,
        )
        notes = [
            f"gate={round(gate_value, 4)}",
            "非调仓日：本策略周频换仓，今天只维护持仓与保护止损，不做买卖",
        ]
        if next_rebalance is not None:
            notes.append(f"下一次调仓日：{next_rebalance.isoformat()}（信号取该日收盘）")
        if gate_value <= 0.0 and holdings:
            notes.append("闸门已转空：按回测口径要等调仓日才清仓，是否提前减仓请自行决定")
        if str((params or {}).get("defensive_mode", "bond")) == "cash":
            notes.append("防御腿口径：现金（余额宝计息），调仓日不再买国债 ETF")
        if used_default_equity:
            notes.append(
                f"首次运行：未给 --equity 且无状态文件，"
                f"按默认模型权益 {DEFAULT_MODEL_EQUITY:,.0f} 元初始化"
            )
        notes.append("模型组合状态文件：" + str(state_file))
        return EtfPlanReport(
            as_of=as_of,
            policy=policy,
            equity=equity,
            cash=cash,
            gate=str(round(gate_value, 4)),
            regime=regime,
            gross=float(sum(a.weight for a in actions)),
            k_target=len(holdings),
            universe_size=universe_size,
            actions=actions,
            notes=notes,
            state_path=str(state_file),
            state_existed=state_file.exists(),
            rebalance_day=False,
            next_rebalance=next_rebalance,
            daily=daily,
            cash_parking=cash_parking_summary(
                equity,
                actions,
                cash_yield,
                defensive_cash=str((params or {}).get("defensive_mode", "bond")) == "cash",
            ),
        )

    plan = policy_obj.plan(panel, universe, i, equity=equity, positions=positions)
    # 防御腿现金化：闸门转空时策略给的是「80% 国债 ETF」。2 万账户买 1 手
    # 511010 就占 70%，配不平 80%；cash 模式直接把这部分留作现金（余额宝计息），
    # 不生成买入单。已有国债持仓不会进 targets，因此会被卖出转为现金。
    defensive_mode = str((params or {}).get("defensive_mode", "bond"))
    defense_cash_weight = 0.0
    if defensive_mode == "cash" and plan.sleeves:
        kept = []
        for sleeve in plan.sleeves:
            if sleeve.name == "defense":
                defense_cash_weight += float(getattr(sleeve, "gross_budget", 0.0) or 0.0)
                continue
            kept.append(sleeve)
        plan.sleeves = kept
    targets = build_targets(plan, panel, i, equity, liquidity_participation=participation)
    adv_row = panel.adv20.iloc[i]
    adv20 = {str(c): float(adv_row.get(c)) for c in panel.codes if pd.notna(adv_row.get(c))}
    atrs: dict[str, float | None] = {}
    for code in {str(t.code) for t in targets} | set(holdings):
        atrs[code], _bars = _load_atr(settings, code, as_of)

    actions = build_actions(
        as_of=as_of,
        targets=targets,
        holdings=holdings,
        prices=prices,
        prev_prices=prev_prices,
        names=names,
        scores={str(t.code): float(t.score) for t in targets},
        atrs=atrs,
        adv20=adv20,
        equity=equity,
        cash=cash,
        participation=participation,
        stop_multiple=stop_multiple,
    )
    score_by_code = {str(t.code): float(t.score) for t in targets}
    raw_notes = plan.notes or {}
    if defense_cash_weight > 0 and isinstance(raw_notes, dict):
        # 策略层仍会记 defensive=511010；报告层已改为现金腿，notes 必须同步，
        # 否则读者会以为还在买国债 ETF。
        raw_notes = dict(raw_notes)
        raw_notes.pop("defensive_code", None)
        raw_notes["defensive"] = "cash"
        raw_notes["defensive_cash_weight"] = round(defense_cash_weight, 4)
        # 策略的 gross 仍含被移除的国债腿；报告口径应为实际目标仓位。
        raw_notes["gross"] = round(float(sum(t.weight for t in targets)), 4)
    if isinstance(raw_notes, dict):
        notes = []
        for key, value in raw_notes.items():
            if isinstance(value, float):
                value = round(value, 4)
            notes.append(f"{key}={value}")
    else:
        notes = [str(x) for x in raw_notes]
    if defense_cash_weight > 0:
        notes.append(
            f"防御腿 {defense_cash_weight:.0%} 改为现金：不买国债 ETF，"
            "按余额宝/货币基金计息（T+0 可取）"
        )
    notes.append(f"决策日收盘信号，成交按次日开盘；共 {len(targets)} 只目标持仓")
    if daily:
        notes.append("调仓日：以下是本次目标组合与次日条件单")
        if next_rebalance is not None:
            notes.append(f"下一次调仓日：{next_rebalance.isoformat()}")
    elif not is_rebalance:
        notes.append(
            "注意：今天不是周频调仓日；本命令仍按当日信号出计划，与回测口径不同，"
            "每天看操作请用 afc etf daily"
        )
    if used_default_equity:
        notes.append(
            f"首次运行：未给 --equity 且无状态文件，"
            f"按默认模型权益 {DEFAULT_MODEL_EQUITY:,.0f} 元初始化"
        )
    notes.append("模型组合状态文件：" + str(state_file))
    gate_value = raw_notes.get("gate", "") if isinstance(raw_notes, dict) else ""
    report = EtfPlanReport(
        as_of=as_of,
        policy=policy,
        equity=equity,
        cash=cash,
        gate=str(gate_value),
        regime=str(plan.regime or ""),
        gross=float(sum(t.weight for t in targets)),
        k_target=len(targets),
        universe_size=max(universe_size, len(targets)),
        actions=actions,
        notes=notes,
        state_path=str(state_file),
        state_existed=state_file.exists(),
        rebalance_day=is_rebalance,
        next_rebalance=next_rebalance,
        daily=daily,
        defensive_cash_weight=defense_cash_weight,
    )
    for action in report.actions:
        action.reasons.append(f"score={score_by_code.get(action.code, 0.0):.2f}")
    report.cash_parking = cash_parking_summary(
        equity, actions, cash_yield, defensive_cash=defense_cash_weight > 0
    )
    return report


def render_report(report: EtfPlanReport) -> list[str]:
    """渲染成人能照着挂单的文本。"""
    lines = [
        f"ETF 轮动组合条件单  决策日 {report.as_of.isoformat()}",
        f"  策略 {report.policy}   闸门 {report.gate or '-'}   状态 {report.regime or '-'}",
        f"  组合权益 {report.equity:,.2f} 元   可用现金 {report.cash:,.2f} 元"
        f"   目标仓位 {report.gross:.0%}   {report.k_target} 只",
    ]
    if report.daily:
        lines.insert(1, f"  {report.headline}")
        if not report.rebalance_day:
            lines.append("  口径：非调仓日（周频换仓），只维护持仓与保护止损")
    if report.defensive_cash_weight > 0:
        rate = float((report.cash_parking or {}).get("annual_yield") or 0.0)
        tail = f"，按 {rate:.2%} 计息" if rate > 0 else ""
        lines.append(
            f"  防御腿 {report.defensive_cash_weight:.0%} → 余额宝/货币基金"
            f"（不买国债 ETF{tail}）"
        )
    if report.cash_parking:
        cp = report.cash_parking
        lines.append(
            f"  闲置现金 {cp['amount']:,.2f} 元按余额宝/货币基金计息"
            f"（参考年化 {cp['annual_yield']:.2%}，每天约 {cp['daily_income']:,.2f} 元）"
        )
    if report.notes:
        for note in report.notes:
            lines.append(f"  · {note}")
    lines.append("")
    if not report.actions:
        lines.append("今日无操作：当前空仓，也没有需要买入的目标（不挂单）。")
        if report.next_rebalance is not None:
            lines.append(
                f"下一次调仓日：{report.next_rebalance.isoformat()}（当天收盘后出新的目标）"
            )
        return lines

    hold_title = "继续持有"
    if report.daily and not report.rebalance_day:
        hold_title = "继续持有（今日不交易，只维护保护止损）"
    blocked_rows = [a for a in report.actions if a.blocked]
    for title, items in (
        ("卖出（先处理，回款才能买）", report.sells),
        ("买入/加仓", report.buys),
        ("未执行（想买但不足 1 手，可看场外替代）", blocked_rows),
        (hold_title, [a for a in report.holds if not a.blocked]),
    ):
        if not items:
            continue
        lines.append(title)
        for a in items:
            head = (
                f"  {a.code} {a.name}  {a.action:<6}  现价 {a.ref_price:.3f}  "
                f"现持 {a.current_shares} 股 → 目标 {a.target_shares} 股"
            )
            if a.action in ("buy", "add"):
                head += f"（{a.delta_shares:+d} 股，约 {a.amount:,.0f} 元，权重 {a.weight:.1%}）"
            elif a.action in ("reduce", "exit"):
                head += f"（{a.delta_shares:+d} 股，约 {a.amount:,.0f} 元）"
            lines.append(head)
            if a.action in ("buy", "add"):
                lines.append(
                    f"     条件单：次日开盘买入，触发/限价 {a.entry_trigger:.3f} /"
                    f" {a.entry_limit:.3f}；止损 {a.stop_price:.3f}（{a.stop_basis}）"
                )
            elif a.action in ("reduce", "exit"):
                lines.append(
                    f"     条件单：次日开盘卖出，触发/限价 {a.entry_trigger:.3f} /"
                    f" {a.entry_limit:.3f}"
                )
            elif a.stop_price > 0 and a.stop_basis:
                lines.append(f"     保护止损 {a.stop_price:.3f}（{a.stop_basis}）")
            for risk in a.risks:
                lines.append(f"     注意：{risk}")
            if a.blocked:
                lines.append(f"     未执行：{a.blocked}")
            if a.fallback:
                fb = a.fallback
                lines.append(
                    f"     场外替代：{fb['code']} {fb['name']} 申购约 {fb['amount']:,.0f} 元"
                    f"（{fb['min_amount']:.0f} 元起，T+1 按净值确认，不能用场内条件单）"
                )
                if fb.get("note"):
                    lines.append(f"      说明：{fb['note']}")
        lines.append("")
    lines.append("执行口径：信号在决策日收盘后生成；回测假设次日开盘成交，因此限价按次日可成交区间给。")
    lines.append("T+1：当天买入的份额当天不能卖；止损单请在买入成交后再挂。")
    lines.append("本报告不自动下单，也不代表投资建议；挂单前请核对券商里的真实持仓与资金。")
    if report.daily:
        lines.append(f"今日结论：{report.headline}")
        if report.next_rebalance is not None:
            lines.append(
                f"下一次调仓日：{report.next_rebalance.isoformat()}（周频；当天收盘后出新的目标）"
            )
    return lines


def write_daily_report(
    report: EtfPlanReport, *, out_dir: Path | str = Path("data/reports")
) -> Path:
    """把每日操作报告写成 markdown（调度任务与 CLI 共用，空仓也写）。"""
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"etf_daily_{report.as_of.isoformat()}.md"
    body = render_report(report)
    md = [
        f"# ETF 每日操作报告 · {report.as_of.isoformat()}",
        "",
        f"> {report.headline}",
    ]
    if report.cash_parking:
        cp = report.cash_parking
        md.append(
            f"> 闲置现金 {cp['amount']:,.0f} 元按余额宝/货币基金计息"
            f"（参考年化 {cp['annual_yield']:.2%}，每天约 {cp['daily_income']:,.2f} 元）"
        )
    md += [
        "",
        "~~~text",
        *body,
        "~~~",
        "",
        "---",
        "",
        "*由 ashare-fund-copilot 生成；数据来自本地库，不自动下单。*",
        "",
    ]
    path.write_text("\n".join(md), encoding="utf-8")
    return path


def _plan_extras(action: EtfAction) -> list[str]:
    # 落库时给台账补一句可执行的备注（场外替代 / 现金计息）。
    if action.fallback:
        fb = action.fallback
        return [
            f"场外替代：{fb['code']} {fb['name']} 申购约 {fb['amount']:,.0f} 元（场内 1 手不足）"
        ]
    if action.blocked and action.code in DEFENSIVE_CODES:
        return [
            f"未执行：{action.blocked}；这部分现金按余额宝/货币基金计息，资金够了再考虑"
        ]
    return []


def save_etf_plan(settings: AppSettings, report: EtfPlanReport) -> int:
    """把可执行动作写入 `trade_plan`（kind=etf），并入统一台账。"""
    rows: list[dict[str, Any]] = []
    for a in report.actions:
        executable = a.action in ("buy", "add", "reduce", "exit")
        if executable and a.delta_shares == 0:
            continue
        # 「继续持有」也要落库：这份表同时是目标组合的账本，模拟仓跟单要读完整
        # 权重。只写有成交的行，会让下一次跟单把没写进去的持仓当成「目标 0」卖掉。
        # 但持有行不带触发价，否则台账回放会把它当成一条新的买入推荐。
        rows.append(
            {
                "plan_date": report.as_of,
                "kind": PLAN_KIND,
                "code": a.code,
                "name": a.name,
                "asset_type": "etf",
                "action": a.action,
                "last_price": a.ref_price,
                "entry_trigger": a.entry_trigger if executable else None,
                "entry_limit": a.entry_limit if executable else None,
                "stop_price": a.stop_price,
                "stop_basis": a.stop_basis or None,
                "holding_mode": "trading",
                "entry_style": "market" if a.action in ("reduce", "exit") else "breakout",
                "shares": a.shares_to_trade,
                "amount": a.amount if executable else 0.0,
                "weight": a.weight,
                "score": a.score,
                "reasons_json": json.dumps(
                    a.reasons + _plan_extras(a),
                    ensure_ascii=False,
                ),
                "risks_json": json.dumps(a.risks, ensure_ascii=False),
                "blocked": a.blocked or None,
                "expires_on": report.as_of + timedelta(days=PLAN_TTL_DAYS),
                "status": (
                    ("pending" if a.tradable else "rejected")
                    if executable
                    else ("rejected" if a.blocked else "hold")
                ),
            }
        )
    if not rows:
        return 0
    with transaction(get_engine(settings)) as conn:
        upsert(trade_plan, rows, ["plan_date", "kind", "code"], conn=conn)
    logger.info(f"[ETF 计划] 落库 {len(rows)} 条（决策日 {report.as_of}）")
    return len(rows)


def commit_state(report: EtfPlanReport, *, state_path: Path | str | None = None) -> Path:
    """把本次目标写成新的模型组合状态（只在 --commit 时调用）。"""
    path = Path(state_path) if state_path else Path(report.state_path)
    previous = ModelState.load(path) if path.exists() else ModelState()
    holdings: dict[str, ModelHolding] = {}
    market_value = 0.0
    for a in report.actions:
        if a.target_shares <= 0 or a.ref_price <= 0:
            continue
        old = previous.holdings.get(a.code)
        if old is not None and a.target_shares >= old.shares and a.action in ("add", "hold") and a.delta_shares >= 0:
            entry_date, entry_price = old.entry_date, old.entry_price
        elif old is not None and a.action == "reduce":
            entry_date, entry_price = old.entry_date, old.entry_price
        else:
            entry_date, entry_price = report.as_of, a.entry_limit or a.ref_price
        holdings[a.code] = ModelHolding(
            code=a.code,
            shares=int(a.target_shares),
            entry_date=entry_date,
            entry_price=float(entry_price),
            score=a.score,
        )
        market_value += a.target_shares * a.ref_price
    state = ModelState(
        equity=round(report.equity, 2),
        cash=round(max(0.0, report.equity - market_value), 2),
        as_of=report.as_of,
        holdings=holdings,
    )
    return state.save(path)


__all__ = [
    "DEFAULT_CASH_YIELD",
    "DEFAULT_POLICY",
    "DEFENSIVE_CODES",
    "ETF_LOT",
    "EtfAction",
    "EtfPlanReport",
    "ModelHolding",
    "ModelState",
    "OTC_FALLBACKS",
    "PLAN_KIND",
    "STATE_PATH",
    "build_actions",
    "build_etf_plan",
    "build_hold_actions",
    "cash_parking_summary",
    "commit_state",
    "effective_equity",
    "render_report",
    "resolve_daily_mode",
    "save_etf_plan",
    "write_daily_report",
]
