"""pydantic 数据模型：用于校验数据源返回、CLI 输入、报告结构。

与 `models.py` 的分工：
    * `models.py`  —— SQLAlchemy Core 的**表结构**（数据库层）
    * `schemas.py` —— pydantic 的**数据契约**（进程内传递、校验、序列化）
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.config import normalize_code

AssetType = Literal["stock", "etf", "fund", "index"]
SignalType = Literal["buy", "sell", "hold", "rebalance"]
AdjustType = Literal["qfq", "hfq", "none"]
AdviceType = Literal["进攻", "均衡", "防守"]


class _Base(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="ignore")


# ---------------------------------------------------------------------------
# 基础数据
# ---------------------------------------------------------------------------


class Instrument(_Base):
    """标的。"""

    code: str
    name: str = ""
    asset_type: AssetType = "stock"
    market: str = ""
    status: str = "active"

    @field_validator("code", mode="before")
    @classmethod
    def _norm_code(cls, value: Any) -> str:
        return normalize_code(value)


class DailyBarSchema(_Base):
    """日线。"""

    code: str
    trade_date: date
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    volume: float | None = None
    amount: float | None = None
    pct_chg: float | None = None
    adjust: AdjustType = "qfq"
    source: str = ""

    @field_validator("code", mode="before")
    @classmethod
    def _norm_code(cls, value: Any) -> str:
        return normalize_code(value)

    @field_validator("high")
    @classmethod
    def _high_ge_low(cls, value: float | None, info: Any) -> float | None:
        low = info.data.get("low")
        if value is not None and low is not None and value < low:
            raise ValueError(f"high({value}) 不能小于 low({low})")
        return value


class FundNavSchema(_Base):
    """基金净值。"""

    code: str
    nav_date: date
    unit_nav: float | None = None
    acc_nav: float | None = None
    daily_return: float | None = None
    source: str = ""

    @field_validator("code", mode="before")
    @classmethod
    def _norm_code(cls, value: Any) -> str:
        return normalize_code(value)


# ---------------------------------------------------------------------------
# 组合
# ---------------------------------------------------------------------------


class Position(_Base):
    """一条持仓。"""

    id: int | None = None
    code: str
    name: str = ""
    asset_type: AssetType = "stock"
    shares: float = 0.0
    cost_price: float = 0.0
    buy_date: date | None = None
    target_weight: float | None = None
    #: 最短持有期（天）。0 表示随时可赎回。
    #: 场外持有期/定开基金在封闭期内**不能赎回**（用户持仓 018846 锁 6 个月），
    #: 不建模会导出"让用户在锁定期卖出"这种**做不到的建议**。
    min_holding_days: int = 0
    notes: str | None = None

    @field_validator("code", mode="before")
    @classmethod
    def _norm_code(cls, value: Any) -> str:
        return normalize_code(value)

    @property
    def cost_amount(self) -> float:
        return float(self.shares) * float(self.cost_price)

    def redemption_date(self, as_of: date | None = None) -> date | None:
        """可赎回日（未设最短持有期时返回 None）。

        若**没有建仓日**（历史持仓常见），返回 None——此时无法判断
        是否已过锁定期。调用方应把它当作"未知"，**不要假定为可赎回**：
        `is_locked` 在这种情况下返回 False（保守地不阻止），
        但 `lock_note` 会明确写出"缺建仓日"，让用户知道这是未知而非已解锁。
        """
        if not self.min_holding_days or not self.buy_date:
            return None
        return self.buy_date + timedelta(days=int(self.min_holding_days))

    def is_locked(self, as_of: date | None = None) -> bool:
        """当前是否仍在锁定期内（不能赎回）。"""
        unlock = self.redemption_date(as_of)
        if unlock is None:
            return False
        return (as_of or date.today()) < unlock

    def days_until_unlock(self, as_of: date | None = None) -> int:
        """距可赎回还有几天（已可赎回或未设锁定期返回 0）。"""
        unlock = self.redemption_date(as_of)
        if unlock is None:
            return 0
        return max(0, (unlock - (as_of or date.today())).days)


class PositionView(Position):
    """带最新价与盈亏的持仓视图（Web/CLI 展示用）。"""

    price: float | None = None
    price_date: date | None = None
    market_value: float = 0.0
    profit: float = 0.0
    profit_pct: float = 0.0
    weight: float = 0.0
    target_weight: float | None = None
    drift: float = 0.0
    price_source: str = ""

    @property
    def locked(self) -> bool:
        """是否处于锁定期（不能卖）。"""
        return self.is_locked()

    @property
    def lock_note(self) -> str:
        """锁定期的可读说明（无锁定返回空串）。"""
        if not self.min_holding_days:
            # L-13：名称含锁定关键词、但解析不出天数且没有显式设置时，
            # 早先完全静默——"名称说锁了，程序当没锁"，这是未知而非无锁。
            from app.analysis.holding_period import has_lock_keyword

            if has_lock_keyword(self.name):
                return (
                    "⚠️ 名称含锁定期关键词（持有/定开/封闭/锁定），"
                    "但未能解析出天数、也未设置最短持有期——当前按「未知」处理，"
                    "不假定为已解锁。请核对并补录："
                    f"python -m app.cli holdings lock {self.code} "
                    "--days N --buy-date YYYY-MM-DD"
                )
            return ""
        if not self.buy_date:
            # 有锁定期但没建仓日：**这是"未知"，不是"已解锁"**。
            # 必须说清楚，否则用户会以为随时能卖。
            return (
                f"该产品有 {self.min_holding_days} 天最短持有期，但**未记录建仓日**，"
                "无法判断是否到期——请补："
                f"python -m app.cli holdings lock {self.code} "
                f"--days {self.min_holding_days} --buy-date YYYY-MM-DD"
            )
        if self.locked:
            unlock = self.redemption_date()
            return (
                f"锁定期内（最短持有 {self.min_holding_days} 天，"
                f"{unlock} 起可赎回，还有 {self.days_until_unlock()} 天）"
            )
        return f"已过锁定期（最短持有 {self.min_holding_days} 天）"


class TradeSchema(_Base):
    """一笔成交。"""

    id: int | None = None
    code: str
    trade_date: date
    side: Literal["buy", "sell"]
    price: float = 0.0
    shares: float = 0.0
    fee: float = 0.0
    amount: float = 0.0
    notes: str | None = None

    @field_validator("code", mode="before")
    @classmethod
    def _norm_code(cls, value: Any) -> str:
        return normalize_code(value)

    @field_validator("amount", mode="before")
    @classmethod
    def _default_amount(cls, value: Any, info: Any) -> Any:
        """未填成交额时按 价格*份额 估算。"""
        if value in (None, 0, 0.0):
            price = info.data.get("price") or 0
            shares = info.data.get("shares") or 0
            return float(price) * float(shares)
        return value


# ---------------------------------------------------------------------------
# 市场评分与信号
# ---------------------------------------------------------------------------


class FactorDetail(_Base):
    """单个因子的明细。"""

    name: str
    score: float
    weight: float
    raw: dict[str, Any] = Field(default_factory=dict)
    note: str = ""
    #: 该因子是否因**样本不足**而退出加权。
    #: True 表示它没有参与总分计算——页面据此提示用户"这个因子当前无效"，
    #: 而不是把中性分 50 误读成"这个因子测出来是中性"。
    excluded: bool = False


class MarketScoreSchema(_Base):
    """市场温度评分。"""

    trade_date: date
    total_score: float
    trend_score: float | None = None
    volume_score: float | None = None
    valuation_score: float | None = None
    capital_score: float | None = None
    sentiment_score: float | None = None
    position_advice: str = "均衡"
    factors: list[FactorDetail] = Field(default_factory=list)
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class SignalSchema(_Base):
    """一条策略信号。"""

    id: int | None = None
    trade_date: date
    code: str
    signal_type: SignalType
    score: float | None = None
    reason: str = ""
    strategy: str = "dual-ma"
    created_at: datetime | None = None

    @field_validator("code", mode="before")
    @classmethod
    def _norm_code(cls, value: Any) -> str:
        return normalize_code(value)


# ---------------------------------------------------------------------------
# 组合建议
# ---------------------------------------------------------------------------


class TradeSuggestion(_Base):
    """一条调仓建议（**只建议，不下单**）。"""

    code: str
    name: str = ""
    asset_type: AssetType = "stock"
    action: Literal["buy", "sell", "hold", "add", "reduce"] = "hold"
    current_weight: float = 0.0
    target_weight: float = 0.0
    weight_gap: float = 0.0
    amount: float = 0.0
    shares_hint: float = 0.0
    price: float | None = None
    reason: str = ""

    @field_validator("code", mode="before")
    @classmethod
    def _norm_code(cls, value: Any) -> str:
        return normalize_code(value)


class PortfolioAdvice(_Base):
    """组合调整建议汇总。"""

    trade_date: date
    total_score: float = 50.0
    advice: str = "均衡"
    target_stock_weight: float = 0.5
    target_fund_weight: float = 0.25
    current_stock_weight: float = 0.0
    current_fund_weight: float = 0.0
    total_value: float = 0.0
    rebalance_triggered: bool = False
    trigger_reason: str = ""
    #: F-TB2：组合层风险控制
    portfolio_vol_annualized: float | None = None
    portfolio_drawdown: float | None = None
    drawdown_protect: bool = False
    #: 风险数字的计算方法（不把近似伪装成精确值）：
    #: ``covariance_shrinkage`` / ``sum_weighted_vol`` / ``single_series`` /
    #: ``replica_current_weights`` / ``unavailable``。
    portfolio_vol_method: str | None = None
    portfolio_drawdown_method: str | None = None
    #: 尾部风险画像（VaR/CVaR/蒙特卡洛/情景压力），结构见
    #: ``app.analysis.tail_risk.build_tail_risk``；数据不足时为 None。
    tail_risk: dict[str, Any] | None = None
    suggestions: list[TradeSuggestion] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 回测
# ---------------------------------------------------------------------------


class BacktestTrade(_Base):
    """回测成交记录。"""

    trade_date: date
    side: Literal["buy", "sell"]
    price: float
    shares: float
    amount: float
    fee: float = 0.0
    reason: str = ""


class BacktestResult(_Base):
    """回测结果。"""

    code: str
    name: str = ""
    strategy: str = "dual-ma"
    start: date
    end: date
    initial_cash: float
    final_value: float = 0.0
    total_return: float = 0.0
    #: 年化/夏普/波动率在**样本不足**时为 None（定投 20-29 天、双均线
    #: 预热期都会走到这里）。早先声明成 float，None 会直接触发
    #: pydantic ValidationError——短序列回测不是"算错"，是直接崩。
    annual_return: float | None = 0.0
    max_drawdown: float = 0.0
    sharpe: float | None = 0.0
    volatility: float | None = 0.0
    win_rate: float = 0.0
    trade_count: int = 0
    benchmark_return: float = 0.0
    equity_curve: list[dict[str, Any]] = Field(default_factory=list)
    trades: list[BacktestTrade] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class FundScreeningRow(_Base):
    """基金筛选结果的一行。"""

    code: str
    name: str = ""
    start_date: date | None = None
    end_date: date | None = None
    days: int = 0
    total_return: float = 0.0
    annual_return: float = 0.0
    max_drawdown: float = 0.0
    volatility: float = 0.0
    #: **必须可空**：样本不足（<60 个交易日）时算不出夏普，
    #: `fund_performance` 会明确返回 None。
    #: 早先这里声明成非空的 `float = 0.0`，与实现矛盾——
    #: 一构造就 ValidationError，而且**用 0.0 冒充"算不出来"更危险**：
    #: 那会被质量门槛当成"夏普 0，很差"而拒绝一只其实没问题的基金。
    sharpe: float | None = None
    return_1y: float | None = None
    return_2y: float | None = None
    return_3y: float | None = None
    return_5y: float | None = None
    rank_1y: int | None = None
    rank_2y: int | None = None
    rank_3y: int | None = None
    #: 各窗口参与排名的基金总数（分位的分母）。
    #:
    #: 必须和 `rank_*` 成对出现：只给"第 3 名"而不给"共几只"，
    #: 读者无法判断这个第 3 名是 8 只里的第 3 还是 800 只里的第 3。
    #: 这两个数合起来才满足设计规范里「池子多大 / 排第几 / 样本够不够」的要求。
    rank_total_1y: int | None = None
    rank_total_2y: int | None = None
    rank_total_3y: int | None = None
    #: 排名的口径。**这个字段是"诚实标注"的核心**：
    #:
    #: * `peer_market` —— 全市场同类排名（同花顺），4433 的原意；
    #: * `pool` —— 只在自选池内排名，分母是个位数，统计意义接近零。
    #: * `unknown` —— 没有可用的同类排名，未做 4433 判定。
    #:
    #: 前两者绝不能混为一谈：池内"第 1/8 名"看起来比全市场"第 120/860 名"还漂亮，
    #: 但前者只说明它比你挑的另外 7 只强。`unknown` 是诚实标注的兜底：
    #: 缓存缺失/过期时既不能标 peer_market（没判定），也不能伪装成池内近似。
    rank_scope: Literal["peer_market", "pool", "unknown"] = "pool"
    #: 排名数据的取数日期（仅 `peer_market` 口径有值）。
    rank_as_of: date | None = None
    pass_4433: bool = False
    reasons: list[str] = Field(default_factory=list)
    #: 4433 逐窗口判定明细（仅 `peer_market` 口径填充），供前端展示「过了哪几关」。
    #: 每项 {label, months, threshold, rank, total, percentile, ok, status}；
    #: status ∈ pass/fail/missing/small_sample。早先 annotate 只回一句「通过/未通过」，
    #: 用户看不到 1 年关明明过了却整体未通过是挂在哪关。
    rank_windows: list[dict[str, Any]] = Field(default_factory=list)

    #: **质量评分（0-100）**。
    #:
    #: 早先没有这个字段，而 `trade_plan` 里写的是
    #: `float(getattr(row, "score", 0.0) or 0.0)` ——它会**静默返回 0**，
    #: 于是报告里每只基金都显示"评分 0"，看不出优劣。
    #: 用 `getattr(..., 默认值)` 读一个不存在的字段，是"不报错但结果是错的"
    #: 的典型；宁可让字段显式存在。
    score: float = 0.0
    #: 是否通过质量门槛；未通过的不该被推荐（`reject_reasons` 说明原因）
    passed_quality: bool = False
    reject_reasons: list[str] = Field(default_factory=list)
    #: 风险与收益的分解（用于展示"这个分是怎么来的"）
    score_detail: dict[str, float] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 同步与报告
# ---------------------------------------------------------------------------


class SyncSummary(_Base):
    """同步简报（结构化的，便于 Web 展示）。"""

    target_date: date | None = None
    total: int = 0
    missing_days: int = 0
    rows_written: int = 0
    succeeded: int = 0
    up_to_date: int = 0
    no_data: int = 0
    failed: int = 0
    elapsed_seconds: float = 0.0
    failures: list[dict[str, Any]] = Field(default_factory=list)


class DailyReport(_Base):
    """每日报告。"""

    trade_date: date
    market_score: MarketScoreSchema | None = None
    advice: PortfolioAdvice | None = None
    signals: list[SignalSchema] = Field(default_factory=list)
    position_views: list[PositionView] = Field(default_factory=list)
    sync: SyncSummary | None = None
    fund_highlights: list[dict[str, Any]] = Field(default_factory=list)
    #: **可执行交易计划**（持仓调仓 + 每日股票 + 每周基金，含条件单价格）。
    #: 结构与 `app.analysis.trade_plan.TradePlanReport` 对应，但这里用宽松的
    #: `dict` 存——那个 dataclass 带方法，序列化进 JSON 会变脆。
    trade_plan: dict[str, Any] | None = None
    #: F09：数据新鲜度快照（`check_freshness().to_dict()`）。
    #: None 表示本次生成没有做新鲜度检查——日报会显式写明，不假装已检查。
    freshness: dict[str, Any] | None = None
    #: F10：逾期未标记的待执行计划条数（0 = 没有待办）
    pending_overdue: int = 0
    #: B1：公开战法基准盘对照（`app.analysis.benchmark.daily_block()`）。
    #: None 表示基准盘缺失或读取失败——日报会显式写明「缺失」，不假装已比较。
    baseline: dict[str, Any] | None = None
    notes: list[str] = Field(default_factory=list)
    content_md: str = ""


__all__ = [
    "AssetType",
    "SignalType",
    "AdjustType",
    "AdviceType",
    "Instrument",
    "DailyBarSchema",
    "FundNavSchema",
    "Position",
    "PositionView",
    "TradeSchema",
    "FactorDetail",
    "MarketScoreSchema",
    "SignalSchema",
    "TradeSuggestion",
    "PortfolioAdvice",
    "BacktestTrade",
    "BacktestResult",
    "FundScreeningRow",
    "SyncSummary",
    "DailyReport",
]
