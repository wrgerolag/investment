"""统一计划闸门：把「风控」从文案变成**结构化阻断**（F02/F04/F06/F09）。

2026-11-11 的系统审查结论（docs/system-optimization-audit-2026-11-11.html）：

    盈亏比不足时只在 `risks` 里写一句话、组合超预算时只写「建议缩减」、
    下跌趋势照样给回调买入……看起来有风控，实际**没有一处真阻断**。

本模块把所有硬约束收敛到单点：

    apply_plan_gates(plan, ...)  ->  list[PlanGate]
    任一不通过  ->  plan.blocked = 首因, plan.shares = 0（连带金额/风险清零）

`OrderPlan.tradable` 随之显式排除 `blocked`，所以 `portfolio_heat()`、
`scale_to_risk_budget()`、候选计数都会自动把被拒计划排除，不需要各处再判断。

设计规格：docs/fix-design-2026-11-11.md §4 F02 / F04 / F06 / F09。

诚实标注约定
------------
* 闸门不可判定（数据不足、新鲜度未知）一律 **fail-closed**，并写明原因；
* 被拒计划**不静默丢弃**，仍出现在报告里，只是 shares=0 并带原因；
* 不接券商、不自动下单，这里只决定「这条建议能不能给用户」。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from app.config import ExecutionSettings

if TYPE_CHECKING:
    from app.analysis.order_plan import OrderPlan

TrendState = Literal["up", "sideways", "down", "unknown"]

#: 组合层闸门的名字，供报表按类统计「今日 N 条因 X 被拒」
GATE_LABELS: dict[str, str] = {
    "data_available": "数据可用性",
    "trend_gate": "趋势",
    "risk_reward": "盈亏比",
    "no_averaging_down": "浮亏不加仓",
    "freshness": "数据新鲜度",
    "portfolio_budget": "组合预算",
    "max_positions": "持仓数量",
}


@dataclass(frozen=True)
class PlanGate:
    """一条硬闸门的判定结果。"""

    name: str
    passed: bool
    reason: str = ""

    @property
    def label(self) -> str:
        return GATE_LABELS.get(self.name, self.name)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "label": self.label, "passed": self.passed, "reason": self.reason}


def _numeric_series(bars: Any, column: str) -> list[float] | None:
    """从 DataFrame / 映射里取一列数值；取不到返回 None（不猜、不补）。"""
    if bars is None:
        return None
    try:
        raw = bars[column]
    except (KeyError, TypeError, IndexError, AttributeError):
        return None
    if raw is None:
        return None
    try:
        return [float(x) for x in raw]
    except (TypeError, ValueError):
        return None


def trend_state(
    bars: Any,
    *,
    ma_days: int = 60,
    volume_ratio: float = 1.0,
) -> TrendState:
    """判断入场时点的趋势状态（F06 纯函数，只用本地日线）。

    判定顺序（未知一律 fail-closed）：

    * `close` 长度 < `ma_days` 或根本没有收盘价 -> `unknown`；
    * `down` = 收盘价在均线之下且均线近 5 日斜率为负；
    * `up`   = 收盘价在均线之上、斜率为正，且（**有 volume 列时**）
      最新成交量 >= 20 日均量 × `volume_ratio`；
    * 其余 `sideways`。

    为什么允许「均线样本不足时用近 5 日收盘变动」代理斜率：
    回测与单测常只给 `ma_days` 根 K 线，此时 MA 序列只有 1 个点，
    算不出 5 日斜率。代理量与 MA 斜率同向、口径明确写在闸门说明里；
    它**不是**把 unknown 放行——数据不足（收盘价都不够）仍然返回 unknown。

    不引入任何外部数据源或新因子，均线/量能/ATR 都来自 `daily_bars`。
    """
    closes = _numeric_series(bars, "close")
    if closes is None or ma_days < 2 or len(closes) < ma_days:
        return "unknown"
    if any(c <= 0 for c in closes[-ma_days:]):
        return "unknown"

    ma_values = [
        sum(closes[i - ma_days + 1 : i + 1]) / ma_days
        for i in range(ma_days - 1, len(closes))
    ]
    if len(ma_values) >= 6:
        slope = ma_values[-1] - ma_values[-6]
    elif len(closes) >= 6:
        slope = closes[-1] - closes[-6]  # 代理：MA 序列不足 6 点
    else:
        return "unknown"

    last, ma = closes[-1], ma_values[-1]
    volumes = _numeric_series(bars, "volume")
    volume_ok = True
    if volumes and len(volumes) >= 20 and all(v >= 0 for v in volumes[-20:]):
        vma = sum(volumes[-20:]) / 20.0
        volume_ok = vma <= 0 or volumes[-1] >= vma * volume_ratio

    if last < ma and slope < 0:
        return "down"
    if last > ma and slope > 0 and volume_ok:
        return "up"
    return "sideways"


def resolve_execution(settings: Any) -> ExecutionSettings:
    """从 AppSettings（或 None / 直接传 ExecutionSettings）里取执行配置。"""
    if settings is None:
        return ExecutionSettings()
    if isinstance(settings, ExecutionSettings):
        return settings
    cfg = getattr(settings, "execution", None)
    return cfg if isinstance(cfg, ExecutionSettings) else ExecutionSettings()


def reject_plan(plan: OrderPlan, reason: str) -> None:
    """把一条计划置为不可执行（保留价格信息，供报告诚实展示）。

    公开的单一入口：组合层（持仓数量上限、只减不加）也走它，
    避免各处自己写 `shares=0` 却漏掉 amount / risk_amount 导致自相矛盾。
    """
    if not plan.blocked:
        plan.blocked = reason
    plan.shares = 0.0
    plan.amount = 0.0
    plan.weight = 0.0
    plan.risk_amount = 0.0
    plan.risk_pct = 0.0


def _last_bar_date(bars: Any) -> str | None:
    """本标的最后一根 K 线的日期（ISO 字符串）；取不到返回 None，不猜。"""
    if bars is None:
        return None
    try:
        values = list(bars["trade_date"])
    except (KeyError, TypeError, IndexError, AttributeError):
        return None
    if not values:
        return None
    value = values[-1]
    if value is None or value != value:  # pandas 把 SQL NULL 变成 NaN
        return None
    return str(value)[:10] or None


def _own_freshness_hint(plan: OrderPlan, bars: Any, ctx: dict[str, Any]) -> str:
    """本标的自己是否落后于**本资产类型的要求日**（P1-P）。

    层级 warn 可能来自另一类资产（场外基金净值按 T-1 披露），把它写成
    「本标的行情滞后 1 天」是两处失实：天数写死、归因到错的标的。
    要求日由 `holding_ctx["freshness_required"]` 传入（来自
    `check_execution_freshness` 的 `sources[*].expected`），不在这里另算一份口径。
    取不到要求日或本标的日期时返回空串——报告层已披露层级状态，不再编一条。
    """
    required = (ctx.get("freshness_required") or {}).get(
        "nav" if plan.asset_type == "fund" else "bars"
    )
    last = _last_bar_date(bars)
    if not required or last is None or last >= str(required):
        return ""
    return f"本标的行情截至 {last}，未达到要求日 {required}；请先同步该标的"


def apply_plan_gates(
    plan: OrderPlan,
    *,
    settings: Any = None,
    bars: Any = None,
    holding_ctx: dict[str, Any] | None = None,
) -> list[PlanGate]:
    """对单条计划执行全部硬闸门，返回结构化判定列表。

    顺序（设计文档 §4 F02）：
    数据可用性 -> 趋势 -> 盈亏比 -> 浮亏不加仓 -> 新鲜度 -> 组合预算 -> 持仓数量。

    `holding_ctx` 可携带：
    ``freshness_level``（ok/warn/stale/unknown，**非 ok 一律冻结新开仓**）、
    ``freshness_required``（``{"bars": 场内要求日, "nav": 场外基金要求日}``，
    用于判「本标的自己是否落后」，见 `_own_freshness_hint`）、``unrealized_pnl_pct``、
    ``reduce_only_reason``、``position_limit_exceeded``、``position_limit_reason``。

    只作用于 `buy` / `add`；`reduce` / `exit` / `hold` / `watch` 不受入场闸门约束
    （减仓本来就是降低风险，不该被"不开新仓"的规则挡住）。
    """
    cfg = resolve_execution(settings)
    ctx = holding_ctx or {}
    gates: list[PlanGate] = []

    if plan.action not in ("buy", "add"):
        return gates

    # ① 数据可用性：build_order_plan 提前 return 时已经写好 blocked
    if plan.blocked:
        gates.append(PlanGate("data_available", False, plan.blocked))
        return gates
    gates.append(PlanGate("data_available", True))

    # ② 趋势闸门
    if cfg.trend_gate_enabled:
        state = trend_state(bars, ma_days=cfg.trend_ma_days, volume_ratio=cfg.volume_confirm_ratio)
        if state in ("down", "unknown"):
            reason = (
                "趋势数据不足，不开新仓（fail-closed）"
                if state == "unknown"
                else "处于下降趋势（收盘价在均线下方且均线向下），不接飞刀"
            )
            gates.append(PlanGate("trend_gate", False, reason))
            reject_plan(plan, reason)
            return gates
        if state == "sideways" and plan.entry_style == "breakout":
            reason = "震荡趋势只允许回调买入，不允许突破买入"
            gates.append(PlanGate("trend_gate", False, reason))
            reject_plan(plan, reason)
            return gates
        gates.append(PlanGate("trend_gate", True, f"趋势 {state}"))
    else:
        gates.append(PlanGate("trend_gate", True, "趋势闸门已关闭（配置）"))

    # ③ 盈亏比硬门槛
    rr = plan.risk_reward
    if rr is None:
        reason = "无法计算盈亏比（缺少止盈/止损/入场价），fail-closed 不开新仓"
        gates.append(PlanGate("risk_reward", False, reason))
        reject_plan(plan, reason)
        return gates
    if rr < cfg.min_risk_reward:
        reason = (
            f"盈亏比 {rr:.2f}:1 低于硬门槛 {cfg.min_risk_reward:.2f}:1；"
            "低波动标的若因最小止损距离挤压而不达标，应放弃而不是放宽止损"
        )
        gates.append(PlanGate("risk_reward", False, reason))
        reject_plan(plan, reason)
        return gates
    gates.append(PlanGate("risk_reward", True, f"盈亏比 {rr:.2f}:1"))

    # ④ 浮亏不加仓（禁止摊平）
    pnl_pct = ctx.get("unrealized_pnl_pct")
    if plan.action == "add" and pnl_pct is not None and float(pnl_pct) < 0:
        reason = f"浮动盈亏 {float(pnl_pct):+.2%}，浮亏标的不加仓（不摊平成本）"
        gates.append(PlanGate("no_averaging_down", False, reason))
        reject_plan(plan, reason)
        return gates
    gates.append(PlanGate("no_averaging_down", True))

    # ⑤ 数据新鲜度：stale / unknown 一律冻结新开仓
    level = str(ctx.get("freshness_level") or "ok")
    if level != "ok":
        if level == "unknown":
            reason = "数据新鲜度未知，无法判断是否可交易（fail-closed）"
        elif level == "stale":
            reason = "行情数据陈旧，今日冻结新开仓（所有信号与交易计划都建立在这批旧数据上）"
        else:
            # lag=1 也是「未达到要求日」：按方案 A 同样冻结新开仓。
            hint = _own_freshness_hint(plan, bars, ctx)
            reason = (
                f"{hint}；执行层数据未达到要求日，今日冻结新开仓"
                if hint
                else "执行层数据未达到要求日（本标的自身行情已到位，滞后来自执行层其他标的），"
                "今日冻结新开仓；请先同步执行层（持仓/在途/候选）后重试"
            )
        gates.append(PlanGate("freshness", False, reason))
        reject_plan(plan, reason)
        return gates
    gates.append(PlanGate("freshness", True, level))

    # ⑥ 组合预算（由 build_trade_plan 的 post-condition 传入）
    reduce_only = str(ctx.get("reduce_only_reason") or "")
    if reduce_only:
        gates.append(PlanGate("portfolio_budget", False, reduce_only))
        reject_plan(plan, reduce_only)
        return gates
    gates.append(PlanGate("portfolio_budget", True))

    # ⑦ 持仓数量上限
    if ctx.get("position_limit_exceeded"):
        reason = str(ctx.get("position_limit_reason") or "组合持仓数量已达上限，今日不再开新仓")
        gates.append(PlanGate("max_positions", False, reason))
        reject_plan(plan, reason)
        return gates
    gates.append(PlanGate("max_positions", True))

    return gates


def enforce_reduce_only(plans: list[OrderPlan], reason: str) -> int:
    """「今日只减不加」：所有 buy/add 置为 blocked，保留 reduce/exit/hold。

    Returns:
        被冻结的计划条数（报告顶部要显式写出，不能静默生效）。
    """
    frozen = 0
    for plan in plans:
        if plan.action in ("buy", "add") and not plan.blocked:
            reject_plan(plan, reason)
            frozen += 1
        elif plan.action in ("buy", "add"):
            plan.shares = 0.0
            plan.amount = 0.0
            plan.risk_amount = 0.0
            plan.risk_pct = 0.0
    return frozen


def summarize_rejections(plans: list[OrderPlan]) -> dict[str, int]:
    """按闸门类别统计被拒条数，供日报写「今日 N 条因盈亏比不足被拒」。"""
    out: dict[str, int] = {}
    for plan in plans:
        if not plan.blocked:
            continue
        key = "其它"
        for name, label in GATE_LABELS.items():
            if label in plan.blocked or (name == "risk_reward" and "盈亏比" in plan.blocked):
                key = label
                break
        out[key] = out.get(key, 0) + 1
    return out
