"""模拟仓的**每日操作台账**与**标的详情**（Web 与 CLI 共用）。

为什么需要这个模块
------------------
`sim_trade` 只记了**成交**。用户真正要回答的问题是：

    "今天（或某一天）这个模拟仓干了什么？为什么没买/没卖？"

只看成交表会漏掉最关键的一半——**被拒绝的订单**。
实测 7 年里 668 笔成交之外还有大量跳过，原因包括：

    「不足 1 手（100 份）」      —— 指数一手 ≈42 万，小额账户根本买不起
    「T+1 不可卖」              —— 当日买入当日不能卖
    「涨跌停」/「停牌」          —— 撮合规则限制
    「现金不足」                —— 目标权重要买但钱不够

不把这些显式呈现出来，用户会以为"策略今天没动作"，
而实际上是**策略想买但买不起**——两者的含义完全不同。

设计约定
--------
* 全部**只读**，不触发任何交易或写库。
* 金额一律按"成交价×份额"与 `total_fee` 分开列，便于手工复核。
* 跳过原因做**归类汇总**（同一原因合并计数），而不是把几百行原样铺开。
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import text

from app.config import AppSettings, normalize_code
from app.db import read_df
from app.strategies.regime import REGIME_LABELS


@dataclass
class TradeRow:
    """一笔成交。"""

    trade_date: date
    code: str
    name: str
    side: str
    price: float
    shares: float
    amount: float
    total_fee: float
    commission: float
    stamp_tax: float
    transfer_fee: float
    pnl: float | None = None
    reason: str = ""
    regime: str = ""

    @property
    def net_cash(self) -> float:
        """现金净变动：买入为负（付出），卖出为正（收到）。"""
        if self.side == "buy":
            return -(self.amount + self.total_fee)
        return self.amount - self.total_fee

    @property
    def cost_ratio(self) -> float:
        """费用占成交额比例（万分之几），用于一眼看出成本高低。"""
        return (self.total_fee / self.amount) if self.amount else 0.0


@dataclass
class SkippedRow:
    """一笔被拒绝/跳过的订单。"""

    code: str
    side: str
    reason: str
    shares: float = 0.0
    amount: float = 0.0


@dataclass
class DayJournal:
    """某账户某一天的完整操作记录。"""

    trade_date: date
    account_id: str
    regime: str = ""
    #: 市场状态中文名（上升趋势 / 震荡 / 下降趋势 / 危机）。前端直接显示，
    #: 不再让用户在一堆中文里看到 `downtrend`。
    regime_label: str = ""
    equity: float | None = None
    drawdown: float | None = None
    cash: float | None = None
    market_value: float | None = None
    position_count: int = 0
    trades: list[TradeRow] = field(default_factory=list)
    skipped: list[SkippedRow] = field(default_factory=list)
    targets: dict[str, float] = field(default_factory=dict)
    notes: str = ""

    @property
    def traded(self) -> bool:
        return bool(self.trades)

    @property
    def total_fee(self) -> float:
        return sum(t.total_fee for t in self.trades)

    def skipped_summary(self) -> list[tuple[str, int]]:
        """跳过原因归类：`[(原因, 笔数)]`，按笔数降序。

        同一原因会反复出现（例如"不足 1 手"在 7 年里出现 1372 次），
        原样铺开会淹没真正的信息，所以这里做聚合。
        """
        counter = Counter(s.reason or "未说明" for s in self.skipped)
        return counter.most_common()


def _to_date(value: Any) -> date | None:
    if value is None:
        return None
    if hasattr(value, "date"):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _finite(value: Any) -> float | None:
    """SQL NULL 经 pandas 会变 NaN；`nan is not None` 且 `bool(nan)` 都为真，
    必须显式过滤（这个坑在本项目里踩过多次）。"""
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result else None  # NaN != NaN


def parse_skipped_rows(raw: Any) -> list[SkippedRow]:
    """解析 `sim_decision.skipped_json`（与 decision_audit 同一口径，L-12）。

    支持三种形状：
        * `[{"code": ..., "side": ..., "reason": ...}, ...]`
        * `["600011", ...]`
        * `{"skipped": [...]}` / `{"orders": [...]}`

    空值/坏 JSON -> 空列表。台账是展示层，**不能因为一条脏数据整页崩掉**；
    "解析失败"的审计语义由 `decision_audit.parse_skipped` 负责区分。
    """
    if not raw:
        return []
    if isinstance(raw, Mapping):
        payload: Any = raw
    else:
        try:
            payload = json.loads(str(raw))
        except (json.JSONDecodeError, TypeError):
            return []
    if isinstance(payload, Mapping):
        inner = payload.get("skipped")
        if inner is None:
            inner = payload.get("orders")
        if inner is None:
            return []
        payload = inner
    if not isinstance(payload, list):
        return []

    rows: list[SkippedRow] = []
    for entry in payload:
        if isinstance(entry, str):
            rows.append(
                SkippedRow(code=normalize_code(entry), side="", reason="未说明")
            )
            continue
        if not isinstance(entry, Mapping):
            continue
        rows.append(
            SkippedRow(
                code=normalize_code(str(entry.get("code") or entry.get("symbol") or "")),
                side=str(entry.get("side") or ""),
                reason=str(entry.get("reason") or "未说明"),
                shares=_finite(entry.get("shares")) or 0.0,
                amount=_finite(entry.get("amount")) or 0.0,
            )
        )
    return rows


def load_journal(
    settings: AppSettings,
    account_id: str,
    *,
    code: str | None = None,
    start: date | None = None,
    end: date | None = None,
    limit_days: int = 60,
) -> list[DayJournal]:
    """加载某账户的每日操作台账（**新的在前**）。

    Args:
        account_id: 账户 id。
        code: 只看某个标的（None 表示全部）。
        start/end: 日期区间。
        limit_days: 最多返回多少个**有记录**的交易日。注意这是"天数"不是"行数"，
            60 天足够看清近期节奏，又不会把页面撑爆。

    Returns:
        按日期倒序的 `DayJournal` 列表。
    """
    params: dict[str, Any] = {"aid": account_id}
    where = ["d.account_id = :aid"]
    if start:
        where.append("d.trade_date >= :start")
        params["start"] = start
    if end:
        where.append("d.trade_date <= :end")
        params["end"] = end
    clause = " AND ".join(where)

    # 取最后 limit_days 个有决策记录的日子（决策表每个交易日都有一行）
    days_frame = read_df(
        text(
            f"""
            SELECT trade_date FROM sim_decision d
            WHERE {clause}
            ORDER BY trade_date DESC LIMIT :n
            """  # noqa: S608 - where 子句由本函数拼装，值全部走参数
        ),
        {**params, "n": int(limit_days)},
    )
    if days_frame.empty:
        return []
    days = [_to_date(v) for v in days_frame["trade_date"].tolist()]
    days = [d for d in days if d is not None]
    if not days:
        return []
    first, last = min(days), max(days)

    # 决策行（含目标权重、跳过原因、自述）
    dec = read_df(
        text(
            """
            SELECT trade_date, regime, target_json, skipped_json, notes
            FROM sim_decision
            WHERE account_id = :aid AND trade_date BETWEEN :first AND :last
            ORDER BY trade_date
            """
        ),
        {"aid": account_id, "first": first, "last": last},
    )
    # 权益行
    eq = read_df(
        text(
            """
            SELECT trade_date, cash, market_value, equity, drawdown, position_count
            FROM sim_equity
            WHERE account_id = :aid AND trade_date BETWEEN :first AND :last
            ORDER BY trade_date
            """
        ),
        {"aid": account_id, "first": first, "last": last},
    )
    # 成交行
    trade_params: dict[str, Any] = {"aid": account_id, "first": first, "last": last}
    trade_code_clause = ""
    if code:
        trade_code_clause = " AND code = :code"
        trade_params["code"] = normalize_code(code)
    tr = read_df(
        text(
            f"""
            SELECT trade_date, code, name, side, price, shares, amount,
                   commission, stamp_tax, transfer_fee, total_fee, pnl, reason, regime
            FROM sim_trade
            WHERE account_id = :aid AND trade_date BETWEEN :first AND :last
              {trade_code_clause}
            ORDER BY trade_date, id
            """  # noqa: S608 - 仅拼接固定字面量
        ),
        trade_params,
    )

    by_day: dict[date, DayJournal] = {}

    def _journal(day: date) -> DayJournal:
        return by_day.setdefault(day, DayJournal(trade_date=day, account_id=account_id))

    for row in dec.to_dict("records"):
        day = _to_date(row["trade_date"])
        if day is None:
            continue
        item = _journal(day)
        item.regime = str(row.get("regime") or "")
        item.regime_label = REGIME_LABELS.get(item.regime, item.regime)
        item.notes = str(row.get("notes") or "")
        raw_targets = row.get("target_json")
        if raw_targets:
            try:
                parsed = json.loads(raw_targets) or {}
                item.targets = {str(k): float(v) for k, v in parsed.items()}
            except (TypeError, ValueError):
                item.targets = {}
        item.skipped.extend(parse_skipped_rows(row.get("skipped_json")))

    for row in eq.to_dict("records"):
        day = _to_date(row["trade_date"])
        if day is None:
            continue
        item = _journal(day)
        item.equity = _finite(row.get("equity"))
        item.drawdown = _finite(row.get("drawdown"))
        item.cash = _finite(row.get("cash"))
        item.market_value = _finite(row.get("market_value"))
        item.position_count = int(_finite(row.get("position_count")) or 0)

    for row in tr.to_dict("records"):
        day = _to_date(row["trade_date"])
        if day is None:
            continue
        _journal(day).trades.append(
            TradeRow(
                trade_date=day,
                code=normalize_code(str(row.get("code") or "")),
                name=str(row.get("name") or ""),
                side=str(row.get("side") or ""),
                price=_finite(row.get("price")) or 0.0,
                shares=_finite(row.get("shares")) or 0.0,
                amount=_finite(row.get("amount")) or 0.0,
                total_fee=_finite(row.get("total_fee")) or 0.0,
                commission=_finite(row.get("commission")) or 0.0,
                stamp_tax=_finite(row.get("stamp_tax")) or 0.0,
                transfer_fee=_finite(row.get("transfer_fee")) or 0.0,
                pnl=_finite(row.get("pnl")),
                reason=str(row.get("reason") or ""),
                regime=str(row.get("regime") or ""),
            )
        )

    # 只保留在请求窗口内的日期（成交可能落在窗口边界外一天）
    out = [by_day[d] for d in sorted(by_day, reverse=True) if first <= d <= last]
    return out


@dataclass
class PositionDetail:
    """某账户持有（或曾持有）某标的的完整情况。"""

    account_id: str
    code: str
    name: str = ""
    asset_type: str = "etf"
    shares: float = 0.0
    cost_price: float = 0.0
    last_price: float | None = None
    #: 价格来源（L-11）："market" = 本地行情库的真实最新价；
    #: "cost_fallback" = 取不到行情，`market_value` 退化为成本价——
    #: 此时 `unrealized` 恒为 0，**不代表真实盈亏**，页面必须明示。
    price_source: str = "market"
    highest_price: float | None = None
    open_date: date | None = None
    #: 该标的在账户里的全部成交（升序）
    trades: list[TradeRow] = field(default_factory=list)
    #: 每日权益构成中该标的的市值（若可算出）。
    #: 日期为 **ISO 字符串**——这个序列直接喂给模板的 `tojson`，
    #: `datetime.date` 不是 JSON 可序列化类型（踩过：页面 500）。
    price_series: list[tuple[str, float]] = field(default_factory=list)

    @property
    def cost_amount(self) -> float:
        return self.shares * self.cost_price

    @property
    def market_value(self) -> float:
        if self.last_price is None:
            return self.cost_amount
        return self.shares * self.last_price

    @property
    def unrealized(self) -> float:
        return self.market_value - self.cost_amount

    @property
    def unrealized_pct(self) -> float:
        return (self.unrealized / self.cost_amount) if self.cost_amount else 0.0

    @property
    def bought_amount(self) -> float:
        return sum(t.amount for t in self.trades if t.side == "buy")

    @property
    def sold_amount(self) -> float:
        return sum(t.amount for t in self.trades if t.side == "sell")

    @property
    def total_fee(self) -> float:
        return sum(t.total_fee for t in self.trades)

    @property
    def realized(self) -> float:
        """已实现盈亏（卖出时引擎记的 pnl 之和）。"""
        return sum(t.pnl or 0.0 for t in self.trades if t.side == "sell")

    @property
    def total_pnl(self) -> float:
        """该标的累计盈亏 = 已实现 + 浮动。"""
        return self.realized + self.unrealized


def load_position_detail(
    settings: AppSettings, account_id: str, code: str
) -> PositionDetail | None:
    """加载某账户某标的的详情（持仓状态 + 完整交易史 + 价格序列）。

    Returns:
        账户与标的都不存在时返回 None。
    """
    from app.analysis.prices import load_price_frame

    code = normalize_code(code)
    pos = read_df(
        text(
            """
            SELECT code, name, asset_type, shares, sellable, cost_price,
                   open_date, highest_price
            FROM sim_position WHERE account_id = :aid AND code = :code
            """
        ),
        {"aid": account_id, "code": code},
    )
    tr = read_df(
        text(
            """
            SELECT trade_date, code, name, side, price, shares, amount,
                   commission, stamp_tax, transfer_fee, total_fee, pnl, reason, regime
            FROM sim_trade
            WHERE account_id = :aid AND code = :code
            ORDER BY trade_date, id
            """
        ),
        {"aid": account_id, "code": code},
    )
    if pos.empty and tr.empty:
        return None

    detail = PositionDetail(account_id=account_id, code=code)
    if not pos.empty:
        row = pos.iloc[0]
        detail.name = str(row.get("name") or "")
        detail.asset_type = str(row.get("asset_type") or "etf")
        detail.shares = _finite(row.get("shares")) or 0.0
        detail.cost_price = _finite(row.get("cost_price")) or 0.0
        detail.open_date = _to_date(row.get("open_date"))
        detail.highest_price = _finite(row.get("highest_price"))

    for row in tr.to_dict("records"):
        day = _to_date(row["trade_date"])
        if day is None:
            continue
        if not detail.name and row.get("name"):
            detail.name = str(row["name"])
        detail.trades.append(
            TradeRow(
                trade_date=day,
                code=code,
                name=str(row.get("name") or detail.name),
                side=str(row.get("side") or ""),
                price=_finite(row.get("price")) or 0.0,
                shares=_finite(row.get("shares")) or 0.0,
                amount=_finite(row.get("amount")) or 0.0,
                total_fee=_finite(row.get("total_fee")) or 0.0,
                commission=_finite(row.get("commission")) or 0.0,
                stamp_tax=_finite(row.get("stamp_tax")) or 0.0,
                transfer_fee=_finite(row.get("transfer_fee")) or 0.0,
                pnl=_finite(row.get("pnl")),
                reason=str(row.get("reason") or ""),
                regime=str(row.get("regime") or ""),
            )
        )

    # 价格序列（用于画图与"当前价"）。口径由 `load_price_frame` 内部解析
    # （它会查 instruments + 探测库里实际存在的 adjust），这里不需要再解一次。
    #
    # **不设 end 截止日**（M-30）：早先硬编码 `end=date(2026, 12, 31)`，
    # 系统时间超过该日后价格序列会静默停在 2026 年底——页面显示陈旧的
    # "现价"且没有任何提示。库里只有真实同步过的数据，不需要未来截止日。
    try:
        frame = load_price_frame(settings, code)
    except Exception:  # noqa: BLE001 - 取不到价格不影响交易史展示
        frame = None
    if frame is not None and not frame.empty:
        detail.last_price = _finite(frame["close"].iloc[-1])
        detail.price_source = "market"
        tail = frame.tail(400)
        # **存成字符串**：这个序列要直接喂给模板的 `tojson`（ECharts 用），
        # 而 Python `date` 不是 JSON 可序列化类型——留成 date 会让页面 500，
        # 报错还发生在模板渲染阶段，堆栈里看不出是哪一行数据的问题。
        detail.price_series = [
            (
                (d.date() if hasattr(d, "date") else d).isoformat(),
                float(p),
            )
            for d, p in zip(
                tail["trade_date"].tolist(), tail["close"].tolist(), strict=False
            )
        ]
    if frame is None or frame.empty:
        # L-11：行情缺失时明确标注"按成本价展示"——
        # 早先静默退回成本价，浮动盈亏显示 0，用户会以为"不亏不赚"。
        detail.price_source = "cost_fallback"
    return detail


def journal_stats(journals: list[DayJournal]) -> dict[str, Any]:
    """台账区间的汇总统计（给页面顶部用）。"""
    trades = [t for j in journals for t in j.trades]
    skipped = [s for j in journals for s in j.skipped]
    reasons = Counter(s.reason or "未说明" for s in skipped)
    return {
        "天数": len(journals),
        "有操作天数": sum(1 for j in journals if j.traded),
        "成交笔数": len(trades),
        "买入笔数": sum(1 for t in trades if t.side == "buy"),
        "卖出笔数": sum(1 for t in trades if t.side == "sell"),
        "费用合计": sum(t.total_fee for t in trades),
        "跳过笔数": len(skipped),
        "跳过原因": reasons.most_common(8),
    }
