"""组合管理：持仓、盈亏、成交流水、目标权重与调仓建议。

重要原则
--------
**本模块只产出建议，永远不会下单。** 所有函数返回数据结构，
由 CLI / Web / 日报展示，用户自己决定是否执行。

成本口径
--------
* 买入：加权平均成本法 `新成本 = (原成本*原份额 + 本次金额 + 手续费) / 新份额`
* 卖出：份额减少、成本价不变（已实现盈亏记在 trades 里，不摊薄剩余成本）
* 份额归零：持仓行删除（视为清仓）
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger
from sqlalchemy import delete, func, select, text

from app.analysis.holding_period import lock_days_for
from app.analysis.prices import load_price_frame, resolve_asset_type
from app.config import AppSettings, normalize_code
from app.db import get_engine, read_df, transaction, upsert
from app.models import instruments, portfolio, position_adjustment, trade_plan, trades
from app.schemas import PortfolioAdvice, PositionView, TradeSuggestion
from app.utils.numbers import TRADING_DAYS_PER_YEAR


def _finite(value: Any) -> float | None:
    """把非有限数值（NaN/None/空串）统一成 None。

    为什么必须做：`read_df` 走 pandas，SQL 的 **NULL 会被读成 float('nan')**，
    而 `nan is not None` 为 True、`bool(nan)` 也为 True ——
    于是「用户没设置目标权重」会被误判成「设置了一个 NaN 权重」，
    一路算下去结果全是 NaN。所有从库里读出来的可选数值都要过这道闸。
    """
    if value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(result) or math.isinf(result):
        return None
    return result


#: 资产大类归类（用于仓位联动与再平衡）
ASSET_GROUPS: dict[str, str] = {
    "stock": "stock",
    "etf": "stock",  # 场内 ETF 归入权益类
    "index": "stock",
    "fund": "fund",
}

#: 场外基金再细分：固收（债券/货币）与权益
FUND_FIXED_INCOME = "fixed_income"
FUND_EQUITY = "equity"

#: 判断固收的关键词（命中即视为固收）
_FIXED_INCOME_KEYWORDS = (
    "债券",
    "纯债",
    "转债",
    "可转债",
    "双债",
    "信用债",
    "利率债",
    "货币",
    "现金",
    "理财",
    "同业存单",
    "持有期债",
    "短债",
    "中短债",
    "增强债",
    "固收",
    "稳健",
)

#: 判断权益的关键词（命中即视为权益）
_EQUITY_KEYWORDS = (
    "股票",
    "指数",
    "联接",
    "混合",
    "ETF",
    "LOF",
    "科创",
    "创业板",
    "红利",
    "成长",
    "价值",
    "消费",
    "医药",
    "科技",
    "新能源",
    "白酒",
    "QDII",
)


def fund_subclass(name: str, asset_type: str = "fund") -> str:
    """把一只基金进一步分成「固收」或「权益」。

    为什么必须分：如果只按 `asset_type=fund` 归成一类，
    债券基金与股票基金的仓位会被混在一起，再平衡建议会完全跑偏
    （例如「股债 50/25」的组合会被误判成「基金 100%」）。

    优先级：固收关键词 > 权益关键词 > 名字以「债」开头/结尾 > 默认权益。
    固收优先是因为「XX债券」里可能出现「增强」「成长」等词，
    但绝不会出现「股票/指数/联接」这类明确的权益标识。
    """
    if asset_type in ("stock", "etf", "index"):
        return FUND_EQUITY
    text = str(name or "")
    if any(word in text for word in _FIXED_INCOME_KEYWORDS):
        return FUND_FIXED_INCOME
    if any(word in text for word in _EQUITY_KEYWORDS):
        return FUND_EQUITY
    if "债" in text:
        return FUND_FIXED_INCOME
    return FUND_EQUITY


def asset_group(asset_type: str) -> str:
    """资产类型 -> 大类（stock 权益 / fund 基金）。"""
    return ASSET_GROUPS.get(asset_type, "stock")


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def load_positions(settings: AppSettings) -> list[dict[str, Any]]:
    """读取当前持仓（原始行）。"""
    stmt = select(
        portfolio.c.id,
        portfolio.c.code,
        portfolio.c.name,
        portfolio.c.asset_type,
        portfolio.c.shares,
        portfolio.c.cost_price,
        portfolio.c.buy_date,
        portfolio.c.target_weight,
        # 漏了这一列，`lock_days_for(row.get("min_holding_days"))` 恒为 None -> 0，
        # `afc lock` 写进去的封闭期天数全链路被忽略（锁定期内照样建议赎回）。
        portfolio.c.min_holding_days,
        portfolio.c.notes,
    ).order_by(portfolio.c.asset_type, portfolio.c.code)
    frame = read_df(stmt)
    if frame.empty:
        return []
    for column in ("shares", "cost_price", "target_weight"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame.to_dict("records")


def latest_prices(
    settings: AppSettings,
    codes: Iterable[str],
    *,
    asset_types: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """取每个标的的最新价：**价格源由标的自己的资产类型决定**。

    场外基金（`fund`）用单位净值，场内标的（`stock` / `etf` / `index`）用日线收盘。
    早先按「是否在自选基金池里」分类，且净值查询铺到**全部**请求代码、写在日线之后
    无条件覆盖——重码股票会被按基金净值估值（真库 `000960` 既是锡业股份 25.65，
    又是招商医药健康产业股票净值 2.479，市值低估 90%，`adjust_position` 折算份额
    多算 10 倍）。口径与证据见 `docs/deferred-landing-design-2026-11-18.md §10`。

    `asset_types` 缺省时退回自选基金池判定（调用方拿不到类型时的既有口径）。
    **基金价格只来自 `fund_nav`**：返回键集合 ⊆ 请求代码集合，取不到价的代码
    不会出现在结果里（缺价必须由调用方显式处理，绝不用同码股票价冒充净值）。

    Returns:
        {code: {"price": float, "price_date": date, "source": str}}
    """
    code_list = [normalize_code(c) for c in codes if c]
    if not code_list:
        return {}

    result: dict[str, dict[str, Any]] = {}

    kinds = {normalize_code(k): str(v) for k, v in (asset_types or {}).items()}
    watchlist_funds = {normalize_code(c) for c in settings.watchlist.funds}

    def is_fund(code: str) -> bool:
        kind = kinds.get(code)
        return kind == "fund" if kind is not None else code in watchlist_funds

    # 场外基金用单位净值（fund_nav），不用日线里的净值占位
    nav_codes = [c for c in code_list if is_fund(c)]
    bar_codes = [c for c in code_list if not is_fund(c)]

    # 1) 日线（股票 / ETF / 指数）：取每个代码最新一行。
    #
    # **按 asset_type 分组查询，不能只按 code**：000905 同时有 none（指数，
    # 收盘约 6252）与 qfq（厦门港务股票，约 7.73）两套行，只按 code 取最新
    # 会把指数收盘当成股票价（市值虚高数百倍）。
    if bar_codes:
        by_type: dict[str, list[str]] = {}
        for c in bar_codes:
            kind = kinds.get(c) or resolve_asset_type(settings, c)
            by_type.setdefault(kind, []).append(c)
        for kind, type_codes in by_type.items():
            bar_stmt = text(
                """
                SELECT DISTINCT ON (code) code, trade_date, close, source
                FROM daily_bars
                WHERE code = ANY(:codes) AND asset_type = :asset_type
                ORDER BY code, trade_date DESC
                """
            )
            frame = read_df(bar_stmt, {"codes": type_codes, "asset_type": kind})
            for record in frame.to_dict("records"):
                price = pd.to_numeric(record.get("close"), errors="coerce")
                if pd.notna(price):
                    result[str(record["code"])] = {
                        "price": float(price),
                        "price_date": pd.Timestamp(record["trade_date"]).date(),
                        "source": record.get("source") or "daily_bars",
                    }

    # 2) 场外基金：优先 fund_nav。**只查基金代码**——铺到全部请求代码会把
    #    重码股票（000960）的收盘价顶成同代码基金的净值。
    if nav_codes:
        nav_stmt = text(
            """
            SELECT DISTINCT ON (code) code, nav_date, unit_nav, source
            FROM fund_nav
            WHERE code = ANY(:codes)
            ORDER BY code, nav_date DESC
            """
        )
        nav_frame = read_df(nav_stmt, {"codes": nav_codes})
        for record in nav_frame.to_dict("records"):
            nav = pd.to_numeric(record.get("unit_nav"), errors="coerce")
            if pd.notna(nav):
                result[str(record["code"])] = {
                    "price": float(nav),
                    "price_date": pd.Timestamp(record["nav_date"]).date(),
                    "source": record.get("source") or "fund_nav",
                }

    # 3) **不再跨资产兜底。**
    #
    # 早先这里会拿 `daily_bars` 里同 code 的最新收盘价顶替基金净值
    # （000411 的股票 9.69 被当成基金净值、000960 的 25.65 被当成 2.479 的替代），
    # 错价会静默进到市值、盈亏和仓位权重里，比缺价危险得多。
    # `daily_bars` 现在也只写 stock/etf/index，本来就不该有基金行；
    # 因此「基金价格只来自 fund_nav」是唯一正确口径，缺价就让缺价一路传上去。
    return result


def instrument_names(settings: AppSettings) -> dict[str, str]:
    """代码 -> 中文名（以 instruments 表为准）。"""
    frame = read_df(select(instruments.c.code, instruments.c.name))
    if frame.empty:
        return {}
    return {
        str(record["code"]): str(record["name"])
        for record in frame.to_dict("records")
        if record.get("name")
    }


def _latest_market_date(settings: AppSettings) -> date | None:
    """库里最新的行情交易日（用于说明「缺哪一天的净值」）。取不到返回 None。"""
    try:
        frame = read_df(text("SELECT max(trade_date) AS d FROM daily_bars"))
    except Exception as exc:  # noqa: BLE001 - 只影响提示文案，不影响估值
        logger.debug(f"[持仓] 读取最新行情日失败：{exc}")
        return None
    if frame is None or frame.empty or "d" not in frame.columns:
        return None
    value = frame.iloc[0]["d"]
    return pd.Timestamp(value).date() if pd.notna(value) else None


def _latest_nav_dates(settings: AppSettings, codes: Iterable[str]) -> dict[str, date]:
    """一批基金的最新净值日（只用于缺价提示）。取不到返回空表。"""
    code_list = [normalize_code(c) for c in codes if c]
    if not code_list:
        return {}
    try:
        frame = read_df(
            text(
                """
                SELECT code, max(nav_date) AS d FROM fund_nav
                WHERE code = ANY(:codes) GROUP BY code
                """
            ),
            {"codes": code_list},
        )
    except Exception as exc:  # noqa: BLE001 - 只影响提示文案
        logger.debug(f"[持仓] 读取最新净值日失败：{exc}")
        return {}
    if frame is None or frame.empty or not {"code", "d"}.issubset(frame.columns):
        return {}
    out: dict[str, date] = {}
    for record in frame.to_dict("records"):
        value = record.get("d")
        if pd.notna(value):
            out[str(record["code"])] = pd.Timestamp(value).date()
    return out


def position_views(settings: AppSettings) -> tuple[list[PositionView], float]:
    """持仓视图：带最新价、市值、盈亏、权重、与目标权重的偏离。

    Returns:
        (持仓列表, 总市值)
    """
    raw = load_positions(settings)
    if not raw:
        return [], 0.0

    # 价格源按**每行自己的 asset_type** 取。同一代码可以同时以股票与基金两种身份入库
    # （portfolio 唯一键是 (code, asset_type)，真库 000960 / 000411 就是重码），
    # 所以按类型分两次取价——一张「代码 → 价」的表会把两种身份压成同一个价。
    typed = [(normalize_code(row["code"]), str(row.get("asset_type") or "stock")) for row in raw]
    fund_codes = [code for code, kind in typed if kind == "fund"]
    bar_codes = [code for code, kind in typed if kind != "fund"]
    prices_by_kind = {
        "fund": latest_prices(settings, fund_codes, asset_types=dict.fromkeys(fund_codes, "fund")),
        "bar": latest_prices(settings, bar_codes, asset_types={c: k for c, k in typed if k != "fund"}),
    }
    # 缺价必须有明确的「缺哪一天」提示，不能只显示一个看起来正常的价格。
    # 基金净值只来自 fund_nav，取不到就是缺价；这里把最新行情日与各基金
    # 最新净值日取出来，拼成「缺 11-19 净值（最新 11-18）」。
    missing_funds = [
        code for code, kind in typed if kind == "fund" and code not in prices_by_kind["fund"]
    ]
    missing_bars = [
        code for code, kind in typed if kind != "fund" and code not in prices_by_kind["bar"]
    ]
    market_date = (
        _latest_market_date(settings) if (missing_funds or missing_bars) else None
    )
    last_navs = _latest_nav_dates(settings, missing_funds)
    names = instrument_names(settings)  # instruments 表里的名称最权威
    views: list[PositionView] = []
    for row in raw:
        code = normalize_code(row["code"])
        kind = str(row.get("asset_type") or "stock")
        # 库里的 NULL 经 pandas 会变成 NaN，必须过 _finite 闸门（否则 NaN 会到处传播）
        shares = _finite(row.get("shares")) or 0.0
        cost = _finite(row.get("cost_price")) or 0.0
        target_weight = _finite(row.get("target_weight"))
        prices = prices_by_kind["fund" if kind == "fund" else "bar"]
        price_info = prices.get(code) or {}
        price = price_info.get("price")
        # 取不到现价时用成本价估算，保证总市值不为 0（并在视图里标明来源）
        valuation_price = float(price) if price else cost
        market_value = shares * valuation_price
        cost_amount = shares * cost
        profit = market_value - cost_amount
        # L-33：这是**只读**视图。早先在这里顺手把持仓表的脏名称写回
        # instruments 名称（每个持仓一次写事务），读页面会触发写库；
        # 现在只用 instruments 名称展示，写库交给显式的数据维护流程。
        name = names.get(code) or row.get("name") or code
        # 锁定期：显式设置优先，否则**从基金名称推断**
        # （持有期基金的名字里就写着"6个月持有"，不识别会给出做不到的减仓建议）
        lock_days = lock_days_for(name, int(_finite(row.get("min_holding_days")) or 0))
        if price:
            price_source = "现价"
        elif kind == "fund":
            # **基金价格只来自 fund_nav**。缺价时如实说缺哪一天，而不是
            # 拿同码股票收盘价冒充净值（错价会被静默算进市值与盈亏）。
            expected = (market_date or date.today()).strftime("%m-%d")
            latest = last_navs.get(code)
            if latest:
                price_source = f"缺 {expected} 净值（最新 {latest.strftime('%m-%d')}）"
            else:
                price_source = f"缺 {expected} 净值（无净值记录）"
        else:
            price_source = "缺行情（未取到收盘价）"
        views.append(
            PositionView(
                id=row.get("id"),
                code=code,
                name=name,
                asset_type=kind,
                shares=shares,
                cost_price=cost,
                buy_date=row.get("buy_date"),
                target_weight=target_weight,
                min_holding_days=lock_days,
                notes=row.get("notes"),
                price=valuation_price,
                price_date=price_info.get("price_date"),
                market_value=market_value,
                profit=profit,
                profit_pct=(profit / cost_amount * 100) if cost_amount else 0.0,
                price_source=price_source,
            )
        )

    total = sum(v.market_value for v in views)
    for view in views:
        view.weight = (view.market_value / total) if total else 0.0
        if view.target_weight is not None:
            view.drift = view.weight - float(view.target_weight)
    return views, total


def group_weights(views: list[PositionView], total: float) -> dict[str, float]:
    """各类资产的当前权重：股票 / 债券基金 / 权益基金。"""
    if not total:
        return {"stock": 0.0, FUND_FIXED_INCOME: 0.0, FUND_EQUITY: 0.0}
    weights = {"stock": 0.0, FUND_FIXED_INCOME: 0.0, FUND_EQUITY: 0.0}
    for view in views:
        if asset_group(view.asset_type) == "stock":
            weights["stock"] += view.market_value / total
        else:
            weights[fund_subclass(view.name, view.asset_type)] += view.market_value / total
    return weights


def equity_weight(views: list[PositionView], total: float) -> float:
    """权益类总权重 = 股票 + 权益基金（市场温度映射用的就是它）。"""
    if not total:
        return 0.0
    return sum(v.market_value for v in views if is_equity(v)) / total


def is_equity(view: PositionView) -> bool:
    """该持仓是否属于权益类。"""
    if asset_group(view.asset_type) == "stock":
        return True
    return fund_subclass(view.name, view.asset_type) == FUND_EQUITY


def fixed_income_weight(views: list[PositionView], total: float) -> float:
    """固收类总权重（债券基金 + 货币）。"""
    if not total:
        return 0.0
    return sum(v.market_value for v in views if not is_equity(v)) / total


# ---------------------------------------------------------------------------
# F-TB2：组合层风险控制（波动率目标 + 回撤硬止损）
# ---------------------------------------------------------------------------


def _asset_daily_vol(settings: AppSettings, code: str, *, days: int = 120) -> float | None:
    """单标的近 ``days`` 日日收益率标准差（年化前的日波动）。

    取不到或样本不足返回 None——调用方据此把整组合估计标记为「未估计」。

    场外基金用**累计净值口径**（nav="acc"）：单位净值在除息日下跌，
    默认口径会把每次分红当成一次暴跌，波动率被系统性高估。
    """
    try:
        frame = load_price_frame(
            settings, code, start=date.today() - timedelta(days=int(days * 1.8)), nav="acc"
        )
    except Exception as exc:  # noqa: BLE001 - 单只失败不影响组合估计
        logger.debug(f"组合波动估计读价失败 {code}: {exc}")
        return None
    if frame is None or frame.empty or "close" not in frame.columns:
        return None
    close = pd.to_numeric(frame["close"], errors="coerce").dropna()
    if len(close) < 20:
        return None
    rets = close.pct_change().dropna().tail(int(days))
    if len(rets) < 10:
        return None
    return float(rets.std())


#: 波动/协方差使用的最近窗口（一个交易年）。
VOL_WINDOW_DAYS = 252
#: 复制组合回撤使用的最近窗口（一个交易年，与旧口径 400 自然日近似）。
DD_WINDOW_DAYS = 252
#: 压力情景需要更长历史；取 10 年以上，数据有多少用多少。
STRESS_LOOKBACK_DAYS = 2600


@dataclass
class PortfolioReturnMatrix:
    """当前持仓按**当前权重**回溯的日收益率矩阵。

    这不是账户的真实历史收益（真实历史需要逐笔成交重建），而是
    「如果一直按今天的权重持有，过去一年会怎样」的复制组合。用途：
    协方差/波动、复制组合回撤、VaR/CVaR 与压力测试都从同一份矩阵出，
    避免三处各算一套口径。

    Attributes:
        returns: index=日期，columns=代码；缺失日保留 NaN（不填 0 假装无波动）。
        weights: **已按覆盖部分归一**的权重，和恒为 1。
        coverage: 参与计算的持仓市值占总市值比例（&lt;0.8 时上层应拒绝估计）。
        observations: 至少有一只标的有收益的交易日数。
        missing: 取不到价格序列的代码（必须点名，不能静默丢）。
    """

    returns: pd.DataFrame
    weights: dict[str, float]
    coverage: float
    observations: int
    missing: list[str] = field(default_factory=list)

    def portfolio_returns(self, days: int | None = None) -> pd.Series:
        """按权重合成的组合日收益（缺失标的当日按 0 贡献处理）。"""
        if self.returns.empty or not self.weights:
            return pd.Series(dtype=float)
        frame = self.returns if days is None else self.returns.tail(int(days))
        weight_series = pd.Series(self.weights).reindex(frame.columns).fillna(0.0)
        return frame.mul(weight_series, axis=1).sum(axis=1, min_count=1)


def _load_close_series(
    settings: AppSettings,
    code: str,
    *,
    days: int,
    asset_type: str | None = None,
) -> pd.Series | None:
    """读单只标的的收盘/累计净值序列（按日期索引）。

    场外基金用 **累计净值口径**（nav="acc"）：单位净值在除息日下跌，
    默认口径会把每次分红当成一次暴跌，波动率被系统性高估。
    """
    try:
        frame = load_price_frame(
            settings,
            code,
            start=date.today() - timedelta(days=int(days * 1.8)),
            nav="acc",
            asset_type=asset_type,
        )
    except Exception as exc:  # noqa: BLE001 - 单只失败不影响组合估计
        logger.debug(f"组合收益矩阵读价失败 {code}: {exc}")
        return None
    if frame is None or frame.empty or "close" not in frame.columns:
        return None
    values = pd.to_numeric(frame["close"], errors="coerce")
    index = pd.to_datetime(frame.get("trade_date"), errors="coerce")
    series = pd.Series(values.to_numpy(), index=index).dropna()
    series = series[~series.index.duplicated(keep="last")].sort_index()
    if len(series) < 20:
        return None
    return series


def _portfolio_return_matrix(
    settings: AppSettings,
    views: list[PositionView],
    total: float,
    *,
    days: int = STRESS_LOOKBACK_DAYS,
) -> PortfolioReturnMatrix | None:
    """把当前持仓对齐成一份收益率矩阵（一次读价，三处复用）。"""
    if not views or not total:
        return None
    series_map: dict[str, pd.Series] = {}
    missing: list[str] = []
    for view in views:
        series = _load_close_series(
            settings, view.code, days=days, asset_type=getattr(view, "asset_type", None)
        )
        if series is None:
            missing.append(view.code)
        else:
            series_map[view.code] = series
    if not series_map:
        return None

    prices = pd.DataFrame(series_map).sort_index()
    # 场外基金 T-1 净值与 ETF/股票的交易日历不同：按行对齐后只对**短缺口**
    # 前向填充，避免把「净值尚未更新」当成 0 收益，也避免长缺口被无限外推。
    prices = prices.ffill(limit=5)
    returns = prices.pct_change(fill_method=None).tail(days)
    keep = [code for code in returns.columns if returns[code].notna().sum() >= 20]
    if not keep:
        return None
    returns = returns[keep]

    raw_weights: dict[str, float] = {}
    for view in views:
        if view.code in keep:
            raw_weights[view.code] = float(view.market_value) / float(total)
    coverage = sum(raw_weights.values())
    if coverage <= 0:
        return None
    weights = {code: weight / coverage for code, weight in raw_weights.items()}
    observations = int(returns.dropna(how="all").shape[0])
    return PortfolioReturnMatrix(
        returns=returns,
        weights=weights,
        coverage=coverage,
        observations=observations,
        missing=missing,
    )


def _ledoit_wolf_shrinkage(sample_cov: np.ndarray, x: np.ndarray) -> np.ndarray:
    """Ledoit-Wolf 收缩（目标：均值方差 × 单位阵）。

    样本协方差在 T 不够大、资产间高度相关时极不稳定（特征值噪声），
    直接求 ``w'Σw`` 会让组合波动估计大幅抖动。收缩把矩阵往「对角 + 等方差」
    拉，强度由数据自己决定（κ/T），无需人工调参。

    参考：Ledoit & Wolf (2004), *Honey, I Shrunk the Sample Covariance Matrix*.
    这里用其简化形式（目标矩阵为单位阵的缩放），足够稳健且不引入新依赖。
    """
    n = sample_cov.shape[0]
    t = x.shape[0]
    if n == 0 or t <= 1:
        return sample_cov
    mu = float(np.trace(sample_cov)) / n
    target = mu * np.eye(n)
    centered = x - x.mean(axis=0, keepdims=True)
    # π：样本协方差各元素渐近方差的估计
    pi_matrix = (centered**2).T @ (centered**2) / t - sample_cov**2
    pi = float(pi_matrix.sum())
    gamma = float(((sample_cov - target) ** 2).sum())
    if gamma <= 0:
        return sample_cov
    delta = max(0.0, min(1.0, (pi / gamma) / t))
    return delta * target + (1.0 - delta) * sample_cov


@dataclass
class PortfolioVolEstimate:
    """组合年化波动估计 + 方法披露（不把近似伪装成精确值）。"""

    annualized: float | None
    estimated: bool
    method: str
    coverage: float = 0.0
    observations: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass
class PortfolioDrawdownEstimate:
    """复制组合回撤估计 + 方法披露。"""

    drawdown: float | None
    estimated: bool
    method: str
    coverage: float = 0.0
    observations: int = 0
    notes: list[str] = field(default_factory=list)


def estimate_portfolio_vol_detail(
    settings: AppSettings,
    views: list[PositionView],
    total: float,
    *,
    matrix: PortfolioReturnMatrix | None = None,
) -> PortfolioVolEstimate:
    """组合年化波动：优先收缩协方差，数据不足时退回保守近似并**标注方法**。

    优先级：
    1. ``covariance_shrinkage``：对齐样本 ≥60 天、≥2 只标的、覆盖率 ≥80%；
    2. ``single_series``：只有 1 只有效标的；
    3. ``sum_weighted_vol``：协方差不可用时的保守近似（Σwσ × 分散因子），
       仍是上界性质，不是精确值。
    """
    if not views or not total:
        return PortfolioVolEstimate(None, False, "unavailable")

    if matrix is None:
        matrix = _portfolio_return_matrix(settings, views, total)

    if matrix is not None and matrix.coverage >= 0.8:
        complete = matrix.returns.tail(VOL_WINDOW_DAYS).dropna()
        codes = list(complete.columns)
        weights = np.array([matrix.weights.get(code, 0.0) for code in codes], dtype=float)
        if len(codes) >= 2 and len(complete) >= 60 and weights.sum() > 0:
            sample_cov = complete.cov().to_numpy(dtype=float)
            shrunk = _ledoit_wolf_shrinkage(sample_cov, complete.to_numpy(dtype=float))
            variance = float(weights @ shrunk @ weights)
            annualized = math.sqrt(max(variance, 0.0) * TRADING_DAYS_PER_YEAR)
            return PortfolioVolEstimate(
                annualized=float(annualized),
                estimated=True,
                method="covariance_shrinkage",
                coverage=matrix.coverage,
                observations=len(complete),
                notes=[
                    "年化波动用 Ledoit-Wolf 收缩协方差计算；"
                    f"对齐样本 {len(complete)} 天、覆盖持仓 {matrix.coverage:.0%}。"
                ],
            )
        if len(codes) == 1 and len(complete) >= 20:
            annualized = float(complete.iloc[:, 0].std() * math.sqrt(TRADING_DAYS_PER_YEAR))
            return PortfolioVolEstimate(
                annualized=annualized,
                estimated=True,
                method="single_series",
                coverage=matrix.coverage,
                observations=len(complete),
                notes=["仅 1 只有效持仓，按该标的自身波动年化。"],
            )

    # 退化路径：沿用原先的 Σwσ × 分散因子近似。
    weights_by_code = {view.code: (view.market_value / total) for view in views}
    vols = {view.code: _asset_daily_vol(settings, view.code) for view in views}
    if any(vol is None for vol in vols.values()):
        return PortfolioVolEstimate(
            None,
            False,
            "unavailable",
            coverage=0.0 if matrix is None else matrix.coverage,
            observations=0 if matrix is None else matrix.observations,
            notes=["部分持仓取不到价格序列，组合波动不做估计（宁可显示 —）。"],
        )
    weighted_daily = sum(weights_by_code[code] * vols[code] for code in weights_by_code)
    n = max(len(views), 1)
    diversification = 1.0 - 0.4 * (1.0 - 1.0 / n)
    annualized = weighted_daily * diversification * math.sqrt(TRADING_DAYS_PER_YEAR)
    return PortfolioVolEstimate(
        annualized=float(annualized),
        estimated=True,
        method="sum_weighted_vol",
        coverage=0.0 if matrix is None else matrix.coverage,
        observations=0 if matrix is None else matrix.observations,
        notes=[
            "协方差矩阵不可用（对齐样本不足或覆盖不足），退回 Σwσ × 分散因子的"
            "保守近似；该值偏上界，不应当作精确风险数字。"
        ],
    )


def estimate_portfolio_vol(
    settings: AppSettings, views: list[PositionView], total: float
) -> tuple[float | None, bool]:
    """兼容包装：返回 ``(年化波动, 是否估计成功)``。

    需要知道用的是哪种方法时，调用 :func:`estimate_portfolio_vol_detail`。
    """
    detail = estimate_portfolio_vol_detail(settings, views, total)
    return detail.annualized, detail.estimated


def portfolio_drawdown_detail(
    settings: AppSettings,
    views: list[PositionView],
    total: float,
    *,
    matrix: PortfolioReturnMatrix | None = None,
) -> PortfolioDrawdownEstimate:
    """复制组合回撤：按当前权重回溯一条净值曲线，取「当前 / 历史高点 − 1」。

    与旧口径的区别：旧口径把每只持仓「各自离一年高点」的回撤按权重平均，
    会**低估**组合回撤（不同标的见顶时间不同，平均后互相抵消）；复制组合
    先合成一条净值曲线再取回撤，才反映真实的组合路径。

    仍不是账户真实历史回撤（那需要逐笔成交重建），所以方法名与 UI 必须
    写明「按当前权重回溯」。
    """
    if not views or not total:
        return PortfolioDrawdownEstimate(0.0, False, "unavailable")

    if matrix is None:
        matrix = _portfolio_return_matrix(settings, views, total)
    if matrix is None or matrix.coverage < 0.8:
        return PortfolioDrawdownEstimate(
            0.0,
            False,
            "unavailable",
            coverage=0.0 if matrix is None else matrix.coverage,
            observations=0 if matrix is None else matrix.observations,
            notes=[
                "价格覆盖不足 80%，复制组合回撤不估计"
                "（宁可显示 —，也不给失真数字）。"
            ],
        )

    portfolio_returns = matrix.portfolio_returns(days=DD_WINDOW_DAYS).dropna()
    if len(portfolio_returns) < 20:
        return PortfolioDrawdownEstimate(
            0.0,
            False,
            "unavailable",
            coverage=matrix.coverage,
            observations=len(portfolio_returns),
            notes=["复制组合有效收益不足 20 天，回撤不估计。"],
        )
    net_value = (1.0 + portfolio_returns).cumprod()
    peak = float(net_value.max())
    if peak <= 0:
        return PortfolioDrawdownEstimate(0.0, False, "unavailable")
    drawdown = float(net_value.iloc[-1] / peak - 1.0)
    return PortfolioDrawdownEstimate(
        drawdown=drawdown,
        estimated=True,
        method="replica_current_weights",
        coverage=matrix.coverage,
        observations=len(portfolio_returns),
        notes=[
            "回撤按「当前权重回溯的复制组合」计算，不是账户真实历史回撤；"
            f"覆盖持仓 {matrix.coverage:.0%}。"
        ],
    )


def portfolio_drawdown_proxy(
    settings: AppSettings, views: list[PositionView], total: float
) -> tuple[float | None, bool]:
    """兼容包装：返回 ``(回撤, 是否估计成功)``。

    名字保留是为了不破坏既有调用方；口径已从「各自离高点加权平均」
    升级为「复制组合净值回撤」，详见 :func:`portfolio_drawdown_detail`。
    """
    detail = portfolio_drawdown_detail(settings, views, total)
    return detail.drawdown, detail.estimated


def _compress_targets_for_risk(
    settings: AppSettings,
    views: list[PositionView],
    targets: dict[str, float],
    *,
    est_vol: float | None,
    vol_estimated: bool,
    port_dd: float | None,
    dd_estimated: bool,
) -> tuple[dict[str, float], bool, bool, list[str]]:
    """F-TB2 核心：按波动率目标 + 回撤硬止损压缩目标权重。

    返回 ``(新 targets, 触发波动压缩, 触发回撤保护, 说明 notes)``。
    只**向下**压缩（释放现金），不放大、不上杠杆，且绝不突破温度档位预算。
    """
    notes: list[str] = []
    targets = dict(targets)
    scale = 1.0
    vol_triggered = False
    dd_triggered = False

    if vol_estimated and est_vol and est_vol > settings.strategy.target_vol:
        scale = min(scale, settings.strategy.target_vol / est_vol)
        vol_triggered = True
        notes.append(
            f"⚠️ 组合预估波动 {est_vol * 100:.1f}% 高于目标 "
            f"{settings.strategy.target_vol * 100:.0f}%，已按比例压缩权益仓位、释放为现金；"
            "固收袖口保持不变（它是分散器，不该跟着砍）。"
        )

    if dd_estimated and port_dd is not None and port_dd <= settings.strategy.portfolio_max_drawdown:
        dd_triggered = True
        notes.append(
            f"🛡️ **回撤保护触发**：复制组合回撤 {port_dd * 100:.1f}% 跌破硬止损线 "
            f"{settings.strategy.portfolio_max_drawdown * 100:.0f}%，权益仓位已压到防守档"
            f"（股票上限 {settings.scoring.defend_stock_cap * 100:.0f}%）。"
        )

    if scale < 1.0:
        # 只压权益袖口：固收/货币是分散器，跟着砍会把组合变成"低收益现金"，
        # 与设计「权益袖口 ×scale、释放空间转现金」不符。
        for code in list(targets.keys()):
            if _is_equity_code(settings, views, code):
                targets[code] = targets[code] * scale

    # 回撤硬止损：无论波动压缩如何，强制把权益袖口压到防守上限。
    if dd_triggered:
        equity_codes = [
            v.code for v in views if _is_equity_code(settings, views, v.code)
        ]
        equity_target = sum(targets.get(c, 0.0) for c in equity_codes)
        cap = settings.scoring.defend_stock_cap
        if equity_target > cap and equity_target > 0:
            factor = cap / equity_target
            for c in equity_codes:
                targets[c] = targets.get(c, 0.0) * factor

    return targets, vol_triggered, dd_triggered, notes


def load_trades(settings: AppSettings, limit: int = 100) -> list[dict[str, Any]]:
    """最近成交流水。"""
    frame = read_df(
        text(
            """
            SELECT id, code, trade_date, side, price, shares, fee, amount, notes
            FROM trades ORDER BY trade_date DESC, id DESC LIMIT :limit
            """
        ),
        {"limit": limit},
    )
    return frame.to_dict("records") if not frame.empty else []


# ---------------------------------------------------------------------------
# 成交流水与持仓更新
# ---------------------------------------------------------------------------


def trade_cash_amount(*, side: str, shares: float, price: float, fee: float = 0.0) -> float:
    """一笔成交的**净现金变动额**（L-7）。

    买入：成交额 + 费用（现金流出更多）；
    卖出：成交额 − 费用（现金流入更少）。
    这不是"含费成交额"——卖出时含费成交额应比净回款更大。
    """
    if side not in ("buy", "sell"):
        raise ValueError(f"side 必须是 buy 或 sell，收到 {side!r}")
    gross = float(shares) * float(price)
    return gross + float(fee) if side == "buy" else gross - float(fee)


class PlanMismatchError(ValueError):
    """成交与建议标的不一致（API 映射 409 plan_mismatch）。"""


def record_trade(
    settings: AppSettings,
    *,
    code: str,
    side: str,
    shares: float,
    price: float,
    trade_date: date | None = None,
    fee: float = 0.0,
    asset_type: str | None = None,
    notes: str | None = None,
    plan_id: int | None = None,
    suggested_price: float | None = None,
) -> dict[str, Any]:
    """记录一笔成交并同步更新持仓（用户手工录入，程序不自动下单）。

    Returns:
        {"amount": **净现金变动额**（买=成交额+费，卖=成交额−费）,
         "shares_after": 持仓份额, "cost_price_after": 成本价}

    Note:
        `trades.amount` 存的不是"含费成交额"（L-7）。买卖两种语义是刻意
        保留的：买入时费用计入成本，卖出时费用从回款里扣。列注释与返回
        说明都按"净现金变动"写，避免与 `sim_trade.amount`（不含费）混用。

        F03：传 `plan_id` 时会把成交与建议配对，记录建议价与滑点。
        滑点符号：`(price - suggested_price) / suggested_price`，
        买入为正 = 买贵了（不利），卖出为正 = 卖得有利——报表必须分侧解释。
        计划与标的不一致时抛 `PlanMismatchError`（API 映射 409）。
    """
    if side not in ("buy", "sell"):
        raise ValueError(f"side 必须是 buy 或 sell，收到 {side!r}")
    if shares <= 0 or price < 0:
        raise ValueError("份额必须为正、价格不能为负")

    code = normalize_code(code)
    when = trade_date or date.today()
    # 用带库查询的解析器而不是只看 config.yaml——
    # 后者对不在自选池列表里的代码默认返回 "stock"，
    # 会让**费用算错**（股票有印花税与 5 元最低佣金，ETF/基金没有）。
    kind = asset_type or resolve_asset_type(settings, code)
    amount = trade_cash_amount(side=side, shares=shares, price=price, fee=fee)

    engine = get_engine(settings)
    with transaction(engine) as conn:
        # F03：关联计划校验必须在**同一事务**内，否则"校验通过但计划刚被改"。
        suggested = suggested_price
        if plan_id is not None:
            row = conn.execute(
                select(trade_plan).where(trade_plan.c.id == plan_id)
            ).mappings().first()
            if row is None:
                raise LookupError(f"交易计划 #{plan_id} 不存在")
            plan_code = normalize_code(str(row["code"]))
            if plan_code != code:
                raise PlanMismatchError(
                    f"成交标的 {code} 与计划 #{plan_id} 的标的 {plan_code} 不一致"
                )
            if str(row.get("status") or "pending") == "expired":
                raise ValueError(f"计划 #{plan_id} 已过期，不能把成交归因到过期计划")
            if suggested is None:
                for key in ("entry_limit", "entry_trigger"):
                    value = row.get(key)
                    if value is not None:
                        try:
                            suggested = float(value)
                        except (TypeError, ValueError):
                            suggested = None
                        if suggested:
                            break

        slip_pct: float | None = None
        if suggested is not None and float(suggested) > 0:
            slip_pct = (float(price) - float(suggested)) / float(suggested)

        # 1) 写流水
        #    **必须带出主键**：前端「录成交」成功后要提供"撤销"，
        #    撤销就是按这个 id 删流水并回滚持仓，没有 id 就没有撤销。
        result = conn.execute(
            trades.insert().values(
                code=code,
                trade_date=when,
                side=side,
                price=price,
                shares=shares,
                fee=fee,
                amount=amount,
                notes=notes,
                plan_id=plan_id,
                suggested_price=suggested,
                slippage_pct=slip_pct,
                exec_source="plan" if plan_id is not None else "manual",
            )
        )
        trade_id = result.inserted_primary_key[0] if result.inserted_primary_key else None

        # 2) 取当前持仓（加锁，避免并发重复计算）
        current = conn.execute(
            select(portfolio.c.shares, portfolio.c.cost_price, portfolio.c.name)
            .where((portfolio.c.code == code) & (portfolio.c.asset_type == kind))
            .with_for_update()
        ).mappings().first()

        old_shares = float(current["shares"]) if current else 0.0
        old_cost = float(current["cost_price"]) if current else 0.0
        name = (current["name"] if current else None) or _instrument_name(conn, code) or code

        if side == "buy":
            new_shares = old_shares + shares
            total_cost = old_shares * old_cost + amount
            new_cost = total_cost / new_shares if new_shares else 0.0
        else:
            if shares > old_shares:
                logger.warning(f"卖出份额（{shares:g}）超过持仓（{old_shares:g}），按全部卖出处理")
            new_shares = max(0.0, old_shares - shares)
            new_cost = old_cost  # 卖出不改变剩余成本价

        # 3) 更新 / 删除持仓行
        if new_shares <= 0:
            conn.execute(
                delete(portfolio).where((portfolio.c.code == code) & (portfolio.c.asset_type == kind))
            )
        else:
            row = {
                "code": code,
                "name": name,
                "asset_type": kind,
                "shares": new_shares,
                "cost_price": new_cost,
                "buy_date": when if old_shares <= 0 else None,
                "notes": notes,
            }
            row = {k: v for k, v in row.items() if v is not None}
            upsert(portfolio, [row], ["code", "asset_type"], conn=conn)

    logger.info(f"已记录成交：{when} {side} {code} {shares:g} @ {price:g}，持仓 {new_shares:g} 份，成本 {new_cost:.4f}")
    return {
        "trade_id": trade_id,
        "amount": amount,
        "shares_after": new_shares,
        "cost_price_after": new_cost,
    }


#: 份额比较容差。NUMERIC(20,6) 反推成本会带浮点尾巴，直接用 `> 0` 比较会误判。
SHARE_EPS = 1e-9


def adjust_position(
    settings: AppSettings,
    *,
    code: str,
    market_value: float | None = None,
    shares: float | None = None,
    cost_amount: float | None = None,
    price: float | None = None,
    asset_type: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """人工校准持仓金额（**不写成交流水**，程序同样不下单）。

    为什么需要
    ----------
    `record_trade` 只能按「成交」改账，但真实账本常常对不上：券商 App 里的
    持仓金额和本地按份额算出的市值差了一截、只想改一只的快照、或者干脆
    手工补一条。以前只能跑 `scripts/import_holdings.py` 全量覆盖，太重且
    只支持基金净值。这个函数给单标的、在线的入口。

    口径
    ----
    * `market_value` / `shares` **二选一**：给金额就按 `price` 折算份额。
      `price` 不传时用最新收盘价/单位净值，再取不到则退回原成本价，
      并在 `price_source` / `warnings` 里如实说明，绝不假装是现价。
    * `cost_amount` 不传 → **保持原成本价不变**（只校准数量，不动盈亏口径）。
      新建持仓且没给成本 → 按折算价当成本（盈亏显示 0）并给出警告。
    * 目标份额为 0 → 删除持仓行，与清仓一致。
    * **不写 `trades`**：这是校准不是成交，撤销不能走「删流水回滚」；
      前端用返回的 `before` 状态做一次反向校准即可。`notes` 里会留下痕迹。

    Returns:
        ``{code, asset_type, price, price_source, before, after,
        warnings, note, position_removed}``。``before/after`` 的 market_value
        都用**同一个折算价**计算，方便前端做撤销时前后可比。
    """
    code = normalize_code(str(code or "").strip())
    if not code:
        raise ValueError("code 不能为空")

    mv = _finite(market_value)
    sh = _finite(shares)
    if (mv is None) == (sh is None):
        raise ValueError("market_value 与 shares 必须且只能提供一个")
    if mv is not None and mv < 0:
        raise ValueError("market_value 不能为负")
    if sh is not None and sh < 0:
        raise ValueError("shares 不能为负")

    cost = _finite(cost_amount)
    if cost is not None and cost < 0:
        raise ValueError("cost_amount 不能为负")
    px = _finite(price)
    if px is not None and px <= 0:
        raise ValueError("price 必须为正数")

    kind = str(asset_type or resolve_asset_type(settings, code))
    if kind not in ("stock", "etf", "fund", "index"):
        raise ValueError(f"asset_type 不支持：{kind}")

    warnings: list[str] = []
    engine = get_engine(settings)
    with transaction(engine) as conn:
        current = (
            conn.execute(
                select(
                    portfolio.c.shares,
                    portfolio.c.cost_price,
                    portfolio.c.name,
                    portfolio.c.notes,
                )
                .where((portfolio.c.code == code) & (portfolio.c.asset_type == kind))
                .with_for_update()
            )
            .mappings()
            .first()
        )
        old_shares = _finite(current["shares"]) or 0.0 if current else 0.0
        old_cost = _finite(current["cost_price"]) or 0.0 if current else 0.0
        old_notes = str(current["notes"] or "") if current else ""
        name = (current["name"] if current else None) or _instrument_name(conn, code) or code

        # 折算价：显式指定 > 最新行情 > 原成本价。
        # 按份额调整时取不到价也不算错（不需要折算），只是市值展示会退化。
        price_source = "指定价"
        if px is None:
            info = latest_prices(settings, [code], asset_types={code: kind}).get(code) or {}
            quoted = _finite(info.get("price"))
            if quoted and quoted > 0:
                px = quoted
                when = info.get("price_date")
                price_source = f"现价（{when} 收盘/净值）" if when else "现价（最新收盘/净值）"
            elif old_cost > 0:
                px = old_cost
                price_source = "原成本价（未取到行情）"
                warnings.append("未取到最新行情，按原成本价折算份额；请核对目标金额是否准确。")
            elif sh is None:
                raise ValueError("取不到行情且没有成本价：请填写 price，或改用 shares 调整")

        target_shares = sh if sh is not None else (mv / px if px and px > 0 else 0.0)

        if cost is not None:
            new_cost = cost / target_shares if target_shares > 0 else 0.0
        elif old_cost > 0:
            new_cost = old_cost
        elif px and px > 0:
            new_cost = px
            warnings.append("新建持仓且未提供成本金额，已按折算价作为成本价（盈亏显示 0），请随后补充成本。")
        else:
            new_cost = 0.0
            warnings.append("既没有成本金额也取不到价格，成本价记为 0，盈亏不可信。")

        # before/after 用同一个价格，避免"调完市值变了却说不清是改了份额还是行情变了"
        value_price = px if px and px > 0 else new_cost
        before_value = old_shares * value_price
        after_value = target_shares * value_price

        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        summary = (
            f"[人工校准 {stamp}] 份额 {old_shares:.4f} → {target_shares:.4f}，"
            f"成本价 {old_cost:.4f} → {new_cost:.4f}，折算价 {value_price:.4f}（{price_source}）"
        )
        if note:
            summary += f"；{str(note).strip()[:200]}"
        merged_notes = f"{old_notes} | {summary}"[-1000:] if old_notes else summary[-1000:]

        position_removed = target_shares <= SHARE_EPS
        if position_removed:
            conn.execute(
                delete(portfolio).where((portfolio.c.code == code) & (portfolio.c.asset_type == kind))
            )

        # F11：校准台账。校准**不写 trades**（否则撤销会错误回滚一次人工校准），
        # 但归因统计必须能看到它，后续按「校准」桶单列。
        try:
            conn.execute(
                position_adjustment.insert().values(
                    code=code,
                    before_shares=old_shares,
                    after_shares=0.0 if position_removed else target_shares,
                    ref_price=value_price,
                    reason="按金额校准" if mv is not None else "按份额校准",
                    note=summary[:1000],
                )
            )
        except Exception as exc:  # noqa: BLE001 - 台账失败不应让校准本身回滚
            logger.warning(f"写校准台账失败（校准仍生效）：{exc}")

        if not position_removed:
            # 只传这几列：buy_date / min_holding_days / target_weight 不传即保留
            upsert(
                portfolio,
                [
                    {
                        "code": code,
                        "name": name,
                        "asset_type": kind,
                        "shares": target_shares,
                        "cost_price": new_cost,
                        "notes": merged_notes,
                    }
                ],
                ["code", "asset_type"],
                conn=conn,
            )
            position_removed = False

    logger.info(
        f"已校准持仓：{code}({kind}) 份额 {old_shares:g} → {target_shares:g}，"
        f"成本价 {old_cost:.4f} → {new_cost:.4f}，折算价 {value_price:g}（{price_source}）"
    )
    return {
        "code": code,
        "asset_type": kind,
        "price": value_price,
        "price_source": price_source,
        "before": {"shares": old_shares, "cost_price": old_cost, "market_value": before_value},
        "after": {
            "shares": 0.0 if position_removed else target_shares,
            "cost_price": 0.0 if position_removed else new_cost,
            "market_value": 0.0 if position_removed else after_value,
        },
        "warnings": warnings,
        "note": summary,
        "position_removed": position_removed,
    }


def reverse_trade_effect(
    *,
    shares_after: float,
    cost_price_after: float,
    side: str,
    shares: float,
    amount: float,
    price: float,
) -> dict[str, Any] | None:
    """撤销一笔成交后，持仓应恢复成什么（纯计算，不碰数据库）。

    返回 None 表示**这笔成交建了仓**，撤销后持仓应为 0（调用方删行）。

    口径与 `record_trade` 严格互逆：
      * 买入：`原份额 = 现份额 - 本笔份额`；
        原总成本 = `现份额 × 现成本 - 本笔金额`（金额含手续费），再摊回原份额。
      * 卖出：份额加回，**成本价不变**（卖出本来就不摊薄成本）；
        若这笔卖出已把持仓清到 0（持仓行被删了），
        原成本价已经不可知 —— 只能用成交价替代，并标记 `cost_estimated`，
        绝不假装算得准。

    Raises:
        ValueError: 撤销这笔买入会得到负持仓（说明之后已卖出过，
            反推成本必然失真），此时应拒绝而不是给出一个错误的成本。
    """
    if side == "buy":
        prev_shares = shares_after - shares
        if prev_shares < -SHARE_EPS:
            raise ValueError(
                f"撤销这笔买入会得到负持仓（当前 {shares_after:g} 份 < 本笔 {shares:g} 份）："
                "说明之后已经卖出过，反推成本会失真。请先撤销后面的卖出，或直接在持仓页手工调整。"
            )
        if prev_shares <= SHARE_EPS:
            return None
        prev_total_cost = shares_after * cost_price_after - amount
        prev_cost = prev_total_cost / prev_shares
        return {
            "shares": prev_shares,
            "cost_price": max(prev_cost, 0.0),
            "cost_estimated": prev_cost < 0,
        }

    estimated = shares_after <= SHARE_EPS
    return {
        "shares": shares_after + shares,
        "cost_price": price if estimated else cost_price_after,
        "cost_estimated": estimated,
    }


def _pick_portfolio_row(
    rows: list[Any], preferred_type: str | None = None
) -> Any | None:
    """同一代码可能同时存在股票与基金两条持仓行（000001 既是平安银行也是华夏成长）。

    `trades` 表只存代码、不存类型，所以撤销时必须挑对行：
    优先按 `resolve_asset_type` 的结果匹配，匹配不上再取第一行（保持确定性）。
    """
    if not rows:
        return None
    if preferred_type:
        for row in rows:
            if str(row["asset_type"]) == preferred_type:
                return row
    return rows[0]


def delete_trade(
    settings: AppSettings,
    trade_id: int,
    *,
    engine: Any = None,
) -> dict[str, Any]:
    """撤销一笔成交流水，并**把持仓回滚到成交之前的状态**。

    为什么必须回滚持仓，而不是删掉流水就完事：
        `trades` 与 `portfolio` 是同一件事的两份记录。只删流水会留下
        "持仓涨了、但没有任何成交解释它"的账 —— 页面上看不出来，
        直到下次调仓建议按错的成本算钱。

    只做**单笔反向**，不重放全部历史：因为 `portfolio` 也可能由
    `scripts/import_holdings.py` 直接导入（不产生 trades），
    重放历史会把导入的持仓抹掉。

    Returns:
        {"trade": 被删的流水, "position": 回滚后的持仓, "position_removed": bool,
         "cost_estimated": bool, "note": 人话说明}

    Raises:
        LookupError: 流水不存在（调用方映射成 404）。
        ValueError: 无法安全回滚（见 `reverse_trade_effect`）。
    """
    eng = engine or get_engine(settings)
    with transaction(eng) as conn:
        row = conn.execute(
            select(trades).where(trades.c.id == trade_id).with_for_update()
        ).mappings().first()
        if row is None:
            raise LookupError(f"成交流水 {trade_id} 不存在（可能已被撤销）")

        positions = conn.execute(
            select(portfolio).where(portfolio.c.code == row["code"])
        ).mappings().all()
        preferred = None
        if len(positions) != 1:
            try:
                preferred = resolve_asset_type(settings, str(row["code"]))
            except Exception as exc:  # noqa: BLE001 - 解析失败时退回"取第一行"
                logger.debug(f"撤销成交时解析 {row['code']} 类型失败（忽略）：{exc}")

        pos = _pick_portfolio_row(positions, preferred)
        out: dict[str, Any] = {
            "trade": {
                "id": int(row["id"]),
                "code": str(row["code"]),
                "trade_date": str(row["trade_date"]),
                "side": str(row["side"]),
                "price": float(row["price"]),
                "shares": float(row["shares"]),
                "fee": float(row["fee"]),
                "amount": float(row["amount"]),
            },
            "position": None,
            "position_removed": False,
            "cost_estimated": False,
            "note": "",
        }

        if pos is None:
            # 该标的当前没有持仓行：可能是"这笔卖出正好清仓，持仓行被删了"，
            # 也可能是别的路径（如导入持仓后又手工删行）造成的。
            # 卖出可以按份额恢复（成本只能用成交价估），买入则无从反推。
            if str(row["side"]) == "sell" and float(row["shares"]) > 0:
                kind = preferred or "stock"
                restored_shares = float(row["shares"])
                upsert(
                    portfolio,
                    [
                        {
                            "code": str(row["code"]),
                            "name": _instrument_name(conn, str(row["code"])) or str(row["code"]),
                            "asset_type": kind,
                            "shares": restored_shares,
                            "cost_price": float(row["price"]),
                            "buy_date": row["trade_date"],
                        }
                    ],
                    ["code", "asset_type"],
                    conn=conn,
                )
                out["position"] = {
                    "code": str(row["code"]),
                    "asset_type": kind,
                    "shares": restored_shares,
                    "cost_price": float(row["price"]),
                }
                out["cost_estimated"] = True
                out["note"] = (
                    "这笔卖出已清仓、原成本价没有留存，已按成交价 "
                    f"{float(row['price']):g} 恢复 {restored_shares:g} 份（成本价为估计值），"
                    "请核对后再使用成本相关结论"
                )
            else:
                # 买入无法反推原持仓（可能本来就是导入的持仓），如实说明，
                # 而不是编一个持仓出来。
                out["note"] = (
                    "该标的当前没有持仓行，已只删除流水、未改动持仓；"
                    "如需修正请手工调整持仓"
                )
        else:
            effect = reverse_trade_effect(
                shares_after=float(pos["shares"]),
                cost_price_after=float(pos["cost_price"]),
                side=str(row["side"]),
                shares=float(row["shares"]),
                amount=float(row["amount"]),
                price=float(row["price"]),
            )
            if effect is None:
                conn.execute(delete(portfolio).where(portfolio.c.id == pos["id"]))
                out["position_removed"] = True
                out["position"] = {
                    "code": str(pos["code"]),
                    "asset_type": str(pos["asset_type"]),
                    "shares": 0.0,
                    "cost_price": 0.0,
                }
            else:
                conn.execute(
                    portfolio.update()
                    .where(portfolio.c.id == pos["id"])
                    .values(shares=effect["shares"], cost_price=effect["cost_price"])
                )
                out["position"] = {
                    "code": str(pos["code"]),
                    "asset_type": str(pos["asset_type"]),
                    "shares": effect["shares"],
                    "cost_price": effect["cost_price"],
                }
                out["cost_estimated"] = bool(effect["cost_estimated"])
                if effect["cost_estimated"]:
                    out["note"] = (
                        "这笔卖出已清仓，原成本价没有留存，持仓按成交价 "
                        f"{float(row['price']):g} 恢复（成本价为估计值）"
                    )

        conn.execute(delete(trades).where(trades.c.id == trade_id))

        # F03：撤销成交 → 关联计划回退。只有该计划**已无其它成交**时才回退，
        # 避免把用户另外一笔真实成交的历史也抹掉。
        linked_plan = row.get("plan_id") if hasattr(row, "get") else None
        if linked_plan is not None:
            try:
                remaining = conn.execute(
                    select(func.count())
                    .select_from(trades)
                    .where(trades.c.plan_id == int(linked_plan))
                ).scalar()
            except Exception as exc:  # noqa: BLE001 - 老库缺列时不影响撤销本身
                logger.debug(f"统计计划关联成交失败（忽略）：{exc}")
                remaining = None
            if remaining == 0:
                conn.execute(
                    trade_plan.update()
                    .where(trade_plan.c.id == int(linked_plan))
                    .values(
                        status="pending",
                        outcome_source="replay",
                        actual_fill_price=None,
                        slippage_pct=None,
                        filled=False,
                        outcome=None,
                    )
                )
                out["plan_reverted"] = int(linked_plan)
                out["note"] = (
                    f"{out['note']}；计划 #{int(linked_plan)} 已回退为待执行"
                    "（该计划已无其它关联成交）"
                ).strip("；")

    logger.info(f"已撤销成交流水 #{trade_id}：{row['trade_date']} {row['side']} {row['code']} {float(row['shares']):g} 份")
    return out


def _instrument_name(conn: Any, code: str) -> str:
    """从 instruments 表取中文名（记成交流水时用，取不到返回空串）。

    为什么需要：`record_trade` 建仓时若直接把代码当名称写进 portfolio，
    会把 instruments 表里已经查好的中文名覆盖掉。这里优先用表里的名字。
    """
    try:
        from app.models import instruments

        row = conn.execute(
            select(instruments.c.name).where(instruments.c.code == code)
        ).scalar()
        return str(row) if row else ""
    except Exception as exc:  # noqa: BLE001 - 表缺失等情况不应影响记账
        logger.debug(f"读取 {code} 名称失败（忽略）：{exc}")
        return ""


def set_target_weights(settings: AppSettings, weights: dict[str, float]) -> int:
    """批量设置目标权重（0-1）。

    Args:
        weights: {代码: 目标权重}，权重为 0 表示清仓目标。

    Returns:
        更新的行数。不存在的持仓会按「新建一行 0 份额」的方式登记目标。
    """
    if not weights:
        return 0
    total = sum(float(w) for w in weights.values())
    if total > 1.0001:
        logger.warning(f"目标权重合计 {total:.4f} > 1，将按比例归一化")
        weights = {k: float(v) / total for k, v in weights.items()}

    engine = get_engine(settings)
    updated = 0
    with transaction(engine) as conn:
        for raw_code, weight in weights.items():
            code = normalize_code(raw_code)
            kind = resolve_asset_type(settings, code)
            result = conn.execute(
                portfolio.update()
                .where((portfolio.c.code == code) & (portfolio.c.asset_type == kind))
                .values(target_weight=float(weight))
            )
            if result.rowcount:
                updated += result.rowcount
            else:
                # 还没有持仓也允许先设目标（后续建议会提示买入）
                upsert(
                    portfolio,
                    [
                        {
                            "code": code,
                            "name": _instrument_name(conn, code) or code,
                            "asset_type": kind,
                            "shares": 0,
                            "cost_price": 0,
                            "target_weight": float(weight),
                        }
                    ],
                    ["code", "asset_type"],
                    conn=conn,
                )
                updated += 1
    logger.info(f"已更新 {updated} 个标的的目标权重")
    return updated


# ---------------------------------------------------------------------------
# 调仓建议
# ---------------------------------------------------------------------------


def asset_class_budgets(settings: AppSettings, *, advice: str) -> dict[str, float]:
    """按市场温度推导**权益总预算**与**固收总预算**（0-1）。

    规则（需求第九节）：
    * 进攻（>70）：股票仓位上限 80%，其余留现金/货基
    * 均衡（40-70）：股票 40%-60%，基金 20%-30%
    * 防守（<40）：股票不超过 30%，**债券基金不低于 40%**

    为什么把「股票 + 权益基金」合成一个权益预算：
        股票与股票型基金在经济意义上都是权益暴露，分开设预算会互相打架。
        固收（债券基金/货币）单独设预算，防守时它必须吃满下限。
    """
    # F08 / D4：预算唯一真源。原先这里有 `*0.9 / *0.8` 两个魔法系数，
    # 与 market_score 的广告语、action_plan 的类别预算给出三种权益比例。
    # 现在统一读 `budget.target_budget()`，并显式带出 cash。
    from app.analysis.budget import target_budget

    return target_budget(advice, settings).as_dict()


def _suggestion_reason(
    view: PositionView,
    target: float,
    gap: float,
    advice: str,
    *,
    budgets: dict[str, float] | None = None,
    score: float | None = None,
) -> str:
    """生成调仓理由。

    为什么要显式传 budgets/score
    ---------------------------
    早先把这个函数写成只按"偏离多少个百分点"生成文案，于是出现了
    **自相矛盾的建议**：

        009267（债券基金） 建议减仓 6.5 个百分点
        理由：该标的属于固收类；市场温度偏低，债券/货币类应补足到下限

    "减仓"与"应补足到下限"放在一起，用户没法判断该听哪句。
    真实原因是：温度判定为防守后，固收预算定在 66%，而这只基金已占
    65.5%，**类别本身没超，是分母变了**（权益要提到 24%）。

    所以理由必须说清三件事：温度 → 类别预算 → 本标的的当前/目标。
    """
    klass = "权益" if is_equity(view) else "固收"
    if abs(gap) <= 0.02:
        return (
            f"权重 {view.weight * 100:.1f}% 与目标 {target * 100:.1f}% 接近，"
            "偏离在 2% 死区内，维持不动"
        )
    direction = "加仓" if gap > 0 else "减仓"
    parts: list[str] = []
    # **先说清目标是怎么来的**：温度 → 类别预算。
    # 不写这句，用户会看到"减仓 6.5 个百分点"却不知道为什么，
    # 甚至看到"债券应补足到下限"与"减仓"并列的自相矛盾表述。
    if budgets is not None and score is not None:
        parts.append(
            f"市场温度 {score:.1f}（{advice}）→ 目标："
            f"权益 {budgets['equity']:.0%} / 固收 {budgets['fixed_income']:.0%}，"
            "据此重算各持仓目标权重"
        )
    parts.append(
        f"本标的属{klass}类，当前 {view.weight * 100:.1f}% → 目标 {target * 100:.1f}%，"
        f"建议{direction} {abs(gap) * 100:.1f} 个百分点"
    )
    if view.target_weight is not None:
        parts.append(f"你为该标的设过目标权重 {view.target_weight * 100:.1f}%，已优先保留")
    if view.profit_pct > 30 and gap < 0:
        parts.append(f"该标的浮盈 {view.profit_pct:.1f}%，可考虑部分止盈")
    if view.profit_pct < -15:
        parts.append(f"该标的浮亏 {abs(view.profit_pct):.1f}%，请复核持有逻辑而非盲目补仓")
    return "；".join(parts)


def default_target_weights(
    settings: AppSettings,
    views: list[PositionView],
    *,
    advice: str,
) -> dict[str, float]:
    """按市场温度推导**每个持仓**的目标权重（0-1）。

    两段式分配：
    1. 先按温度定「权益总预算」与「固收总预算」（`asset_class_budgets`）；
    2. 再在每一类内部按现有仓位市值加权分配（等权会高估小仓位标的的重要性）。

    用户显式设置过 `target_weight` 的标的：在预算内按原比例缩放保留，
    未设置的按市值权重吃掉剩余额度。
    """
    budgets = asset_class_budgets(settings, advice=advice)
    members: dict[str, list[PositionView]] = {"equity": [], "fixed_income": []}
    for view in views:
        members["equity" if is_equity(view) else "fixed_income"].append(view)

    targets: dict[str, float] = {}
    for klass, budget in budgets.items():
        # F08：budgets 现在带 `cash` 键（三类合计为 1），但现金没有对应持仓，
        # 不能拿它去分配个股权重。
        if klass not in members:
            continue
        group = members[klass]
        if not group or budget <= 0:
            # 预算为 0 或该类没有持仓：目标权重就是 0（明确表达"不该持有"）
            for view in group:
                targets[view.code] = 0.0
            continue

        explicit = {v.code: w for v in group if (w := _finite(v.target_weight)) is not None}
        unset = [v for v in group if v.code not in explicit]
        explicit_sum = sum(explicit.values())

        if explicit and explicit_sum > budget:
            # 显式合计超预算：按比例压回预算内
            targets.update({code: w * budget / explicit_sum for code, w in explicit.items()})
            remaining = 0.0
        else:
            targets.update(explicit)
            remaining = budget - explicit_sum

        if unset and remaining > 0:
            # 类内按市值加权（取不到市值就等权）
            weights = {v.code: max(v.market_value, 0.0) for v in unset}
            total_w = sum(weights.values())
            if total_w > 0:
                for code, w in weights.items():
                    targets[code] = remaining * w / total_w
            else:
                each = remaining / len(unset)
                targets.update({v.code: each for v in unset})
        elif not unset and remaining > 1e-9:
            # 全是显式权重且预算没花完：按比例放大到用满预算
            scale = (explicit_sum + remaining) / explicit_sum if explicit_sum else 0.0
            for code in explicit:
                targets[code] = explicit[code] * scale
    return targets


def build_portfolio_advice(
    settings: AppSettings,
    *,
    trade_date: date | None = None,
    market: Any = None,
) -> PortfolioAdvice | None:
    """生成组合调整建议（买入列表 / 卖出列表 / 目标仓位 / 理由 / 风险提示）。"""
    from app.analysis.market_score import compute_market_score, position_advice

    views, total = position_views(settings)
    if market is None:
        market = compute_market_score(settings, trade_date=trade_date, persist=True)
    if market is None:
        logger.warning("没有市场评分，无法生成组合建议")
        return None

    score = float(market.total_score)
    advice = market.position_advice or position_advice(score, settings)[0]

    if not views:
        # 空仓也要给建仓建议
        budgets = asset_class_budgets(settings, advice=advice)
        return PortfolioAdvice(
            trade_date=market.trade_date,
            total_score=score,
            advice=advice,
            target_stock_weight=budgets["equity"],
            target_fund_weight=budgets["fixed_income"],
            total_value=0.0,
            suggestions=[],
            notes=[
                "当前没有持仓记录。",
                f"市场温度 {score:.1f}（{advice}）："
                + ("可考虑分批建仓权益类资产。" if advice != "防守" else "建议以债券基金/货币基金为主，等待温度回升。"),
                f"温度对应的目标：权益类 {budgets['equity'] * 100:.0f}%，固收类 {budgets['fixed_income'] * 100:.0f}%",
                "录入持仓： python -m app.cli buy 000001 --shares 1000 --price 12.5",
                "从持仓快照批量录入： python scripts/import_holdings.py --snapshot data/holdings_snapshot.json --date YYYY-MM-DD",
            ],
            risks=["空仓状态下不建议一次性满仓，建议分 3-5 批建仓"],
            portfolio_vol_annualized=None,
            portfolio_drawdown=None,
            drawdown_protect=False,
        )

    targets = default_target_weights(settings, views, advice=advice)

    # M-20：显式权重合计超预算时，`default_target_weights` 把预算按比例
    # 压给显式权重、剩余额度为 0——**未设目标权重的持仓拿不到目标**，
    # 下游 `targets.get(code, view.weight)` 会静默按现状冻结：
    # 报告说"目标权益 60%"，用户照做后实际 80%+，且没有任何提示。
    # 这里把冻结**显式化**：写入当前权重（让下面的汇总反映真实结果），
    # 并在 notes 里点名 + 给出真实合计，用户才能发现方案与目标不一致。
    frozen = [v for v in views if v.code not in targets]
    frozen_codes = {v.code for v in frozen}
    for view in frozen:
        targets[view.code] = view.weight

    # F-TB2：组合层风险控制（波动率目标 + 回撤硬止损）。
    # 一次读价构建收益率矩阵，波动/回撤/尾部风险共用，避免三处各算一套口径。
    # 先估计**当前**组合的波动与复制组合回撤，再据此压缩目标权重（只向下、不杠杆）。
    # 放在冻结之后：压缩对全部目标（含冻结项）统一生效，才真正压得住组合波动。
    matrix = _portfolio_return_matrix(settings, views, total)
    vol_detail = estimate_portfolio_vol_detail(settings, views, total, matrix=matrix)
    dd_detail = portfolio_drawdown_detail(settings, views, total, matrix=matrix)
    est_vol, vol_est = vol_detail.annualized, vol_detail.estimated
    port_dd, dd_est = dd_detail.drawdown, dd_detail.estimated
    targets, vol_triggered, dd_triggered, risk_notes = _compress_targets_for_risk(
        settings,
        views,
        targets,
        est_vol=est_vol,
        vol_estimated=vol_est,
        port_dd=port_dd,
        dd_estimated=dd_est,
    )
    # 尾部风险画像（VaR/CVaR/蒙特卡洛/情景压力）：只展示，不参与压缩。
    # 与收益端的「无显著超额」相互独立——风险工具再精确，也不会凭空造出 alpha。
    tail_risk: dict[str, Any] | None = None
    if matrix is not None:
        try:
            from app.analysis.tail_risk import build_tail_risk

            tail_risk = build_tail_risk(matrix)
        except Exception as exc:  # noqa: BLE001 - 尾部风险失败不该拖垮调仓建议
            logger.warning(f"尾部风险画像计算失败：{exc}")

    # 目标侧的权益/固收预算（与 default_target_weights 用的同一套口径）
    budgets = asset_class_budgets(settings, advice=advice)
    target_equity = budgets["equity"]
    target_fixed_income = budgets["fixed_income"]

    # 实际目标权重之和（用户显式权重缩放后可能略偏离预算，以实际为准更诚实）
    target_equity_actual = sum(w for code, w in targets.items() if _is_equity_code(settings, views, code))
    target_fixed_actual = sum(w for code, w in targets.items() if not _is_equity_code(settings, views, code))

    suggestions: list[TradeSuggestion] = []
    locked: list[str] = []
    for view in views:
        target = targets.get(view.code, view.weight)
        gap = target - view.weight
        amount = gap * total
        action = "buy" if gap > 0.02 else "sell" if gap < -0.02 else "hold"
        reason = _suggestion_reason(
            view, target, gap, advice, budgets=budgets, score=score
        )
        if view.code in frozen_codes:
            # M-20：点名说清"为什么它没有目标"——否则用户会以为程序漏算了
            reason = (
                f"{reason} ⚠️ **未设目标权重，且该类预算已被其它显式权重占满，"
                "本次维持现状**。要让它参与再平衡，请为它设置 target_weight，"
                "或调低同类的显式权重。"
            )
        # **锁定期内不能卖**：场外持有期/定开基金在封闭期根本不能赎回
        # （用户持仓 018846 锁 6 个月）。若照常给"卖出"建议，
        # 用户执行不了，方案就是废的——而且会误以为程序算错了。
        # 这里把动作降级为 hold 并**说明原因与可赎回日**，
        # 同时不给"减仓金额"，避免用户照着数字去下单。
        if action == "sell" and view.is_locked():
            reason = (
                f"{reason} ⚠️ **改为止持**：该基金处于锁定期，现在无法赎回"
                f"（{view.lock_note}）。到期后再按目标权重 {target:.2%} 处理。"
            )
            action = "hold"
            amount = 0.0
            locked.append(f"{view.code} {view.name}：{view.lock_note}")
        suggestions.append(
            TradeSuggestion(
                code=view.code,
                name=view.name,
                asset_type=view.asset_type,
                action=action,
                current_weight=view.weight,
                target_weight=target,
                weight_gap=gap,
                amount=abs(amount),
                shares_hint=(abs(amount) / view.price) if view.price else 0.0,
                price=view.price,
                reason=reason,
            )
        )

    suggestions.sort(key=lambda s: abs(s.weight_gap), reverse=True)

    # 再平衡触发判断：按「权益 / 固收」两大类比较
    current_equity = equity_weight(views, total)
    current_fixed_income = fixed_income_weight(views, total)
    drift = {
        "权益": abs(current_equity - target_equity),
        "固收": abs(current_fixed_income - target_fixed_income),
    }
    max_drift = max(drift.values()) if drift else 0.0
    triggered = max_drift > settings.strategy.rebalance_drift_threshold
    reason = ""
    if triggered:
        biggest = max(drift, key=lambda k: drift[k])
        reason = (
            f"{biggest}类权重偏离目标 {drift[biggest] * 100:.1f}%"
            f"（阈值 {settings.strategy.rebalance_drift_threshold * 100:.0f}%）"
        )
    else:
        elapsed = _trading_days_since_rebalance(settings, total=total)
        if elapsed is not None and elapsed >= settings.strategy.rebalance_every_trading_days:
            triggered = True
            reason = (
                f"距上次实质性成交已 {elapsed} 个交易日"
                f"（阈值 {settings.strategy.rebalance_every_trading_days} 日；"
                "小额成交不重置计时，近似口径）"
            )

    risks = _risk_notes(settings, views, total, score, advice)
    notes = [
        "本建议由本地程序基于历史数据生成，仅供研究参考，不构成投资建议。",
        "程序不会自动下单：请自行在券商/基金平台执行，并注意手续费与冲击成本。",
    ]
    if not triggered:
        notes.append("当前未触发再平衡条件，可继续持有并按月度定投节奏执行。")
    if locked:
        notes.append(
            "🔒 **锁定期提示**：以下持仓在封闭期内无法赎回，相关减仓建议已自动改为止持——"
            + "；".join(locked)
            + "。这意味着**可用于调仓的资金比账面少**，加仓请只动未被锁定的部分。"
        )
    if frozen:
        # M-20：把"汇总失真"讲清楚——报告的目标合计与实际执行后的合计不同
        frozen_weight = sum(v.weight for v in frozen)
        frozen_names = "、".join(f"{v.code} {v.name}".strip() for v in frozen[:6])
        notes.append(
            f"⚠️ **{len(frozen)} 个持仓没有目标权重**（{frozen_names}），"
            "同类的显式权重已占满预算，本次一律维持现状（合计 "
            f"{frozen_weight:.1%}）。因此按本方案执行后，"
            f"权益合计约为 {target_equity_actual:.1%}、固收约为 {target_fixed_actual:.1%}，"
            f"与温度目标（权益 {target_equity:.0%} / 固收 {target_fixed_income:.0%}）**并不相同**——"
            "这是显式权重与温度预算冲突的结果，不是程序算错。"
        )

    return PortfolioAdvice(
        trade_date=market.trade_date,
        total_score=score,
        advice=advice,
        target_stock_weight=target_equity_actual or target_equity,
        target_fund_weight=target_fixed_actual or target_fixed_income,
        current_stock_weight=current_equity,
        current_fund_weight=current_fixed_income,
        total_value=total,
        rebalance_triggered=triggered,
        trigger_reason=reason,
        suggestions=suggestions,
        risks=risks,
        notes=notes + risk_notes + vol_detail.notes + dd_detail.notes,
        portfolio_vol_annualized=est_vol if vol_est else None,
        portfolio_drawdown=port_dd if dd_est else None,
        portfolio_vol_method=vol_detail.method if vol_est else "unavailable",
        portfolio_drawdown_method=dd_detail.method if dd_est else "unavailable",
        tail_risk=tail_risk,
        drawdown_protect=dd_triggered,
    )


def _is_equity_code(settings: AppSettings, views: list[PositionView], code: str) -> bool:
    """按代码判断是否权益类（用持仓视图的名称做基金细分判断）。"""
    for view in views:
        if view.code == normalize_code(code):
            return is_equity(view)
    return asset_group(_type_of(settings, code)) == "stock"


def _type_of(settings: AppSettings, code: str) -> str:
    """代码 -> 资产类型（优先看持仓表，其次看自选池分组）。"""
    code = normalize_code(code)
    for group, kind in (
        (settings.watchlist.funds, "fund"),
        (settings.watchlist.etfs, "etf"),
        (settings.watchlist.indices, "index"),
        (settings.watchlist.stocks, "stock"),
    ):
        if code in group:
            return kind
    return "stock"


def _risk_notes(
    settings: AppSettings,
    views: list[PositionView],
    total: float,
    score: float,
    advice: str,
) -> list[str]:
    """风险提示。"""
    risks: list[str] = []
    if not views:
        return ["当前为空仓，任何建仓都应分批进行"]

    for view in views:
        if view.weight > settings.strategy.max_single_weight:
            risks.append(
                f"{view.code} {view.name} 单一标的权重 {view.weight * 100:.1f}%，"
                f"超过建议上限 {settings.strategy.max_single_weight * 100:.0f}%，集中度偏高"
            )

    # 权益暴露 = 股票 + 权益基金（只数股票会漏掉股票型基金，严重低估风险）
    stock_weight = equity_weight(views, total)
    fixed_weight = fixed_income_weight(views, total)
    if advice == "防守" and stock_weight > settings.scoring.defend_stock_cap:
        risks.append(
            f"市场温度 {score:.1f} 属于防守区间，但权益仓位 {stock_weight * 100:.1f}% "
            f"高于上限 {settings.scoring.defend_stock_cap * 100:.0f}%"
        )
    if advice == "防守" and fixed_weight < settings.scoring.defend_bond_floor:
        risks.append(
            f"市场温度 {score:.1f} 属于防守区间，固收仓位 {fixed_weight * 100:.1f}% "
            f"低于下限 {settings.scoring.defend_bond_floor * 100:.0f}%（债券基金/货币）"
        )
    if advice == "进攻" and stock_weight > settings.scoring.attack_stock_cap:
        risks.append(
            f"权益仓位 {stock_weight * 100:.1f}% 超过进攻档上限 {settings.scoring.attack_stock_cap * 100:.0f}%"
        )
    losers = [v for v in views if v.profit_pct < -20]
    if losers:
        risks.append(
            f"{len(losers)} 个标的浮亏超过 20%（{', '.join(v.code for v in losers[:5])}），"
            "请检查基本面是否变化，避免越跌越买"
        )
    if stock_weight > 0.8:
        risks.append(f"权益总仓位 {stock_weight * 100:.1f}%，回撤风险较大，建议保留现金或债券基金缓冲")
    if not risks:
        risks.append("未发现明显的集中度或仓位风险；仍需注意单一数据源延迟导致的判断偏差")
    return risks


#: 视为"实质性调仓成交"的门槛：金额（元）与占组合总市值的比例取最松者（M-19）。
#:
#: 为什么需要它：早先"距上次再平衡"直接用 `max(trade_date) FROM trades`
#: 近似——任何一笔 100 元小额买入都会重置 20 个交易日计时器，时间触发
#: 通道对零碎成交账户几乎永不生效；且"小额买入"与"再平衡"语义不同
#: （再平衡是有目的的调仓，小额买入只是加仓）。现在只让**实质性成交**
#: 重置计时器，并在所有展示面注明这是近似口径。
MATERIAL_TRADE_AMOUNT = 1000.0
MATERIAL_TRADE_WEIGHT = 0.01


def _material_trade_floor(total: float | None) -> float:
    """实质性成交的金额下限：绝对阈值与"组合市值 1%"取最松者。"""
    if total and total > 0:
        return max(MATERIAL_TRADE_AMOUNT, MATERIAL_TRADE_WEIGHT * float(total))
    return MATERIAL_TRADE_AMOUNT


def _trading_days_since_rebalance(settings: AppSettings, total: float | None = None) -> int | None:
    """距上一次**实质性成交**经过的交易日数（近似视为上次调仓，M-19）。

    近似口径必须说清：这里没有独立的"再平衡日志"表，只能用成交记录近似。
    小额成交（< max(1000 元, 组合市值 1%)）不重置计时器——否则时间触发
    通道对零碎成交账户永不生效。真正的调仓请以漂移通道（偏离阈值）为准。
    """
    from app.data.calendar import get_calendar

    engine = get_engine(settings)
    floor = _material_trade_floor(total)
    frame = read_df(
        text("SELECT max(trade_date) AS last_trade FROM trades WHERE amount >= :floor"),
        {"floor": floor},
    )
    if frame.empty or pd.isna(frame.iloc[0]["last_trade"]):
        return None
    last_trade = pd.Timestamp(frame.iloc[0]["last_trade"]).date()
    try:
        calendar = get_calendar(engine)
        return len(calendar.trading_days(last_trade, date.today()))
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"计算再平衡间隔失败（忽略）：{exc}")
        return None


def rebalance_summary(settings: AppSettings) -> dict[str, Any]:
    """再平衡状态摘要（CLI/Web 展示用）。"""
    from app.data.calendar import get_calendar

    engine = get_engine(settings)
    total: float | None = None
    try:
        _views, total = position_views(settings)
    except Exception as exc:  # noqa: BLE001 - 取不到市值就退回绝对阈值
        logger.debug(f"读取持仓市值失败（再平衡摘要退回绝对阈值）：{exc}")
    floor = _material_trade_floor(total)
    frame = read_df(
        text("SELECT max(trade_date) AS last_trade FROM trades WHERE amount >= :floor"),
        {"floor": floor},
    )
    last_trade = None
    if not frame.empty and not pd.isna(frame.iloc[0]["last_trade"]):
        last_trade = pd.Timestamp(frame.iloc[0]["last_trade"]).date()

    elapsed = None
    if last_trade:
        try:
            elapsed = len(get_calendar(engine).trading_days(last_trade, date.today()))
        except Exception:  # noqa: BLE001
            elapsed = None
    return {
        "last_rebalance": last_trade,
        "trading_days_since": elapsed,
        "every_days": settings.strategy.rebalance_every_trading_days,
        "drift_threshold": settings.strategy.rebalance_drift_threshold,
        # M-19：披露近似口径——计时器只被实质性成交重置，
        # 没有独立的再平衡日志，小额买入不视为调仓。
        "material_trade_floor": floor,
        "note": "距上次调仓 = 距最近一笔实质性成交（近似口径，无独立再平衡日志）",
    }


__all__ = [
    "ASSET_GROUPS",
    "asset_group",
    "load_positions",
    "latest_prices",
    "instrument_names",
    "position_views",
    "group_weights",
    "load_trades",
    "record_trade",
    "delete_trade",
    "reverse_trade_effect",
    "set_target_weights",
    "default_target_weights",
    "build_portfolio_advice",
    "rebalance_summary",
]
