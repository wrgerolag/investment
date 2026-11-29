"""推荐兑现追踪：把已落库的交易计划**按后续行情回放**，判断它到底能不能执行、结果如何。

为什么必须做这件事
------------------
交易计划与"选股建议"有一个本质区别：

    它是**条件单**——只有价格真的走到触发价，这笔交易才发生。
    触发价没到，就是**没成交**，不是"赚了/亏了"。

不追踪的话，用户无法回答任何关键问题：

    * 我按这个价格挂单，成交了吗？
    * 挂了 10 条建议，有几条真的能买到？
    * 止损被打掉了几次？止盈呢？
    * 止损被打掉之后，价格是继续跌（止损有效）还是又涨回去了（止损太紧）？

尤其是最后一条——**它是"ATR 倍数选得对不对"的唯一证据**。
2×ATR 太紧就会被反复扫损，太松则单笔亏太多；只有回放真实行情才知道。

判定规则（必须按顺序，不能只看"是否触及"）
------------------------------------------
一天之内既触及止损又触及止盈时，**无法从日线判断先后**。
处置方式：按**保守**方向记为止损（假设最坏情况）。
这是行业惯例，也是我宁可选的做法——高估胜率比低估更危险。

场内与场外的差异
----------------
* **股票 / ETF**：日内高低点决定是否触及；`high >= 触发价` 即视为成交。
* **场外基金**：只有**每日净值一个价**，且申赎按 T+1~T+2 确认。
  所以"触及"就是 `当日净值 <= 触发价`，且**当天无法按止损价成交**——
  这与订单计划里的风险提示一致（基金风控只能靠降仓位，不能靠挂单）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any, Literal

from loguru import logger
from sqlalchemy import text

from app.analysis.gates import resolve_execution
from app.config import AppSettings, normalize_code
from app.db import get_engine, read_df, transaction
from app.models import trade_plan
from app.sim.broker import TradingCostSettings, compute_fees, fund_share_class

#: 单条推荐的最终结局
Outcome = Literal[
    "pending",      # 尚未到期，还在观察窗口内
    "not_filled",   # 触发价从未达到 -> 没成交（**这是合法结果，不是失败**）
    "stopped",      # 成交后触发止损
    "taken_profit", # 成交后达到第一止盈目标
    "trailing_exit", # F01：剩余仓位触发吊灯止损（从最高价回撤 N×ATR）离场
    "time_stop",    # F01：持有超过 max_holding_days 个交易日，按收盘价结算
    "expired",      # 观察期结束仍未触及止损/止盈 -> 按最后价结算
    "expired_plan", # 超过 expires_on（TTL）作废（M-6）——不计入成交率/胜率
    "closed_actual", # 真实买卖配对已平仓；**不推断**了结机制（止损/止盈/手动），盈亏看收益率
]


@dataclass
class PlanOutcome:
    """一条推荐的追踪结果。"""

    plan_date: date
    kind: str
    code: str
    name: str
    action: str
    #: 资产类型（stock/etf/fund），决定费用口径；缺省按 kind 推断
    asset_type: str = ""
    #: 计划给出的价格
    entry_trigger: float | None = None
    stop_price: float | None = None
    take_profit: float | None = None
    last_price: float | None = None

    #: 是否成交、何时、以什么价
    filled: bool = False
    fill_date: date | None = None
    fill_price: float | None = None
    #: 结局
    outcome: Outcome = "pending"
    resolve_date: date | None = None
    resolve_price: float | None = None
    #: 持有天数与收益率（未成交则为 None）
    holding_days: int | None = None
    #: **净收益率**：有计划份数与费率时扣佣金/印花税/过户费/申赎费；
    #: 缺份数（如早期计划）时退化为毛口径，并在 note 里说明。
    return_pct: float | None = None
    #: 毛收益率（未扣费），用于对账与展示"费用吃掉了多少"
    return_pct_gross: float | None = None
    #: 追踪到的最新价（用于展示"现在浮盈多少"）
    latest_date: date | None = None
    latest_price: float | None = None
    note: str = ""
    #: D1 双轨：replay 行情回放 / actual 用户真实成交
    source: Literal["replay", "actual"] = "replay"
    plan_id: int | None = None
    side: str = ""
    reason_tag: str = ""
    suggested_price: float | None = None
    slippage_pct: float | None = None
    is_floating: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_date": self.plan_date.isoformat(),
            "kind": self.kind,
            "code": self.code,
            "name": self.name,
            "action": self.action,
            "asset_type": self.asset_type,
            "entry_trigger": self.entry_trigger,
            "stop_price": self.stop_price,
            "take_profit": self.take_profit,
            "filled": self.filled,
            "fill_date": self.fill_date.isoformat() if self.fill_date else None,
            "fill_price": self.fill_price,
            "outcome": self.outcome,
            "resolve_date": self.resolve_date.isoformat() if self.resolve_date else None,
            "resolve_price": self.resolve_price,
            "holding_days": self.holding_days,
            "return_pct": self.return_pct,
            "return_pct_gross": self.return_pct_gross,
            "latest_date": self.latest_date.isoformat() if self.latest_date else None,
            "latest_price": self.latest_price,
            "note": self.note,
            "source": self.source,
            "plan_id": self.plan_id,
            "side": self.side,
            "reason_tag": self.reason_tag,
            "suggested_price": self.suggested_price,
            "slippage_pct": self.slippage_pct,
            "is_floating": self.is_floating,
        }


@dataclass
class PlanOutcomeReport:
    """一批推荐的追踪汇总。"""

    outcomes: list[PlanOutcome] = field(default_factory=list)
    as_of: date | None = None
    #: D1：报表口径。replay 是行情回放（**非实盘成绩**），actual 是真实成交。
    source: Literal["replay", "actual"] = "replay"
    #: 无法归因的真实成交条数（trades.plan_id 为空），必须显式显示而不是丢弃
    unattributed: int = 0
    #: 按买入/卖出分侧留存的滑点样本（一个计划可能有多笔成交）
    slippage_samples: dict[str, list[float]] = field(default_factory=dict)

    @property
    def total(self) -> int:
        """有效样本数：**过期作废的计划不计入**（M-6）。

        早先 90 天回溯窗口不管 `expires_on`，股票推荐 TTL 只有 3 天，
        于是第 4 天以后的"成交"记的是**已作废计划**的成交——
        成交率/胜率混入本应作废的样本，方向偏乐观。
        """
        return sum(1 for o in self.outcomes if o.outcome != "expired_plan")

    @property
    def filled(self) -> list[PlanOutcome]:
        return [o for o in self.outcomes if o.filled]

    def by_outcome(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for o in self.outcomes:
            counts[o.outcome] = counts.get(o.outcome, 0) + 1
        return counts

    @property
    def fill_rate(self) -> float:
        return len(self.filled) / self.total if self.total else 0.0

    @property
    def win_rate(self) -> float | None:
        """已成交中盈利的比例。**未成交的不计入分母**——
        它们既没赚也没亏，混进来会稀释真实胜率。
        """
        done = [o for o in self.outcomes if o.return_pct is not None and o.filled]
        if not done:
            return None
        return sum(1 for o in done if o.return_pct > 0) / len(done)

    @property
    def avg_return(self) -> float | None:
        done = [o for o in self.outcomes if o.return_pct is not None and o.filled]
        if not done:
            return None
        return sum(o.return_pct or 0.0 for o in done) / len(done)

    @property
    def source_label(self) -> str:
        return "实盘执行成绩" if self.source == "actual" else "策略回放（非实盘成绩）"

    @property
    def profit_factor(self) -> float | None:
        """盈亏因子 = 总盈利 / |总亏损|；没有亏损样本时返回 None（不报 ∞）。"""
        done = [
            o.return_pct for o in self.outcomes
            if o.return_pct is not None and o.filled
        ]
        gains = sum(x for x in done if x > 0)
        losses = -sum(x for x in done if x < 0)
        return gains / losses if losses > 0 else None

    @property
    def slippage_avg_by_side(self) -> dict[str, float | None]:
        """买入/卖出**分开**统计滑点。

        符号约定：`slippage_pct = (fill - suggested) / suggested`。
        买入为正 = 买贵了（不利）；卖出为正 = 卖贵了（对卖出方**有利**）。
        混算平均会互相抵消，属于误导，因此必须分侧。
        """
        out: dict[str, float | None] = {}
        for side in ("buy", "sell"):
            values = list(self.slippage_samples.get(side, []))
            if not values:
                values = [
                    o.slippage_pct for o in self.outcomes
                    if o.side == side and o.slippage_pct is not None
                ]
            out[side] = sum(values) / len(values) if values else None
        return out

    def _group_report(self, key_of: Any) -> dict[str, dict[str, Any]]:
        groups: dict[str, list[PlanOutcome]] = {}
        for o in self.outcomes:
            groups.setdefault(str(key_of(o) or "未标注"), []).append(o)
        result: dict[str, dict[str, Any]] = {}
        for key, items in groups.items():
            done = [o.return_pct or 0.0 for o in items if o.return_pct is not None and o.filled]
            wins = sum(x for x in done if x > 0)
            losses = -sum(x for x in done if x < 0)
            result[key] = {
                "count": len(items),
                "samples": len(done),
                "win_rate": (sum(1 for x in done if x > 0) / len(done)) if done else None,
                "profit_factor": (wins / losses) if losses > 0 else None,
                "avg_return": (sum(done) / len(done)) if done else None,
                "note": "样本不足，未计入结论" if len(done) < 10 else "",
            }
        return result

    def by_kind(self) -> dict[str, dict[str, Any]]:
        """按 stock / fund 分组的成绩（F10-2）。样本 < 10 显式标注。"""
        return self._group_report(lambda o: o.kind)

    def by_reason_tag(self) -> dict[str, dict[str, Any]]:
        """按入场信号标签分组的成绩（F10-2），回答「哪类信号在赚钱」。"""
        return self._group_report(lambda o: o.reason_tag)

    def render_lines(self) -> list[str]:
        lines = [
            f"{'=' * 72}",
            f"推荐兑现追踪   {self.as_of or ''}",
            f"{'=' * 72}",
            f"口径：{self.source_label}（{'真实成交' if self.source == 'actual' else '行情回放，不是用户按建议操作的成绩'}）",
            f"共 {self.total} 条已落库推荐",
        ]
        if self.unattributed:
            lines.append(
                f"  ⚠️ 无法归因的真实成交 {self.unattributed} 条（未关联计划），"
                "不计入本报表，也不用回放数据补空"
            )
        counts = self.by_outcome()
        label = {
            "not_filled": "未成交（触发价未达到）",
            "stopped": "已止损",
            "taken_profit": "已止盈",
            "trailing_exit": "吊灯止损离场（剩余仓位）",
            "time_stop": "时间止损离场",
            "expired": "到期按最后价结算",
            "expired_plan": "超过有效期作废（不计入成交率/胜率）",
            "closed_actual": "已平仓（真实成交，未判定了结机制）",
            "pending": "仍在观察",
        }
        for key, name in label.items():
            if counts.get(key):
                lines.append(f"  {name}：{counts[key]} 条")
        lines.append(f"  成交率：{self.fill_rate:.1%}")
        if self.win_rate is not None:
            lines.append(f"  已成交胜率：{self.win_rate:.1%}（未成交不计入分母）")
        if self.avg_return is not None:
            lines.append(f"  已成交平均收益（扣费）：{self.avg_return:+.2%}")
            lines.append("  毛/净口径见每条备注；限价单按计划价成交，不计滑点。")
        if self.profit_factor is not None:
            lines.append(f"  盈亏因子（Σ盈利 ÷ |Σ亏损|）：{self.profit_factor:.2f}")
        slip = self.slippage_avg_by_side
        if slip["buy"] is not None or slip["sell"] is not None:
            buy_text = f"{slip['buy']:+.3%}" if slip["buy"] is not None else "—"
            sell_text = f"{slip['sell']:+.3%}" if slip["sell"] is not None else "—"
            lines.append(
                f"  平均滑点（分侧）：买入 {buy_text}（正=买贵）／卖出 {sell_text}（正=卖得有利）。"
                "两侧符号含义相反，不混算平均。"
            )
        lines.append("")
        lines.append("注意：**未成交不是失败**。条件单的价格没走到，就不该有仓位。")
        lines.append("止损被打掉后价格若继续下跌，说明止损有效；若迅速涨回，说明 ATR 倍数偏紧。")
        return lines


def _load_bars(settings: AppSettings, code: str, start: date, end: date) -> Any:
    """取 [start, end] 的行情（含 high/low；场外基金只有 close）。"""
    from app.analysis.prices import load_price_frame

    try:
        frame = load_price_frame(settings, code, start=start, end=end)
    except Exception as exc:  # noqa: BLE001 - 单只失败不影响整批
        logger.debug(f"[兑现追踪] 取 {code} 行情失败：{exc}")
        return None
    if frame is None or frame.empty:
        return None
    return frame


def track_one(
    settings: AppSettings,
    *,
    plan_date: date,
    code: str,
    name: str,
    kind: str,
    action: str,
    entry_trigger: float | None,
    stop_price: float | None,
    take_profit_price: float | None,
    as_of: date,
    last_price: float | None = None,
    asset_type: str = "",
    shares: float | None = None,
    costs: TradingCostSettings | None = None,
    exit_rules: list[dict[str, Any]] | None = None,
    trailing_distance: float | None = None,
    max_holding_days: int | None = None,
    stop_confirm: Literal["intraday", "close"] = "intraday",
    stop_confirm_buffer: float = 0.003,
) -> PlanOutcome:
    """回放单条推荐，判断成交与结局。

    Args:
        as_of: 观察截止日（通常是今天）。
        take_profit_price: **第一档**止盈价（阶梯的第一层）。
        shares: 计划建议的份数；给出且提供 `costs` 时，收益率扣交易费用。
        costs: 交易成本模型（佣金/印花税/过户费/申赎费）。
        asset_type: 资产类型；缺省按 kind 推断（fund / stock）。
        exit_rules: F01 结构化固定阶梯 `[{tier,label,price,sell_fraction,stop_after}]`。
            **传了才走新状态机**；旧计划不传，保持单档回放结果不突变。
        trailing_distance: 吊灯回撤金额；None = 不启用（长期持有基金即此口径）。
        max_holding_days: 时间止损（交易日）；None = 关闭。
        stop_confirm / stop_confirm_buffer: 止损确认方式与容差。

    Returns:
        `PlanOutcome`；无行情时 outcome 保持 pending 并写明原因。

    Note:
        触发语义：计划默认是**回调买入**（挂低于现价的限价单），
        所以"成交" = 当日**最低价**跌到触发价。这与订单计划里
        `trigger = max(近10日低点, 现价 − 1×ATR)` 的定义一致。
    """
    outcome = PlanOutcome(
        plan_date=plan_date,
        kind=kind,
        code=normalize_code(code),
        name=name,
        action=action,
        asset_type=asset_type,
        entry_trigger=entry_trigger,
        stop_price=stop_price,
        take_profit=take_profit_price,
        last_price=last_price,
    )
    if not entry_trigger or entry_trigger <= 0:
        outcome.note = "计划未给出有效的入场触发价（可能是不可执行的建议）"
        return outcome

    # 从**计划日的下一个交易日**开始观察：计划是在当日收盘后生成的，
    # 当天不可能成交（这一点与模拟仓的 D 决策 / D+1 成交一致）。
    frame = _load_bars(settings, outcome.code, plan_date + timedelta(days=1), as_of)
    if frame is None or frame.empty:
        outcome.note = "计划日之后没有行情（尚未产生新交易日，或数据未同步）"
        return outcome

    # F01：有结构化出场规则时走「固定阶梯 + 保本位移 + 吊灯 + 时间止损」状态机；
    # 旧计划没有该字段，继续走下面的单档回放，历史成绩不突变。
    if exit_rules:
        return _track_structured(
            outcome,
            frame,
            entry_trigger=entry_trigger,
            stop_price=stop_price,
            exit_rules=exit_rules,
            trailing_distance=trailing_distance,
            max_holding_days=max_holding_days,
            stop_confirm=stop_confirm,
            stop_confirm_buffer=stop_confirm_buffer,
            shares=shares,
            costs=costs,
            is_fund=(kind == "fund"),
        )

    is_fund = kind == "fund"
    has_hl = "high" in frame.columns and "low" in frame.columns
    has_open = "open" in frame.columns
    filled = False
    resolved = False

    for row in frame.itertuples(index=False):
        day = row.trade_date.date() if hasattr(row.trade_date, "date") else row.trade_date
        close = float(row.close)
        high = float(getattr(row, "high", close)) if has_hl else close
        low = float(getattr(row, "low", close)) if has_hl else close
        open_price = float(getattr(row, "open", close)) if has_open else close
        outcome.latest_date = day
        outcome.latest_price = close

        # ---- 1) 是否成交（只看一次）----
        if not filled:
            if low <= entry_trigger:
                filled = True
                outcome.filled = True
                outcome.fill_date = day
                # 场外基金只有净值一个价，成交价就是当日净值；
                # 场内标的按触发价成交（限价单不会比委托价更差）。
                # **跳空低开**（M-7）：开盘价已经低于触发价时，挂钩单会在
                # 开盘就成交、价格是开盘价（比限价更便宜）。早先一律记
                # entry_trigger，与"止损跳空按开盘价"的诚实口径不对称，
                # 也把买入成本记贵了（收益偏低）。
                if has_open and not is_fund and open_price < entry_trigger:
                    outcome.fill_price = open_price
                    outcome.note = (
                        f"跳空低开成交：开盘 {open_price:g} 已低于触发价 "
                        f"{entry_trigger:g}，按开盘价成交（比限价更便宜）"
                    )
                else:
                    outcome.fill_price = entry_trigger if not is_fund else close
            else:
                continue  # 还没成交，继续等

        # ---- 2) 成交后判断结局 ----
        # 同时触及止损与止盈时按**保守**记为止损：
        # 日线无法判断当天先后，假设最坏情况。高估胜率比低估更危险。
        if stop_price and low <= stop_price:
            outcome.outcome = "stopped"
            outcome.resolve_date = day
            # **跳空穿越止损**：如果当日开盘就已经低于止损价，
            # 说明价格是跳空穿过去的，实盘**不可能成交在止损价上**——
            # 会以开盘（或更差）成交。按止损价记会**低估亏损**。
            # 实测 600011 在 2026-09-02 开于 6.72、止损 6.80：
            # 按止损价记 -6.85%，按开盘价记 -7.12%，差 0.27 个百分点。
            if has_open and not is_fund and open_price < stop_price:
                outcome.resolve_price = open_price
                outcome.note = (
                    f"跳空穿越止损：开盘 {open_price:g} 已低于止损 "
                    f"{stop_price:g}，按开盘价成交（实盘无法在止损价成交）"
                )
            else:
                outcome.resolve_price = stop_price
            resolved = True
            break
        if take_profit_price and high >= take_profit_price:
            outcome.outcome = "taken_profit"
            outcome.resolve_date = day
            # L-1：跳空高开穿越止盈时，实盘会在**开盘**成交（价格比止盈价更好）。
            # 与止损跳空的保守口径对称：止损按开盘记更差，止盈按开盘记更好。
            # 场外基金只有净值一个价，不存在跳空成交。
            if has_open and not is_fund and open_price > take_profit_price:
                outcome.resolve_price = open_price
                outcome.note = (
                    f"跳空高开止盈：开盘 {open_price:g} 已高于止盈 "
                    f"{take_profit_price:g}，按开盘价成交（比止盈价更好）"
                )
            else:
                outcome.resolve_price = take_profit_price
            resolved = True
            break

    if not resolved:
        if outcome.filled:
            # 成交了但既没打止损也没到止盈 -> 按最新价结算（观察期结束）
            outcome.outcome = "expired"
            outcome.resolve_date = outcome.latest_date
            outcome.resolve_price = outcome.latest_price
            settle_note = "观察期结束仍未触及止损或止盈，按最新价结算"
            # 保留买入时的跳空说明（M-7），不要被结算说明覆盖掉
            outcome.note = f"{outcome.note}；{settle_note}" if outcome.note else settle_note
        else:
            outcome.outcome = "not_filled"
            lowest = "—"
            if has_hl:
                low_col = frame["low"]
                lowest = f"{float(low_col.min()):g}"
            outcome.note = (
                f"触发价 {entry_trigger:g} 从未达到（观察期最低 {lowest}）；"
                "**没成交就没有仓位，这不是亏损**"
            )
        # 到期结算也要算持有天数与浮盈——否则"还拿着"的仓位看不到盈亏。
        # 早先只在止损/止盈分支算，于是 expired 的 holding_days 与
        # return_pct 都是 None，用户无从判断这笔该不该继续拿。
        _finalize(outcome, entry_trigger, shares=shares, costs=costs)
        return outcome

    _finalize(outcome, entry_trigger, shares=shares, costs=costs)
    return outcome


def _track_structured(
    outcome: PlanOutcome,
    frame: Any,
    *,
    entry_trigger: float | None,
    stop_price: float | None,
    exit_rules: list[dict[str, Any]],
    trailing_distance: float | None,
    max_holding_days: int | None,
    stop_confirm: Literal["intraday", "close"],
    stop_confirm_buffer: float,
    shares: float | None,
    costs: TradingCostSettings | None,
    is_fund: bool,
) -> PlanOutcome:
    """F01 出场状态机：固定阶梯 + 保本位移 + 吊灯 + 时间止损。

    设计规格 docs/fix-design-2026-11-11.md §4 F01。关键顺序（保守原则）：

        ① 止损优先（同日既触止损又触止盈，按止损记）
        ② 逐档止盈（while 允许同日连穿多档），每档后把 effective_stop
           上移到该档的 `stop_after`（生成日即可确定的固定价）
        ③ 吊灯离场（仅剩余仓位）：close <= 持仓期最高价 − distance
        ④ 时间止损：持有交易日数达到上限，按 close 结算

    收益率按**分档加权**：`Σ 卖出比例 × (成交价/买入价 − 1)`，
    剩余仓位按最后结算价计。为了复用既有 `compute_fees` 扣费口径，
    把加权毛收益折算成一个「等效结算价」交给 `_finalize`；
    note 里写明这是等效价与分档明细，不冒充真实单笔成交价。

    跳空口径与旧回放一致（M-7 / L-1）：低开按开盘价买入/止损，
    高开按开盘价止盈。场外基金只有净值，不存在跳空。
    """
    has_hl = "high" in frame.columns and "low" in frame.columns
    has_open = "open" in frame.columns
    trigger = float(entry_trigger or 0.0)
    rules = [r for r in exit_rules if float(r.get("price") or 0) > 0]
    fill = 0.0
    remaining = 1.0
    effective_stop = float(stop_price or 0.0)
    running_max = 0.0
    tier = 0
    weighted_gross = 0.0
    tier_notes: list[str] = []
    bars_held = 0
    resolved = False

    for row in frame.itertuples(index=False):
        day = row.trade_date.date() if hasattr(row.trade_date, "date") else row.trade_date
        close = float(row.close)
        high = float(getattr(row, "high", close)) if has_hl else close
        low = float(getattr(row, "low", close)) if has_hl else close
        open_price = float(getattr(row, "open", close)) if has_open else close
        outcome.latest_date = day
        outcome.latest_price = close

        if not outcome.filled:
            if low > trigger:
                continue
            outcome.filled = True
            outcome.fill_date = day
            if has_open and not is_fund and open_price < trigger:
                fill = open_price
                outcome.note = (
                    f"跳空低开成交：开盘 {open_price:g} 已低于触发价 {trigger:g}，按开盘价成交"
                )
            else:
                fill = trigger if not is_fund else close
            outcome.fill_price = fill
            running_max = max(high, fill)
            bars_held = 0
        else:
            bars_held += 1
        running_max = max(running_max, high)

        # ① 止损优先
        stop_hit = (
            low <= effective_stop
            if stop_confirm == "intraday"
            else close <= effective_stop * (1 - stop_confirm_buffer)
        )
        if effective_stop > 0 and stop_hit:
            settle = (
                open_price
                if has_open and not is_fund and open_price < effective_stop
                else effective_stop
            )
            weighted_gross += remaining * (settle / fill - 1.0)
            outcome.outcome = "stopped"
            outcome.resolve_date = day
            outcome.resolve_price = settle
            if settle != effective_stop:
                _append_note(outcome, f"跳空穿越止损，按开盘价 {open_price:g} 结算")
            resolved = True
            break

        # ② 逐档止盈（同日可连穿多档）
        while tier < len(rules) and high >= float(rules[tier]["price"]):
            rule = rules[tier]
            tp = float(rule["price"])
            sell = open_price if has_open and not is_fund and open_price > tp else tp
            portion = min(remaining, max(0.0, float(rule.get("sell_fraction") or 0)))
            if portion <= 0:
                break
            weighted_gross += portion * (sell / fill - 1.0)
            remaining -= portion
            effective_stop = float(rule.get("stop_after") or effective_stop)
            tier_notes.append(
                f"第{tier + 1}档 {tp:g} 卖 {portion:.0%}（成交 {sell:g}）"
                f"→ 剩余止损 {effective_stop:g}"
            )
            tier += 1

        # ③ 吊灯离场（剩余仓位）
        if (
            remaining > 1e-9
            and trailing_distance
            and trailing_distance > 0
            and close <= running_max - trailing_distance
        ):
            weighted_gross += remaining * (close / fill - 1.0)
            outcome.outcome = "trailing_exit"
            outcome.resolve_date = day
            outcome.resolve_price = close
            resolved = True
            break

        # ④ 时间止损
        if remaining > 1e-9 and max_holding_days and bars_held >= max_holding_days:
            weighted_gross += remaining * (close / fill - 1.0)
            outcome.outcome = "time_stop"
            outcome.resolve_date = day
            outcome.resolve_price = close
            resolved = True
            break

    if not outcome.filled:
        outcome.outcome = "not_filled"
        lowest = f"{float(frame['low'].min()):g}" if has_hl else "—"
        outcome.note = (
            f"触发价 {trigger:g} 从未达到（观察期最低 {lowest}）；"
            "**没成交就没有仓位，这不是亏损**"
        )
        return outcome

    last_settle = float(outcome.resolve_price or outcome.latest_price or fill)
    if not resolved:
        outcome.outcome = "expired"
        outcome.resolve_date = outcome.latest_date
        weighted_gross += remaining * (last_settle / fill - 1.0)
        _append_note(outcome, "观察期结束仍未触发任何出场规则，按最新价结算剩余仓位")

    # 等效结算价：让 `_finalize` 既有的扣费口径直接复用分档加权收益。
    outcome.resolve_price = fill * (1.0 + weighted_gross)
    if tier_notes:
        _append_note(outcome, "分档：" + "；".join(tier_notes))
    _append_note(
        outcome,
        f"分档加权毛收益 {weighted_gross:+.2%}；resolve_price 为等效结算价"
        "（非单笔真实成交价），费用按等效成交额扣",
    )
    _finalize(outcome, trigger, shares=shares, costs=costs)
    return outcome


def _fee_adjusted_return(
    *,
    asset_type: str,
    fill: float,
    resolve: float,
    shares: float,
    holding_days: int,
    costs: TradingCostSettings,
    share_class: str = "",
) -> tuple[float, str] | None:
    """按**计划份数**扣双边费用后的收益率（L-2）。

    早先的追踪收益率是纯价差（毛口径）。场外基金双边申购 1.5% +
    短期赎回 0.5%，一笔 +1% 的"止盈"实际是亏的——毛口径会推翻结论。
    股票/ETF 的 5 元最低佣金同理：小账户 2000 元一笔，双边可能吃掉 0.5%。

    滑点不计：追踪的是**限价/条件单**，成交价就是计划价或更好；
    再叠一层滑点会重复惩罚。费用口径与模拟仓 `compute_fees` 同一套。
    """
    if fill <= 0 or resolve <= 0 or shares <= 0:
        return None
    no_slip = replace(costs, slippage_rate=0.0)
    _, buy_fee = compute_fees(
        side="buy", price=fill, shares=shares, asset_type=asset_type,
        costs=no_slip, share_class=share_class,
    )
    _, sell_fee = compute_fees(
        side="sell",
        price=resolve,
        shares=shares,
        asset_type=asset_type,
        costs=no_slip,
        holding_days=holding_days,
    )
    invested = buy_fee.gross + buy_fee.total
    if invested <= 0:
        return None
    proceeds = sell_fee.gross - sell_fee.total
    detail = (
        f"买入费 {buy_fee.total:,.2f} + 卖出费 {sell_fee.total:,.2f}；"
        "限价单按计划价成交，不计滑点"
    )
    return (proceeds - invested) / invested, detail


def _append_note(outcome: PlanOutcome, text: str) -> None:
    outcome.note = f"{outcome.note}；{text}" if outcome.note else text


def _finalize(
    outcome: PlanOutcome,
    entry_trigger: float,
    *,
    shares: float | None = None,
    costs: TradingCostSettings | None = None,
) -> None:
    """统一算持有天数与收益率（止损/止盈/到期结算三条路径共用）。"""
    if not outcome.filled or not outcome.resolve_date or not outcome.fill_date:
        return
    outcome.holding_days = (outcome.resolve_date - outcome.fill_date).days
    fill = outcome.fill_price or entry_trigger
    if not (fill > 0 and outcome.resolve_price):
        return

    gross = outcome.resolve_price / fill - 1.0
    outcome.return_pct_gross = gross
    outcome.return_pct = gross
    if costs is None:
        return

    asset_type = outcome.asset_type or ("fund" if outcome.kind == "fund" else "stock")
    if not shares or shares <= 0:
        _append_note(outcome, "计划缺建议份数，收益率未扣费（毛口径）")
        return
    net = _fee_adjusted_return(
        asset_type=asset_type,
        fill=fill,
        resolve=outcome.resolve_price,
        shares=shares,
        holding_days=outcome.holding_days,
        costs=costs,
        share_class=fund_share_class(outcome.name),
    )
    if net is None:
        return
    outcome.return_pct, detail = net
    _append_note(outcome, f"收益率已扣交易费用（{detail}）")


def track_plans(
    settings: AppSettings,
    *,
    as_of: date | None = None,
    days: int = 90,
    kind: str | None = None,
    write: bool = False,
) -> PlanOutcomeReport:
    """追踪最近 N 天内落库的全部推荐。

    Args:
        days: 回溯多少个自然日。
        kind: 只看 `stock` 或 `fund`。
        write: 是否把结果写回 `trade_plan`（更新 outcome 等列）。
    """
    day = as_of or date.today()
    params: dict[str, Any] = {"since": day - timedelta(days=days)}
    clause = ""
    if kind:
        clause = " AND kind = :kind"
        params["kind"] = kind

    frame = read_df(
        text(
            f"""
            SELECT id, plan_date, kind, code, name, action, asset_type,
                   last_price, entry_trigger, stop_price, take_profit_json,
                   exit_rules_json, trailing_json, shares, status, expires_on,
                   holding_mode, outcome_source, actual_fill_price
            FROM trade_plan
            WHERE plan_date >= :since AND entry_trigger IS NOT NULL AND ledger_alias = ''
              AND (outcome_source IS NULL OR outcome_source <> 'actual')
              {clause}
            ORDER BY plan_date DESC, kind, code
            """  # noqa: S608 - 仅拼接固定字面量
        ),
        params,
        engine=get_engine(settings),
    )
    report = PlanOutcomeReport(as_of=day, source="replay")
    if frame.empty:
        return report
    trading = getattr(settings, "trading", None)
    costs = trading.to_cost_settings() if trading is not None else None
    exec_cfg = resolve_execution(settings)

    for row in frame.to_dict("records"):
        plan_day = row["plan_date"]
        if hasattr(plan_day, "date"):
            plan_day = plan_day.date()
        expires_on = row.get("expires_on")
        if hasattr(expires_on, "date"):
            expires_on = expires_on.date()
        status = str(row.get("status") or "pending")
        # M-6：超过 TTL 且尚未终结的计划**作废**，不再回放"是否成交"。
        # 已经成交/止损/止盈/用户标记过的保持原结局（那是真实发生的事，不作废）。
        if expires_on is not None and day > expires_on and status == "pending":
            report.outcomes.append(
                PlanOutcome(
                    plan_date=plan_day,
                    kind=str(row["kind"]),
                    code=str(row["code"]),
                    name=str(row.get("name") or ""),
                    action=str(row.get("action") or "buy"),
                    entry_trigger=_num(row.get("entry_trigger")),
                    stop_price=_num(row.get("stop_price")),
                    last_price=_num(row.get("last_price")),
                    outcome="expired_plan",
                    resolve_date=expires_on,
                    note=(
                        f"超过有效期 {expires_on}（计划生成于 {plan_day}），已作废——"
                        "过期的触发价今天可能已毫无意义，不计入成交率/胜率"
                    ),
                )
            )
            continue
        tp_price: float | None = None
        raw_tp = row.get("take_profit_json")
        if raw_tp:
            try:
                items = json.loads(raw_tp) or []
                if items:
                    tp_price = float(items[0].get("price"))
            except (TypeError, ValueError):
                tp_price = None

        # F01：新计划用完整结构化阶梯；旧计划没有 exit_rules_json 时保持
        # 单档回放（tp_price 来自 take_profit_json[0]），历史成绩不突变。
        rules = _parse_json(row.get("exit_rules_json"))
        exit_rules: list[dict[str, Any]] | None = None
        trailing_distance: float | None = None
        max_holding_days: int | None = None
        if isinstance(rules, list) and rules:
            exit_rules = [r for r in rules if isinstance(r, dict)]
            trailing = _parse_json(row.get("trailing_json"))
            long_term = str(row.get("holding_mode") or "") == "long_term"
            if isinstance(trailing, dict) and trailing.get("enabled", True):
                trailing_distance = _num(trailing.get("distance"))
            # 长期持有基金不套用吊灯与时间止损（M-3 口径）
            if not long_term:
                max_holding_days = exec_cfg.max_holding_days
            if long_term:
                trailing_distance = None

        report.outcomes.append(
            track_one(
                settings,
                plan_date=plan_day,
                code=str(row["code"]),
                name=str(row.get("name") or ""),
                kind=str(row["kind"]),
                action=str(row.get("action") or "buy"),
                entry_trigger=_num(row.get("entry_trigger")),
                stop_price=_num(row.get("stop_price")),
                take_profit_price=tp_price,
                as_of=day,
                last_price=_num(row.get("last_price")),
                asset_type=str(row.get("asset_type") or ""),
                shares=_num(row.get("shares")),
                costs=costs,
                exit_rules=exit_rules,
                trailing_distance=trailing_distance,
                max_holding_days=max_holding_days,
                stop_confirm=exec_cfg.stop_confirm,
                stop_confirm_buffer=exec_cfg.stop_confirm_buffer,
            )
        )

    if write and report.outcomes:
        _persist_outcomes(settings, report.outcomes)
    return report


def pending_overdue_count(
    settings: AppSettings,
    *,
    as_of: date | None = None,
    engine: Any = None,
) -> int:
    """统计「已过期但仍是 pending」的待执行计划条数（F10-1）。

    这些计划本该被用户标记执行或跳过，却一直挂着。日报顶部要提醒，
    否则「忘了执行」会被误读成「系统没有建议」。查询失败返回 0，
    调用方应把异常留痕（不能让提醒功能自己拖垮日报）。
    """
    day = as_of or date.today()
    frame = read_df(
        text(
            """
            SELECT count(*) AS n
            FROM trade_plan
            WHERE status = 'pending' AND plan_date < :day
            """
        ),
        {"day": day},
        engine=engine or get_engine(settings),
    )
    if frame.empty:
        return 0
    value = frame.iloc[0]["n"]
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _reason_tag(row: dict[str, Any]) -> str:
    """从计划的入场方式 / 理由里推断信号标签（F10-3）。"""
    style = str(row.get("entry_style") or "").lower()
    if style in ("pullback", "breakout", "market"):
        return {"market": "momentum"}.get(style, style)
    raw = str(row.get("reasons_json") or "")
    if "均值回归" in raw or "mean_reversion" in raw:
        return "mean_reversion"
    if "动量" in raw or "momentum" in raw:
        return "momentum"
    return "未标注"


def actual_outcomes(
    settings: AppSettings,
    *,
    as_of: date | None = None,
    days: int = 90,
    engine: Any = None,
) -> PlanOutcomeReport:
    """真实成交轨（`actual`）成绩：以 `trades.plan_id` 关联计划配对盈亏。

    D1 双轨记账的关键一半：页面上的「胜率」此前是行情回放成绩，
    被误读成实盘成绩。这里只看**用户真实录入的成交**：

    * 有 `plan_id` 的成交按计划分组，买入成本（含费）与卖出收入（扣费）配对；
      卖出份额不足时按最近成交价估算剩余市值，明确标注「浮动」；
    * 无 `plan_id` 的历史成交归入「无法归因」桶并**显式计数**，
      绝不拿回放数据补空；
    * 滑点按买入/卖出分侧留存，符号含义相反，不混算平均。

    Returns:
        `PlanOutcomeReport(source="actual")`；无成交时 `total=0`，
        **不 fallback 到 replay**（否则口径又混了）。
    """
    day = as_of or date.today()
    eng = engine or get_engine(settings)
    frame = read_df(
        text(
            """
            SELECT t.id AS trade_id, t.code AS tcode, t.trade_date, t.side,
                   t.price, t.shares, t.fee, t.plan_id, t.suggested_price,
                   t.slippage_pct, t.exec_source,
                   p.plan_date, p.kind, p.code AS pcode, p.name, p.asset_type,
                   p.action, p.entry_trigger, p.stop_price, p.last_price,
                   p.entry_limit, p.entry_style, p.reasons_json, p.outcome_source
            FROM trades t
            LEFT JOIN trade_plan p ON p.id = t.plan_id
            WHERE t.trade_date >= :since
            ORDER BY t.trade_date, t.id
            """
        ),
        {"since": day - timedelta(days=days)},
        engine=eng,
    )
    report = PlanOutcomeReport(as_of=day, source="actual")
    if frame.empty:
        return report

    groups: dict[int, list[dict[str, Any]]] = {}
    for row in frame.to_dict("records"):
        pid = row.get("plan_id")
        if pid is None or pid != pid:  # NaN != NaN
            report.unattributed += 1
            continue
        groups.setdefault(int(pid), []).append(row)
        side = str(row.get("side") or "")
        suggested = _num(row.get("suggested_price")) or _num(row.get("entry_limit"))
        price = _num(row.get("price"))
        slip = _num(row.get("slippage_pct"))
        if slip is None and suggested and price:
            slip = (price - suggested) / suggested
        if slip is not None and side in ("buy", "sell"):
            report.slippage_samples.setdefault(side, []).append(float(slip))

    for pid, rows in groups.items():
        first = rows[0]
        buys = [r for r in rows if str(r.get("side")) == "buy"]
        sells = [r for r in rows if str(r.get("side")) == "sell"]
        if not buys:
            continue
        buy_shares = sum(float(r.get("shares") or 0) for r in buys)
        buy_cost = sum(
            float(r.get("price") or 0) * float(r.get("shares") or 0) + float(r.get("fee") or 0)
            for r in buys
        )
        sell_shares = sum(float(r.get("shares") or 0) for r in sells)
        sell_net = sum(
            float(r.get("price") or 0) * float(r.get("shares") or 0) - float(r.get("fee") or 0)
            for r in sells
        )
        closed = sell_shares + 1e-9 >= buy_shares
        # rows 按 (trade_date, id) 升序，**最后一行才是最近成交价**。
        # 早先取 first（最早那笔买入价），未平仓市值就永远按建仓价估，
        # 涨了显示不赚、跌了显示不亏，而注释却写着「最近成交价」。
        last_price = _num(rows[-1].get("price")) or _num(first.get("price")) or 0.0
        if closed:
            proceeds = sell_net
            note = (
                "真实成交配对：买入成本与卖出净收入均已计入手续费；"
                "盈亏见收益率。未判定了结机制（止损/止盈/手动），"
                "因此不标「已止盈」——亏钱平仓同样是这个结局"
            )
            floating = False
            outcome_label: Outcome = "closed_actual"
        else:
            remaining = buy_shares - sell_shares
            proceeds = sell_net + remaining * last_price
            note = (
                "未平仓：剩余份额按**最近成交价**估算市值，属浮动盈亏，"
                "不是实时市值，也不代表已落袋"
            )
            floating = True
            outcome_label = "pending"
        ret = (proceeds / buy_cost - 1.0) if buy_cost > 0 else None
        plan_day = first.get("plan_date") or first.get("trade_date")
        if hasattr(plan_day, "date"):
            plan_day = plan_day.date()
        fill_day = first.get("trade_date")
        if hasattr(fill_day, "date"):
            fill_day = fill_day.date()
        last_day = rows[-1].get("trade_date")
        if hasattr(last_day, "date"):
            last_day = last_day.date()
        suggested = _num(buys[0].get("suggested_price")) or _num(first.get("entry_limit"))
        fill_price = _num(buys[0].get("price"))
        slip_pct = _num(buys[0].get("slippage_pct"))
        if slip_pct is None and suggested and fill_price:
            slip_pct = (fill_price - suggested) / suggested
        report.outcomes.append(
            PlanOutcome(
                plan_date=plan_day,
                kind=str(first.get("kind") or "stock"),
                code=str(first.get("tcode") or first.get("pcode") or ""),
                name=str(first.get("name") or ""),
                action=str(first.get("action") or "buy"),
                asset_type=str(first.get("asset_type") or ""),
                entry_trigger=_num(first.get("entry_trigger")),
                stop_price=_num(first.get("stop_price")),
                last_price=_num(first.get("last_price")),
                filled=True,
                fill_date=fill_day,
                fill_price=fill_price,
                outcome=outcome_label,
                resolve_date=last_day if closed else None,
                resolve_price=proceeds / buy_shares if buy_shares else None,
                holding_days=(last_day - fill_day).days if last_day and fill_day else None,
                return_pct=ret,
                return_pct_gross=ret,
                latest_date=last_day,
                latest_price=last_price,
                note=note,
                source="actual",
                plan_id=pid,
                side="buy",
                reason_tag=_reason_tag(first),
                suggested_price=suggested,
                slippage_pct=slip_pct,
                is_floating=floating,
            )
        )
    return report


def mark_plan_executed(
    settings: AppSettings,
    plan_id: int,
    *,
    fill_price: float | None = None,
    fill_date: date | None = None,
    engine: Any = None,
) -> dict[str, Any]:
    """把一条交易计划标记为「已执行」，并回填成交价（用户手工确认）。

    边界（很重要）
    --------------
    * 只改**计划台账**（`trade_plan`），**不动 `trades` / `portfolio`**。
      真实持仓仍由「录成交」维护 —— 否则同一次买入会被记两遍，
      持仓份额凭空变多。
    * `status='expired'` 的计划拒绝标记：计划已过期，此时再回填成交价
      会让"过期计划"看起来像"按时执行"，是对历史的篡改。
      真实成交请直接在持仓页录入。

    Args:
        fill_price: 实际成交价。不传则沿用已回填的价格；从未回填过才依次退到
            委托价 / 触发价 / 决策日现价。
        fill_date: 实际成交日。不传则沿用已回填的日期；没有才用今天。

    **重复调用不会覆盖已录入的真实成交价**（用户点两次按钮是常事，
    把 7.42 悄悄改成计划价 7.30 属于篡改历史）。

    Raises:
        LookupError: 计划不存在（调用方映射 404）。
        ValueError: 已过期 / 没有可用价格 / 成交日早于计划生成日。
    """
    from sqlalchemy import select

    eng = engine or get_engine(settings)
    with transaction(eng) as conn:
        row = conn.execute(
            select(trade_plan).where(trade_plan.c.id == plan_id).with_for_update()
        ).mappings().first()
        if row is None:
            raise LookupError(f"交易计划 #{plan_id} 不存在")
        if row.get("ledger_alias"):
            raise ValueError(f"请在券商账本 {row['ledger_alias']} 导入计划成交")

        status = str(row["status"] or "pending")
        if status == "expired":
            raise ValueError(
                "该计划已过期（expires_on），拒绝回填成交；"
                "如果确实成交了，请在持仓页录入成交流水"
            )

        plan_day = row["plan_date"]
        if hasattr(plan_day, "date"):
            plan_day = plan_day.date()

        # 重复点击「标记已执行」不能把**已经录进去的真实成交价**改掉。
        # 只有显式传了新价格才覆盖，否则沿用已有值（没有才退到计划价）。
        already_done = status == "done" and bool(row.get("filled"))
        existing_price = _num(row.get("actual_fill_price")) or _num(row.get("fill_price"))
        existing_day = row.get("fill_date")
        if hasattr(existing_day, "date"):
            existing_day = existing_day.date()

        price = fill_price
        if price is None and already_done:
            price = existing_price
        if price is None:
            for key in ("entry_limit", "entry_trigger", "last_price"):
                price = _num(row.get(key))
                if price:
                    break
        if not price or price <= 0:
            raise ValueError("该计划没有可用价格（委托价/触发价/现价都为空），请显式传 fill_price")

        day = fill_date or (existing_day if already_done else None) or date.today()
        if day < plan_day:
            raise ValueError(f"成交日 {day} 早于计划生成日 {plan_day}")

        # F03：真实成交价与行情回放价**分列**。
        # `actual_fill_price` 存用户填的真实价、`outcome_source='actual'`
        # 让 track_plans 的回放彻底跳过这行；`fill_price` 若已有回放价就保留，
        # 不覆盖历史回放结果（旧报表仍能对账）。
        suggested = _num(row.get("entry_limit")) or _num(row.get("entry_trigger"))
        slip = ((float(price) - suggested) / suggested) if suggested else None
        values: dict[str, Any] = {
            "status": "done",
            "filled": True,
            "fill_date": day,
            "actual_fill_price": float(price),
            "outcome_source": "actual",
            "slippage_pct": slip,
            "checked_at": day,
        }
        if not existing_price:
            values["fill_price"] = float(price)
        # 之前的机器回放判定"没成交"时，用户手工确认执行 → 以用户为准，
        # 但不能留一个自相矛盾的 outcome='not_filled' + filled=True。
        if str(row.get("outcome") or "") in ("", "not_filled"):
            values["outcome"] = "pending"

        conn.execute(trade_plan.update().where(trade_plan.c.id == plan_id).values(**values))

        updated = dict(row)
        updated.update(values)
        updated["id"] = plan_id
    logger.info(f"[交易计划] #{plan_id} {row['code']} 标记已执行 @ {float(price):g}（{day}）")
    return updated


def _parse_json(value: Any) -> Any:
    """解析落库的 JSON 文本；空值/坏值返回 None，绝不抛到调用方。"""
    if value is None or value == "":
        return None
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _num(value: Any) -> float | None:
    """SQL NULL 经 pandas 变 NaN，`nan is not None` 且 `bool(nan)` 都为真——
    必须显式过滤（这个坑在本项目里踩过多次）。"""
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result else None


def _persist_outcomes(settings: AppSettings, outcomes: list[PlanOutcome]) -> int:
    """把追踪结果写回 `trade_plan`（按 plan_date + kind + code 匹配）。"""
    rows: list[dict[str, Any]] = []
    for o in outcomes:
        rows.append(
            {
                "plan_date": o.plan_date,
                "kind": o.kind,
                "code": o.code,
                "filled": o.filled,
                "fill_date": o.fill_date,
                "fill_price": o.fill_price,
                "outcome": o.outcome,
                "outcome_json": json.dumps(o.to_dict(), ensure_ascii=False),
                "realized_pct": o.return_pct,
                "checked_at": o.latest_date,
                # M-6：过期作废的计划把 status 置为 expired，
                # 与 mark_plan_executed 的"过期拒绝回填"口径一致
                "status": "expired" if o.outcome == "expired_plan" else None,
            }
        )
    if not rows:
        return 0
    with transaction(get_engine(settings)) as conn:
        for row in rows:
            values = {
                "filled": row["filled"],
                "fill_date": row["fill_date"],
                "fill_price": row["fill_price"],
                "outcome": row["outcome"],
                "outcome_json": row["outcome_json"],
                "realized_pct": row["realized_pct"],
                "checked_at": row["checked_at"],
            }
            # M-6：只有过期作废才动 status——None 会把用户已标记的
            # done/expired 覆盖成 NULL，那是破坏数据。
            if row["status"]:
                values["status"] = row["status"]
            conn.execute(
                trade_plan.update()
                .where(
                    (trade_plan.c.plan_date == row["plan_date"])
                    & (trade_plan.c.kind == row["kind"])
                    & (trade_plan.c.code == row["code"])
                    & (trade_plan.c.ledger_alias == "")
                    # F03：用户确认的真实成交轨，行情回放不得覆盖
                    & (
                        (trade_plan.c.outcome_source.is_(None))
                        | (trade_plan.c.outcome_source != "actual")
                    )
                )
                .values(**values)
            )
    logger.info(f"[兑现追踪] 回写 {len(rows)} 条推荐结果")
    return len(rows)


__all__ = [
    "PlanOutcome",
    "PlanOutcomeReport",
    "mark_plan_executed",
    "track_one",
    "track_plans",
]
