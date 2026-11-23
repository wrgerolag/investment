"""条件单跟单（E 账户）：把系统自己给出的推荐拿去纸面执行。

用户诉求
--------
「自动在前一天采用你的条件单推荐，第二天我打开程序更新数据后自动根据条件单
操作」——不投真钱也要能试出策略可用与否、短板在哪。

与既有两条路径的分工
--------------------
* `app/sim/engine.py` 的 A/B/C/D 账户跑的是**策略目标权重**，不读 `trade_plan`；
* `app/analysis/plan_tracking.py` 把条件单按后续行情**回放**，没有现金、T+1、
  整手约束，也没有权益曲线；
* 本模块是第三条：把 `trade_plan` 的条件单**冻结成单据**，在模拟账户里按
  真实约束逐日撮合。成交/持仓/权益仍走既有 sim 五张表，所以模拟仓页、台账页、
  绩效对比、双口径收益率对 E 账户自动生效。

口径同源
--------
触发与出场判定逐条对齐 `plan_tracking.track_one` / `_track_structured`：
回调买入看最低价、跳空低开按开盘价、基金按净值、止损优先于止盈、
跳空穿越止损按开盘价（更差）、跳空高开止盈按开盘价（更好）。
差别只有两处，都是"模拟仓必须更真实"的方向：
  1. 出场要过 `OrderGuard`（T+1 可卖、整手、涨跌停、停牌、现金），会被拒；
  2. 收益率按**真实现金流**算，不用回放那种"分档加权等效结算价"。

设计文档：docs/sim-advice-follow-design-2026-11-17.md
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from loguru import logger
from sqlalchemy import text

from app.config import AdviceFollowSettings, AppSettings, normalize_code
from app.db import get_engine, read_df, transaction, upsert
from app.models import sim_advice_order, sim_decision, sim_position, sim_trade
from app.sim.broker import MIN_TRADE_AMOUNT, MarketSnapshot

#: 注册表里的策略名（引擎据此走条件单分支，而不是目标权重分支）
ADVICE_STRATEGY = "advice-follow"

#: 已平仓样本量低于此值时明确披露"不足以判定策略可用"（与 OOS 披露口径一致）
MIN_CLOSED_SAMPLE = 30

#: 拒单分类：把"策略价格给得不现实"与"账户规模不够"分开计数
REJECT_CLASSES: dict[str, str] = {
    "cash_lot": "资金/整手/最小金额",
    "t1": "T+1 可卖限制",
    "limit_board": "涨跌停/停牌（日线近似判定）",
    "position_cap": "仓位/持仓数上限",
    "limit_price": "限价未满足",
    "other": "其他",
}

#: 单据状态里"还活着"的两种（占用标的与持仓数额度）
ACTIVE_STATUSES = ("pending", "filled")

#: 出场方式 -> 单据结局（与 plan_tracking 的 outcome 命名一致）
EXIT_OUTCOMES: dict[str, str] = {
    "stop": "stopped",
    "tier": "taken_profit",
    "trailing": "trailing_exit",
    "time_stop": "time_stop",
}

#: 单据状态 / 结局的中文标签：CLI 与前端共用同一份，避免两处各写一套译名
STATUS_LABELS: dict[str, str] = {
    "pending": "在挂（未触发）",
    "filled": "已成交（持仓中）",
    "closed": "已平仓",
    "expired": "过期作废",
    "cancelled": "已撤销",
}

OUTCOME_LABELS: dict[str, str] = {
    "not_filled": "从未触发",
    "duplicate": "同标的已有在挂单",
    "stopped": "止损离场",
    "taken_profit": "止盈离场",
    "trailing_exit": "移动止损离场",
    "time_stop": "持有到期离场",
}

#: 落库时允许更新的列。**冻结参数不在其中**——采纳后条件单参数不可变，
#: 这是"可复现"的前提（trade_plan 之后再改也不影响已冻结的单）。
_STATE_COLS = (
    "status", "outcome", "target_amount", "fill_date", "fill_price", "filled_shares",
    "cost_basis", "tier", "effective_stop", "running_max", "bars_held",
    "remaining_fraction", "resolve_date", "resolve_price", "realized_pct",
    "realized_amount", "fees", "reject_count", "last_reject_reason",
    "last_eval_date", "notes",
)


# ---------------------------------------------------------------------------
# 纯函数：条件单参数解析
# ---------------------------------------------------------------------------


def _parse_json(value: Any) -> Any:
    if not value:
        return None
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return None


def _num(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result else None  # NaN -> None


def effective_tiers(exit_rules_json: Any, take_profit_json: Any) -> list[dict[str, Any]]:
    """把止盈规则统一成阶梯 `[{price, sell_fraction, stop_after, label}]`。

    两种来源：
      * `exit_rules_json`（F01 结构化阶梯）：原样用，含每档卖出比例与保本位移；
      * 只有 `take_profit_json` 的旧计划：**退化为首档全平**，与
        `plan_tracking.track_one` 的旧计划口径一致（它只取 `items[0].price`
        并且一次全平）。现有 7 条计划都是这种，退化事实会写进单据 notes。
    """
    rules = _parse_json(exit_rules_json)
    tiers: list[dict[str, Any]] = []
    if isinstance(rules, list):
        for item in rules:
            if not isinstance(item, dict):
                continue
            price = _num(item.get("price"))
            if not price or price <= 0:
                continue
            tiers.append(
                {
                    "price": price,
                    "sell_fraction": max(0.0, min(1.0, _num(item.get("sell_fraction")) or 0.0)),
                    "stop_after": _num(item.get("stop_after")),
                    "label": str(item.get("label") or f"第{len(tiers) + 1}档"),
                }
            )
    if tiers:
        return tiers
    legacy = _parse_json(take_profit_json)
    if isinstance(legacy, list) and legacy:
        first = legacy[0] if isinstance(legacy[0], dict) else {}
        price = _num(first.get("price"))
        if price and price > 0:
            return [
                {
                    "price": price,
                    "sell_fraction": 1.0,
                    "stop_after": None,
                    "label": str(first.get("label") or "首档止盈（旧计划全平）"),
                }
            ]
    return []


def trailing_distance_of(trailing_json: Any, holding_mode: str) -> float | None:
    """吊灯离场距离；长期持有模式不启用（与 `track_plans` 的 M-3 口径一致）。"""
    if str(holding_mode or "") == "long_term":
        return None
    payload = _parse_json(trailing_json)
    if not isinstance(payload, dict) or not payload.get("enabled", True):
        return None
    distance = _num(payload.get("distance"))
    return distance if distance and distance > 0 else None


def classify_reject(reason: str) -> str:
    """把拒单原因归到诊断桶里（纯函数，关键词来自 OrderGuard 的原文）。"""
    text_reason = str(reason or "")
    if "限价未满足" in text_reason:
        return "limit_price"
    if "T+1" in text_reason or "无可卖份额" in text_reason or "可卖份数为 0" in text_reason:
        return "t1"
    if "涨停" in text_reason or "跌停" in text_reason or "无行情" in text_reason or "停牌" in text_reason:
        return "limit_board"
    if "持仓数上限" in text_reason or "仓位上限" in text_reason or "单标的上限" in text_reason:
        return "position_cap"
    if (
        "现金不足" in text_reason or "不足 1 手" in text_reason or "不足 0.01" in text_reason
        or "目标金额过小" in text_reason or "成交金额过小" in text_reason
        or "最小交易金额" in text_reason
    ):
        return "cash_lot"
    return "other"


# ---------------------------------------------------------------------------
# 单据
# ---------------------------------------------------------------------------


@dataclass
class AdviceOrder:
    """一张冻结的条件单（内存态 + 可落库）。

    `exit_rules` 是**生效阶梯**（由 `effective_tiers` 从冻结的 JSON 推导），
    落库只存原始 JSON，恢复时重新推导——避免两份真相漂移。
    """

    account_id: str
    plan_id: int
    plan_date: date
    code: str
    kind: str = "stock"
    name: str = ""
    asset_type: str = "stock"
    entry_trigger: float | None = None
    entry_limit: float | None = None
    stop_price: float | None = None
    take_profit_json: str | None = None
    exit_rules_json: str | None = None
    trailing_distance: float | None = None
    max_holding_days: int | None = None
    stop_confirm: str = "intraday"
    stop_confirm_buffer: float = 0.003
    plan_weight: float | None = None
    plan_shares: float | None = None
    plan_amount: float | None = None
    expires_on: date | None = None
    holding_mode: str = ""
    # ---- 生命周期 ----
    status: str = "pending"
    outcome: str | None = None
    target_amount: float | None = None
    fill_date: date | None = None
    fill_price: float | None = None
    filled_shares: float = 0.0
    cost_basis: float | None = None
    tier: int = 0
    effective_stop: float | None = None
    running_max: float | None = None
    bars_held: int = 0
    remaining_fraction: float = 1.0
    resolve_date: date | None = None
    resolve_price: float | None = None
    realized_pct: float | None = None
    realized_amount: float | None = None
    fees: float = 0.0
    reject_count: int = 0
    last_reject_reason: str | None = None
    last_eval_date: date | None = None
    notes: str = ""
    id: int | None = None
    #: 生效止盈阶梯（不落库，由冻结 JSON 推导）
    tiers: list[dict[str, Any]] = field(default_factory=list)

    @property
    def is_fund(self) -> bool:
        return self.asset_type == "fund" or self.kind == "fund"

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    def refresh_tiers(self) -> None:
        self.tiers = effective_tiers(self.exit_rules_json, self.take_profit_json)

    def to_row(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "plan_id": self.plan_id,
            "plan_date": self.plan_date,
            "kind": self.kind,
            "code": self.code,
            "name": self.name,
            "asset_type": self.asset_type,
            "entry_trigger": self.entry_trigger,
            "entry_limit": self.entry_limit,
            "stop_price": self.stop_price,
            "take_profit_json": self.take_profit_json,
            "exit_rules_json": self.exit_rules_json,
            "trailing_distance": self.trailing_distance,
            "max_holding_days": self.max_holding_days,
            "stop_confirm": self.stop_confirm,
            "stop_confirm_buffer": self.stop_confirm_buffer,
            "plan_weight": self.plan_weight,
            "plan_shares": self.plan_shares,
            "plan_amount": self.plan_amount,
            "expires_on": self.expires_on,
            "holding_mode": self.holding_mode or None,
            "status": self.status,
            "outcome": self.outcome,
            "target_amount": self.target_amount,
            "fill_date": self.fill_date,
            "fill_price": self.fill_price,
            "filled_shares": self.filled_shares,
            "cost_basis": self.cost_basis,
            "tier": self.tier,
            "effective_stop": self.effective_stop,
            "running_max": self.running_max,
            "bars_held": self.bars_held,
            "remaining_fraction": self.remaining_fraction,
            "resolve_date": self.resolve_date,
            "resolve_price": self.resolve_price,
            "realized_pct": self.realized_pct,
            "realized_amount": self.realized_amount,
            "fees": self.fees,
            "reject_count": self.reject_count,
            "last_reject_reason": self.last_reject_reason,
            "last_eval_date": self.last_eval_date,
            "notes": self.notes,
        }

    def to_dict(self) -> dict[str, Any]:
        """给 API/CLI 的展示态（日期转 ISO，附生效阶梯与拒单分类）。"""
        row = self.to_row()
        for key in ("plan_date", "expires_on", "fill_date", "resolve_date", "last_eval_date"):
            value = row.get(key)
            row[key] = value.isoformat() if isinstance(value, date) else value
        row["tiers"] = self.tiers
        row["reject_class"] = classify_reject(self.last_reject_reason or "") if self.last_reject_reason else None
        row["reject_class_label"] = REJECT_CLASSES.get(row["reject_class"] or "", None)
        return row


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    if hasattr(value, "date"):
        return value.date()
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def order_from_row(row: dict[str, Any]) -> AdviceOrder:
    """库行 -> 单据（SQLite 镜像回读的日期是字符串，这里统一强转）。"""
    order = AdviceOrder(
        id=int(row["id"]) if row.get("id") is not None else None,
        account_id=str(row["account_id"]),
        plan_id=int(row["plan_id"]),
        plan_date=_as_date(row["plan_date"]) or date.today(),
        code=str(row["code"]),
        kind=str(row.get("kind") or "stock"),
        name=str(row.get("name") or ""),
        asset_type=str(row.get("asset_type") or "stock"),
        entry_trigger=_num(row.get("entry_trigger")),
        entry_limit=_num(row.get("entry_limit")),
        stop_price=_num(row.get("stop_price")),
        take_profit_json=row.get("take_profit_json"),
        exit_rules_json=row.get("exit_rules_json"),
        trailing_distance=_num(row.get("trailing_distance")),
        max_holding_days=int(row["max_holding_days"]) if row.get("max_holding_days") is not None else None,
        stop_confirm=str(row.get("stop_confirm") or "intraday"),
        stop_confirm_buffer=_num(row.get("stop_confirm_buffer")) or 0.0,
        plan_weight=_num(row.get("plan_weight")),
        plan_shares=_num(row.get("plan_shares")),
        plan_amount=_num(row.get("plan_amount")),
        expires_on=_as_date(row.get("expires_on")),
        holding_mode=str(row.get("holding_mode") or ""),
        status=str(row.get("status") or "pending"),
        outcome=row.get("outcome"),
        target_amount=_num(row.get("target_amount")),
        fill_date=_as_date(row.get("fill_date")),
        fill_price=_num(row.get("fill_price")),
        filled_shares=_num(row.get("filled_shares")) or 0.0,
        cost_basis=_num(row.get("cost_basis")),
        tier=int(row.get("tier") or 0),
        effective_stop=_num(row.get("effective_stop")),
        running_max=_num(row.get("running_max")),
        bars_held=int(row.get("bars_held") or 0),
        remaining_fraction=_num(row.get("remaining_fraction")) or 0.0,
        resolve_date=_as_date(row.get("resolve_date")),
        resolve_price=_num(row.get("resolve_price")),
        realized_pct=_num(row.get("realized_pct")),
        realized_amount=_num(row.get("realized_amount")),
        fees=_num(row.get("fees")) or 0.0,
        reject_count=int(row.get("reject_count") or 0),
        last_reject_reason=row.get("last_reject_reason"),
        last_eval_date=_as_date(row.get("last_eval_date")),
        notes=str(row.get("notes") or ""),
    )
    order.refresh_tiers()
    return order


# ---------------------------------------------------------------------------
# 纯函数：入场触发 / 出场状态机 / 头寸缩放
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EntrySignal:
    """入场判定结果。

    action:
      * `fill`   —— 触发且限价满足，按 `price` 成交；
      * `wait`   —— 还没触发（或当日无行情），继续挂着；
      * `expire` —— 超过有效期仍未触发，作废（**没成交不是亏损**）；
      * `limit_reject` —— 触发了但成交价高于委托上限，限价单不保证成交。
    """

    action: str
    price: float | None = None
    note: str = ""


def entry_signal(order: AdviceOrder, snap: MarketSnapshot | None, trade_date: date) -> EntrySignal:
    """判定一张待触发单在 `trade_date` 是否成交（口径同 `track_one`）。

    无前视守卫：`trade_date <= plan_date` 一律不成交——计划是当日收盘后
    生成的，当天不可能挂单。这条与引擎"D 决策 / D+1 成交"约定一致。
    """
    if trade_date <= order.plan_date:
        return EntrySignal("wait", note="计划当日收盘后才生成，当天不成交（无前视）")
    if order.expires_on is not None and trade_date > order.expires_on:
        return EntrySignal(
            "expire",
            note=(
                f"超过有效期 {order.expires_on.isoformat()}，触发价 "
                f"{order.entry_trigger or 0:g} 从未达到——没成交就没有仓位，这不是亏损"
            ),
        )
    trigger = float(order.entry_trigger or 0.0)
    if trigger <= 0:
        return EntrySignal("expire", note="计划未给出有效的入场触发价（不可执行的建议）")
    if snap is None or not snap.close:
        return EntrySignal("wait", note="当日无行情（停牌/未上市），条件单继续等待")

    close = float(snap.close)
    if order.is_fund:
        # 场外基金只有净值一个价：净值跌到触发价即按当日净值申购，不存在跳空。
        if close > trigger:
            return EntrySignal("wait")
        price = close
        note = f"净值 {close:g} 达到触发价 {trigger:g}，按当日净值申购"
    else:
        low = float(snap.low if snap.low is not None else close)
        if low > trigger:
            return EntrySignal("wait")
        open_price = _num(snap.open)
        if open_price is not None and open_price < trigger:
            price = open_price
            note = (
                f"跳空低开成交：开盘 {open_price:g} 已低于触发价 {trigger:g}，"
                "按开盘价成交（比限价更便宜）"
            )
        else:
            price = trigger
            note = f"最低价 {low:g} 触及触发价 {trigger:g}，按触发价成交"

    limit = float(order.entry_limit or 0.0)
    if limit > 0 and price > limit + 1e-9:
        return EntrySignal(
            "limit_reject",
            price=price,
            note=f"限价未满足：成交价 {price:g} 高于委托上限 {limit:g}，限价单不保证成交",
        )
    return EntrySignal("fill", price=price, note=note)


@dataclass(frozen=True)
class ExitSignal:
    """出场判定结果。

    kind: `stop` / `tier` / `trailing` / `time_stop` / `hold`。
    fraction 是**占初始成交份额**的卖出比例（止损/吊灯/时间止损 = 全部剩余）。
    """

    kind: str
    price: float | None = None
    fraction: float = 0.0
    stop_after: float | None = None
    tier_index: int | None = None
    note: str = ""


def exit_signal(order: AdviceOrder, snap: MarketSnapshot | None) -> ExitSignal:
    """已成交单在当日的出场判定（顺序同 `_track_structured`，保守原则）。

    ① 止损优先（同日既触止损又触止盈按止损记——日线无法判断先后，取最坏情况）
    ② 逐档止盈（跳空高开按开盘价，比止盈价更好），每档后止损上移到 stop_after
    ③ 吊灯离场（剩余仓位）：close <= 持仓期最高价 − distance
    ④ 时间止损：bars_held >= max_holding_days

    调用方负责先推进 `bars_held` 与 `running_max`（本函数只读，不改动单据）。
    未触发任何规则就返回 `hold`——模拟仓**不像追踪报告那样在观察期末强制结算**，
    继续持有，浮动盈亏单独披露。
    """
    if snap is None or not snap.close:
        return ExitSignal("hold", note="当日无行情（停牌），维持持仓")
    close = float(snap.close)
    high = float(snap.high if snap.high is not None else close)
    low = float(snap.low if snap.low is not None else close)
    open_price = _num(snap.open)
    remaining = max(0.0, float(order.remaining_fraction))
    if remaining <= 1e-9:
        return ExitSignal("hold")

    # ① 止损优先
    stop = float(order.effective_stop or 0.0)
    if stop > 0:
        hit = (
            low <= stop
            if order.stop_confirm == "intraday"
            else close <= stop * (1.0 - float(order.stop_confirm_buffer))
        )
        if hit:
            gap = open_price is not None and not order.is_fund and open_price < stop
            settle = open_price if gap else stop
            note = (
                f"跳空穿越止损：开盘 {open_price:g} 已低于止损 {stop:g}，"
                "按开盘价成交（实盘无法在止损价成交）"
                if gap
                else f"触及止损 {stop:g}（确认方式 {order.stop_confirm}）"
            )
            return ExitSignal("stop", price=float(settle), fraction=remaining, note=note)

    # ② 逐档止盈（一次返回一档；调用方成交后可继续评估下一档）
    if order.tier < len(order.tiers):
        rule = order.tiers[order.tier]
        target = float(rule["price"])
        if high >= target:
            gap = open_price is not None and not order.is_fund and open_price > target
            sell_price = open_price if gap else target
            portion = min(remaining, max(0.0, float(rule.get("sell_fraction") or 0.0)))
            if portion > 1e-9:
                note = (
                    f"跳空高开止盈：开盘 {open_price:g} 已高于止盈 {target:g}，按开盘价成交"
                    if gap
                    else f"最高价 {high:g} 触及{rule.get('label') or '止盈档'} {target:g}"
                )
                return ExitSignal(
                    "tier",
                    price=float(sell_price),
                    fraction=portion,
                    stop_after=_num(rule.get("stop_after")),
                    tier_index=order.tier,
                    note=note,
                )

    # ③ 吊灯离场（仅剩余仓位；长期持有模式在采纳时就把 distance 置空）
    distance = float(order.trailing_distance or 0.0)
    peak = float(order.running_max or high)
    if distance > 0 and close <= peak - distance:
        return ExitSignal(
            "trailing",
            price=close,
            fraction=remaining,
            note=f"吊灯离场：收盘 {close:g} <= 持仓最高 {peak:g} − 回撤距离 {distance:g}",
        )

    # ④ 时间止损
    if order.max_holding_days and order.bars_held >= int(order.max_holding_days):
        return ExitSignal(
            "time_stop",
            price=close,
            fraction=remaining,
            note=f"时间止损：已持有 {order.bars_held} 个交易日，达到上限 {order.max_holding_days}",
        )

    return ExitSignal("hold")


def size_target(
    order: AdviceOrder,
    *,
    equity: float,
    cash: float,
    cfg: AdviceFollowSettings,
) -> tuple[float, str]:
    """把建议权重换算成**本模拟账户**的目标金额，返回 (金额, 拒单原因)。

    `target = weight × 权益`，再依次夹到：单标的上限、总仓位剩余空间、可用现金。
    建议没给权重时退化为等权 `1 / max_positions`（假设写在单据 notes 里）。

    为什么不直接用 `trade_plan.amount`：那是按**用户真实组合规模**推导的金额
    （现有计划 weight≈4.8%、amount≈7473 元，隐式组合约 15.5 万），
    直接搬进 10 万模拟账户会让仓位口径失真。按权重缩放才是同一套建议。
    """
    if equity <= 0:
        return 0.0, "账户权益为 0，无法开仓"
    weight = float(order.plan_weight or 0.0)
    if weight <= 0:
        weight = 1.0 / max(1, int(cfg.max_positions))
    invested = max(0.0, equity - cash)
    room = max(0.0, float(cfg.max_invested) * equity - invested)
    cap = float(cfg.per_position_cap) * equity
    target = min(weight * equity, cap, room, cash)
    if target < MIN_TRADE_AMOUNT:
        binding = "现金不足" if cash <= min(cap, room, weight * equity) else "仓位上限"
        return 0.0, (
            f"{binding}：可投金额 {target:.0f} 元低于最小交易金额 "
            f"{MIN_TRADE_AMOUNT:.0f} 元（权益 {equity:.0f} / 现金 {cash:.0f} / "
            f"建议权重 {weight:.2%}）"
        )
    return float(target), ""


# ---------------------------------------------------------------------------
# 采纳（冻结快照）与持久化
# ---------------------------------------------------------------------------


def adopt_plans(
    settings: AppSettings,
    account_id: str,
    as_of: date,
    *,
    cfg: AdviceFollowSettings | None = None,
    existing: list[AdviceOrder] | None = None,
    since: date | None = None,
) -> dict[str, Any]:
    """把 `trade_plan` 里可执行的推荐冻结成条件单（幂等，**只读原表**）。

    Args:
        as_of: 采纳水位。只采纳 `plan_date <= as_of` 的计划；执行侧另有
            `plan_date < trade_date` 守卫，所以计划生成排在模拟仓之前还是
            之后都不影响正确性。
        existing: 已在内存里的单据（引擎逐日推进时传它，避免每天重读全表）。
            新冻结的单会**追加进这个列表**，调用方与引擎共用同一份真相。
        since: 只看 `plan_date > since` 的计划（采纳水位，逐日推进时用来缩小查询）。

    Returns:
        `{adopted, duplicates, existing, candidates, as_of}` 计数。

    Note:
        逐日采纳（而不是回测开始前一次性全采纳）是**必须的**：同一标的在不同
        日期会被反复推荐，一次性全采纳会把后来那些全判成"重复标的"而作废，
        尽管按时间顺序前一张单早已平仓。逐日采纳让去重发生在正确的时间点上。
    """
    # 延迟导入：`app.analysis.__init__` 会导入回测，回测又导入 sim.broker，
    # 顶层导入 gates 会形成循环（与 broker.limit_move 同一处理）。
    from app.analysis.gates import resolve_execution

    cfg = cfg or settings.simulation.advice_follow
    engine = get_engine(settings)
    # **不按 status 过滤**：status 是台账/追踪的可变产物，不是"推荐生成时是否成立"。
    # plan_tracking 会把过期计划写成 'expired'（plan_tracking.py:830/1234）、
    # mark_plan_executed 会把用户手工确认的写成 'done'（:1168）。按 pending 采纳
    # 会让 E 永远漏掉那批历史推荐（几天没开程序就空转），也会让模拟样本随用户
    # 真实操作而变——而模拟仓的目的正是不投真钱也要试出策略。过期由本模块的
    # expires_on 自己判（见 entry_signal）。详见设计文档 §3.1。
    sql = """
        SELECT id, plan_date, kind, code, name, asset_type, action,
               entry_trigger, entry_limit, stop_price, take_profit_json,
               exit_rules_json, trailing_json, holding_mode,
               shares, amount, weight, expires_on
        FROM trade_plan
        WHERE plan_date <= :as_of
          AND (blocked IS NULL OR blocked = '')
          AND entry_trigger > 0 AND action IN ('buy', 'add')
    """
    params: dict[str, Any] = {"as_of": as_of}
    if since is not None:
        sql += " AND plan_date > :since"
        params["since"] = since
    sql += " ORDER BY plan_date, kind, code"
    frame = read_df(text(sql), params, engine=engine)  # noqa: S608 - 仅拼接固定字面量
    orders = existing if existing is not None else load_orders(settings, account_id)
    known_plans = {o.plan_id for o in orders}
    active_codes = {o.code for o in orders if o.active}
    exec_cfg = resolve_execution(settings)

    rows: list[dict[str, Any]] = []
    duplicates = 0
    for raw in frame.to_dict("records") if not frame.empty else []:
        plan_id = int(raw["id"])
        if plan_id in known_plans:
            continue
        code = normalize_code(str(raw["code"]))
        holding_mode = str(raw.get("holding_mode") or "")
        plan_day = _as_date(raw.get("plan_date")) or as_of
        order = AdviceOrder(
            account_id=account_id,
            plan_id=plan_id,
            plan_date=plan_day,
            code=code,
            kind=str(raw.get("kind") or "stock"),
            name=str(raw.get("name") or ""),
            asset_type=str(raw.get("asset_type") or ("fund" if raw.get("kind") == "fund" else "stock")),
            entry_trigger=_num(raw.get("entry_trigger")),
            entry_limit=_num(raw.get("entry_limit")),
            stop_price=_num(raw.get("stop_price")),
            take_profit_json=raw.get("take_profit_json"),
            exit_rules_json=raw.get("exit_rules_json"),
            trailing_distance=trailing_distance_of(raw.get("trailing_json"), holding_mode),
            max_holding_days=None if holding_mode == "long_term" else exec_cfg.max_holding_days,
            stop_confirm=exec_cfg.stop_confirm,
            stop_confirm_buffer=exec_cfg.stop_confirm_buffer,
            plan_weight=_num(raw.get("weight")),
            plan_shares=_num(raw.get("shares")),
            plan_amount=_num(raw.get("amount")),
            expires_on=_as_date(raw.get("expires_on")),
            holding_mode=holding_mode,
            effective_stop=_num(raw.get("stop_price")),
        )
        order.refresh_tiers()
        notes: list[str] = []
        if code in active_codes:
            order.status = "cancelled"
            order.outcome = "duplicate"
            notes.append(f"已持有/已挂该标的的条件单，本条不重复采纳（{code}）")
            duplicates += 1
        else:
            active_codes.add(code)
        if not order.tiers:
            notes.append("计划未给出止盈价：只按止损/吊灯/时间止损离场")
        elif not _parse_json(order.exit_rules_json):
            notes.append("旧计划无结构化阶梯，退化为首档全平（与推荐兑现追踪的旧计划口径一致）")
        if not order.plan_weight or order.plan_weight <= 0:
            notes.append(f"计划未给权重，按等权 1/{cfg.max_positions} 缩放（默认假设）")
        if order.expires_on is None:
            notes.append("计划未给有效期：不作废，持续等待触发")
        order.notes = "；".join(notes)
        rows.append(order.to_row())
        orders.append(order)
        known_plans.add(plan_id)

    if rows:
        with transaction(engine) as conn:
            # do_nothing：并发/重复推进时唯一键兜底，且**绝不覆盖已冻结的参数**
            upsert(sim_advice_order, rows, ["account_id", "plan_id"], do_nothing=True, conn=conn)
    adopted = len(rows) - duplicates
    if rows:
        logger.info(
            f"[条件单跟单] {account_id} 采纳 {adopted} 条（重复标的 {duplicates} 条），水位 {as_of}"
        )
    return {
        "adopted": adopted,
        "duplicates": duplicates,
        "existing": len(known_plans),
        "candidates": int(len(frame)) if not frame.empty else 0,
        "as_of": as_of.isoformat(),
    }


def load_orders(settings: AppSettings, account_id: str) -> list[AdviceOrder]:
    """读回该账户的全部单据（含已终结的——诊断与去重都要用）。"""
    frame = read_df(
        sim_advice_order.select().where(sim_advice_order.c.account_id == account_id),
        engine=get_engine(settings),
    )
    if frame.empty:
        return []
    orders = [order_from_row(row) for row in frame.to_dict("records")]
    orders.sort(key=lambda o: (o.plan_date, o.id or 0))
    return orders


def persist_orders(
    settings: AppSettings,
    account_id: str,
    orders: list[AdviceOrder],
    *,
    conn: Any = None,
) -> int:
    """把单据状态落库（只更新状态列，冻结参数不动）。

    Args:
        conn: 复用外部事务（引擎逐日落库时与决策/净值同一个事务，
            避免"成交落了、单据状态没落"的半截状态）。
    """
    rows = [o.to_row() for o in orders if o.account_id == account_id]
    if not rows:
        return 0
    if conn is not None:
        return upsert(
            sim_advice_order, rows, ["account_id", "plan_id"],
            update_cols=list(_STATE_COLS), conn=conn,
        )
    with transaction(get_engine(settings)) as conn:
        return upsert(
            sim_advice_order, rows, ["account_id", "plan_id"],
            update_cols=list(_STATE_COLS), conn=conn,
        )


# ---------------------------------------------------------------------------
# 诊断：回答「可用吗 / 哪里不足」
# ---------------------------------------------------------------------------


#: 短板结论的性质：结构性事实（小样本也成立）/ 统计结论（需足够样本）/ 样本不足
WEAKNESS_KINDS: dict[str, str] = {
    "structural": "结构性事实",
    "statistical": "统计结论",
    "insufficient": "样本不足",
}

#: 触发率低于此值且样本 >= 5 时，判定「多数推荐从未成交」
LOW_FILL_RATE = 0.5


def strategy_weaknesses(
    *,
    adopted_count: int,
    closed_count: int,
    fill_rate: float | None,
    fill_denom: int,
    outcomes: dict[str, int],
    win_rate: float | None,
    profit_factor: float | None,
    expectancy: float | None,
    gross_realized: float,
    realized_amount: float,
    fees_paid: float,
    reject_by_class: dict[str, int],
) -> list[dict[str, Any]]:
    """把「策略哪里不足」写成**显式规则的判定结果**，而不是靠人读数字猜。

    每条都带触发条件与证据数字，且区分性质（`WEAKNESS_KINDS`）：

    * `structural`：结构性事实，小样本也成立（费用把毛利吃光、当日止损被 T+1
      挡住、全部止损离场）——这些是**机制**问题，不需要 30 条样本才能说；
    * `statistical`：统计结论，**必须** `closed_count >= MIN_CLOSED_SAMPLE`
      才允许输出，否则就是拿小样本胜率当结论；
    * `insufficient`：还没有已平仓样本。这不是「策略无效」，是「还测不出来」。

    纯函数：不读库、不看当前日期，同样输入永远同样输出。
    """
    out: list[dict[str, Any]] = []

    def add(code: str, label: str, detail: str, kind: str) -> None:
        out.append({"code": code, "label": label, "detail": detail, "kind": kind})

    if adopted_count > 0 and closed_count == 0:
        add(
            "no_closed_sample",
            "尚无已平仓样本",
            f"已采纳 {adopted_count} 条，但还没有一条平仓，无法判断策略可用性"
            "（这是「还测不出来」，不是「策略无效」）",
            "insufficient",
        )

    # 费用侵蚀：毛盈亏为正、扣费后为负 —— 止盈/止损距离相对交易成本过窄
    if gross_realized > 1e-9 and realized_amount < -1e-9:
        add(
            "fee_erosion",
            "费用吃掉全部毛利",
            f"毛盈亏 {gross_realized:+.2f} 元，交易费用 {fees_paid:.2f} 元，"
            f"扣费后净亏 {abs(realized_amount):.2f} 元：进出场距离相对交易成本过窄，"
            "价格波动还没覆盖手续费就被止损扫出",
            "structural",
        )

    t1 = int(reject_by_class.get("t1") or 0)
    if t1 > 0:
        add(
            "stop_too_tight",
            "止损近到当日就触发",
            f"{t1} 次「当日买入、当日即触止损」，但 T+1 卖不掉，只能次日离场："
            "止损距离小于标的日内波动，实际成交价比止损价更差",
            "structural",
        )

    cash_lot = int(reject_by_class.get("cash_lot") or 0)
    if cash_lot >= 2:
        add(
            "size_too_small",
            "账户规模撑不起推荐仓位",
            f"{cash_lot} 次因资金/整手/最小金额被拒：单标的目标金额相对账户规模过小，"
            "或标的价格过高导致不足一手",
            "structural",
        )

    if fill_rate is not None and fill_denom >= 5 and fill_rate < LOW_FILL_RATE:
        add(
            "low_fill_rate",
            "多数推荐从未成交",
            f"触发率 {fill_rate:.1%}（{fill_denom} 条里只有 "
            f"{round(fill_rate * fill_denom)} 条成交）：触发价离现价太远或有效期太短，"
            "推荐停留在纸面，无法验证其后的止盈止损是否合理",
            "structural",
        )

    if closed_count >= 3 and outcomes.get("stopped", 0) == closed_count:
        add(
            "all_stopped",
            "已平仓全部止损离场",
            f"{closed_count} 条已平仓无一例外都是止损，没有一条走到止盈："
            "止盈阶梯相对止损过远，或入场时点选在回落途中",
            "structural",
        )

    if closed_count >= MIN_CLOSED_SAMPLE:
        if expectancy is not None and expectancy < 0:
            add(
                "negative_expectancy",
                "期望收益为负",
                f"{closed_count} 条已平仓样本的期望收益率 {expectancy:+.2%}"
                f"（胜率 {win_rate:.1%} × 平均盈利 − 败率 × 平均亏损）："
                "按此口径长期重复执行会亏钱",
                "statistical",
            )
        if win_rate is not None and win_rate < 0.4:
            add(
                "low_win_rate",
                "胜率偏低",
                f"{closed_count} 条已平仓样本胜率 {win_rate:.1%}（< 40%）："
                "若平均盈利不足以覆盖平均亏损，低胜率会直接拖累期望",
                "statistical",
            )
        if profit_factor is not None and profit_factor < 1.0:
            add(
                "profit_factor_below_one",
                "盈亏因子小于 1",
                f"{closed_count} 条已平仓样本盈亏因子 {profit_factor:.2f}（< 1）："
                "总盈利小于总亏损，赚的次数或幅度不足以覆盖亏的",
                "statistical",
            )

    return out


def diagnose(
    orders: list[AdviceOrder],
    *,
    skipped_reasons: list[str] | None = None,
    trades: list[dict[str, Any]] | None = None,
    open_positions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """聚合单据生命周期 + 拒单历史 + 费用 + 持仓浮盈（纯函数，便于单测）。

    Args:
        skipped_reasons: 台账里全部被拒原因（`sim_decision.skipped_json`），
            用来做**分类计数**——单据上的 `last_reject_reason` 只有最近一次，
            数不出历史全貌。
        trades: 成交流水（算费用拖累与换手）。
        open_positions: `[{code, name, shares, cost_price, price}]`，持仓中浮盈。

    口径要点：
      * 胜率/盈亏因子/期望**只用已平仓单据**；过期未触发不计入分母
        （没成交不是亏损）；持仓中浮盈不与已平仓混算。
      * 触发率 = 已成交 ÷（已成交 + 过期未触发）。
      * 已平仓 < 30 条时明确写"样本不足"，不拿小样本胜率当结论。
      * `weaknesses` 是显式规则的短板判定（见 `strategy_weaknesses`）：
        结构性事实小样本也报，统计结论必须样本 >= 30 才报。
    """
    closed = [o for o in orders if o.status == "closed" and o.realized_pct is not None]
    filled = [o for o in orders if o.status in ("filled", "closed")]
    expired = [o for o in orders if o.status == "expired"]
    pending = [o for o in orders if o.status == "pending"]
    cancelled = [o for o in orders if o.status == "cancelled"]

    denom = len(filled) + len(expired)
    fill_rate = len(filled) / denom if denom else None

    wins = [o for o in closed if float(o.realized_pct or 0) > 0]
    losses = [o for o in closed if float(o.realized_pct or 0) <= 0]
    win_rate = len(wins) / len(closed) if closed else None
    gain = sum(float(o.realized_amount or 0) for o in wins)
    pain = abs(sum(float(o.realized_amount or 0) for o in losses))
    profit_factor = gain / pain if pain > 1e-9 else None
    avg_win = sum(float(o.realized_pct or 0) for o in wins) / len(wins) if wins else 0.0
    avg_loss = sum(abs(float(o.realized_pct or 0)) for o in losses) / len(losses) if losses else 0.0
    expectancy = (
        win_rate * avg_win - (1.0 - win_rate) * avg_loss if win_rate is not None else None
    )

    outcomes: dict[str, int] = {}
    for order in closed:
        key = str(order.outcome or "unknown")
        outcomes[key] = outcomes.get(key, 0) + 1

    reasons = list(skipped_reasons or [])
    by_class: dict[str, int] = {}
    for reason in reasons:
        key = classify_reject(reason)
        by_class[key] = by_class.get(key, 0) + 1

    trade_list = list(trades or [])
    turnover = sum(float(t.get("amount") or 0) for t in trade_list)
    fees_paid = sum(float(t.get("total_fee") or 0) for t in trade_list)
    realized_net = sum(float(o.realized_amount or 0) for o in closed)

    positions = list(open_positions or [])
    unrealized = sum(
        (float(p.get("price") or 0) - float(p.get("cost_price") or 0)) * float(p.get("shares") or 0)
        for p in positions
        if p.get("price")
    )
    open_cost = sum(float(p.get("cost_price") or 0) * float(p.get("shares") or 0) for p in positions)

    return {
        "adopted": len(orders),
        "pending": len(pending),
        "open": len(filled) - len(closed),
        "closed": len(closed),
        "expired_not_filled": len(expired),
        "cancelled": len(cancelled),
        "fill_rate": fill_rate,
        "outcomes": outcomes,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "expectancy": expectancy,
        "avg_win": avg_win if wins else None,
        "avg_loss": avg_loss if losses else None,
        "realized_amount": realized_net,
        "gross_realized": realized_net + fees_paid,
        "fees_paid": fees_paid,
        "turnover": turnover,
        "fee_drag": fees_paid / turnover if turnover > 1e-9 else None,
        "rejects": {
            "total": len(reasons),
            "by_class": by_class,
            "labels": REJECT_CLASSES,
        },
        "open_positions": {
            "count": len(positions),
            "unrealized_amount": unrealized,
            "unrealized_pct": unrealized / open_cost if open_cost > 1e-9 else None,
            "positions": positions,
        },
        "sample_warning": (
            f"已平仓仅 {len(closed)} 条（< {MIN_CLOSED_SAMPLE}），样本不足，"
            "不足以判定策略可用；胜率/盈亏因子只作观察，不作结论"
            if len(closed) < MIN_CLOSED_SAMPLE
            else None
        ),
        "weaknesses": strategy_weaknesses(
            adopted_count=len(orders),
            closed_count=len(closed),
            fill_rate=fill_rate,
            fill_denom=denom,
            outcomes=outcomes,
            win_rate=win_rate,
            profit_factor=profit_factor,
            expectancy=expectancy,
            gross_realized=realized_net + fees_paid,
            realized_amount=realized_net,
            fees_paid=fees_paid,
            reject_by_class=by_class,
        ),
        "weakness_kinds": WEAKNESS_KINDS,
        "notes": [
            "过期未触发不计入胜率分母：没成交就没有仓位，这不是亏损",
            "持仓中浮盈单独披露，不与已平仓收益混算",
            "条件单成交价 = 触发价或跳空开盘价，不另叠滑点（与推荐兑现追踪同口径）",
            "出场受 T+1/整手/涨跌停/停牌/现金约束，被拒原因逐条进台账",
        ],
    }


def advice_report(settings: AppSettings, account_id: str | None = None) -> dict[str, Any]:
    """读库产出 E 账户的完整报告（API / CLI 共用）。"""
    cfg = settings.simulation.advice_follow
    account = account_id or cfg.account_id
    engine = get_engine(settings)
    orders = load_orders(settings, account)

    skipped: list[str] = []
    decisions = read_df(
        sim_decision.select().where(sim_decision.c.account_id == account), engine=engine
    )
    if not decisions.empty:
        for raw in decisions["skipped_json"].tolist():
            payload = _parse_json(raw)
            if isinstance(payload, list):
                skipped.extend(str(item.get("reason") or "") for item in payload if isinstance(item, dict))

    trades_frame = read_df(
        sim_trade.select().where(sim_trade.c.account_id == account), engine=engine
    )
    trades = trades_frame.to_dict("records") if not trades_frame.empty else []

    positions_frame = read_df(
        sim_position.select().where(
            (sim_position.c.account_id == account) & (sim_position.c.shares > 0)
        ),
        engine=engine,
    )
    open_positions: list[dict[str, Any]] = []
    if not positions_frame.empty:
        from app.analysis.prices import load_price_frame

        for row in positions_frame.to_dict("records"):
            code = str(row["code"])
            price: float | None = None
            try:
                frame = load_price_frame(settings, code, start=_as_date(row.get("open_date")))
                if frame is not None and not frame.empty and "close" in frame.columns:
                    price = _num(frame["close"].iloc[-1])
            except Exception as exc:  # noqa: BLE001 - 拿不到最新价就不报浮盈，不中断诊断
                logger.debug(f"[条件单跟单] {code} 最新价读取失败（浮盈按未知处理）：{exc}")
            open_positions.append(
                {
                    "code": code,
                    "name": str(row.get("name") or ""),
                    "shares": float(row.get("shares") or 0),
                    "cost_price": float(row.get("cost_price") or 0),
                    "price": price,
                    "unrealized_pct": (
                        price / float(row["cost_price"]) - 1.0
                        if price and float(row.get("cost_price") or 0) > 0
                        else None
                    ),
                }
            )

    account_row = read_df(
        text(
            """
            SELECT id, name, initial_cash, cash, equity, peak_equity, last_settle_date, regime
            FROM sim_account WHERE id = :id
            """
        ),
        {"id": account},
        engine=engine,
    )
    account_info: dict[str, Any] = {"id": account, "name": cfg.name, "configured": cfg.enabled}
    if not account_row.empty:
        row = account_row.to_dict("records")[0]
        last_settle = _as_date(row.get("last_settle_date"))
        account_info.update(
            {
                "name": str(row.get("name") or cfg.name),
                "initial_cash": _num(row.get("initial_cash")),
                "cash": _num(row.get("cash")),
                "equity": _num(row.get("equity")),
                "peak_equity": _num(row.get("peak_equity")),
                "last_settle_date": last_settle.isoformat() if last_settle else None,
                "regime": str(row.get("regime") or ""),
                "total_return": (
                    _num(row.get("equity")) / _num(row.get("initial_cash")) - 1.0
                    if _num(row.get("initial_cash"))
                    else None
                ),
            }
        )

    return {
        "account": account_info,
        "config": {
            "enabled": cfg.enabled,
            "auto_adopt": cfg.auto_adopt,
            "initial_cash": cfg.initial_cash,
            "max_positions": cfg.max_positions,
            "per_position_cap": cfg.per_position_cap,
            "max_invested": cfg.max_invested,
        },
        "diagnostics": diagnose(
            orders, skipped_reasons=skipped, trades=trades, open_positions=open_positions
        ),
        "orders": [o.to_dict() for o in orders],
        "labels": {
            "status": STATUS_LABELS,
            "outcome": OUTCOME_LABELS,
            "reject": REJECT_CLASSES,
        },
    }


__all__ = [
    "ADVICE_STRATEGY",
    "MIN_CLOSED_SAMPLE",
    "REJECT_CLASSES",
    "STATUS_LABELS",
    "OUTCOME_LABELS",
    "WEAKNESS_KINDS",
    "LOW_FILL_RATE",
    "AdviceOrder",
    "EntrySignal",
    "ExitSignal",
    "effective_tiers",
    "trailing_distance_of",
    "classify_reject",
    "entry_signal",
    "exit_signal",
    "size_target",
    "adopt_plans",
    "load_orders",
    "persist_orders",
    "order_from_row",
    "strategy_weaknesses",
    "diagnose",
    "advice_report",
]
