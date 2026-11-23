"""自主选股选基：漏斗式筛选 + 反追涨。

设计要点
--------
**漏斗三层，成本从低到高**（这是个人电脑上能筛全市场的前提）：
    1. `universe` 名录粗筛    —— 3 万只标的，零网络成本
    2. 排行收益细筛            —— 20,582 只带多窗口收益，零网络成本
    3. 逐只拉 NAV 精算         —— 只对最终入围的 15~40 只做，
                                 算夏普/最大回撤/滚动一致性

**为什么必须反追涨（这是本模块最重要的设计）**
    实测：按「近1年收益」排序，权益指数基金第一名全是半导体主题
    （华夏上证科创板半导体材料设备主题ETF联接A 近1年 +67.65%）。
    如果直接把它推荐给用户，就是在**用历史最高涨幅的品种做建仓建议**，
    典型的追高。所以粗筛通过后还要做三件事：

    a. **多窗口一致性**（4433 思路的简化）：要求近3月、近6月、近1年都为
       正且排名不极端，避免"只有一个窗口暴涨"的品种。
    b. **均值回归惩罚**：对近期涨幅过高的品种扣分而不是加分。
       涨幅越高，说明**未来预期收益越低**（估值已被推高），
       这与"保守型"的定位一致。
    c. **NAV 精算把关**：用真实净值序列算最大回撤与波动率，回撤过大的
       直接剔除——不管它涨了多少。

**诚实声明**
    * 排行接口的区间收益是**外部数据**，本项目未复现，已加数据质量闸门。
    * 本模块产出的是**候选清单与理由**，不是收益承诺。
    * 筛选参数集中在 `ScreenSettings`，调整它们会改变候选，但**不应**
      为了"让某个品种入选"而去改——那是在拟合。
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from loguru import logger
from sqlalchemy import bindparam, text

from app.config import AppSettings
from app.data.universe import CYCLE_MIN_BARS_FOR_SIGNAL
from app.db import get_engine, read_df, upsert
from app.models import instruments
from app.utils.numbers import TRADING_DAYS_PER_YEAR

# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------


@dataclass
class ScreenSettings:
    """筛选参数。

    默认值刻意偏保守：宁可漏掉一些好品种，也不要推荐追高的。
    """

    #: 每类最终保留的候选数（进入 NAV 精算的数量）
    shortlist_per_category: int = 12
    #: NAV 精算后每类保留的数量
    final_per_category: int = 5
    #: NAV 历史最少需要多少个交易日（不足则剔除，避免样本太短）
    min_nav_days: int = 400
    #: 最大可接受的最大回撤（负值）。超过就剔除，不管收益多高。
    max_drawdown_limit: float = -0.35
    #: 风险指标（回撤/波动/夏普）的计算窗口（年）。M-16：
    #:
    #: 早先按**全历史**算回撤——沪深300 完整覆盖 2015-2016 的那次暴跌
    #: （约 -46%）就被 -35% 的闸门永久剔除，而 2016 年后成立的同标的
    #: ETF 因为没经历那段行情反而通过。**用一次历史久远的市场暴跌惩罚
    #: 资产本身**，等于鼓励"年轻的基金"、歧视"有完整记录的基金"。
    #: 现在按近 N 年窗口算，并在候选说明里注明窗口，可复现、可解释。
    risk_window_years: float = 5.0
    #: 最低年化波动率下限与上限（太低说明是货币类，太高不符合保守定位）
    min_volatility: float = 0.002
    max_volatility: float = 0.45
    #: 多窗口一致性：要求这些窗口都为正
    require_positive_windows: tuple[str, ...] = ("ret_3m", "ret_6m", "ret_1y")
    #: 反追涨：近 1 年收益超过该值（**绝对下限**）才进入过热判定。
    #:
    #: M-21：这个 0.60 早先是**唯一**判据，且是围着单个样本校准的——
    #: 实测权益指数第一名某半导体 ETF +67.65%，比较 0.50 / 0.60 两档
    #: 对它的惩罚力度后取 0.60。这正是本模块 docstring 反对的
    #: "为了某个品种入选/出局去调参"。
    #: 现在它只作下限，必须**同时**满足同类横截面分位（见
    #: `overheat_percentile`）才判过热：牛市里同类都涨 60%+ 时，
    #: 相对最强的那只不会被当成追高；单独暴涨（同类 20%、它 70%）才扣分。
    #: F06-4：由 0.60 收紧到 0.30。审查发现 0.60 是围着单只样本校准的，
    #: 几乎拦不住任何追高；收紧后由 `overheat_action` 决定是剔除还是扣分。
    overheated_ret_1y: float = 0.30
    #: reject = 直接从候选剔除并留痕（默认） / penalize = 退回旧扣分行为
    overheat_action: str = "reject"
    #: 反追涨的**横截面分位**：同类 ret_1y 分布中位于该分位以上才算过热
    #: （0.85 = 前 15%）。样本少于 `MIN_POOL_FOR_OVERHEAT` 只时退回绝对下限。
    overheat_percentile: float = 0.85
    #: 反追涨惩罚强度（每超出 10 个百分点扣多少分）
    overheat_penalty_per_10pct: float = 6.0
    #: 优先指数基金（费率低、透明）——给主动基金一个折扣
    index_fund_bonus: float = 8.0

    # ---- 按资产类型分离的风险闸门（019 审查修复）--------------------------
    #: 个股近 5 年回撤 -50% 属常态，用基金的 -35% 会把所有股票剔除。
    #: 实测：12 只股票候选精算后全部因「回撤超限」出局，导致选股页方案恒空。
    stock_max_drawdown_limit: float = -0.65
    stock_max_volatility: float = 0.90
    stock_min_nav_days: int = 250
    #: 粗筛排除 ST / 退市整理，以及历史日线不足的标的。
    exclude_non_normal: bool = True
    min_history_bars: int = 120

    def to_dict(self) -> dict[str, Any]:
        """把**实际生效**的参数下发给前端，避免页面把阈值写死。"""
        return {
            "每类候选数": self.shortlist_per_category,
            "每类最终数": self.final_per_category,
            "最少净值天数": self.min_nav_days,
            "回撤上限": self.max_drawdown_limit,
            "风险指标窗口（年）": self.risk_window_years,
            "波动率区间": [self.min_volatility, self.max_volatility],
            "反追涨阈值": self.overheated_ret_1y,
            "反追高分位": self.overheat_percentile,
            "反追高动作": self.overheat_action,
            "最少同类样本": MIN_POOL_FOR_OVERHEAT,
            "股票回撤上限": self.stock_max_drawdown_limit,
            "股票波动上限": self.stock_max_volatility,
            "股票最少历史天数": self.stock_min_nav_days,
            "排除非正常状态": self.exclude_non_normal,
            "最短历史日线": self.min_history_bars,
        }

    def risk_limits_for(self, asset_type: str) -> tuple[float, float, int]:
        """返回该资产类型的 (回撤上限, 波动上限, 最少历史天数)。"""
        if asset_type == "stock":
            return (
                self.stock_max_drawdown_limit,
                self.stock_max_volatility,
                self.stock_min_nav_days,
            )
        return (self.max_drawdown_limit, self.max_volatility, self.min_nav_days)


#: 判定"同类过热分位"所需的最小样本数（M-21）。少于它时分位没有意义，
#: 退回绝对下限单条件。
MIN_POOL_FOR_OVERHEAT: int = 8

#: 反追高「直接剔除」模式下的哨兵分数。`shortlist` 见到它就跳过并留痕，
#: 不用 NaN / None 改变 `score_candidate` 的返回类型。
OVERHEAT_REJECT_SCORE: float = -1e9

#: 各类型的筛选目标（类别 -> 是否为主要配置方向）
CATEGORY_TARGETS: dict[str, str] = {
    "固收": "防守腿：债券基金/债券ETF，保守组合的底仓",
    "权益指数": "进攻腿：宽基与行业指数基金，费率低、透明度高",
    "商品": "分散腿：黄金等商品，与股债低相关",
    "货币": "现金管理：活钱存放，收益接近于零但几乎无回撤",
    "权益主动": "进攻腿备选：主动管理型（费率更高，需额外审查）",
    "QDII": "海外分散：需注意额度与汇率风险",
}

#: 各类别参与筛选的**最低窗口要求**。
#:
#: 为什么不能对所有类别都用「近3月/6月/1年都为正」：
#:   货币基金的收益本质接近 0，商品（黄金）在特定年份可能为负。
#:   用权益类的一致性标准去卡它们，结果就是这两类永远筛不出候选，
#:   预算被迫空置——那不是"保守"，那是**配置残缺**。
#: 所以按类别设门槛：权益类要求趋势一致，防守类只要求"不亏"。
CATEGORY_WINDOW_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "货币": (),                      # 不要求区间收益（本来就近零）
    "商品": ("ret_1y",),             # 只看一年，允许短期回调（黄金常有）
    "固收": ("ret_6m", "ret_1y"),    # 债基看半年与一年
    "权益指数": ("ret_3m", "ret_6m", "ret_1y"),
    "权益主动": ("ret_3m", "ret_6m", "ret_1y"),
    "QDII": ("ret_6m", "ret_1y"),
}

#: 哪些类别要求"所有要求窗口都为正"。
#:
#: **货币与商品刻意不在其中**，理由不同：
#:   * 货币基金收益本质接近 0，要求"为正"没有意义；
#:   * 商品的配置理由是**与股债低相关**（分散），不是因为它会涨。
#:     实测黄金 ETF 近1年 −7.78%——若要求为正，商品腿会永远筛不出候选，
#:     10% 的分散预算被迫空置。**为了分散而持有一点跌了的黄金，
#:     与"追涨"是两件相反的事**，不该用同一把尺子。
CATEGORY_STRICT_POSITIVE: frozenset[str] = frozenset(
    {"权益指数", "权益主动", "固收", "QDII"}
)


def windows_for(category: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """取该类别的窗口要求（未配置的类别用默认值）。"""
    return CATEGORY_WINDOW_REQUIREMENTS.get(category, default)


def requires_positive(category: str) -> bool:
    """该类别是否要求所有要求窗口都为正。"""
    return category in CATEGORY_STRICT_POSITIVE


@dataclass
class Candidate:
    """一个候选标的及其评分明细。"""

    code: str
    name: str
    asset_type: str
    category: str
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    #: 来自 universe 的区间收益
    ret_1m: float | None = None
    ret_3m: float | None = None
    ret_6m: float | None = None
    ret_1y: float | None = None
    ret_3y: float | None = None
    #: NAV 精算指标（未做精算时为 None）
    nav_days: int = 0
    annual_return: float | None = None
    max_drawdown: float | None = None
    volatility: float | None = None
    sharpe: float | None = None
    is_index_fund: bool = False
    source: str = "universe"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "asset_type": self.asset_type,
            "category": self.category,
            "score": round(self.score, 2),
            "ret_1m": _r(self.ret_1m),
            "ret_3m": _r(self.ret_3m),
            "ret_6m": _r(self.ret_6m),
            "ret_1y": _r(self.ret_1y),
            "ret_3y": _r(self.ret_3y),
            "nav_days": self.nav_days,
            "annual_return": _r(self.annual_return),
            "max_drawdown": _r(self.max_drawdown),
            "volatility": _r(self.volatility),
            "sharpe": _r(self.sharpe, 3),
            "is_index_fund": self.is_index_fund,
            "reasons": self.reasons,
            "risks": self.risks,
            "source": self.source,
        }


def _r(value: float | None, digits: int = 6) -> float | None:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return None
    return round(float(value), digits)


@dataclass
class ScreenReport:
    """一次筛选的结果。

    019 审查修复：``scanned`` / ``passed_screen`` 原先都等于「每类截断后
    的前 12 名」，却与全市场池子并排展示，用户看到「5193 → 12 → 12」。
    现在由 ``counts`` 记录逐层真实计数，前端漏斗才能解释中间去哪了。
    ``data_as_of`` 是评分输入（``universe.returns_as_of``）的数据日期，
    不一定是今天——新鲜度必须按它判定，不能按 ``date.today()``。
    """

    as_of: date
    scanned: int = 0
    passed_screen: int = 0
    priced: int = 0
    candidates: dict[str, list[Candidate]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    rejected_reasons: dict[str, int] = field(default_factory=dict)
    #: 逐层计数：池子 / SQL 行数 / 状态过滤 / 窗口过滤 / 反追高 / 截断
    counts: dict[str, int] = field(default_factory=dict)
    data_as_of: date | None = None
    params: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(len(v) for v in self.candidates.values())

    def to_dict(self) -> dict[str, Any]:
        effective_date = self.data_as_of or self.as_of
        notes = list(self.notes)
        notes.extend(self.warnings)
        return {
            "日期": effective_date.isoformat(),
            "数据日期": effective_date.isoformat(),
            "扫描标的数": self.scanned,
            "通过粗筛": self.passed_screen,
            "完成精算": self.priced,
            "候选": {k: [c.to_dict() for c in v] for k, v in self.candidates.items()},
            "剔除统计": self.rejected_reasons,
            "层级计数": dict(self.counts),
            "参数": dict(self.params),
            "说明": notes,
        }


# ---------------------------------------------------------------------------
# 评分
# ---------------------------------------------------------------------------


def score_candidate(
    row: dict[str, Any],
    settings: ScreenSettings,
    pool_ret_1y: list[float] | None = None,
    *,
    sorted_pool: list[float] | None = None,
    pool_p85: float | None = None,
) -> tuple[float, list[str], list[str]]:
    """给一个候选打分（分数越高越值得考虑）。

    Args:
        pool_ret_1y: **同类候选**的近 1 年收益分布（M-21 横截面校准用）。
            为 None 或样本太少时，过热判定退回绝对下限，并明确标注未校准。
        sorted_pool: 已排序的同类分布。传入时改用二分查分位（O(log n)），
            避免全市场筛选时对每只候选重算 ``np.quantile`` 导致 O(n²)。
        pool_p85: 预先算好的同类 P85 阈值，由 ``shortlist`` 每组算一次。

    评分构成（刻意让"涨得多"不是主要加分项）：

        + 多窗口一致性（近3月/6月/1年都为正）+12
        + 中期动量（近3月、近6月的**稳健**部分，上限 +15）
        + 指数基金加分 +8（费率高透明度好）
        + 短中期不背离 +6（避免"3月很好但1月崩了"）
        - 反追涨惩罚：近1年 > overheated_ret_1y 时开始扣分
        - 近1月极端上涨惩罚（短期过热）

    Returns:
        (分数, 加分理由列表, 风险提示列表)
    """
    score = 0.0
    reasons: list[str] = []
    risks: list[str] = []

    ret_1m = _num(row.get("ret_1m"))
    ret_3m = _num(row.get("ret_3m"))
    ret_6m = _num(row.get("ret_6m"))
    ret_1y = _num(row.get("ret_1y"))
    ret_3y = _num(row.get("ret_3y"))

    # ---- 多窗口一致性 -------------------------------------------------
    windows = [ret_3m, ret_6m, ret_1y]
    if all(w is not None for w in windows):
        if all(w > 0 for w in windows):
            score += 12.0
            reasons.append(
                f"多窗口一致为正（近3月 {ret_3m:+.1%}、近6月 {ret_6m:+.1%}、近1年 {ret_1y:+.1%}）"
            )
        else:
            negative = [
                name
                for name, value in (("近3月", ret_3m), ("近6月", ret_6m), ("近1年", ret_1y))
                if value is not None and value <= 0
            ]
            risks.append(f"{'、'.join(negative)}为负，趋势不一致")

    # ---- 中期动量（用 3 月与 6 月，不用 1 年，降低追高成分）-----------
    #
    # 这里修过一个会误导决策的错误：原来写的是
    #     annualized = (ret_3m + ret_6m) / 2 * 2.0
    # 两个毛病：
    #   1. `×2` 只是"半年翻倍"，不是年化。3 个月的正确年化是 (1+r)^4-1，
    #      6 个月是 (1+r)^2-1，两者年化倍数根本不同，不能套同一个系数。
    #   2. **更严重**：把方向相反的两个窗口一平均，会把真实的下跌抹平。
    #      实测 014737（创金合信专精特新C）近3月 −26.59%、近6月 +30.71%，
    #      平均后变成"年化 +4.1%"，于是输出
    #      「中期动量稳健（年化约 +4.1%）」——**一只近三月跌 26.6% 的基金
    #      被写成动量稳健**。全市场有 185 只标的出现这种符号反转。
    #
    # 现在的做法：逐窗口正确年化，取**更保守的那个**（较小值），
    # 并在两窗口方向不一致时明确写进风险提示——不一致本身就是重要信息，
    # 不该被平均掉。
    windows_annualized: dict[str, float] = {}
    if ret_3m is not None and ret_3m > -1.0:
        windows_annualized["近3月"] = (1.0 + ret_3m) ** 4 - 1.0
    if ret_6m is not None and ret_6m > -1.0:
        windows_annualized["近6月"] = (1.0 + ret_6m) ** 2 - 1.0

    if windows_annualized:
        # 取保守值：动量给分只看"最差的那个窗口"，避免用一个窗口的好掩盖另一个的坏
        annualized = min(windows_annualized.values())
        detail = "、".join(f"{k}年化 {v:+.1%}" for k, v in windows_annualized.items())

        # 年化后限制在 0~25% 区间映射到 0~15 分（超过 25% 不再加分）
        momentum_score = max(0.0, min(0.25, annualized)) / 0.25 * 15.0
        score += momentum_score

        # **只有正动量才叫"稳健"**。负动量不该被当成优点写进推荐理由里。
        if annualized > 0:
            reasons.append(f"中期动量为正（{detail}）")
        else:
            risks.append(
                f"中期动量为负（{detail}），不是趋势向上，"
                "买入理由只能来自分散或估值，不能来自动量"
            )

        # 两窗口方向不一致：明确提示，不要静默平均
        signs = {v > 0 for v in windows_annualized.values()}
        if len(signs) > 1:
            risks.append(
                f"近3月与近6月方向不一致（{detail}）——"
                "短期与中期趋势打架，说明趋势不稳定，不应据动量建仓"
            )

    # ---- 指数基金加分 -------------------------------------------------
    if row.get("is_index_fund"):
        score += settings.index_fund_bonus
        reasons.append("被动指数型：费率低、持仓透明、风格不易漂移")

    # ---- 短中期不背离 -------------------------------------------------
    if ret_1m is not None and ret_3m is not None:
        if ret_1m > -0.05 and ret_3m > 0:
            score += 6.0
            reasons.append("短期未走坏（近1月回撤在 5% 以内）")
        elif ret_1m < -0.15:
            risks.append(f"近1月大跌 {ret_1m:.1%}，需要先确认是市场性下跌还是品种问题")

    # ---- 反追涨惩罚（本模块的核心）------------------------------------
    # M-21：**绝对下限 + 同类横截面分位**双条件，不再围着单只样本调阈值。
    #   * 绝对下限 `overheated_ret_1y`：涨得不够多，即使同类第一也不算过热；
    #   * 横截面分位 `overheat_percentile`：必须在同类里也排进前 15%。
    #   牛市里同类普遍 60%+ 时，相对最强的那只不会被当成追高（扣分很轻）；
    #   只有"同类普遍 20%、它 70%"这种单独暴涨才会被重扣。
    if ret_1y is not None and ret_1y > settings.overheated_ret_1y:
        # 019：分位参照系固定为「同一 (category, asset_type) 的全量收益」，
        # 且由 shortlist 预排序 + 每组的 P85 只算一次。既修了「幸存者子集
        # 分位」的偏差，也去掉了全市场扫描时的 O(n²) 热点。
        pool = (
            sorted_pool
            if sorted_pool is not None
            else sorted(v for v in (pool_ret_1y or []) if v is not None)
        )
        n_pool = len(pool)
        calibrated = n_pool >= MIN_POOL_FOR_OVERHEAT
        threshold = settings.overheated_ret_1y
        top_pct = max(1, round((1 - settings.overheat_percentile) * 100))
        hot_relative = True
        if calibrated:
            import bisect

            import numpy as np

            percentile = bisect.bisect_right(pool, ret_1y) / n_pool
            hot_relative = percentile >= settings.overheat_percentile
            p85 = (
                pool_p85
                if pool_p85 is not None
                else float(np.quantile(pool, settings.overheat_percentile))
            )
            threshold = max(threshold, p85)
        else:
            # 样本不足时不能声称「进入同类前 15%」——分位根本没算。
            reasons.append(
                f"同类样本仅 {n_pool} 只（少于 {MIN_POOL_FOR_OVERHEAT}）："
                "未做横截面分位校准，本次只按绝对下限判定"
            )
        if calibrated and not hot_relative:
            reasons.append(
                f"近1年 {ret_1y:.1%} 虽高于 {settings.overheated_ret_1y:.0%}，"
                f"但未进同类前 {top_pct}%——同类普涨时不按追高处理（M-21 横截面校准）"
            )
        elif hot_relative:
            # F06-4：默认**直接剔除**并留痕，不靠扣分（扣分后仍可能高分入选，
            # 等于没有闸门）。penalize 保留为可回退开关。
            if getattr(settings, "overheat_action", "reject") == "reject":
                why = (
                    f"进入同类前 {top_pct}%（惩罚基准 {threshold:.0%}）"
                    if calibrated
                    else f"超过绝对下限 {settings.overheated_ret_1y:.0%}"
                    f"（同类样本 {n_pool} 只，未做分位校准）"
                )
                reasons.append(f"反追高剔除：近 1 年 {ret_1y:.1%} {why}，不纳入候选")
                risks.append("该标的已被反追高闸门剔除，未进入评分排序")
                return OVERHEAT_REJECT_SCORE, reasons, risks
            excess = ret_1y - threshold
            penalty = (max(excess, 0.0) / 0.10) * settings.overheat_penalty_per_10pct
            score -= penalty
            risks.append(
                f"近1年已涨 {ret_1y:.1%}，判定为**过热**"
                f"（{'同类前 ' + str(top_pct) + '%' if calibrated else '分位未校准，按绝对下限'}，"
                f"惩罚基准 {threshold:.0%}），"
                f"扣 {penalty:.0f} 分——涨幅越高，未来预期收益通常越低（这是均值回归，不是看空）"
            )
            reasons.append(f"反追涨惩罚 -{penalty:.0f} 分")

    # ---- 周期位置（只有长历史才能算）----------------------------------
    #
    # 为什么需要它：上面的「反追涨」只看**近 1 年**。对周期股（钢铁、煤炭、
    # 有色、化工、航运）这远远不够——一只股票近 1 年涨 30% 可能只是周期上行
    # 的中段，也可能已经是 5 年区间的顶部。这两种情况的**风险完全不同**。
    #
    # 用户的原话是「有些股票是周期性的，时间越长胜率越高」。
    # 长历史真正的用途就在这里：算出现价在**多年区间**中的位置。
    #
    #   pos_5y > 0.90  周期高位 -> 扣分。近1年涨得好+已在多年顶部 = 最危险的组合
    #   pos_5y < 0.30  周期低位 -> 小幅加分，但**不加"买入理由"**
    #                  （低位可能继续低，即"价值陷阱"；只说明下行空间相对有限）
    #
    # ⚠️ **必须按实际可用年数下判断，不能一律说"近5年"**：
    #     数据从 2024-10 开始的股票只有 ~492 根日线，它算出来的是
    #     **近 2 年位置**，不是 5 年位置。把 2 年高标成"5 年高"是误导——
    #     中国神华（煤炭周期股）就是典型：**2 年新高不等于周期顶部**。
    #     实测 universe 里 5,142 只有位置，但其中约 3,300 只只有 2 年数据。
    #
    #   所以：**只有数据够长（≥4 年）才做顶部惩罚**；不足时只记录不判断。
    pos_5y = _num(row.get("pos_5y"))
    bars_5y = int(_num(row.get("bars_5y")) or 0)
    cycle_reliable = bars_5y >= CYCLE_MIN_BARS_FOR_SIGNAL
    span_years = max(1, round(bars_5y / TRADING_DAYS_PER_YEAR)) if bars_5y else 0
    span_text = f"近{span_years}年" if span_years else "可用区间"

    if pos_5y is not None and cycle_reliable:
        if pos_5y > 0.90:
            cycle_penalty = 10.0 * min(1.0, (pos_5y - 0.90) / 0.10)
            score -= cycle_penalty
            risks.append(
                f"**处于多年区间顶部**（现价在{span_text} {pos_5y:.0%} 位置），"
                f"扣 {cycle_penalty:.0f} 分——周期股最大的亏损来自在周期顶部买入；"
                "近1年涨得好不代表还能涨"
            )
            reasons.append(f"周期位置惩罚 -{cycle_penalty:.0f} 分")
        elif pos_5y < 0.30:
            score += 4.0
            reasons.append(
                f"处于{span_text}区间偏低位置（{pos_5y:.0%} 位置）"
                "——下行空间相对有限（但低位可能继续低，不构成买入理由）"
            )
        elif pos_5y > 0.75:
            risks.append(
                f"现价在{span_text} {pos_5y:.0%} 位置，已偏高位，"
                "若这是周期行业需确认所处周期阶段"
            )
    elif pos_5y is not None and bars_5y >= 240:
        # 数据只够算"短期位置"：**记录但不当作周期信号**。
        # 这类股票要先补历史（`python -m app.cli deepen`）才能判断周期阶段。
        risks.append(
            f"现价在{span_text} {pos_5y:.0%} 位置，但只有 {bars_5y} 根日线"
            "（不足 4 年）——**无法判断它在完整周期中的位置**；"
            "周期股需先补历史（`app.cli deepen`）"
        )

    # ---- 长周期一致性（3 年）------------------------------------------
    #
    # 短中期都为正确实好，但如果**3 年下来是亏的**，说明它可能只是
    # 在一轮长期下跌里的一次反弹。这不是否决项（周期底部就是这样），
    # 但必须写进风险提示，让用户知道"这个动量建立在一个下跌的大背景上"。
    ret_3y = _num(row.get("ret_3y"))
    if ret_3y is not None and ret_3y < -0.20 and ret_1y is not None and ret_1y > 0:
        risks.append(
            f"近3年仍亏 {ret_3y:.1%}，而近1年转正 {ret_1y:.1%}——"
            "可能是一轮长期下跌中的反弹（周期底部常见）；"
            "对周期股这是机会，对衰退中的行业则是陷阱，需看基本面判断"
        )

    if ret_1m is not None and ret_1m > 0.25:
        penalty = (ret_1m - 0.25) / 0.05 * 3.0
        score -= penalty
        risks.append(f"近1月暴涨 {ret_1m:.1%}，短期过热，可能是情绪推动，扣 {penalty:.0f} 分")

    # ---- 长期参考 -----------------------------------------------------
    if ret_3y is not None and ret_3y < 0:
        risks.append(f"近3年累计 {ret_3y:.1%}，长期未见正收益，需谨慎")
        score -= 5.0

    return score, reasons, risks


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


# ---------------------------------------------------------------------------
# 筛选流程
# ---------------------------------------------------------------------------


class InstrumentScreener:
    """自主选股选基的筛选器。"""

    def __init__(self, settings: AppSettings, screen: ScreenSettings | None = None) -> None:
        self.settings = settings
        self.screen = screen or ScreenSettings()
        # 019 审查修复：原实现只在 ``screen is None`` 时从配置注入，而**所有
        # 生产调用点都显式传 ScreenSettings()**，注入分支事实上只有单测命中。
        # 现在改成：显式传入且字段仍是默认值的，同样接受配置注入；
        # 调用方明确自定义过的字段保持原值（不破坏单测与 CLI 定制）。
        exec_cfg = getattr(settings, "execution", None)
        if exec_cfg is not None:
            defaults = ScreenSettings()
            for attr, cfg_attr in (
                ("overheated_ret_1y", "overheat_ret_1y"),
                ("overheat_percentile", "overheat_percentile"),
                ("overheat_action", "overheat_action"),
            ):
                if getattr(self.screen, attr) == getattr(defaults, attr):
                    value = getattr(exec_cfg, cfg_attr, None)
                    if value is not None:
                        setattr(self.screen, attr, value)
        #: F06-4 / M-28：被闸门直接剔除的候选留痕，供报告「剔除统计」展示
        self.reject_notes: dict[str, int] = {}
        #: 019：shortlist 的逐层真实计数，供 ScreenReport.counts 输出
        self.last_counts: dict[str, int] = {}

    # -- 第 1+2 层：用 universe 的收益数据粗筛（零网络成本）-------------

    def shortlist(
        self,
        *,
        categories: Iterable[str] | None = None,
        asset_types: Iterable[str] | None = None,
        require_universe: bool = True,
    ) -> dict[str, list[Candidate]]:
        """从 universe 表里粗筛出每类的候选。

        这一步**不访问网络**，全部基于已落库的名录与排行收益。

        Args:
            categories: 要筛的类别。
            asset_types: 只在指定资产类型里筛。

                **为什么必须能按资产类型过滤**：`权益主动` 这个类别里
                既有场外主动权益基金（12,294 只）也有个股（355 只）。
                不区分资产类型时，"按分数取前 12 名"会被基金**全部占满**
                ——基金数量是个股的 35 倍，个股永远进不了候选。
                实测因此导致"每日股票推荐"始终为空。

                要推荐**股票**就用 `asset_types=["stock"]`，
                要推荐**基金**就用 `asset_types=["fund", "etf"]`。
        """
        wanted = list(categories) if categories else list(CATEGORY_TARGETS)
        default_windows = self.screen.require_positive_windows

        if require_universe:
            # 直接调用 shortlist 的路径也必须被拦住：快照陈旧时不能拿旧池排序。
            from app.data.universe_gate import UniverseNotReady, check_universe_ready

            readiness = check_universe_ready(self.settings, asset_types=asset_types)
            if not readiness.ready:
                raise UniverseNotReady(readiness)

        # 哪些类别需要"有区间收益数据"才能参与筛选？
        # **不能对所有类别都硬要求 ret_1y IS NOT NULL**：
        # 实测货币基金 977 只全部没有区间收益（货币基金按万份收益披露，
        # 排行接口给的是空值）。若在 SQL 里就要求 ret_1y，货币类会被
        # 提前清空，后面的"按类别放宽窗口"根本没机会生效。
        need_return = {
            c for c in wanted if windows_for(c, default_windows)
        }

        # 用 IN :xxx（expanding bindparam）而不是 PostgreSQL 专有的 = ANY()：
        # 前者两个方言都认，内存 SQLite 镜像才能跑这条生产路径
        # （H-4 的全路径集成测试就建在这上面）。
        clauses = ["category IN :categories"]
        if need_return:
            # 需要收益的类别要 ret_1y；不需要的类别（货币等）放行
            clauses.append(
                "(category IN :need_return AND ret_1y IS NOT NULL"
                " OR NOT (category IN :need_return))"
            )
        params: dict[str, Any] = {"categories": wanted, "need_return": sorted(need_return)}
        if asset_types:
            clauses.append("asset_type IN :asset_types")
            params["asset_types"] = [str(t) for t in asset_types]
        # bindparams 必须与 SQL 文本里实际出现的占位符一一对应：
        # asset_types 子句只在 asset_types 为真时才拼进 clauses，
        # 否则 SQL 里没有 :asset_types，无条件注册会触发 ArgumentError。
        binds: list[Any] = [
            bindparam("categories", expanding=True),
            bindparam("need_return", expanding=True),
        ]
        if asset_types:
            binds.append(bindparam("asset_types", expanding=True))
        # 019：用 SELECT * 而不是显式列名——universe 在 019 迁移后新增了
        # status / returns_as_of，而内存 SQLite 测试镜像没有这两列。
        # 取回后在 Python 侧按列是否存在决定用哪套过滤，生产与测试都跑得通。
        engine = get_engine(self.settings)
        stmt = text(f"SELECT * FROM universe WHERE {' AND '.join(clauses)}").bindparams(*binds)
        frame = read_df(stmt, params, engine=engine)
        from app.data.tradable import filter_tradable_frame, tradable_sql

        frame = filter_tradable_frame(frame)
        out: dict[str, list[Candidate]] = {c: [] for c in wanted}
        # 019 / H-6：SQL 的 ret_1y IS NOT NULL 会静默挡掉大批标的
        # （实测 1687 只 ETF 里 1674 只没有区间收益）。把差额记下来，
        # 否则「候选池规模 29836 → 扫描 19385」这一步无从解释。
        pool_total = len(frame)
        try:
            totals = read_df(
                text(
                    "SELECT asset_type, count(*) AS n FROM universe WHERE 1=1"
                    + tradable_sql(engine)
                    + " GROUP BY asset_type"
                ),
                engine=engine,
            )
            if not totals.empty:
                if asset_types:
                    wanted_types = {str(t) for t in asset_types}
                    pool_total = int(
                        totals[totals["asset_type"].isin(wanted_types)]["n"].sum()
                    )
                else:
                    pool_total = int(totals["n"].sum())
        except Exception as exc:  # noqa: BLE001 - 统计失败不影响筛选
            logger.debug(f"[筛选] 池子总数统计失败：{exc}")
        counts: dict[str, int] = {
            "池子总数": pool_total,
            "池子行数": len(frame),
            "收益字段缺失未入SQL": max(0, pool_total - len(frame)),
        }
        self.last_counts = counts
        if frame.empty:
            self.last_data_as_of = None
            return out

        # ---- 第 0 层：非正常状态 / 历史过短 -------------------------------
        if self.screen.exclude_non_normal:
            before = len(frame)
            if "status" in frame.columns:
                frame = frame[frame["status"].fillna("active").astype(str) != "non_normal"]
            # 名称兜底：旧库没回填 status 时，ST / 退市整理仍要挡住。
            # 用 app.data.risk_names 的前缀判定而不是 `str.contains("ST|退")`：
            # 子串匹配会把名字里带拉丁字母 st 的正常标的误杀成 ST，
            # 也会漏掉「退市XX / XX退」两种退市整理命名里的个别形态。
            if "name" in frame.columns:
                from app.data.risk_names import risk_name_mask

                frame = frame[~risk_name_mask(frame["name"])]
            counts["非正常状态剔除"] = before - len(frame)
        if "bars_5y" in frame.columns:
            import pandas as pd

            bars = pd.to_numeric(frame["bars_5y"], errors="coerce")
            short = bars.notna() & (bars > 0) & (bars < self.screen.min_history_bars)
            counts["历史日线不足剔除"] = int(short.sum())
            frame = frame[~short]
        counts["进入窗口筛选"] = len(frame)

        # 评分输入的数据日期（universe.returns_as_of；旧库回退 updated_at）
        self.last_data_as_of = None
        for col in ("returns_as_of", "updated_at"):
            if col in frame.columns:
                import pandas as pd

                values = pd.to_datetime(frame[col], errors="coerce").dropna()
                if not values.empty:
                    self.last_data_as_of = values.max().date()
                    break
        if frame.empty:
            return out

        # 019：横截面参照系改为「同 (category, asset_type) 的**全量** ret_1y」，
        # 且收集发生在窗口过滤之前。原实现只收「已通过三窗口全为正」的
        # 幸存者，P85 被系统性抬高，牛市里本该判过热的强势股反而放行；
        # 同时按 category 而非资产类型分组，会把场外基金与 ETF 两套口径
        # 的收益混进同一个分布。分组键固定后，asset_types 过滤也不再改变
        # 分位结果（生成器全市场跑 / 页面按类型跑，判定必须一致）。
        records = frame.to_dict("records")
        pool_returns: dict[tuple[str, str], list[float]] = {}
        for row in records:
            r1y = _num(row.get("ret_1y"))
            if r1y is not None:
                key = (
                    str(row.get("category") or "其他"),
                    str(row.get("asset_type") or "fund"),
                )
                pool_returns.setdefault(key, []).append(r1y)

        import numpy as np

        calibrated: dict[tuple[str, str], tuple[list[float], float | None]] = {}
        for key, values_pool in pool_returns.items():
            ordered = sorted(values_pool)
            p85 = (
                float(np.quantile(ordered, self.screen.overheat_percentile))
                if len(ordered) >= MIN_POOL_FOR_OVERHEAT
                else None
            )
            calibrated[key] = (ordered, p85)

        # 第一遍：窗口过滤（逐层留痕，漏斗不再只显示截断后的 12/72）
        valid: list[tuple[str, dict[str, Any]]] = []
        window_reject = 0
        for row in records:
            category = str(row.get("category") or "其他")
            windows = windows_for(category, default_windows)
            values = {name: _num(row.get(name)) for name in windows}

            # 窗口要求按类别区分：
            #   货币类 windows 为空 -> 完全不卡区间收益（它本来就接近零）
            #   商品类只要求"有数据"，允许为负（黄金会有回调年份）
            #   权益/固收/QDII 要求都有数据且都为正（趋势一致性）
            if windows:
                if any(v is None for v in values.values()):
                    window_reject += 1
                    continue
                if requires_positive(category) and not all(v > 0 for v in values.values()):
                    window_reject += 1
                    continue
            valid.append((category, row))
        counts["窗口过滤剔除"] = window_reject
        counts["通过粗筛"] = len(valid)

        # 第二遍：打分（预排序分布 + 每组只算一次 P85，去掉 O(n²) 热点）
        overheat_reject = 0
        for category, row in valid:
            key = (category, str(row.get("asset_type") or "fund"))
            ordered, p85 = calibrated.get(key, ([], None))
            score, reasons, risks = score_candidate(
                row, self.screen, None, sorted_pool=ordered, pool_p85=p85
            )
            if score <= OVERHEAT_REJECT_SCORE:
                overheat_reject += 1
                self.reject_notes["反追高剔除"] = self.reject_notes.get("反追高剔除", 0) + 1
                continue
            out.setdefault(category, []).append(
                Candidate(
                    code=str(row["code"]),
                    name=str(row.get("name") or ""),
                    asset_type=str(row.get("asset_type") or "fund"),
                    category=category,
                    score=score,
                    reasons=reasons,
                    risks=risks,
                    ret_1m=_num(row.get("ret_1m")),
                    ret_3m=_num(row.get("ret_3m")),
                    ret_6m=_num(row.get("ret_6m")),
                    ret_1y=_num(row.get("ret_1y")),
                    ret_3y=_num(row.get("ret_3y")),
                    is_index_fund=bool(row.get("is_index_fund")),
                    source=str(row.get("source") or "universe"),
                )
            )

        counts["反追高剔除"] = overheat_reject
        counts["评分通过（截断前）"] = sum(len(v) for v in out.values())
        for category, items in out.items():
            # 货币类没有任何收益窗口，分数几乎全相同；加确定性次级键，
            # 避免按 SQL 返回顺序任意取前 12（该类实际上没有筛选含义）。
            items.sort(key=lambda c: (c.score, c.is_index_fund, c.code), reverse=True)
            out[category] = items[: self.screen.shortlist_per_category]
        counts["截断后候选"] = sum(len(v) for v in out.values())
        return out

    # -- 第 3 层：拉 NAV 精算（贵，只对入围者做）------------------------

    def enrich_with_nav(
        self,
        candidates: dict[str, list[Candidate]],
        *,
        per_category: int | None = None,
    ) -> dict[str, list[Candidate]]:
        """对入围候选拉取净值历史并精算风险指标。

        会**同步这些基金的净值到库**（供策略与回测复用），
        但只同步入围的少数标的，避免全市场拉取。
        """
        from app.analysis.series import price_metrics as fund_metrics

        keep = per_category or self.screen.final_per_category
        out: dict[str, list[Candidate]] = {}
        # 019：剔除原因分类留痕。原实现把「联网同步失败」和「标的历史太短」
        # 一律写成「净值历史不足 400 个交易日」，用户以为标的不行，其实是
        # 数据链路断了；且这些剔除根本不进 report.rejected_reasons。
        self.last_enrich_rejects: dict[str, int] = {}

        # 先把入围标的登记到 instruments。`sync_watchlist(codes=[...])`
        # 只认已登记的标的，不登记的话联网补净值会被直接跳过，
        # 候选就会以"净值历史不足"被剔除——看起来像数据缺失，其实是没登记。
        self._register_all(candidates)

        for category, items in candidates.items():
            scored: list[Candidate] = []
            for cand in items:
                # 019：最少历史天数按资产类型取。个股日线本来就比场外净值短，
                # 用基金的 400 天门槛会把次新股一律排除。
                _dd, _vol, min_days = self.screen.risk_limits_for(cand.asset_type)
                series = self._nav_series(cand.code, cand.asset_type)
                if series is None or len(series) < min_days:
                    reason = getattr(self, "_last_nav_reason", "") or ""
                    if series is None and "同步失败" in reason:
                        key = "净值同步失败剔除"
                        cand.risks.append(
                            f"净值/行情同步失败（{reason}），本次无法精算，已剔除"
                            "——不是标的历史短，是数据链路问题"
                        )
                    else:
                        key = "历史样本不足剔除"
                        cand.risks.append(
                            f"历史不足 {min_days} 个交易日"
                            f"（实得 {0 if series is None else len(series)}），无法精算，已剔除"
                        )
                    self.last_enrich_rejects[key] = self.last_enrich_rejects.get(key, 0) + 1
                    continue
                # M-16：风险指标按**近 N 年**窗口算，不再用全历史。
                # 否则一次历史久远的市场暴跌（如 2015-2016 的 -46%）会把
                # 有完整记录的宽基 ETF 永久剔除，而年轻基金因"没见过暴跌"
                # 反而通过——惩罚的是记录长度而不是资产本身。
                window_series, window_note = self._recent_window(series)
                try:
                    metrics = fund_metrics(window_series)
                except Exception as exc:  # noqa: BLE001 - 单只算失败不影响整体
                    logger.debug(f"[筛选] {cand.code} 指标计算失败：{exc}")
                    continue

                # 注意：`fund_metrics` 返回的是 **dict**，不是对象。
                # 早先这里写的是 `getattr(metrics, "annual_return", None)`，
                # 对 dict 永远返回 None —— 于是"精算"拿不到任何指标，
                # 风险闸门因为所有字段都是 None 而**从不生效**，
                # 而且不报错。这是本项目最隐蔽的一类 bug：功能静默失效。
                cand.nav_days = len(series)
                cand.annual_return = _num(metrics.get("annual_return"))
                # fund_metrics 的 max_drawdown 已统一为**负数**（-0.20 = 跌两成）。
                # 这里仍用 -abs() 做一次幂等规整：万一上游又改回正数，
                # 也不会让 `max_drawdown < limit` 的判断反转。
                raw_dd = _num(metrics.get("max_drawdown"))
                cand.max_drawdown = -abs(raw_dd) if raw_dd is not None else None
                cand.volatility = _num(metrics.get("volatility"))
                cand.sharpe = _num(metrics.get("sharpe"))
                if window_note:
                    cand.reasons.append(window_note)
                # 019：`_price_series` 给 ETF / 个股算的是收盘价序列，不是
                # 单位净值；原 docstring 承诺「已在候选说明里标注」却从没写。
                if getattr(self, "_last_nav_source", "") == "price":
                    cand.risks.append(
                        "风险指标基于日线收盘价（非单位净值，含折溢价与分红扰动），"
                        "与场外基金的净值口径不可直接比较"
                    )

                if not self._passes_risk_gate(cand):
                    key = "风险闸门剔除"
                    self.last_enrich_rejects[key] = self.last_enrich_rejects.get(key, 0) + 1
                    continue
                # 精算通过后，用真实风险指标调整分数
                self._apply_risk_bonus(cand)
                scored.append(cand)

            scored.sort(key=lambda c: c.score, reverse=True)
            out[category] = scored[:keep]
        return out

    def _recent_window(self, series):  # noqa: ANN001, ANN201
        """把序列裁到近 `risk_window_years` 年（M-16）。返回 (序列, 说明)。

        为什么不留全历史：一次 2015 年级别的暴跌会让**记录完整**的宽基 ETF
        永久出局，而年轻基金因为"没见过暴跌"反而通过——这条闸门实际
        惩罚的是记录长度，不是资产风险。窗口化后闸门衡量的是"近年风险"，
        且窗口起点写进候选说明，可复现。
        """
        years = float(getattr(self.screen, "risk_window_years", 0) or 0)
        if years <= 0 or series is None or len(series) < 2:
            return series, ""
        import pandas as pd

        last = series.index[-1]
        cutoff = last - pd.Timedelta(days=int(years * 365))
        window = series[series.index >= cutoff]
        # 窗口内太短（例如新基金）：用全部可得历史，并在说明里讲清
        floor_days = max(60, int(self.screen.min_nav_days * 0.25))
        if len(window) < floor_days:
            return series, (
                f"风险指标按全部可得历史计算（{len(series)} 天，"
                f"不足 {years:g} 年窗口）"
            )
        return window, (
            f"风险指标按近 {years:g} 年窗口计算"
            f"（{window.index[0].date()} 起 {len(window)} 天，M-16）"
        )

    def _nav_series(self, code: str, asset_type: str = "fund"):  # noqa: ANN201
        """取用于精算的序列：净值优先，没有净值就退回日线价格。

        019：最少历史天数按资产类型取，并把「序列来源」与「失败原因」
        记在实例上，供 ``enrich_with_nav`` 写进 risks / 剔除统计。
        原实现里 ETF 候选走 ``only="fund"`` 的联网同步永远拿不到数据，
        却把结果统一报成「净值历史不足」，掩盖了同步路径配错。
        """
        _dd, _vol, min_days = self.screen.risk_limits_for(asset_type)
        self._last_nav_source = ""
        self._last_nav_reason = ""

        series = self._try_load(code)
        if series is not None and len(series) >= min_days:
            self._last_nav_source = "nav"
            return series

        price = self._price_series(code)
        if price is not None and len(price) >= min_days:
            self._last_nav_source = "price"
            return price

        # 股票 / ETF 的日线已在本地，不需要也不该去补场外净值。
        if asset_type != "fund":
            if price is not None:
                self._last_nav_source = "price"
                self._last_nav_reason = f"历史 {len(price)} 天，少于 {min_days} 天"
            else:
                self._last_nav_reason = "本地无日线序列"
            return price

        try:
            from app.data.sync import DataSynchronizer

            sync = DataSynchronizer(self.settings)
            result = sync.sync_watchlist(codes=[code], only="fund")
            logger.debug(f"[筛选] 同步 {code} 净值：{result}")
        except Exception as exc:  # noqa: BLE001
            self._last_nav_reason = f"同步失败：{type(exc).__name__}: {exc}"
            logger.debug(f"[筛选] 同步 {code} 净值失败：{self._last_nav_reason}")
            return price

        series = self._try_load(code)
        if series is not None and len(series) >= min_days:
            self._last_nav_source = "nav"
            return series
        if price is not None:
            self._last_nav_source = "price"
        return price

    def _try_load(self, code: str):  # noqa: ANN201
        """读净值序列（失败返回 None，不抛）。"""
        from app.analysis.fund import load_nav_series

        try:
            return load_nav_series(self.settings, code)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[筛选] 读取 {code} 净值失败：{exc}")
            return None

    def _price_series(self, code: str):  # noqa: ANN201
        """把 ETF/个股日线收盘价当成"净值序列"返回（找不到返回 None）。

        019 审查修复：原实现直接 ``SELECT close FROM daily_bars`` 不带
        ``adjust`` 过滤。库里 8 个 ETF/指数代码同时有 ``none`` 与 ``qfq``
        两套日线（14,707 个重复 code+date），混进一条序列后 510300 的
        年化波动被算成 127%（正确 qfq 是 21%）、夏普 0.629（正确 0.098），
        直接触发假风险闸门。现在统一走 ``load_price_frame`` 的复权解析。
        """
        from app.analysis.prices import load_price_frame

        try:
            frame = load_price_frame(self.settings, code)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[筛选] 读取 {code} 日线失败：{exc}")
            return None
        if frame is None or frame.empty or "close" not in frame.columns:
            return None
        date_col = "trade_date" if "trade_date" in frame.columns else "date"
        if date_col not in frame.columns:
            return None

        import pandas as pd

        return pd.Series(
            frame["close"].astype(float).to_numpy(),
            index=pd.to_datetime(frame[date_col]),
            name=code,
        )

    def _passes_risk_gate(self, cand: Candidate) -> bool:
        """风险闸门：回撤/波动超限一律剔除，**不管它涨了多少**。

        L-10：**指标缺失时 fail-closed**。早先只在指标非 None 时检查，
        缺失就等于默认放行——"没有证据"被当成了"低风险"，与整个闸门的
        原则相反。回撤/波动是 `fund_metrics` 对足够长序列必然给出的字段；
        缺失说明数据链路有问题，不能拿它当安全证明。
        """
        # 019：股票与基金不能共用同一套闸门。个股近 5 年回撤 -50% 属常态，
        # 用基金的 -35% 会让 12 只股票候选精算后全灭（选股页方案恒空）。
        dd_limit, vol_limit, _min_days = self.screen.risk_limits_for(cand.asset_type)
        if cand.max_drawdown is None or cand.volatility is None:
            cand.risks.append(
                "风险指标缺失（最大回撤/年化波动至少一项未算出）："
                "**没有证据不等于低风险**，已剔除"
            )
            return False
        if cand.max_drawdown < dd_limit:
            cand.risks.append(
                f"最大回撤 {cand.max_drawdown:.1%} 超过"
                f"{cand.asset_type} 上限 {dd_limit:.0%}，已剔除"
            )
            return False
        if cand.volatility > vol_limit:
            cand.risks.append(
                f"年化波动 {cand.volatility:.1%} 超过"
                f"{cand.asset_type} 上限 {vol_limit:.0%}，已剔除"
            )
            return False
        # M-25：**货币类豁免波动下限**。`CATEGORY_WINDOW_REQUIREMENTS`
        # 专门为货币类放行了窗口要求（它本来就近零收益），下一层
        # 却又被"波动太低 = 可能是货币类"的下限全部筛掉——
        # 前面的用心被自己抵消，现金类预算永远空置。
        if cand.volatility < self.screen.min_volatility and cand.category != "货币":
            cand.risks.append(
                f"年化波动 {cand.volatility:.2%} 低于下限 {self.screen.min_volatility:.2%}，"
                "可能是货币类或数据异常，已剔除（货币类本身豁免此下限）"
            )
            return False
        return True

    def _apply_risk_bonus(self, cand: Candidate) -> None:
        """用真实风险指标加减分（回撤小、夏普高加分）。"""
        if cand.max_drawdown is not None:
            # 回撤 -10% 以内加 12 分；-30% 及以上加 0 分，线性递减
            dd = abs(cand.max_drawdown)
            bonus = max(0.0, min(12.0, (0.30 - dd) / 0.20 * 12.0))
            if bonus > 0:
                cand.score += bonus
                cand.reasons.append(
                    f"最大回撤 {cand.max_drawdown:.1%}，风险控制较好（+{bonus:.1f} 分）"
                )
        if cand.sharpe is not None:
            if cand.sharpe >= 1.0:
                cand.score += 10.0
                cand.reasons.append(f"夏普 {cand.sharpe:.2f} ≥ 1.0，风险调整后收益好（+10 分）")
            elif cand.sharpe >= 0.5:
                cand.score += 5.0
                cand.reasons.append(f"夏普 {cand.sharpe:.2f}，尚可（+5 分）")
            elif cand.sharpe < 0:
                cand.score -= 8.0
                cand.risks.append(f"夏普 {cand.sharpe:.2f} 为负，承担风险未获补偿（-8 分）")

    # -- 全流程 ---------------------------------------------------------

    def run(
        self,
        *,
        categories: Iterable[str] | None = None,
        asset_types: Iterable[str] | None = None,
        with_nav: bool = True,
        use_cache: bool = True,
        require_universe: bool = True,
    ) -> ScreenReport:
        """跑完整筛选流程。

        Args:
            categories: 要筛的类别；None = 全部。
            asset_types: 只在指定资产类型里筛（`["stock"]` 或 `["fund","etf"]`）。
                见 `shortlist` 的说明：`权益主动` 同时包含基金与个股，
                不区分时个股会被数量多 35 倍的基金挤掉。
            with_nav: 是否做 NAV 精算（慢，会联网补净值）。
            use_cache: 是否走进程内缓存。**看板默认开启**——
                同一交易日内筛选结果不会变，重复跑只是白花时间。
                CLI 想强制拿最新结果时传 False。
            require_universe: 是否强制「全量池全集且最新」。默认 True：
                快照陈旧时抛 `UniverseNotReady`，绝不返回旧池结果；
                只有明确知道自己只做局部评分、不依赖全量池的调用方才传 False。

        Note:
            缓存按「交易日 + 类别 + 资产类型 + 是否精算」失效，
            所以改参数不会串结果。
            数据同步后应调 `app.utils.cache.clear()`，否则会看到旧结果。
        """
        key_suffix = f":at={sorted(asset_types)}" if asset_types else ""
        if require_universe:
            # 必须先于缓存检查：缓存里的旧报告同样不能拿旧池充数。
            from app.data.universe_gate import UniverseNotReady, check_universe_ready

            readiness = check_universe_ready(self.settings, asset_types=asset_types)
            if not readiness.ready:
                raise UniverseNotReady(readiness)
        if use_cache:
            from app.utils.cache import memo

            key = (
                f"screen:{sorted(categories) if categories else 'all'}"
                f"{key_suffix}:nav={with_nav}:gate={int(require_universe)}"
            )
            # 允许缓存的只是"算出来的报告"；异常不缓存（memo 只存成功结果）
            return memo(
                key,
                lambda: self._run_uncached(
                    categories=categories,
                    asset_types=asset_types,
                    with_nav=with_nav,
                    # run() 已在缓存前做过闸门检查，这里避免重复查库。
                    require_universe=False,
                ),
            )
        return self._run_uncached(
            categories=categories,
            asset_types=asset_types,
            with_nav=with_nav,
            require_universe=False,
        )

    def _run_uncached(
        self,
        *,
        categories: Iterable[str] | None = None,
        asset_types: Iterable[str] | None = None,
        with_nav: bool = True,
        require_universe: bool = True,
    ) -> ScreenReport:
        """真正的筛选流程（不带缓存）。"""
        report = ScreenReport(as_of=date.today())
        self.reject_notes.clear()
        # run() 已经做过闸门检查；这里传 False 避免同一请求查两次库。
        shortlist = self.shortlist(
            categories=categories,
            asset_types=asset_types,
            require_universe=require_universe,
        )
        counts = dict(getattr(self, "last_counts", {}))
        report.counts = counts
        report.data_as_of = getattr(self, "last_data_as_of", None)
        report.params = self.screen.to_dict()
        # 019：原来 scanned / passed_screen 都等于「每类截断后的前 12 名」，
        # 却与全市场池子并排显示。现在 scanned = SQL 实际扫描行数，
        # passed_screen = 通过窗口过滤的真实数量，两者不再恒等。
        report.scanned = counts.get("池子行数", 0)
        report.passed_screen = counts.get("通过粗筛", 0)
        for key, count in self.reject_notes.items():
            # 019：原实现写死 +1，把 73 次反追高剔除记成 1 次。
            report.rejected_reasons[key] = report.rejected_reasons.get(key, 0) + count

        if with_nav:
            final = self.enrich_with_nav(shortlist)
        else:
            final = shortlist

        report.candidates = final
        report.priced = sum(len(v) for v in final.values())
        counts["完成精算" if with_nav else "粗筛入选"] = report.priced

        # 精算层剔除原因（原先完全不进 rejected_reasons）
        for key, count in getattr(self, "last_enrich_rejects", {}).items():
            report.rejected_reasons[key] = report.rejected_reasons.get(key, 0) + count
            counts[key] = count
        for items in shortlist.values():
            for cand in items:
                for risk in cand.risks:
                    if "剔除" in risk and "已剔除" not in risk:
                        key = risk.split("，")[0]
                        report.rejected_reasons[key] = report.rejected_reasons.get(key, 0) + 1

        if with_nav:
            report.notes.append(
                f"从 {report.scanned} 只标的中粗筛通过 {report.passed_screen} 只，"
                f"精算后保留 {report.priced} 只"
            )
        else:
            report.notes.append(
                f"从 {report.scanned} 只标的中粗筛通过 {report.passed_screen} 只，"
                f"本次未做精算，入选 {report.priced} 只"
            )
        # 019：动作口径动态生成。默认 reject 是「直接剔除」，原 notes 却写
        # 「被扣分」，与同一页前端文案互相矛盾。
        top_pct = max(1, round((1 - self.screen.overheat_percentile) * 100))
        if self.screen.overheat_action == "reject":
            report.notes.append(
                f"反追高已生效：近 1 年涨幅超过 {self.screen.overheated_ret_1y:.0%} "
                f"且进入同类前 {top_pct}% 的品种被**直接剔除并留痕**"
            )
        else:
            report.notes.append(
                f"反追涨已生效：近 1 年涨幅超过 {self.screen.overheated_ret_1y:.0%} "
                "的品种被扣分（penalize 模式）"
            )
        if not with_nav:
            report.notes.append(
                "本次未做 NAV 精算：年化 / 夏普 / 回撤为空是「没算」，"
                "且**风险闸门（回撤 / 波动 / 最短历史）也未执行**"
            )
        missing_returns = counts.get("收益字段缺失未入SQL", 0)
        if missing_returns > 0:
            report.warnings.append(
                f"{missing_returns} 只标的因缺区间收益（绝大多数是 ETF）在 SQL "
                "阶段未进入筛选；本次候选不能代表全部标的池，"
                "可执行 `afc etf-returns --sync N` 分批补数"
            )
        report.warnings.append(
            "因子 IC 检验：近 1 月 / 3 月 / 6 月动量在本样本的平均 IC 均为负"
            "（见 data/screen_factor_validation.json），本页评分只是排序启发式，"
            "不是预期收益估计"
        )
        if report.data_as_of:
            stale_days = (date.today() - report.data_as_of).days
            if stale_days > 3:
                report.warnings.append(
                    f"评分用的收益快照截至 {report.data_as_of}（距今 {stale_days} 天），"
                    "与行情最新交易日不是同一批数据；本页结论建立在这批旧快照上"
                )
        logger.info(f"[筛选] {report.notes[0]}")
        return report

    # -- 把入围标的加入自选池（可选，便于后续同步与跟踪）---------------

    def _register_all(self, candidates: dict[str, list[Candidate]]) -> int:
        """把（类别 -> 候选）里的全部标的登记到 instruments。

        登记是联网补净值的前提：`sync_watchlist(codes=[...])` 只会处理
        instruments 里已有的 code。不登记就变成"看起来没数据"，
        而实际原因是程序不认识这个代码。
        """
        # 019：只有场外基金需要联网补净值；股票 / ETF 走本地日线。
        # 原实现把全部候选都写进 instruments，让 GET /api/pick 产生写库副作用。
        flat = [
            cand for items in candidates.values() for cand in items
            if cand.asset_type == "fund"
        ]
        return self.register_candidates(flat)

    def register_candidates(self, candidates: Iterable[Candidate]) -> int:
        """把候选登记到 instruments，便于后续按 code 同步行情。"""
        rows = []
        for cand in candidates:
            # ETF 的 market 前缀决定用哪个数据源接口。
            # 按代码段判断（51/56/58=SH，15/16=SZ），判不出来就交给数据源自己试。
            from app.data.etf_backfill import exchange_of

            if cand.asset_type == "etf":
                market = (exchange_of(cand.code) or "SH").upper()
            elif cand.asset_type == "stock":
                market = "SZ" if cand.code.startswith(("00", "30")) else "SH"
            else:
                market = "OF"
            rows.append(
                {
                    "code": cand.code,
                    "name": cand.name,
                    "asset_type": cand.asset_type if cand.asset_type in ("etf", "stock") else "fund",
                    "market": market,
                    "status": "active",
                }
            )
        if not rows:
            return 0
        with get_engine(self.settings).begin() as conn:
            return upsert(instruments, rows, ["code", "asset_type"], ["name"], conn=conn)


__all__ = [
    "ScreenSettings",
    "CATEGORY_TARGETS",
    "Candidate",
    "ScreenReport",
    "InstrumentScreener",
    "score_candidate",
]
