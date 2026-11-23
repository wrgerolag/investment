"""可执行方案：建仓 / 定投 / 止盈。

用户的诉求
----------
「我的目标是我可以通过这个程序的结果进行建仓定投和止盈」——
所以这个模块产出的必须是**能照着做的东西**：
具体代码、具体金额、具体触发条件、以及什么情况下该放弃。

设计原则
--------
1. **先定预算，再选品种**（顺序不能反）。
   自主筛选器会告诉我们"哪类现在最强"，但**不能让它决定配多少**。
   如果让筛选器决定权重，结果必然是"全押当下最热的类别"——
   那是追涨，与"保守型"直接冲突。
   所以：仓位预算来自**市场温度 + 用户风险预算**（已有的评分体系），
   筛选器只在预算内挑品种。

2. **按风险预算分配，不按收益预期分配**。
   用户可接受 15-17% 回撤，这是硬约束。所以固收腿必须占住底仓。

3. **每个方案都要写清失效条件**。
   只讲"买什么"不讲"什么时候该卖/该停"的建议是不可执行的。

4. **止盈用规则而不是感觉**。
   分批止盈（涨到 +20%/+35%/+50% 各减一部分）+ 跟踪止损，
   避免"涨了舍不得卖、跌回去后悔"。

诚实声明
--------
* 金额是基于**假设的组合规模**算出来的，用户要按自己的实际资金等比缩放。
* 触发阈值（止盈 +20% 等）是**惯例值**，不是从数据优化出来的；
  本项目**不做**为这些阈值做参数寻优（那会过拟合）。
* 本模块不预测收益，只把已经算好的市场判断翻译成可执行动作。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from loguru import logger

from app.analysis.screener import CATEGORY_TARGETS, Candidate
from app.config import AppSettings

#: 止盈档位：涨幅达到这些阈值时各减一部分仓
#:
#: 为什么用固定档位而不是优化出来的数字：止盈阈值高度依赖个人风险偏好与
#: 市场环境，用历史数据优化出来的"最优止盈线"几乎必然是过拟合。
#: 这里用分批止盈的惯例做法，并明确标注它未经优化。
TAKE_PROFIT_LADDER: tuple[tuple[float, float], ...] = (
    (0.20, 0.25),  # 涨 20% -> 减 25% 仓位
    (0.35, 0.35),  # 涨 35% -> 再减 35%
    (0.50, 0.50),  # 涨 50% -> 再减 50%
)

#: 各类别的默认止损线（负值）。固收类容忍度更低是有意的：
#: 债券基金出现明显回撤通常意味着信用事件，不该"扛"；
#: 而权益类回撤是常态，止损线必须留足空间，否则会被正常波动震出去。
DEFAULT_STOP_LOSS: dict[str, float] = {
    "固收": -0.05,
    "货币": -0.005,
    "权益指数": -0.15,
    "权益主动": -0.15,
    "商品": -0.12,
    "QDII": -0.15,
}

#: 各类别的止损说明（**类别专属**）
#:
#: 早先版本对所有类别都写"债券基金出现明显回撤通常意味着信用事件"，
#: 对权益基金是**错的**——权益回撤是常态而非信用事件，两者的止损含义
#: 完全不同。这里按类别分开写。
STOP_LOSS_EXPLANATION: dict[str, str] = {
    "固收": "债券基金出现明显回撤通常意味着信用事件或利率快速上行，不要扛",
    "货币": "货币基金几乎不该有回撤，一旦出现说明流动性或数据异常，应立即检查",
    "权益指数": "指数回撤是常态；止损的意义是给单次损失设上限，不是预测方向",
    "权益主动": "除止损外还要关注基金经理是否更换、投资风格是否漂移",
    "商品": "商品波动来自供需与避险情绪，止损需留足空间否则容易被震出去",
    "QDII": "除价格回撤还要注意汇率与额度限制（可能暂停申购导致无法补仓）",
}


def stop_loss_note(category: str, stop: float) -> str:
    """生成**类别专属**的止损说明（不要一句套所有类别）。"""
    base = STOP_LOSS_EXPLANATION.get(category, "按既定止损线执行，不要临场改主意")
    return f"若跌破止损线 {stop:.0%} 应执行止损。{base}"

#: 各类别的默认定投周期（月）
DEFAULT_DCA_PERIOD: dict[str, str] = {
    "固收": "monthly",
    "货币": "monthly",
    "权益指数": "monthly",
    "权益主动": "monthly",
    "商品": "monthly",
    "QDII": "monthly",
}


@dataclass
class ActionSettings:
    """方案参数。"""

    #: 假设的组合规模（用户按实际资金等比缩放）
    portfolio_size: float = 200_000.0
    #: 定投建议分几期建仓（避免一次性买在高点）
    dca_times: int = 6
    #: 单类最多占组合的比例（防止押注单一类别）
    max_category_weight: float = 0.45
    #: 单只标的占组合的上限
    max_single_weight: float = 0.25
    #: 是否生成止盈方案
    with_take_profit: bool = True
    #: 已有持仓的止盈阈值来源（None 表示用 TAKE_PROFIT_LADDER 第一档）
    take_profit_first: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "假设组合规模": self.portfolio_size,
            "定投期数": self.dca_times,
            "单类上限": self.max_category_weight,
            "单标的上限": self.max_single_weight,
        }


@dataclass
class ActionItem:
    """一条可执行方案。"""

    action: str  # open / dca / take_profit / reduce / hold / watch
    code: str
    name: str
    asset_type: str = "fund"
    category: str = ""
    amount: float | None = None
    suggested_weight: float | None = None
    current_weight: float | None = None
    dca_period: str | None = None
    dca_amount: float | None = None
    dca_times: int | None = None
    trigger_type: str | None = None
    trigger_value: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    score: float | None = None
    reason: str = ""
    risk: str = ""
    priority: int = 0
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_row(self, plan_date: date) -> dict[str, Any]:
        import json

        return {
            "plan_date": plan_date,
            "action": self.action,
            "code": self.code,
            "name": self.name,
            "asset_type": self.asset_type,
            "category": self.category,
            "amount": self.amount,
            "suggested_weight": self.suggested_weight,
            "current_weight": self.current_weight,
            "dca_period": self.dca_period,
            "dca_amount": self.dca_amount,
            "dca_times": self.dca_times,
            "trigger_type": self.trigger_type,
            "trigger_value": self.trigger_value,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "score": self.score,
            "reason": self.reason,
            "risk": self.risk,
            "evidence_json": json.dumps(self.evidence, ensure_ascii=False, default=str),
            "priority": self.priority,
        }

    def render(self) -> str:
        """人类可读的一行（CLI/日报用）。"""
        head = f"{self.code} {self.name}"
        if self.action == "open":
            return f"【建仓】{head} 首笔 {self.amount:,.0f} 元，占组合 {self.suggested_weight:.1%}"
        if self.action == "dca":
            return (
                f"【定投】{head} 每期 {self.dca_amount:,.0f} 元 × {self.dca_times} 期"
                f"（{self.dca_period}），目标占组合 {self.suggested_weight:.1%}"
            )
        if self.action == "take_profit":
            return (
                f"【止盈】{head} 触发线 +{self.trigger_value:.0%}，"
                f"建议减仓，预计落袋 {self.amount:,.0f} 元"
            )
        if self.action == "reduce":
            return f"【减仓】{head} 当前 {self.current_weight:.1%} -> 目标 {self.suggested_weight:.1%}"
        if self.action == "hold":
            return f"【持有】{head} 维持，止损 {self.stop_loss:.0%}"
        return f"【观察】{head}"


@dataclass
class ActionPlanReport:
    """一次生成的完整方案。"""

    plan_date: date
    market_score: float | None = None
    position_advice: str = ""
    regime: str = ""
    items: list[ActionItem] = field(default_factory=list)
    budget: dict[str, float] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)

    def by_action(self, action: str) -> list[ActionItem]:
        return [i for i in self.items if i.action == action]

    def to_dict(self) -> dict[str, Any]:
        return {
            "日期": self.plan_date.isoformat(),
            "市场温度": self.market_score,
            "仓位建议": self.position_advice,
            "市场状态": self.regime,
            "类别预算": {k: round(v, 4) for k, v in self.budget.items()},
            "方案": [
                {**item.to_row(self.plan_date), "一行摘要": item.render()} for item in self.items
            ],
            "说明": self.notes,
            "风险": self.risks,
        }


#: 权益内部拆分：指数 : 主动（M-22）。指数更透明、费率更低，默认偏指数。
#: 这是本模块的**结构常数**，不随温度档变化；随温度档变化的是权益**合计**。
EQUITY_INDEX_SHARE: float = 0.60

#: 商品 / 货币在三个温度档的占比（结构常数，不随档位变化）。
#: 权益与固收的合计由 config 的温度档位派生；进攻档不留货币（钱要干活），
#: 防守档货币是常数（危机里留着现金才能捡便宜），均衡档货币吃"剩余"。
#: 保证预算合计恒为 1——合计不足 1 意味着有一部分资金没有去向，那是藏决策。
ATTACK_COMMODITY: float = 0.10
BALANCE_COMMODITY: float = 0.10
DEFEND_COMMODITY: float = 0.05
DEFEND_MONEY: float = 0.15


def _cap_and_renormalize(
    budget: dict[str, float], cap: float
) -> tuple[dict[str, float], list[str]]:
    """把各类别裁到单类上限以内，砍掉的额度按原占比还给仍有空间的类别（M-29）。

    为什么必须重归一：早先直接 `min(v, cap)` 就返回，预算合计会静默缩水
    （实测 max_category_weight=0.30 时进攻档合计只剩 85%，15% 的去向不明，
    报告说"目标 60%"，照做后实际 80%+ 却没有任何警告）。重归一保证
    合计仍是 1，同时把"哪类被裁过、裁掉多少"显式说出来。
    """
    total = sum(budget.values())
    if total <= 0 or cap <= 0:
        return dict(budget), []
    capped = {k: min(v, cap) for k, v in budget.items()}
    trimmed = [k for k, v in budget.items() if v > cap + 1e-12]
    # 迭代把差额还给未触顶的类别（触顶集合只会变小，几次内收敛）
    for _ in range(16):
        shortfall = total - sum(capped.values())
        if shortfall <= 1e-9:
            break
        room = {k: cap - v for k, v in capped.items() if v < cap - 1e-12}
        if not room:
            break  # 全部触顶：数学上不可避免（类别数 × cap < 1），如实保留
        base = sum(budget[k] for k in room) or 1.0
        for k in room:
            capped[k] = min(cap, capped[k] + shortfall * budget[k] / base)
    notes = [
        f"「{k}」预算 {budget[k]:.1%} 超过单类上限 {cap:.1%}，已裁到上限；"
        f"裁掉的额度按占比还给其它类别（合计仍为 100%）"
        for k in trimmed
    ]
    return capped, notes


class ActionPlanBuilder:
    """把"市场判断 + 筛选结果 + 现有持仓"翻译成可执行方案。"""

    def __init__(self, settings: AppSettings, action: ActionSettings | None = None) -> None:
        self.settings = settings
        self.action = action or ActionSettings()

    # -- 预算：来自市场温度，不来自筛选器 ---------------------------------

    def category_budget(self, advice: str, *, equity_scale: float = 1.0) -> dict[str, float]:
        """按市场温度给出**类别预算**（占组合比例）。

        这是本模块最重要的函数：**仓位由市场温度决定，不由筛选器决定**。
        筛选器只负责在每个类别里挑品种。

        M-22：权益/固收的合计从 config 的温度档位**派生**，不再另写一套
        硬编码。早先的矛盾：进攻档 config 说股票上限 80%，方案权益合计
        只有 70%；均衡档 position_advice 广告"基金 20-30%"，方案固收给到
        35%——用户改 config 没有任何效果。派生关系：

            进攻：权益 = scoring.attack_stock_cap
            均衡：权益 = balance_stock_range 中值，
                  固收 = balance_fund_range 中值（与 position_advice 同源）
            防守：权益 = scoring.defend_stock_cap，
                  固收 ≥ scoring.defend_bond_floor（不足用下限补齐）

        固收在进攻/防守档吃"剩余"（1 − 权益 − 商品 − 货币），
        这样合计恒为 1，没有藏起来的资金去向。
        """
        # F08 / D4：三档的 equity / fixed_income / cash 统一从
        # `budget.target_budget()` 读取，不再在本函数里另算一套。
        # 细分（权益指数/主动、商品/货币）只负责把这三个总量摊开，
        # 摊开前后合计恒为 1，不会凭空造出或吃掉资金。
        from app.analysis.budget import target_budget

        target = target_budget(advice, self.settings)
        equity = max(0.0, target.equity)
        fixed = max(0.0, target.fixed_income)
        cash = max(0.0, target.cash)
        # 019 / M-16：组合层风控（target_vol、回撤保护）原先只作用于
        # trade_plan 的条件单，/api/pick 的可执行方案完全绕开它，
        # 同一天两页给出不同权益金额。压下来的权益转到固收，
        # 合计恒为 1，不会凭空造出或吃掉资金。
        if 0.0 < equity_scale < 1.0:
            reduced = equity * (1.0 - equity_scale)
            equity -= reduced
            fixed += reduced
        commodity_by_regime = {
            "attack": ATTACK_COMMODITY,
            "balance": BALANCE_COMMODITY,
            "defend": DEFEND_COMMODITY,
        }
        commodity = min(commodity_by_regime.get(target.regime, BALANCE_COMMODITY), cash)
        money = max(0.0, cash - commodity)

        budget: dict[str, float] = {"固收": max(0.0, fixed), "商品": commodity}
        if money > 0:
            budget["货币"] = money
        if equity > 0:
            # 权益内部拆分仍受单类上限约束：指数先拿自己的份额，
            # 剩下的归主动（两者都不会超过权益合计）
            index = min(equity * EQUITY_INDEX_SHARE, self.action.max_category_weight)
            active = max(0.0, equity - index)
            budget["权益指数"] = index
            if active > 0:
                budget["权益主动"] = active
        budget = {k: v for k, v in budget.items() if v > 0}

        capped, notes = _cap_and_renormalize(budget, self.action.max_category_weight)
        for note in notes:
            logger.info(f"[方案预算] {note}")
        return capped

    # -- 建仓 / 定投 -------------------------------------------------------

    def build_entries(
        self,
        candidates: dict[str, list[Candidate]],
        budget: dict[str, float],
        *,
        current_weights: dict[str, float] | None = None,
        held_details: dict[str, dict[str, Any]] | None = None,
        skipped_out: list[str] | None = None,
    ) -> list[ActionItem]:
        """在预算内为每类挑品种，生成建仓 + 定投 + **减仓**方案。

        Args:
            current_weights: 已持有权重（code -> 权重）。
            held_details: 已持有的明细（code -> name/asset_type/category），
                用于给"预算外的持仓"生成减仓建议（M-28）。
            skipped_out: 收集"落选候选"的说明（M-28：选 5 只只用 2 只时
                要解释去向，不能静默丢弃），由调用方并入 report.notes。
        """
        held = current_weights or {}
        details = held_details or {}
        items: list[ActionItem] = []

        for category, weight in budget.items():
            pool = candidates.get(category) or []
            if not pool:
                items.append(
                    ActionItem(
                        action="watch",
                        code="-",
                        name=f"{category}（暂无可投标的）",
                        category=category,
                        suggested_weight=weight,
                        reason=f"{category} 预算 {weight:.1%}，但本次筛选没有合格候选，暂不建仓",
                        risk="没有合格候选通常意味着该类当前风险偏高或数据不足，宁可空着",
                    )
                )
                continue

            # 类内平均分配，并受单标的上限约束
            count = min(len(pool), max(1, int(round(weight / self.action.max_single_weight)) or 1))
            per = weight / count
            per = min(per, self.action.max_single_weight)

            # M-28：落选候选必须留痕——"选 5 只、方案只用 2 只"如果不解释，
            # 用户会以为筛出来的另外 3 只被程序吞了。
            if skipped_out is not None and len(pool) > count:
                dropped = pool[count:]
                skipped_out.append(
                    f"「{category}」池内 {len(pool)} 只候选，本次取前 {count} 只"
                    f"（单类预算 {weight:.1%} ÷ 单标的上限 {self.action.max_single_weight:.0%}）；"
                    f"未入选：{'、'.join(c.code for c in dropped[:6])}"
                    + ("…" if len(dropped) > 6 else "")
                )

            for cand in pool[:count]:
                already = held.get(cand.code, 0.0)
                gap = per - already
                if gap <= 1e-6:
                    # M-28：**温度降档时只停买不止卖**是早先的缺陷——
                    # 超配的持仓被标成"维持"，超出的部分永远降不回预算。
                    # 现在：明显超配（>目标 10% 相对）就出减仓建议。
                    if per > 0 and already > per * 1.10:
                        amount = (already - per) * self.action.portfolio_size
                        items.append(
                            ActionItem(
                                action="reduce",
                                code=cand.code,
                                name=cand.name,
                                asset_type=cand.asset_type,
                                category=category,
                                amount=amount,
                                current_weight=already,
                                suggested_weight=per,
                                stop_loss=DEFAULT_STOP_LOSS.get(category, -0.15),
                                score=cand.score,
                                reason=(
                                    f"当前持仓 {already:.1%} 高于该类目标 {per:.1%}"
                                    f"（温度档位下调后的预算为 {weight:.1%}），"
                                    f"建议减仓约 {amount:,.0f} 元，把超配部分降回预算内"
                                ),
                                risk=(
                                    "减仓意味着放弃一部分后续上涨；"
                                    "这是为了把组合风险拉回与市场温度匹配的水平"
                                ),
                                priority=12,
                                evidence={**cand.to_dict(), "reduce_to": per},
                            )
                        )
                        continue
                    items.append(
                        ActionItem(
                            action="hold",
                            code=cand.code,
                            name=cand.name,
                            asset_type=cand.asset_type,
                            category=category,
                            current_weight=already,
                            suggested_weight=per,
                            stop_loss=DEFAULT_STOP_LOSS.get(category, -0.15),
                            take_profit=TAKE_PROFIT_LADDER[0][0],
                            score=cand.score,
                            reason=f"已持有 {already:.1%}，达到该类目标 {per:.1%}，维持",
                            risk="若基本面或趋势转差，按止损线退出",
                            priority=1,
                            evidence=cand.to_dict(),
                        )
                    )
                    continue

                amount = gap * self.action.portfolio_size
                first = amount / max(1, self.action.dca_times)

                # 建仓首笔
                items.append(
                    ActionItem(
                        action="open",
                        code=cand.code,
                        name=cand.name,
                        asset_type=cand.asset_type,
                        category=category,
                        amount=first,
                        suggested_weight=per,
                        current_weight=already,
                        stop_loss=DEFAULT_STOP_LOSS.get(category, -0.15),
                        take_profit=TAKE_PROFIT_LADDER[0][0],
                        score=cand.score,
                        reason=(
                            f"{CATEGORY_TARGETS.get(category, category)}；"
                            f"该类预算 {weight:.1%}，本标的分配 {per:.1%}（{amount:,.0f} 元），"
                            f"分 {self.action.dca_times} 期建仓，首笔 {first:,.0f} 元。"
                            + "；".join(cand.reasons[:3])
                        ),
                        risk="；".join(cand.risks[:3]) or "无特别提示，但仍需注意单一品种风险",
                        priority=10,
                        evidence=cand.to_dict(),
                    )
                )
                # 定投计划
                items.append(
                    ActionItem(
                        action="dca",
                        code=cand.code,
                        name=cand.name,
                        asset_type=cand.asset_type,
                        category=category,
                        suggested_weight=per,
                        dca_period=DEFAULT_DCA_PERIOD.get(category, "monthly"),
                        dca_amount=first,
                        dca_times=self.action.dca_times - 1,
                        stop_loss=DEFAULT_STOP_LOSS.get(category, -0.15),
                        score=cand.score,
                        reason=(
                            f"首笔之后按 {DEFAULT_DCA_PERIOD.get(category, 'monthly')} 定投，"
                            f"每期 {first:,.0f} 元，共 {self.action.dca_times - 1} 期，"
                            f"把剩余 {amount - first:,.0f} 元投完"
                        ),
                        risk="定投不保证摊薄成本；若趋势明确转差应暂停而非加倍投入",
                        priority=8,
                        evidence={"dca_amount": first, "remaining": amount - first},
                    )
                )

        # ---- M-28：预算外的持仓必须给出减仓建议 ----
        # 温度从进攻切到防守时，某些类别会拿到 0 预算（例如进攻档不含货币）。
        # 早先这些持仓连一条建议都没有，用户根本不知道"该卖掉"。
        covered = {item.code for item in items}
        for code, current in held.items():
            if code in covered or current <= 0.005:
                continue
            info = details.get(code) or {}
            name = str(info.get("name") or code)
            asset_type = str(info.get("asset_type") or "fund")
            category = str(info.get("category") or _guess_category(name, asset_type))
            target = float(budget.get(category, 0.0))
            if target > 0:
                # 该类有预算，只是这只不在候选池里：维持即可，不强行换仓
                continue
            amount = current * self.action.portfolio_size
            items.append(
                ActionItem(
                    action="reduce",
                    code=code,
                    name=name,
                    asset_type=asset_type,
                    category=category,
                    amount=amount,
                    current_weight=current,
                    suggested_weight=0.0,
                    stop_loss=DEFAULT_STOP_LOSS.get(category, -0.15),
                    reason=(
                        f"当前温度档位下「{category}」没有预算（类别预算为 0），"
                        f"但持仓占 {current:.1%}——建议减仓约 {amount:,.0f} 元，"
                        "把腾出的资金按预算配置到有位置的类别"
                    ),
                    risk="若该类资产正是你的长期底仓，请把它的类别预算调高后再看结论",
                    priority=15,
                )
            )
        return items

    # -- 止盈 / 减仓 -------------------------------------------------------

    def build_exits(
        self,
        positions: Iterable[Any],
    ) -> list[ActionItem]:
        """对现有持仓生成止盈/减仓方案。

        Args:
            positions: `PositionView` 列表（含 profit_pct / weight / cost_price）。
        """
        if not self.action.with_take_profit:
            return []

        items: list[ActionItem] = []
        for pos in positions:
            profit_pct = float(getattr(pos, "profit_pct", 0.0)) / 100.0
            weight = float(getattr(pos, "weight", 0.0))
            market_value = float(getattr(pos, "market_value", 0.0))
            name = str(getattr(pos, "name", "") or "")
            code = str(getattr(pos, "code", ""))
            category = _guess_category(name, str(getattr(pos, "asset_type", "")))

            # 找当前跨过的最高档
            hit: tuple[float, float] | None = None
            for threshold, ratio in TAKE_PROFIT_LADDER:
                if profit_pct >= threshold:
                    hit = (threshold, ratio)

            if hit is not None:
                threshold, ratio = hit
                items.append(
                    ActionItem(
                        action="take_profit",
                        code=code,
                        name=name,
                        asset_type=str(getattr(pos, "asset_type", "fund")),
                        category=category,
                        amount=market_value * ratio,
                        current_weight=weight,
                        trigger_type="profit_pct",
                        trigger_value=threshold,
                        take_profit=threshold,
                        stop_loss=DEFAULT_STOP_LOSS.get(category, -0.15),
                        reason=(
                            f"浮盈 {profit_pct:.1%} 已达到第 {TAKE_PROFIT_LADDER.index(hit) + 1} 档"
                            f"（+{threshold:.0%}），建议减 {ratio:.0%} 仓位，"
                            f"约落袋 {market_value * ratio:,.0f} 元。"
                            "**分批止盈的目的是锁定部分收益，不是预测见顶**"
                        ),
                        risk=(
                            "止盈后若继续上涨会少赚——这是刻意付出的代价，"
                            "用来换取'不会把浮盈全还回去'"
                        ),
                        priority=20,
                        evidence={"profit_pct": profit_pct, "market_value": market_value},
                    )
                )
                continue

            # 未达止盈线：给持有 + 止损提示 + 下一档止盈线
            next_threshold = next(
                (t for t, _ in TAKE_PROFIT_LADDER if profit_pct < t), TAKE_PROFIT_LADDER[-1][0]
            )
            stop = DEFAULT_STOP_LOSS.get(category, -0.15)
            items.append(
                ActionItem(
                    action="hold" if profit_pct >= 0 else "watch",
                    code=code,
                    name=name,
                    asset_type=str(getattr(pos, "asset_type", "fund")),
                    category=category,
                    current_weight=weight,
                    trigger_type="profit_pct",
                    trigger_value=next_threshold,
                    take_profit=next_threshold,
                    stop_loss=stop,
                    reason=(
                        f"当前浮盈 {profit_pct:+.1%}，未到第一档止盈线 +{TAKE_PROFIT_LADDER[0][0]:.0%}，"
                        f"继续持有。下一档止盈线 +{next_threshold:.0%}，止损线 {stop:.0%}"
                    ),
                    risk=stop_loss_note(category, stop),
                    priority=5,
                    evidence={"profit_pct": profit_pct, "next_take_profit": next_threshold},
                )
            )
        return items

    # -- 全流程 -----------------------------------------------------------

    def _apply_execution_gate(self, candidates: dict, report: Any) -> dict:
        """019 / H-5：把暂停申购 / 超限购的基金挡在建仓方案之外。

        未知档案只写提醒、不拦（避免没跑过资料核查时把所有候选清空）；
        资料查询失败必须留痕，不能表现成「已检查且无问题」。
        """
        try:
            from app.data.fund_profile import assess_execution_risk, load_profiles
        except Exception as exc:  # noqa: BLE001
            report.notes.append(f"基金可执行性模块不可用（{type(exc).__name__}），本次未拦截")
            return candidates
        codes = [
            c.code
            for items in candidates.values()
            for c in items
            if c.asset_type in ("fund", "etf")
        ]
        if not codes:
            return candidates
        try:
            profiles = load_profiles(self.settings, codes)
        except Exception as exc:  # noqa: BLE001
            report.notes.append(
                f"基金资料查询失败（{type(exc).__name__}: {exc}），本次未拦截"
            )
            return candidates
        blocked: dict[str, list[str]] = {}
        for code in codes:
            prof = profiles.get(code)
            if prof is None:
                report.notes.append(f"基金 {code} 无资料行：申购状态未核查，下单前自行确认")
                continue
            for risk in assess_execution_risk(prof):
                if risk.blocked:
                    blocked.setdefault(code, []).append(risk.reason)
        if not blocked:
            return candidates
        out = {
            cat: [c for c in items if c.code not in blocked]
            for cat, items in candidates.items()
        }
        report.notes.append(
            "基金可执行性闸门剔除："
            + "；".join(f"{k}（{'、'.join(v)}）" for k, v in blocked.items())
        )
        return out

    def run(
        self,
        *,
        candidates: dict[str, list[Candidate]],
        positions: Iterable[Any] | None = None,
        market: Any = None,
        asset_types: Iterable[str] | None = None,
    ) -> ActionPlanReport:
        """生成完整方案：预算 -> 建仓/定投 -> 止盈/持有。"""
        from app.analysis.market_score import compute_market_score, position_advice
        from app.analysis.portfolio import position_views

        report = ActionPlanReport(plan_date=date.today())

        if market is None:
            market = compute_market_score(self.settings, persist=False)
        if market is not None:
            report.market_score = float(getattr(market, "total_score", 0.0))
            report.regime = str(getattr(market, "position_advice", "") or "")
            advice = report.regime or position_advice(report.market_score, self.settings)[0]
        else:
            advice = "均衡"
            report.notes.append("取不到市场温度，按『均衡』处理（保守缺省）")
        report.position_advice = advice

        # 现有持仓（真实组合）
        views, _total = position_views(self.settings) if positions is None else (list(positions), 0.0)
        # 019：选股线 / 选基线分开生成后，每条线只处理自己的持仓，
        # 否则两线都会为全部持仓产 hold / reduce 方案，同日重复落库。
        if asset_types:
            wanted = set(asset_types)
            views = [
                v for v in views
                if str(getattr(v, "asset_type", "fund") or "fund") in wanted
            ]
        current_weights = {str(v.code): float(v.weight) for v in views} if views else {}

        # 019 / M-16：把组合层 target_vol / drawdown_protect 的压缩结果
        # 接到类别预算上，与 /plan 条件单同口径。market 为 None 时不调用
        # build_portfolio_advice（它会自己算一次评分并写库）。
        equity_scale = 1.0
        if market is not None:
            try:
                from app.analysis.budget import target_budget as _target_budget
                from app.analysis.portfolio import build_portfolio_advice

                p_advice = build_portfolio_advice(self.settings, market=market)
                if p_advice is not None:
                    base = float(_target_budget(advice, self.settings).equity)
                    compressed = float(getattr(p_advice, "target_stock_weight", 0.0) or 0.0)
                    if base > 0 and 0 < compressed < base:
                        equity_scale = compressed / base
                        report.notes.append(
                            f"组合层风控把权益预算从 {base:.0%} 压到 {compressed:.0%}"
                            "（与 /plan 条件单同口径）；压下的部分转入固收"
                        )
            except Exception as exc:  # noqa: BLE001 - 风控不可用要留痕，不能静默
                report.notes.append(
                    f"组合层风控不可用（{type(exc).__name__}），本次类别预算未做风险压缩"
                )

        budget = self.category_budget(advice, equity_scale=equity_scale)
        report.budget = budget

        # M-28：把持仓明细传下去（预算外持仓要能生成减仓建议），
        # 同时收集"落选候选"的说明——选 5 只用 2 只要解释去向。
        held_details = {
            str(v.code): {
                "name": str(getattr(v, "name", "") or ""),
                "asset_type": str(getattr(v, "asset_type", "fund")),
                "category": _guess_category(
                    str(getattr(v, "name", "") or ""), str(getattr(v, "asset_type", "fund"))
                ),
            }
            for v in views
        }
        skips: list[str] = []
        candidates = self._apply_execution_gate(candidates, report)
        entry_items = self.build_entries(
            candidates,
            budget,
            current_weights=current_weights,
            held_details=held_details,
            skipped_out=skips,
        )
        # 019：「暂无可投标的」占位条目（code="-"）没传 asset_type，会吃
        # ActionItem 的默认值 "fund"。分业务线生成后，选股线里也会出现几条
        # 标成基金的占位条目。统一按本线类型修正，避免口径串页。
        if asset_types:
            line_type = "stock" if "stock" in set(asset_types) else "fund"
            for item in entry_items:
                if item.code == "-" or not item.asset_type:
                    item.asset_type = line_type
        # build_exits 会为每个持仓出一条止盈/持有/观察；对已经给出减仓建议的
        # 持仓不再重复出"维持"条目（两条建议互相矛盾，用户不知道该听哪条）。
        reduced = {item.code for item in entry_items if item.action == "reduce"}
        report.items.extend(entry_items)
        report.items.extend(
            item for item in self.build_exits(views) if item.code not in reduced
        )
        if skips:
            report.notes.append("**未入选的候选**（不是被否决，是预算装不下）：" + "；".join(skips))

        report.items.sort(key=lambda i: (-i.priority, i.code))

        report.notes.append(
            f"类别预算由市场温度 {report.market_score}（{advice}）决定，"
            "**不由筛选器决定**——否则会全押当下最热的类别，那就是追涨"
        )
        report.notes.append(
            f"金额按假设组合规模 {self.action.portfolio_size:,.0f} 元计算，"
            "请按你的实际资金等比缩放"
        )
        report.risks.extend(
            [
                "止盈阈值（+20%/+35%/+50%）是惯例值，**未经参数优化**——"
                "用历史数据优化出的「最优止盈线」几乎必然是过拟合",
                "筛选器基于过去收益与风险指标，过去表现不代表未来",
                "本程序不会下单，所有方案需你自行判断并手动执行",
                "定投不保证摊薄成本；单边下跌时应暂停而不是加倍投入",
            ]
        )
        logger.info(f"[方案] 生成 {len(report.items)} 条可执行方案（市场温度 {report.market_score}）")
        return report


def _guess_category(name: str, asset_type: str) -> str:
    """从名称猜类别（用于给已有持仓配止损线）。

    M-17：早先这里 `asset_type in ("stock", "etf")` 直接返回"权益指数"，
    **债券 ETF**（应配 -5% 固收止损）拿到 -15% 权益止损——与模块自述
    "债券回撤通常意味着信用事件，不要扛"直接矛盾；商品 ETF 同理
    （黄金 ETF 该 -12%，却按权益 -15%）。

    现在委托给 `app.data.universe.classify`——全库唯一的类别判定：
    ETF 走名字关键词分支（债/商品/货币优先于类型字段），个股不会被
    "山东黄金"这种名字带进商品类。同一概念收敛到单一函数，
    从架构上杜绝"两处判定、两种答案"。
    """
    from app.data.universe import classify

    return classify("", name, asset_type)


def save_action_plan(
    settings: AppSettings,
    report: ActionPlanReport,
    *,
    score_basis: str | None = None,
) -> int:
    """把方案落库。

    019 迁移后唯一键是 ``plan_date + action + code + asset_type``：
    六位代码在基金与股票之间会重码（000411），选股线与选基线分开生成后
    必须靠 asset_type 区分，否则两条线互相 upsert 覆盖、方案静默消失。

    ``score_basis`` 记录这批方案用的筛选口径（``screen_coarse`` /
    ``screen_nav``）。候选表与方案表的分数来自不同次筛选，页面上必须能
    标注来源，不能让用户以为同一个数字算错了。
    """
    from app.db import get_engine, transaction, upsert
    from app.models import action_plan

    rows = [item.to_row(report.plan_date) for item in report.items]
    rows = [r for r in rows if r["code"] and r["code"] != "-"]
    if not rows:
        return 0
    for row in rows:
        row["asset_type"] = str(row.get("asset_type") or "fund")
        row["score_basis"] = score_basis
    with transaction(get_engine(settings)) as conn:
        written = upsert(
            action_plan,
            rows,
            ["plan_date", "action", "code", "asset_type"],
            [
                "name", "category", "amount", "suggested_weight",
                "current_weight", "dca_period", "dca_amount", "dca_times",
                "trigger_type", "trigger_value", "stop_loss", "take_profit",
                "score", "score_basis", "reason", "risk", "evidence_json", "priority",
            ],
            conn=conn,
        )
    return written


#: 可执行方案的状态机：**只有 pending 能改终态**。
#:
#: 为什么终态之间互改要显式报错而不是静默覆盖：把「已完成」的方案改成
#: 「已取消」等于抹掉一条执行记录。本项目 2026-10-22 审计的核心结论就是
#: 「静默失效比报错更糟」——用户以为点过了，其实状态被悄悄改没了。
ACTION_PLAN_STATUS_FLOW: dict[str, tuple[str, ...]] = {
    # F03-6：`skipped` 是「主动跳过」的终态，与 `cancelled`（撤销/作废）
    # 语义区分：跳过 = 我看到了但决定不做；撤销 = 这条建议本身不成立。
    # 两者都不计入执行率，但归因时要分开看。
    "pending": ("done", "cancelled", "skipped"),
    "done": (),
    "cancelled": (),
    "skipped": (),
    "expired": (),  # 由生成器写入，同样不接受人工改态
}


def mark_action_plan_status(
    settings: AppSettings,
    plan_id: int,
    status: str,
    *,
    engine: Any = None,
) -> dict[str, Any]:
    """把一条可执行方案标记为「完成 / 取消」（用户手工确认，程序不代下单）。

    契约（design-spec §14.6 冻结）：``pending → done|cancelled`` **幂等**。

    * 重复标记同一状态 → 原样返回当前行（连点两下不该报错）；
    * 终态互改（done → cancelled）→ ``ValueError``（HTTP 409）；
    * ``expired`` 由生成器写入，同样不接受人工改态；
    * id 不存在 → ``LookupError``（HTTP 404）。

    只改 ``action_plan.status`` 一列：**不动持仓、不产生成交**——
    真实持仓仍由「录成交」维护（与 ``mark_plan_executed`` 同口径）。
    """
    from sqlalchemy import select

    from app.db import get_engine, transaction
    from app.models import action_plan

    status = str(status or "").strip()
    if status not in ACTION_PLAN_STATUS_FLOW["pending"]:
        allowed = " / ".join(ACTION_PLAN_STATUS_FLOW["pending"])
        raise ValueError(f"status 必须是 {allowed} 之一（收到 {status!r}）")

    eng = engine or get_engine(settings)
    with transaction(eng) as conn:
        row = conn.execute(
            select(action_plan).where(action_plan.c.id == plan_id).with_for_update()
        ).mappings().first()
        if row is None:
            raise LookupError(f"可执行方案 #{plan_id} 不存在")
        current = str(row["status"] or "pending")
        if current == status:
            return dict(row)  # 幂等：已经是目标状态，原样返回
        if status not in ACTION_PLAN_STATUS_FLOW.get(current, ()):
            raise ValueError(f"方案当前是 {current}，不能改为 {status}")
        conn.execute(action_plan.update().where(action_plan.c.id == plan_id).values(status=status))
        updated = conn.execute(
            select(action_plan).where(action_plan.c.id == plan_id)
        ).mappings().first()
    return dict(updated)


__all__ = [
    "TAKE_PROFIT_LADDER",
    "DEFAULT_STOP_LOSS",
    "STOP_LOSS_EXPLANATION",
    "ACTION_PLAN_STATUS_FLOW",
    "stop_loss_note",
    "ActionSettings",
    "ActionItem",
    "ActionPlanReport",
    "ActionPlanBuilder",
    "save_action_plan",
    "mark_action_plan_status",
]
