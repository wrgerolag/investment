"""持仓持续跟踪：对「标记已执行的条件单」与「实际持仓」给出卖出 / 加仓 / 减仓建议。

设计要点
--------
* 程序**绝不自动下单**，只给建议；真实操作仍在券商 / 基金平台。
* 两类跟踪来源（用户在「让 afc web 自带调度」之外，明确要都盯）：
    1. 条件单里「标记已执行」的标的（``trade_plan.outcome_source = 'actual'``）；
    2. 持仓页真实录入的持仓（``portfolio``）。
* 建议口径：对比计划的止损 / 止盈线、回踩加仓区、趋势（20 日 MA）、
  市场温度，以及当前权重 vs 目标权重。

为什么单独成模块
----------------
「标记已执行」原本只回填成交价做**归因**（F03），之后这只标的一去不回——
用户挂了条件单、点了已执行，就再没人提醒他该卖 / 该加 / 该减。
这个模块把"被动记录"升级成"主动跟踪"：每次打开页面（或数据刷新后）
都按当前行情重新评估每只被盯的标的，给出下一步动作。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import select, text

from app.db import get_engine, read_df
from app.models import trade_plan

ACTION_LABELS: dict[str, str] = {
    "sell": "卖出 / 减仓",
    "reduce": "减仓",
    "add": "加仓",
    "hold": "持有",
}
#: 与 design-spec 的"红涨绿跌"正交——这里是**操作建议**轴，颜色只看紧急度。
ACTION_TONE: dict[str, str] = {
    "sell": "red",
    "reduce": "orange",
    "add": "green",
    "hold": "gray",
}


def _latest_price_atr(code: str, settings: Any) -> tuple[float | None, float | None, float | None]:
    """读最近价格序列，返回 (最新价, ATR, 20 日 MA)。"""
    from app.analysis.indicators import atr_latest
    from app.analysis.prices import load_price_frame

    try:
        frame = load_price_frame(
            settings, code, start=date.today() - timedelta(days=120)
        )
    except Exception as exc:  # noqa: BLE001 - 读不到价就跳过这只，不影响其他
        logger.debug(f"持仓跟踪读价失败 {code}: {exc}")
        return None, None, None
    if frame is None or frame.empty or "close" not in frame.columns:
        return None, None, None
    close = frame["close"].dropna()
    if close.empty:
        return None, None, None
    price = float(close.iloc[-1])
    ma20 = float(close.rolling(20).mean().iloc[-1]) if len(close) >= 20 else None
    high = frame.get("high")
    low = frame.get("low")
    atr = atr_latest(high, low, close)
    return price, atr, ma20


#: 名称含这些词的 ETF 视为固收/货币——不做股票式技术择时。
#: 注意「转债」偏权益，单独排除，避免误伤可转债 ETF。
_FIXED_INCOME_ETF_WORDS = ("国债", "债", "短融", "货币", "现金", "理财")


def _is_fixed_income(asset_type: str, name: str) -> bool:
    """是否是固收/货币类（不做双均线/ATR 择时）。"""
    if asset_type == "fund":
        from app.analysis.portfolio import FUND_FIXED_INCOME, fund_subclass

        return fund_subclass(name, "fund") == FUND_FIXED_INCOME
    if asset_type == "etf":
        if "转债" in name:
            return False
        return any(word in name for word in _FIXED_INCOME_ETF_WORDS)
    return False


def _position_levels(
    code: str,
    settings: Any,
    *,
    name: str | None = None,
    asset_type: str | None = None,
    ref_price: float | None = None,
    buy_date: Any = None,
) -> dict[str, Any] | None:
    """为持仓计算**真实**的止损 / 止盈 / 建仓区（F-TB1）。

    此前所有持仓（含基金）都因 entry/stop/tp=None 落入「兜底」分支，
    只按市场温度给方向，**没有任何自身风险控制**。这里基于价格序列给出：

    * 止损：**自买入以来的峰值**回撤 3 日波动（close-to-close，下限 3%、
      上限 20%）的移动止损（吊灯式）。峰值随新高上移、止损跟着上移，
      因此**创新高时不会触发**，只有从峰值真实回撤才触发——既保护本金
      也保护浮盈。早先止损/止盈都用「当日价×系数」推导，再拿当日价去比，
      `price<=price*(1-x)` / `price>=price*1.08` 数学上永假，止损止盈是死分支。
    * 止盈：锚定**持仓成本价** +8% / +15%（阶梯减仓）。是否真的建议减仓
      由 `_advise` 结合目标权重判定（长期在目标权重内的持仓不反复 nag）。
    * 建仓区：长均线 MA120——回踩至长均线才视为加仓区（下跌趋势里
      entry>price，自然不会触发加仓）。

    ``ref_price``（成本价）缺失时无法锚定固定止损/止盈，返回 None 价位
    （只保留 MA120 建仓区），**不冒充**一个随当日价漂移的假止损。

    货币/短债类 NAV 近乎直线（日波动≈0）或小样本（<120 日）时返回 None，
    保留原有「兜底」行为，不冒充择时。ETF-only 后所有资产统一用日线收盘价。

    **固收豁免（F-TB1 边界）**：债券基金/债券 ETF/货币类按名称识别后直接
    返回 None——给债券基金挂 +8%/+15% 止盈、3ATR 止损没有意义，只会制造
    噪声建议。豁免后这些持仓仍走市场温度兜底。

    Returns:
        {price, ma20, entry_trigger, stop_price, take_profit_prices,
         ref_price, peak_price} 或 None。
    """
    from app.analysis.prices import load_price_frame, resolve_asset_type

    kind = asset_type or resolve_asset_type(settings, code)
    if _is_fixed_income(str(kind), str(name or "")):
        return None

    try:
        # ETF-only 后只剩 daily_bars：`load_price_frame` 已没有 `nav` 参数。
        # 早先这里仍传 nav="acc"，TypeError 被下面的 except 吞掉 → 真实路径恒
        # 返回 None，持仓止盈止损对所有标的静默失效（测试靠 mock 掩盖）。
        frame = load_price_frame(settings, code, start=date.today() - timedelta(days=400))
    except Exception as exc:  # noqa: BLE001 - 读不到价就跳过这只
        logger.debug(f"持仓价位计算读价失败 {code}: {exc}")
        return None
    if frame is None or frame.empty or "close" not in frame.columns:
        return None
    # close = 日线收盘价 —— 波动与回撤幅度、展示价、均线建仓区、止损/止盈
    # 价位统一用它。ETF-only 后不再有单位净值列；`unit_nav` 分支只为历史
    # frame 兼容（真库里已无该列）。
    total_return = pd.to_numeric(frame["close"], errors="coerce")
    unit = (
        pd.to_numeric(frame["unit_nav"], errors="coerce")
        if "unit_nav" in frame.columns
        else total_return
    )
    valid = total_return.notna() & unit.notna()
    total_return, unit = total_return[valid], unit[valid]
    # 需要至少 120 个交易日才能算 MA120；不足则无法给出长均线建仓区。
    if len(unit) < 120:
        return None
    price = float(unit.iloc[-1])
    ma20 = float(unit.rolling(20).mean().iloc[-1]) if len(unit) >= 20 else None
    ma_slow = float(unit.rolling(120).mean().iloc[-1])
    rets = total_return.pct_change().dropna().tail(20)
    daily_vol = float(rets.std()) if len(rets) >= 5 else 0.0
    if daily_vol <= 0:
        return None
    stop_dist = float(min(0.20, max(0.03, 3.0 * daily_vol)))
    entry_trigger = round(ma_slow, 4)
    # 峰值：自买入日以来的最高收盘（吊灯止损锚点）。买入日早于加载窗口
    # 或不可知时退化为窗口内最高——保守近似。峰值不低于当日价。
    # 幅度取自全收益序列，再按当前单位净值缩放回展示口径：
    # acc_peak / acc_now 才是真实回撤倍数，直接拿 acc 当价位会与成本价对不上。
    peak_price = price
    try:
        dates = pd.to_datetime(frame["trade_date"], errors="coerce")[valid]
        mask = pd.Series(True, index=total_return.index)
        if buy_date is not None:
            bd = pd.to_datetime(buy_date, errors="coerce")
            if pd.notna(bd):
                mask = dates >= bd
        window = total_return[mask]
        now_tr = float(total_return.iloc[-1])
        if len(window) and now_tr > 0:
            peak_price = price * float(window.max()) / now_tr
    except Exception:  # noqa: BLE001 - 取不到峰值就用窗口最高
        now_tr = float(total_return.iloc[-1])
        if now_tr > 0:
            peak_price = price * float(total_return.max()) / now_tr
    peak_price = max(peak_price, price)
    ref = float(ref_price) if ref_price is not None and ref_price > 0 else None
    if ref is not None:
        # 移动止损：峰值（不低于成本）回撤 stop_dist；止盈锚定成本价。
        stop_price = round(max(peak_price, ref) * (1.0 - stop_dist), 4)
        take_profit_prices = [round(ref * 1.08, 4), round(ref * 1.15, 4)]
    else:
        # 无成本锚点：不冒充随当日价漂移的假止损/止盈，只保留建仓区。
        stop_price = None
        take_profit_prices = []
    return {
        "price": price,
        "ma20": ma20,
        "entry_trigger": entry_trigger,
        "stop_price": stop_price,
        "take_profit_prices": take_profit_prices,
        "ref_price": ref,
        "peak_price": round(peak_price, 4),
    }


def _current_market_score(settings: Any) -> tuple[float | None, Any]:
    """读最近一次市场温度（不实时重算，页面加载够用）。

    注意：``market_score`` 表的温度列叫 ``total_score``（不是 ``market_score``——
    后者会被 PostgreSQL 当成"整行复合类型"解析成整行元组）。
    """
    engine = get_engine(settings)
    try:
        frame = read_df(
            text(
                "SELECT total_score, position_advice FROM market_score "
                "ORDER BY trade_date DESC LIMIT 1"
            ),
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"读市场温度失败：{exc}")
        return None, None
    if frame.empty:
        return None, None
    ms = frame.iloc[0]["total_score"]
    return (float(ms) if ms is not None else None, frame.iloc[0].get("position_advice"))


def _parse_take_profit(take_profit_json: Any) -> list[float]:
    """从 trade_plan 的 take_profit_json 抽出所有止盈价。"""
    if not take_profit_json:
        return []
    try:
        data = (
            json.loads(take_profit_json)
            if isinstance(take_profit_json, str)
            else take_profit_json
        )
    except Exception:  # noqa: BLE001
        return []
    return [float(x["price"]) for x in data if isinstance(x, dict) and x.get("price") is not None]


def _advise(
    *,
    price: float | None,
    ma20: float | None,
    market_score: float | None,
    entry_trigger: float | None,
    entry_limit: float | None,
    stop_price: float | None,
    take_profit_prices: list[float],
    current_weight: float | None,
    target_weight: float | None,
) -> tuple[str, str, str]:
    """核心决策：返回 (action, urgency, reason)。

    优先级：止损 > 止盈 > 回踩加仓 > 超配减仓 > 持有（无价位时按市场温度兜底）。
    """
    # 1) 止损：跌破移动止损线（自买入以来峰值回撤）= 风险失控，最高优先级（红）。
    if stop_price and price is not None and price <= stop_price:
        return "sell", "high", (
            f"已跌破移动止损线 {stop_price:.3f}（自峰值回撤），建议减仓 / 卖出控制风险"
        )

    # 2) 止盈：到达第一档止盈目标，分批减仓落袋。
    #    长期持有且仍在目标权重内的持仓不反复建议止盈（落袋靠再平衡，
    #    见 TRADING_STANDARDS §8.6）；只有超配或目标未知时才据此减仓。
    if take_profit_prices and price is not None:
        first_tp = min(take_profit_prices)
        within_target = (
            target_weight is not None
            and current_weight is not None
            and current_weight <= target_weight * 1.05
        )
        if price >= first_tp and not within_target:
            return "reduce", "normal", f"到达止盈目标 {first_tp:.3f}，建议分批减仓落袋"

    # 3) 回踩加仓：价格回到建仓区且趋势未破坏，可分批加。
    entry = entry_trigger or entry_limit
    uptrend = (ma20 is not None and price is not None and price >= ma20) or (
        market_score is not None and market_score >= 55
    )
    if entry and price is not None and uptrend and price <= entry * 1.02:
        not_overweight = target_weight is None or current_weight is None or current_weight <= target_weight * 1.05
        if not_overweight:
            return "add", "normal", (
                f"回踩至建仓区（触发价 {entry:.3f}），趋势未破坏，可分批加仓"
            )

    # 4) 超配减仓：当前权重明显高于目标，先降回目标。
    if (
        target_weight is not None
        and current_weight is not None
        and target_weight > 0
        and current_weight > target_weight * 1.1
    ):
        return "reduce", "normal", (
            f"当前权重 {current_weight * 100:.1f}% 高于目标 "
            f"{target_weight * 100:.1f}%，建议降至目标"
        )

    # 5) 兜底（无计划价位时）：按市场温度给方向。
    if entry is None and stop_price is None and not take_profit_prices:
        if market_score is not None:
            if market_score < 35:
                return "reduce", "normal", (
                    f"市场偏冷（温度 {market_score:.0f}），建议降低风险敞口、暂不加仓"
                )
            if market_score > 65 and uptrend:
                return "add", "low", (
                    f"市场偏暖（温度 {market_score:.0f}）且趋势向上，可小幅加仓"
                )

    # 6) 持有：把计划里的关键价位告诉用户，别让他挂完单就忘了。
    bits: list[str] = []
    if entry:
        bits.append(f"建仓区 {entry:.3f}")
    if stop_price:
        bits.append(f"止损 {stop_price:.3f}")
    if take_profit_prices:
        bits.append(f"止盈 {min(take_profit_prices):.3f}")
    reason = "按计划持有" + ("；" + "、".join(bits) if bits else "（无计划价位，按市场温度判断）")
    return "hold", "low", reason


def _item_from_plan_row(row: dict[str, Any], settings: Any, market_score: float | None) -> dict[str, Any]:
    code = str(row["code"])
    asset_type = str(row.get("asset_type") or "stock")
    price, _atr, ma20 = _latest_price_atr(code, settings)
    tp = _parse_take_profit(row.get("take_profit_json"))
    action, urgency, reason = _advise(
        price=price,
        ma20=ma20,
        market_score=market_score,
        entry_trigger=_num(row.get("entry_trigger")),
        entry_limit=_num(row.get("entry_limit")),
        stop_price=_num(row.get("stop_price")),
        take_profit_prices=tp,
        current_weight=None,
        target_weight=None,
    )
    fill = _num(row.get("actual_fill_price")) or _num(row.get("fill_price"))
    pnl = None
    if price is not None and fill is not None and fill > 0:
        pnl = (price - fill) / fill
    return {
        "source": "plan",
        "plan_id": row.get("id"),
        "code": code,
        "name": row.get("name"),
        "asset_type": asset_type,
        "action": action,
        "action_label": ACTION_LABELS[action],
        "tone": ACTION_TONE[action],
        "urgency": urgency,
        "reason": reason,
        "price": price,
        "atr": _atr,
        "fill_price": fill,
        "pnl_since_fill": pnl,
        "entry_trigger": _num(row.get("entry_trigger")),
        "entry_limit": _num(row.get("entry_limit")),
        "stop_price": _num(row.get("stop_price")),
        "take_profit": tp,
        "plan_date": str(row["plan_date"]) if row.get("plan_date") is not None else None,
        "fill_date": str(row["fill_date"]) if row.get("fill_date") is not None else None,
        "current_weight": None,
        "target_weight": None,
    }


def _item_from_holding(view: Any, settings: Any, market_score: float | None) -> dict[str, Any]:
    code = str(view.code)
    price_live, _atr, ma20_live = _latest_price_atr(code, settings)
    # 成本锚点：优先持仓成本价；缺失时用「记录价 / (1+浮盈亏%)」反推。
    cost = _num(getattr(view, "cost_price", None))
    if not cost or cost <= 0:
        pp = _num(getattr(view, "profit_pct", None))
        vp = _num(getattr(view, "price", None))
        if pp is not None and vp and (1.0 + pp / 100.0) > 0:
            cost = vp / (1.0 + pp / 100.0)
        else:
            cost = None
    levels = _position_levels(
        code,
        settings,
        name=getattr(view, "name", None),
        asset_type=getattr(view, "asset_type", None),
        ref_price=cost,
        buy_date=getattr(view, "buy_date", None),
    )
    # 决策价用最新可得价（NAV/收盘价）；止损/止盈锚定成本与峰值，比较才有意义。
    advise_price = (levels["price"] if levels else None) or price_live or view.price
    ma20 = (levels["ma20"] if levels else None) or ma20_live
    entry_trigger = levels["entry_trigger"] if levels else None
    stop_price = levels["stop_price"] if levels else None
    take_profit = levels["take_profit_prices"] if levels else []
    action, urgency, reason = _advise(
        price=advise_price,
        ma20=ma20,
        market_score=market_score,
        entry_trigger=entry_trigger,
        entry_limit=None,
        stop_price=stop_price,
        take_profit_prices=take_profit,
        current_weight=getattr(view, "weight", None),
        target_weight=getattr(view, "target_weight", None),
    )
    asset_type = getattr(view, "asset_type", "stock")
    # 诚实标注：基金信号基于 NAV（T-1 收盘），非实时盘中价。
    if levels is not None and asset_type == "fund":
        reason = f"{reason}（基金信号基于 NAV，T-1 收盘，最早 T+1 执行）"
    if levels is not None and levels.get("ref_price"):
        reason = f"{reason}（止损/止盈锚定成本价 {levels['ref_price']:.3f}，止损随峰值上移）"
    return {
        "source": "holding",
        "plan_id": None,
        "code": code,
        "name": getattr(view, "name", None),
        "asset_type": asset_type,
        "action": action,
        "action_label": ACTION_LABELS[action],
        "tone": ACTION_TONE[action],
        "urgency": urgency,
        "reason": reason,
        "price": view.price,
        "atr": _atr,
        "fill_price": None,
        "pnl_since_fill": (view.profit_pct / 100.0) if getattr(view, "profit_pct", None) is not None else None,
        "entry_trigger": entry_trigger,
        "entry_limit": None,
        "stop_price": stop_price,
        "take_profit": take_profit,
        "plan_date": None,
        "fill_date": None,
        "current_weight": getattr(view, "weight", None),
        "target_weight": getattr(view, "target_weight", None),
    }


def list_tracking_advice(settings: Any) -> dict[str, Any]:
    """汇总两类来源的跟踪建议。

    Returns:
        {items: [...], market_score, generated_at, counts: {action: n}}
    """
    engine = get_engine(settings)
    market_score, _advice = _current_market_score(settings)
    items: list[dict[str, Any]] = []

    # 来源 1：标记已执行的条件单（outcome_source='actual' 且已回填成交）。
    try:
        rows = (
            read_df(
                select(trade_plan)
                .where(trade_plan.c.outcome_source == "actual", trade_plan.c.filled.is_(True))
                .order_by(trade_plan.c.plan_date.desc(), trade_plan.c.code),
                engine=engine,
            )
            .to_dict("records")
        )
        for row in rows:
            items.append(_item_from_plan_row(row, settings, market_score))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"持仓跟踪：读取已执行计划失败：{exc}")

    # 来源 2：实际持仓。
    try:
        from app.analysis.portfolio import position_views

        views, _total = position_views(settings)
        for view in views:
            items.append(_item_from_holding(view, settings, market_score))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"持仓跟踪：读取持仓失败：{exc}")

    counts: dict[str, int] = {}
    for it in items:
        counts[it["action"]] = counts.get(it["action"], 0) + 1
    return {
        "items": items,
        "market_score": market_score,
        "generated_at": date.today().isoformat(),
        "counts": counts,
        "sources": {
            "plan_executed": sum(1 for it in items if it["source"] == "plan"),
            "holding": sum(1 for it in items if it["source"] == "holding"),
        },
    }


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)
        return f if f == f else None  # NaN -> None
    except (TypeError, ValueError):
        return None


__all__ = ["ACTION_LABELS", "ACTION_TONE", "list_tracking_advice"]
