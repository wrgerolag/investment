"""多策略模拟撮合引擎。

撮合时序（这是无未来函数的关键）
--------------------------------
每一天的处理顺序是::

    1. 结算 T+1：把昨天买入的份额转为可卖
    2. 用【今天】的开高低收执行【昨天收盘】产生的决策
    3. 用截至【今天收盘】的数据，为明天生成新决策
    4. 按今天收盘价结算净值

也就是说：**T 日收盘决策 -> T+1 日成交**。
绝不用 T 日的信息在 T 日成交。这样做回测会比"当日收盘成交"难看，
但那是真实的代价，不是可以省掉的。

现金日度无风险收益（F12-3）
--------------------------
`step()` 每交易日按 `simulation.cash_annual_yield / 252` 给现金余额计提
无风险收益（默认 0.0 时完全不改现金、逐位兼容历史结果）；收益直接进
现金余额，因而会反映在净值曲线与 metrics 里。

断点续跑
--------
`run(account_id, start, end, persist=True)` 会把每天的决策、成交、净值落库。
程序再次启动时用 `last_settle_date` 判断从哪天开始补，
因此**跳过几天再开也不会算错**——补跑时用的是当天真实价格。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import bindparam, text

from app.analysis.prices import detect_dividends, resolve_asset_type
from app.config import AppSettings, adjust_for_asset, normalize_code
from app.db import get_engine, read_df, transaction, upsert
from app.models import sim_account, sim_decision, sim_equity, sim_position, sim_trade
from app.sim.advice import (
    ADVICE_STRATEGY,
    EXIT_OUTCOMES,
    AdviceOrder,
    entry_signal,
    exit_signal,
    load_orders,
    persist_orders,
    size_target,
)
from app.sim.broker import (
    FeeBreakdown,
    MarketSnapshot,
    OrderGuard,
    PlannedOrder,
    SimPositionState,
    TradingCostSettings,
    lots_from_json,
    lots_to_json,
    total_equity,
)
from app.strategies.base import AccountView, BarHistory, MarketContext, StrategyDecision
from app.strategies.regime import RegimeConfig, RegimeDetector
from app.strategies.registry import build_strategy

#: F12-3：现金日度无风险收益按多少个交易日折算（设计规格 §4 F12-3 取 252）。
#: 与 `app.utils.numbers.TRADING_DAYS_PER_YEAR`（244，波动率/夏普年化口径）
#: 刻意区分：这里是现金计息的日折算口径，按设计规格取 252。
CASH_YIELD_TRADING_DAYS = 252


@dataclass
class AccountState:
    """模拟仓的完整状态（内存态 + 可落库）。"""

    account_id: str
    name: str
    strategy_name: str
    initial_cash: float
    cash: float
    positions: dict[str, SimPositionState] = field(default_factory=dict)
    peak_equity: float = 0.0
    equity: float = 0.0
    last_settle_date: date | None = None
    regime: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    #: 该账户**可交易**的标的清单（策略只应在这批里选）。
    #: 为空表示不限制（向后兼容）；非空时 `_build_context` 会用它过滤，
    #: 以免策略把基准指数或别的账户的标的当成可买对象。
    universe: list[str] = field(default_factory=list)
    #: 候选池快照原文（`sim/pool.py:PoolResult` 的 JSON）。
    #: 池化账户靠它保证「同一账户永远交易同一批标的」，
    #: 重启/重跑不会因为重新选池而改写历史。
    universe_json: str = ""

    def snapshot_positions(self) -> list[SimPositionState]:
        return [p for p in self.positions.values() if p.shares > 1e-9]


@dataclass
class DayResult:
    """单日运行结果。"""

    trade_date: date
    account_id: str
    regime: str
    orders: list[PlannedOrder]
    skipped: list[PlannedOrder]
    equity: float
    drawdown: float
    notes: str = ""
    decision: StrategyDecision | None = None
    #: 当日现金分红入账（仅场外基金；ETF 走前复权价不含此项）。
    #: 落进 `sim_equity.dividend_credited`，供 ADR-5 单位净值口径使用（020）。
    dividend_credited: float = 0.0


@dataclass
class RunReport:
    """一段时间的运行汇总。"""

    account_id: str
    strategy: str
    start: date | None = None
    end: date | None = None
    days: int = 0
    trades: int = 0
    regime_counts: dict[str, int] = field(default_factory=dict)
    final_equity: float = 0.0
    initial_cash: float = 0.0
    notes: list[str] = field(default_factory=list)

    @property
    def total_return(self) -> float:
        if self.initial_cash <= 0:
            return 0.0
        return self.final_equity / self.initial_cash - 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "strategy": self.strategy,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "days": self.days,
            "trades": self.trades,
            "regime_counts": self.regime_counts,
            "initial_cash": round(self.initial_cash, 2),
            "final_equity": round(self.final_equity, 2),
            "total_return": round(self.total_return, 6),
            "notes": self.notes,
        }


# ---------------------------------------------------------------------------
# 数据装载
# ---------------------------------------------------------------------------


class MarketData:
    """一次性把所需行情读进内存，避免逐日查库。

    **重要**：这里读的是"全量历史"，但策略拿到的 `BarHistory` 会被
    按决策日裁剪，所以策略看不到未来（见 `BarHistory`）。
    """

    def __init__(self) -> None:
        self.bars: dict[str, pd.DataFrame] = {}
        self.prices: dict[str, dict[date, float]] = {}
        self.snapshots: dict[str, dict[date, MarketSnapshot]] = {}
        self.asset_types: dict[str, str] = {}
        self.names: dict[str, str] = {}
        #: 每份分红（仅场外基金）：code -> {日期: 每份金额}。
        #: 除息日净值会下跌，但那不是亏损——必须在结算时把分红计入现金，
        #: 否则模拟仓会把分红当成亏损（实测 A 账户被低估约 2.29%）。
        #: ETF / 交易所标的不在此列：其价格是 qfq 前复权（见 config.yaml
        #: `strategy.adjust: "qfq"`），已含分红、无需现金入账（M-13/M-14）。
        self.dividends: dict[str, dict[date, float]] = {}
        #: 数值因子：key -> {日期: 值}。**只在当天有值时才有条目**，
        #: 不做前值填充——用三天前的新闻去调今天的仓，就是新型的未来函数。
        self.factors: dict[str, dict[date, float]] = {}

    def factor(self, key: str, day: date, *, max_age_days: int = 0) -> float | None:
        """取某天某因子的值（**有新鲜度上限的 as-of 查找**）。

        Args:
            max_age_days: 允许向前回溯的自然日数。
                0 = 只认当天；3 = 取最近 3 天内最近的一次（覆盖周末与谷时延迟）。
                超过窗口返回 None——"没有新鲜数据"和"中性 0"是两件事。
        """
        series = self.factors.get(key) or {}
        if not series:
            return None
        best: date | None = None
        for candidate in series:
            age = (day - candidate).days
            if age < 0 or age > max_age_days:
                continue
            if best is None or candidate > best:
                best = candidate
        return series[best] if best is not None else None

    def dividend(self, code: str, day: date) -> float:
        """取某标的在某天的**每份分红**（非除息日为 0）。"""
        return self.dividends.get(code, {}).get(day, 0.0)

    def add(self, code: str, frame: pd.DataFrame, *, asset_type: str = "etf", name: str = "") -> None:
        if frame is None or frame.empty:
            return
        data = frame.copy()
        dividends: dict[date, float] = {}
        if "trade_date" in data.columns:
            data["trade_date"] = pd.to_datetime(data["trade_date"])
            data = data.sort_values("trade_date").reset_index(drop=True)
        elif "nav_date" in data.columns:
            # 先算分红（需要原始 nav_date/unit_nav/daily_return 三列）
            if asset_type == "fund":
                series = detect_dividends(data)
                dividends = {
                    (idx.date() if hasattr(idx, "date") else idx): float(value)
                    for idx, value in series.items()
                    if value > 0
                }
            data = data.rename(columns={"nav_date": "trade_date", "unit_nav": "close"})
            data["trade_date"] = pd.to_datetime(data["trade_date"])
            data = data.sort_values("trade_date").reset_index(drop=True)
        self.bars[code] = data
        self.asset_types[code] = asset_type
        if dividends:
            self.dividends[code] = dividends
        if name:
            self.names[code] = name

        prices: dict[date, float] = {}
        snaps: dict[date, MarketSnapshot] = {}
        prev_close: float | None = None
        for row in data.itertuples(index=False):
            day = row.trade_date.date() if hasattr(row.trade_date, "date") else row.trade_date
            close = _num(getattr(row, "close", None))
            if close is None:
                prev_close = None
                continue
            high = _num(getattr(row, "high", None))
            low = _num(getattr(row, "low", None))
            prices[day] = close
            snaps[day] = MarketSnapshot(
                code=code,
                trade_date=day,
                open=_num(getattr(row, "open", None)),
                high=high if high is not None else close,
                low=low if low is not None else close,
                close=close,
                volume=_num(getattr(row, "volume", None)),
                amount=_num(getattr(row, "amount", None)),
                prev_close=prev_close,
                asset_type=asset_type,
                name=self.names.get(code, ""),
            )
            prev_close = close
        self.prices[code] = prices
        self.snapshots[code] = snaps

    def snapshot(self, code: str, day: date) -> MarketSnapshot | None:
        return self.snapshots.get(code, {}).get(day)

    def price(self, code: str, day: date) -> float | None:
        return self.prices.get(code, {}).get(day)

    def bar_history(self, code: str, decision_day: date) -> BarHistory:
        return BarHistory(self.bars.get(code, pd.DataFrame()), decision_day, code=code)

    @property
    def codes(self) -> list[str]:
        return list(self.bars)


def _num(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if pd.notna(result) else None


def load_market_data(
    settings: AppSettings,
    codes: Sequence[str],
    *,
    start: date,
    end: date,
    asset_types: dict[str, str] | None = None,
) -> MarketData:
    """从库中装载行情（日线优先，场外基金用净值）。"""
    engine = get_engine(settings)
    market = MarketData()
    types = dict(asset_types or {})

    # 名称必须**在装载行情之前**解析：`MarketData.add` 建 MarketSnapshot 时
    # 读的是 `self.names`，早先名称在循环之后才补，于是每一根快照的 name
    # 都是空串——模拟仓的成交/持仓/日志里标的全都只显示代码。
    # `instruments` 按 (code, asset_type) 存，同一代码可能有多行
    # （`000001` = 平安银行 + 华夏成长混合），所以让 SQL 按固定优先级排序，
    # 否则同一代码在不同账户里可能显示成不同名字。
    normalized = [normalize_code(c) for c in codes]
    if normalized:
        names = read_df(
            text(
                """
                SELECT DISTINCT ON (code) code, name
                FROM instruments
                WHERE code = ANY(:codes) AND name IS NOT NULL AND name <> ''
                ORDER BY code,
                         array_position(ARRAY['stock','etf','index','fund']::text[], asset_type)
                """
            ),
            {"codes": normalized},
            engine=engine,
        )
        for row in names.to_dict("records"):
            market.names[str(row["code"])] = str(row["name"] or "")
        for code in normalized:
            if not market.names.get(code):
                market.names[code] = code

    for raw_code in codes:
        code = normalize_code(raw_code)
        kind = types.get(code) or resolve_asset_type(settings, code)
        types[code] = kind

        if kind == "fund":
            frame = read_df(
                text(
                    """
                    SELECT n.nav_date, n.unit_nav AS close, n.acc_nav, n.daily_return
                    FROM fund_nav n
                    WHERE n.code = :code AND n.nav_date BETWEEN :start AND :end
                      AND n.unit_nav IS NOT NULL
                    ORDER BY n.nav_date
                    """
                ),
                {"code": code, "start": start, "end": end},
                engine=engine,
            )
        else:
            adjust = adjust_for_asset(kind, settings.strategy.adjust)
            frame = read_df(
                text(
                    """
                    SELECT b.trade_date, b.open, b.high, b.low, b.close, b.volume, b.amount
                    FROM daily_bars b
                    WHERE b.code = :code AND b.trade_date BETWEEN :start AND :end
                      AND b.adjust = :adjust AND b.asset_type = :asset_type
                    ORDER BY b.trade_date
                    """
                ),
                {
                    "code": code,
                    "start": start,
                    "end": end,
                    "adjust": adjust,
                    "asset_type": kind,
                },
                engine=engine,
            )
        if frame.empty:
            logger.warning(f"[模拟仓] {code} 在 {start}~{end} 没有行情，已忽略")
            continue
        market.add(code, frame, asset_type=kind, name=market.names.get(code, ""))

    # 事件因子：表不存在（未迁移）或还没有物化时安静跳过，
    # 不影响 A/B/C——它们根本不读这个字段。
    try:
        from app.analysis.news_factor import FACTOR_MARKET_DIR, load_factor_series

        series = load_factor_series(settings, start=start, end=end)
        if series:
            market.factors[FACTOR_MARKET_DIR] = series
    except Exception as exc:  # noqa: BLE001 - 因子是可选增强，读失败不能拖垮模拟仓
        logger.debug(f"[模拟仓] 事件因子装载失败（按无因子处理）：{exc}")
    return market


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------


class SimEngine:
    """多资金池模拟撮合引擎。

    一个引擎实例可以驱动多个账户（各自独立资金、独立策略实例、独立状态）。
    """

    def __init__(
        self,
        settings: AppSettings,
        *,
        costs: TradingCostSettings | None = None,
        regime_config: RegimeConfig | None = None,
        benchmark: str = "000300",
        rebalance_band: float = 0.02,
    ) -> None:
        self.settings = settings
        self.costs = costs or TradingCostSettings()
        self.guard = OrderGuard(self.costs)
        self.regime_config = regime_config or RegimeConfig()
        self.benchmark = benchmark
        #: 调仓死区（占权益比例）。0.02 = 权重偏离目标 2 个百分点以内不交易
        self.rebalance_band = rebalance_band
        self.market: MarketData | None = None
        self.accounts: dict[str, AccountState] = {}
        self._strategies: dict[str, Any] = {}
        self._detectors: dict[str, RegimeDetector] = {}
        self._pending: dict[str, StrategyDecision] = {}
        #: 待落库的成交流水。**必须是实例属性**——早先是类属性，
        #: 导致同一进程内不同引擎实例共享同一份缓冲（跑两次就累加）。
        self._trades_buffer: dict[str, list[dict[str, Any]]] = {}
        #: E 账户（条件单跟单）的冻结单据。与 `_pending` 不同，它**逐日落库**，
        #: 所以跨进程续跑不依赖内存接力（见 app/sim/advice.py）。
        self._advice: dict[str, list[AdviceOrder]] = {}
        #: 条件单成交**不另叠滑点**：成交价就是触发价或跳空开盘价，
        #: 再叠 5bp 是重复惩罚（与 plan_tracking._fee_adjusted_return 同口径）。
        self._advice_costs = replace(self.costs, slippage_rate=0.0)
        self._advice_guard = OrderGuard(self._advice_costs)

    # -- 账户 ---------------------------------------------------------------

    def add_account(
        self,
        account_id: str,
        *,
        strategy: str,
        initial_cash: float,
        name: str = "",
        params: dict[str, Any] | None = None,
        cash: float | None = None,
        universe: Sequence[str] | None = None,
        universe_json: str = "",
    ) -> AccountState:
        """新建（或覆盖）一个内存账户。

        Args:
            universe: 该账户可交易的标的。留空则不限制——
                但**不限制会导致策略把基准指数当成可买对象**（见 `_build_context`）。
            universe_json: 候选池快照原文（池化账户用；会随账户落库）。
        """
        state = AccountState(
            account_id=account_id,
            name=name or account_id,
            strategy_name=strategy,
            initial_cash=float(initial_cash),
            cash=float(initial_cash if cash is None else cash),
            peak_equity=float(initial_cash if cash is None else cash),
            universe=[normalize_code(c) for c in (universe or [])],
            universe_json=str(universe_json or ""),
        )
        self.accounts[account_id] = state
        self._strategies[account_id] = build_strategy(strategy, params)
        self._detectors[account_id] = RegimeDetector(self.regime_config)
        return state

    def load_accounts(self, configs: Sequence[Any]) -> None:
        """按配置批量建账户。

        Args:
            configs: `SimAccountConfig` 列表（见 app/config.py）。
        """
        for cfg in configs:
            if not getattr(cfg, "enabled", True):
                continue
            self.add_account(
                cfg.id,
                strategy=cfg.strategy,
                initial_cash=cfg.initial_cash,
                name=cfg.name or cfg.id,
                params=dict(getattr(cfg, "params", {}) or {}),
                universe=list(getattr(cfg, "universe", None) or []),
            )

    def load_advice_orders(self, account_id: str) -> int:
        """装载 E 账户已冻结的条件单（跨进程续跑的状态来源）。

        表还没迁移/测试镜像里没建这张表时按"没有单据"处理并给出警告——
        静默当成空会让 E 账户永远不成交，而日志里看不出原因。
        """
        try:
            orders = load_orders(self.settings, account_id)
        except Exception as exc:  # noqa: BLE001 - 表缺失不该让其它账户跑不起来
            logger.warning(f"[条件单跟单] 读取 sim_advice_order 失败（按无单据处理）：{exc}")
            orders = []
        self._advice[account_id] = orders
        return len(orders)

    def advice_orders(self, account_id: str) -> list[AdviceOrder]:
        """该账户在内存里的条件单列表（采纳与执行共用同一份对象）。"""
        return self._advice.setdefault(account_id, [])

    def restore_accounts(self, configs: Sequence[Any] | None = None) -> int:
        """从数据库恢复账户状态（断点续跑）。

        Args:
            configs: `SimAccountConfig` 列表。用于补回每个账户的 `universe`——
                不传的话会退回"用该账户已有持仓当 universe"，
                虽然保守但可能与配置不一致。

        Returns:
            恢复的账户数量。
        """
        configs_by_id = {
            str(getattr(c, "id", "")): c for c in (configs or []) if getattr(c, "id", None)
        }
        engine = get_engine(self.settings)
        accounts = read_df(
            text(
                """
                SELECT id, name, strategy, initial_cash, cash, last_settle_date,
                       equity, peak_equity, params_json, regime, universe_json
                FROM sim_account WHERE status = 'active'
                """
            ),
            engine=engine,
        )
        if accounts.empty:
            return 0

        positions = read_df(
            text(
                """
                SELECT account_id, code, name, asset_type, shares, sellable,
                       cost_price, open_date, highest_price, lots_json
                FROM sim_position WHERE shares > 0
                """
            ),
            engine=engine,
        )
        by_account: dict[str, list[dict[str, Any]]] = {}
        for row in positions.to_dict("records"):
            by_account.setdefault(str(row["account_id"]), []).append(row)

        count = 0
        for row in accounts.to_dict("records"):
            account_id = str(row["id"])
            last_settle = row["last_settle_date"]
            if hasattr(last_settle, "date"):
                last_settle = last_settle.date()
            params: dict[str, Any] = {}
            if row.get("params_json"):
                try:
                    params = json.loads(row["params_json"])
                except (TypeError, ValueError):
                    params = {}
            state = AccountState(
                account_id=account_id,
                name=str(row["name"] or account_id),
                strategy_name=str(row["strategy"]),
                initial_cash=float(row["initial_cash"]),
                cash=float(row["cash"]),
                peak_equity=float(row["peak_equity"] or row["initial_cash"]),
                equity=float(row["equity"] or row["cash"]),
                last_settle_date=last_settle,
                regime=str(row["regime"] or ""),
                params=params,
                universe_json=str(row.get("universe_json") or ""),
            )
            for p in by_account.get(account_id, []):
                open_date = p.get("open_date")
                if hasattr(open_date, "date"):
                    open_date = open_date.date()
                shares = float(p["shares"] or 0)
                lots = lots_from_json(p.get("lots_json"))
                # 旧持仓没有批次账本：把整笔存量视为一个 open_date 批次，
                # 这样新买入的批次不会在 FIFO 里排到旧持仓前面。
                if not lots and open_date is not None and shares > 0:
                    lots = [(open_date, shares)]
                state.positions[str(p["code"])] = SimPositionState(
                    code=str(p["code"]),
                    name=str(p.get("name") or ""),
                    asset_type=str(p.get("asset_type") or "etf"),
                    shares=shares,
                    sellable=float(p.get("sellable") or 0),
                    cost_price=float(p.get("cost_price") or 0),
                    open_date=open_date,
                    highest_price=float(p["highest_price"]) if p.get("highest_price") else None,
                    lots=lots,
                )
            self.accounts[account_id] = state
            self._strategies[account_id] = build_strategy(state.strategy_name, params)
            # **恢复 regime 滞后状态**（H-2）：`_pending_days` 是纯内存计数，
            # 不恢复的话日常增量模式（每天一个进程）永远凑不齐 confirm_days=3，
            # 「危机→强制清仓」在实盘模拟里不可达，而回测里却生效——
            # 回测结果会包含实盘不会执行的风控。
            #
            # `sim_account.regime` 只存了**已确认**的状态，pending（候选态与
            # 已连续天数）没有落库。因此这里用「回放最近 confirm_days 个
            # 交易日的基准行情」把滞后计数重建出来——回放的数据全部早于
            # 本次运行日，不构成前视；少回放几天只会让确认晚一天到来，
            # 不会把没确认的状态当成已确认。
            detector = RegimeDetector(self.regime_config)
            detector.restore(state.regime or "range")
            self._warm_up_detector(detector, state)
            self._detectors[account_id] = detector
            # E 账户的接力状态是**冻结的条件单**，不是目标权重决策
            if state.strategy_name == ADVICE_STRATEGY:
                self.load_advice_orders(account_id)

            # 恢复路径也要带上 universe，否则 `_build_context` 会因为
            # universe 为空而退回"全部已装载行情"，基准指数又混进可选池。
            # 优先级：**落库的冻结池** > 配置手写 universe > 它已有的持仓。
            # 第一项是池化账户的关键：重新组池会改写「这个账户究竟能买什么」，
            # 历史台账会变得无法复现。
            if state.universe_json:
                try:
                    snapshot = json.loads(state.universe_json)
                except (TypeError, ValueError):
                    snapshot = None
                codes = snapshot.get("codes") if isinstance(snapshot, dict) else None
                if codes:
                    state.universe = [normalize_code(c) for c in codes]
            cfg = configs_by_id.get(account_id)
            if not state.universe and cfg is not None:
                state.universe = [normalize_code(c) for c in (getattr(cfg, "universe", None) or [])]
            if not state.universe:
                state.universe = sorted(state.positions)
            count += 1
        logger.info(f"[模拟仓] 从数据库恢复 {count} 个账户")
        self.restore_pending_decisions()
        return count

    def _warm_up_detector(self, detector: RegimeDetector, state: AccountState) -> None:
        """用最近若干交易日重建 regime 检测器的滞后计数（H-2）。

        `sim_account.regime` 只持久化了**已确认**的状态；候选状态与
        "已连续确认几天"是纯内存的。日常增量模式下每个进程只跑一天，
        不重建的话 `_pending_days` 永远从 0 开始数，连续 confirm_days
        天的确认跨进程凑不齐。

        做法：回放 `last_settle_date` 之前最近 `confirm_days` 个交易日的
        基准行情（每次喂当天的完整历史，与正常 `update` 用法一致）。
        回放的数据全部早于本次运行日，**不构成前视**。
        """
        if self.market is None or state.last_settle_date is None:
            return
        bench = self.benchmark or "000300"
        if bench not in self.market.codes:
            return
        closes = self.market.bar_history(bench, state.last_settle_date).close()
        total = len(closes)
        replay_from = max(0, total - self.regime_config.confirm_days)
        for i in range(replay_from, total):
            day = closes.index[i]
            detector.update(
                day.date() if hasattr(day, "date") else day,
                closes.iloc[: i + 1],
            )

    def restore_pending_decisions(self) -> int:
        """从 `sim_decision` 恢复"上一交易日已生成、尚未执行"的决策。

        为什么必须恢复（这是一个真实的功能性 bug）
        ------------------------------------------
        交易约定是「T 日决策、T+1 用次日价格成交」，而**待执行决策原先只存在
        内存里**（`self._pending`）。于是：

          * 每个交易日在**新进程**里跑一天（正是 `16:15` 定时任务与
            "开机补跑一天"的做法）→ `_pending` 永远是空的 →
            **一笔都不会成交**，模拟仓退化成"只买一次然后一路持有"。
          * 实测：同一段行情，每交易日单独启动一次跑 6 天 = **0 笔成交**；
            一个进程里连跑 6 天 = 2 笔。重启一次还会让同一笔成交推迟一天，
            期末权益差 359 元（本金的 1.8%）。

        `sim_decision.target_json` 本来就存了当天生成的目标权重，
        所以可以直接还原成待执行决策——不需要改表结构。

        恢复**哪一条**（H-1 修复的核心）
        --------------------------------
        不变量：`step(T)` 先执行昨日决策、再生成 D(T)、最后把
        `last_settle_date` 置为 T。因此决策行里

            * 日期 **== last_settle_date** 的那条，就是尚未执行的那笔
              （正常流程与"崩溃在 persist_account 之前"都成立——
              后一种情况下它的成交没落库，重新执行正好补上）；
            * 日期 < last_settle_date 的都已执行过，再执行就是重复下单；
            * 日期 > last_settle_date 的不该存在（真出现了说明那天没跑完，
              补跑时会重新生成，直接忽略）。

        早先的守卫是 `day <= last_settle_date → 跳过`，恰好把唯一该恢复的
        那条跳过；而 SQL 又是"每账户取最新一条"，多日补跑时还会拿到更晚的
        决策——**看过更多未来数据的决策在更早日期成交**（轻微前视）。

        Returns:
            成功恢复的决策数量。
        """
        if not self.accounts:
            return 0

        engine = get_engine(self.settings)
        # 用 IN :ids（expanding）而不是 DISTINCT ON：后者是 PostgreSQL 专有语法，
        # 内存 SQLite 镜像跑不了这条生产路径（H-1 回归测试就建在这上面）。
        stmt = (
            text(
                """
                SELECT account_id, trade_date, target_json, regime
                FROM sim_decision
                WHERE account_id IN :ids AND target_json IS NOT NULL
                ORDER BY account_id, trade_date
                """
            )
            .bindparams(bindparam("ids", expanding=True))
        )
        frame = read_df(stmt, {"ids": sorted(self.accounts)}, engine=engine)
        if frame.empty:
            return 0

        restored = 0
        for row in frame.to_dict("records"):
            account_id = str(row["account_id"])
            state = self.accounts.get(account_id)
            if state is None:
                continue
            # 条件单跟单账户不用"目标权重接力"：它的待执行状态是 sim_advice_order
            # 里的冻结单据（逐日落库，由 load_advice_orders 恢复）。
            if state.strategy_name == ADVICE_STRATEGY:
                continue
            if state.last_settle_date is None:
                continue  # 新账户（库里没水位）没有"昨日决策"可恢复
            day = row["trade_date"]
            if hasattr(day, "date"):
                day = day.date()
            # 只恢复"尚未执行"的那一条：日期必须**等于**账户已结算日。
            if day != state.last_settle_date:
                continue
            try:
                targets = json.loads(row["target_json"]) or {}
            except (TypeError, ValueError):
                logger.warning(f"[模拟仓] {account_id} 的 target_json 解析失败，跳过恢复")
                continue
            self._pending[account_id] = StrategyDecision(
                trade_date=day,
                targets={str(k): float(v) for k, v in targets.items()},
                notes="（从台账恢复的待执行决策）",
            )
            restored += 1

        if restored:
            logger.info(
                f"[模拟仓] 恢复 {restored} 个待执行决策"
                "（否则新进程里这些决策会丢失，导致当日不成交）"
            )
        return restored

    # -- 单日推进 -----------------------------------------------------------

    def step(self, account_id: str, trade_date: date) -> DayResult:
        """推进一个账户一天。

        严格顺序：T+1 解锁 -> 识别今日市场状态 -> 执行昨日决策（今日价格）
        -> 生成今日决策 -> 结算。
        """
        if self.market is None:
            raise RuntimeError("请先设置 engine.market（调用 load_market_data）")
        state = self.accounts[account_id]
        strategy = self._strategies[account_id]
        detector = self._detectors[account_id]

        # 1) T+1：昨日买入的份额今日可卖
        for pos in state.positions.values():
            pos.sellable = pos.shares

        # 1.5) 分红入账。必须在**执行决策之前**——分红现金当天就可用，
        #      而且要赶在按净值估值之前把"净值下跌"补回来，
        #      否则除息日会被记成亏损并打进回撤。
        #      金额要逐日落库（`sim_equity.dividend_credited`）：ADR-5 的
        #      「单位净值口径」= 权益 − 累计分红，只有总数算不出回撤/夏普。
        dividend_credited = self._credit_dividends(state, trade_date)

        # 1.6) 现金日度无风险收益（F12-3）。同样赶在执行决策 / 按净值估值
        #      之前计入 cash，才能反映到当日净值曲线与 metrics；默认 0.0
        #      时完全不改动现金（逐位兼容历史结果）。
        self._credit_cash_yield(state, trade_date)

        # 2) 先识别**今日**市场状态。执行昨日决策发生在今天，成交台账
        #    `sim_trade.regime` 必须记成交日的状态；早先在结算时才更新
        #    `state.regime`，于是当天成交记的是**昨日**的 regime（L-14）。
        ctx = self._build_context(account_id, trade_date, detector)
        state.regime = ctx.regime_of()

        # 3) 执行昨日（上一交易日）生成的决策，用**今天**的价格。
        #    E 账户（条件单跟单）走另一条分支：它没有目标权重决策，
        #    买卖由冻结的条件单触发（见 app/sim/advice.py）。
        orders: list[PlannedOrder] = []
        skipped: list[PlannedOrder] = []
        decision: StrategyDecision | None = None
        notes = ""
        if state.strategy_name == ADVICE_STRATEGY:
            orders, skipped, notes = self._execute_advice(state, trade_date)
        else:
            pending = self._pending.pop(account_id, None)
            if pending is not None:
                orders, skipped = self._execute(state, pending, trade_date)

            # 4) 生成今日决策（只能看到今天及之前的数据）
            account_view = self._account_view(state, trade_date)
            decision = strategy.decide(ctx, account_view)
            self._pending[account_id] = decision
            notes = decision.notes

        # 5) 结算
        equity = self._mark_to_market(state, trade_date)
        state.equity = equity
        state.peak_equity = max(state.peak_equity, equity)
        state.last_settle_date = trade_date
        drawdown = equity / state.peak_equity - 1.0 if state.peak_equity > 0 else 0.0

        return DayResult(
            trade_date=trade_date,
            account_id=account_id,
            regime=state.regime,
            orders=orders,
            skipped=skipped,
            equity=equity,
            drawdown=drawdown,
            notes=notes,
            decision=decision,
            dividend_credited=dividend_credited,
        )

    def _build_context(
        self, account_id: str, trade_date: date, detector: RegimeDetector
    ) -> MarketContext:
        assert self.market is not None
        state = self.accounts[account_id]

        # 策略能"看到"的标的 = 该账户的 universe（若已配置），
        # 否则退回全部已装载行情。
        #
        # 为什么必须过滤（这是一个真实的功能性缺陷）：
        #   `load_market_data` 装载的是**所有账户 universe 的并集 + 基准指数**，
        #   然后原封不动传给每个账户。于是策略会把**基准指数 000300**
        #   当成可买标的：B-inv-vol 在 1,376 个决策日把 000300 纳入目标
        #   （平均占目标权重 14.1%），而指数"一手"≈ 42 万元永远买不起，
        #   全部以「不足 1 手（100 份）」被静默丢弃。
        #   后果：① 实际仓位系统性低于策略意图；② 账户间 universe 隔离失效；
        #        ③ 跳过原因把"策略在买指数"误报成"账户太小"。
        tradable = state.universe or list(self.market.codes)
        bench = self.benchmark or "000300"
        bars = {
            code: self.market.bar_history(code, trade_date)
            for code in tradable
            if code in self.market.codes
        }

        # 基准指数单独取，只用于判定市场状态（不进策略的可选池）
        bench_bars = self.market.bar_history(bench, trade_date) if bench in self.market.codes else None
        if bench_bars is not None and bench_bars.available_days > 0:
            regime_state = detector.update(trade_date, bench_bars.close())
        else:
            regime_state = detector.update(trade_date, pd.Series(dtype=float))

        return MarketContext(
            trade_date=trade_date,
            bars=bars,
            regimes={"__market__": regime_state},
            news=self._news_for(trade_date),
            factors=self._factors_for(trade_date),
            settings=self.settings,
        )

    def _factors_for(self, trade_date: date) -> dict[str, float]:
        """取决策日的因子（有新鲜度上限的 as-of，不做无限前值填充）。

        用 `getattr` 取而不是直接访问：测试里的假行情对象没有 factors 字段，
        引擎不该因为一个可选增强而依赖假对象的实现细节。
        """
        market = self.market
        if market is None:
            return {}
        getter = getattr(market, "factor", None)
        series = getattr(market, "factors", None) or {}
        if getter is None or not series:
            return {}
        max_age = int(getattr(self.settings.simulation, "factor_max_age_days", 0) or 0)
        out: dict[str, float] = {}
        for key in series:
            value = getter(key, trade_date, max_age_days=max_age)
            if value is not None:
                out[key] = float(value)
        return out

    def _news_for(self, trade_date: date) -> list[dict[str, Any]]:
        """取当天的消息面（可选，失败不影响主流程）。"""
        try:
            frame = read_df(
                text(
                    """
                    SELECT title, category, importance, url
                    FROM news_items WHERE news_date = :day
                    ORDER BY importance DESC LIMIT 10
                    """
                ),
                {"day": trade_date},
            )
            return frame.to_dict("records") if not frame.empty else []
        except Exception as exc:  # noqa: BLE001 - 消息面是辅助信息
            logger.debug(f"读取消息面失败（忽略）：{exc}")
            return []

    def _account_view(self, state: AccountState, trade_date: date) -> AccountView:
        assert self.market is not None
        prices = {code: self.market.price(code, trade_date) for code in state.positions}
        equity = total_equity(state.cash, state.positions.values(), prices)
        return AccountView(
            account_id=state.account_id,
            cash=state.cash,
            equity=equity,
            peak_equity=max(state.peak_equity, equity),
            positions=dict(state.positions),
            initial_cash=state.initial_cash,
        )

    def _mark_to_market(self, state: AccountState, trade_date: date) -> float:
        assert self.market is not None
        prices = {code: self.market.price(code, trade_date) for code in state.positions}
        return total_equity(state.cash, state.positions.values(), prices)

    def _credit_dividends(self, state: AccountState, trade_date: date) -> float:
        """把当天的**现金分红**计入账户现金，返回入账金额。

        为什么必须有这一步
        ------------------
        场外基金除息日 `unit_nav` 会下跌，但持有人的钱没少——那部分以现金
        分红发了出去。模拟仓原来只用净值估值，于是**把分红当成了亏损**：
        份额不变、净值下降、现金也不增加。

        实测（A 账户持有 009267，2024-03-22 起 5107 份）：
        持有期内 10 次分红、每份累计 0.0897 元，被当成亏损约 458 元
        （占该账户初始资金 2.29%）。更严重的是这些假跌会打进
        `peak_equity`/`drawdown`，**可能触发假止损**。

        Note:
            只对**场外基金**做（`dividends` 只在场外基金装载时构建）：
            场外基金用**单位净值**（unit_nav）估值，除息日净值下跌但钱以
            现金分红发了出去，必须补一笔现金才不被记成亏损。

            ETF / 交易所标的**不需要**这笔现金入账（M-13/M-14 结论）：
            `config.yaml` 的 `strategy.adjust: "qfq"`（前复权，`load_market_data`
            经 `adjust_for_asset` 选口径）已把分红/除权调整进价格序列——
            **qfq 价格已含分红**（其收益率即全收益），除息日不再有假跌，
            持仓按 qfq 估值已经反映了分红再投资；若再单独入账现金会
            **重复计算**分红。故这里只对场外基金入账，ETF 侧保持不计，
            与 README / config.yaml 的 qfq 声明一致。
        """
        if not self.market.dividends:
            return 0.0
        credited = 0.0
        for code, pos in state.positions.items():
            per_share = self.market.dividend(code, trade_date)
            if per_share <= 0 or pos.shares <= 0:
                continue
            amount = per_share * pos.shares
            state.cash += amount
            credited += amount
        if credited > 0:
            logger.debug(f"[模拟仓] {state.account_id} {trade_date} 分红入账 {credited:.2f} 元")
        return credited

    def _credit_cash_yield(self, state: AccountState, trade_date: date) -> float:
        """按配置给**现金余额**计提日度无风险收益（F12-3）。

        口径
        ----
        * 日利率 = ``cash_annual_yield / 252``（252 见 `CASH_YIELD_TRADING_DAYS`）。
        * 每个交易日按**当日计提前的现金余额**计提一次（隔夜现金收益），
          收益直接进 ``state.cash``，因此会反映在当日净值曲线、
          `sim_equity` 与 metrics 里（防守档现金也有收益，不再被算成择时能力）。
        * 这是**无风险收益的简化估算**：单利按日折算、不区分实际计息日历、
          不含税，仅用于「防守档现金也应计息」的对照，不承诺任何实盘收益。

        兼容性（回归底线）
        ------------------
        `simulation.cash_annual_yield` 默认 0.0。为保持历史回测结果
        **逐位一致**，当其为 0（或配置节缺字段 / 为 None / 为负）时本方法
        **完全不改动** `state.cash`（不执行任何浮点运算），直接返回 0.0。
        配置节由主代理添加；这里用 `getattr` 可选读取，缺字段时行为与旧版
        完全一致。

        Args:
            trade_date: 计提日（仅用于日志留痕）。

        Returns:
            当日计提金额（元）；未启用时为 0.0。
        """
        annual = float(getattr(self.settings.simulation, "cash_annual_yield", 0.0) or 0.0)
        daily_rate = annual / CASH_YIELD_TRADING_DAYS
        if daily_rate <= 0:
            return 0.0
        interest = state.cash * daily_rate
        state.cash += interest
        if interest > 0:
            logger.debug(
                f"[模拟仓] {state.account_id} {trade_date} 现金收益入账 {interest:.4f} 元"
                f"（年化 {annual:.4f}，估算）"
            )
        return interest

    # -- 订单执行 -----------------------------------------------------------

    def _execute(
        self, state: AccountState, decision: StrategyDecision, trade_date: date
    ) -> tuple[list[PlannedOrder], list[PlannedOrder]]:
        """把目标权重翻译成订单并成交。

        卖出优先于买入：先腾出现金，避免因为现金不足而买不进
        （真实交易里也是先卖后买）。
        """
        assert self.market is not None
        executed: list[PlannedOrder] = []
        skipped: list[PlannedOrder] = []

        equity = self._mark_to_market(state, trade_date)
        if equity <= 0:
            return executed, skipped

        # 调仓死区：权重偏离不足阈值就不动。
        # 没有死区的话，价格每波动一点就会产生"目标-当前"的微小差额，
        # 策略会被噪声驱动着不断买卖，交易成本白送给券商。
        band = abs(self.rebalance_band) * equity

        targets = dict(decision.targets)
        # 目标里没提到的持仓 -> 目标 0
        for code in state.positions:
            targets.setdefault(code, 0.0)

        # ---- 先卖 ---------------------------------------------------------
        for code, target_weight in list(targets.items()):
            pos = state.positions.get(code)
            if pos is None or pos.shares <= 0:
                continue
            price = self.market.price(code, trade_date)
            target_value = target_weight * equity
            current_value = pos.market_value(price)
            delta = current_value - target_value
            if delta <= band:  # 未超出死区，不值得交易
                continue
            shares_wanted = delta / (price or pos.cost_price or 1.0)
            snap = self.market.snapshot(code, trade_date)
            order = self.guard.plan_sell(
                code=code,
                shares_wanted=shares_wanted,
                snapshot=snap,
                sellable=pos.sellable,
                reason=_sell_reason(decision, code, shares_wanted, pos),
            )
            if not order.ok:
                skipped.append(order)
                continue
            self._fill_sell(state, pos, order, decision, trade_date)
            executed.append(order)

        # ---- 再买 ---------------------------------------------------------
        equity_after = self._mark_to_market(state, trade_date)
        for code, target_weight in targets.items():
            if target_weight <= 1e-9:
                continue
            price = self.market.price(code, trade_date)
            if price is None:
                skipped.append(
                    PlannedOrder(code=code, side="buy", shares=0.0, price=0.0, amount=0.0,
                                 reason=decision.reasons.get(code, ""),
                                 rejected_reason="当日无行情（停牌/未上市）")
                )
                continue
            pos = state.positions.get(code)
            current_value = pos.market_value(price) if pos else 0.0
            target_value = target_weight * equity_after
            delta = target_value - current_value
            if delta <= band:  # 未超出死区
                continue
            snap = self.market.snapshot(code, trade_date)
            order = self.guard.plan_buy(
                code=code,
                target_amount=delta,
                snapshot=snap,
                cash=state.cash,
                reason=decision.reasons.get(code, "调仓买入"),
            )
            if not order.ok:
                skipped.append(order)
                continue
            # M-18：`_fill_buy` 可能在**成交阶段**才发现现金不足
            # （预算按 commission_rate 预留、成交实收 fund_purchase_rate）。
            # 早先这里无条件 `executed.append(order)`，于是一笔 shares=0 的
            # "成交"落进 sim_trade，而 skipped_json 里没有——被拒订单从
            # 台账彻底消失，"被拒订单必须显式呈现"的主张在这条路径失效。
            if self._fill_buy(state, code, snap, order, decision, trade_date):
                executed.append(order)
            else:
                skipped.append(order)

        # 清掉零持仓
        for code in [c for c, p in state.positions.items() if p.shares <= 1e-9]:
            state.positions.pop(code, None)

        return executed, skipped

    # -- 条件单跟单（E 账户）-------------------------------------------------

    def _execute_advice(
        self, state: AccountState, trade_date: date
    ) -> tuple[list[PlannedOrder], list[PlannedOrder], str]:
        """按冻结的条件单推进一天：先出场 -> 再入场 -> 披露当日 T+1 拒单。

        与目标权重路径（`_execute`）的差别：
          * 买卖由**价格触发**决定，不是权重差，也**没有调仓死区**——
            条件单本来就是"到这个价才动"，再加死区会把触发单静默吞掉；
          * 成交价 = 触发价 / 跳空开盘价 / 止损价 / 止盈价，**不另叠滑点**；
          * 出场仍受 T+1、整手、涨跌停、停牌、现金约束，被拒原因逐条进台账。

        最后一段"当日 T+1 拒单"是刻意保留的诊断信号：当天触发买入、当天又打到
        止损，说明**止损给得太近**（策略短板），必须让它以拒单形式显式出现，
        而不是因为"出场先于入场"就悄悄消失。次日重新评估（真实条件单次日仍有效）。
        """
        assert self.market is not None
        orders = self._advice.get(state.account_id, [])
        if not orders:
            return [], [], "条件单跟单：暂无已采纳的条件单（等下一次推荐落库后自动冻结）"
        cfg = self.settings.simulation.advice_follow
        executed: list[PlannedOrder] = []
        skipped: list[PlannedOrder] = []
        notes: list[str] = []
        # `_fill_*` 需要一个决策对象作上下文；E 账户没有目标权重决策
        decision = StrategyDecision(trade_date=trade_date, targets={}, notes="条件单跟单")
        filled_today: list[AdviceOrder] = []

        # ---- ① 已持仓单据的出场（先腾出现金，与 _execute 的先卖后买一致）----
        for order in orders:
            if order.status != "filled":
                continue
            snap = self.market.snapshot(order.code, trade_date)
            pos = state.positions.get(order.code)
            if snap is None or pos is None or pos.shares <= 1e-9:
                continue  # 停牌/无持仓：维持状态，不推进持有天数
            if order.fill_date is not None and trade_date > order.fill_date:
                order.bars_held += 1
            high = float(snap.high if snap.high is not None else snap.close or 0.0)
            order.running_max = max(float(order.running_max or high), high)
            order.last_eval_date = trade_date
            self._advice_exit_pass(state, order, snap, trade_date, decision, executed, skipped, notes)

        # ---- ② 待触发单据的入场 ----
        equity = self._mark_to_market(state, trade_date)
        for order in orders:
            if order.status != "pending":
                continue
            snap = self.market.snapshot(order.code, trade_date)
            signal = entry_signal(order, snap, trade_date)
            order.last_eval_date = trade_date
            if signal.action == "wait":
                continue
            if signal.action == "expire":
                order.status = "expired"
                order.outcome = "not_filled"
                order.resolve_date = trade_date
                order.notes = _append_note(order.notes, signal.note)
                notes.append(f"{order.code} {signal.note}")
                continue
            if signal.action == "limit_reject":
                self._reject_advice(
                    order,
                    PlannedOrder(code=order.code, side="buy", shares=0.0,
                                 price=float(signal.price or 0.0), amount=0.0,
                                 reason="条件单入场", rejected_reason=signal.note),
                    skipped, notes,
                )
                continue

            held = len(state.snapshot_positions())
            if held >= int(cfg.max_positions):
                self._reject_advice(
                    order,
                    PlannedOrder(code=order.code, side="buy", shares=0.0,
                                 price=float(signal.price or 0.0), amount=0.0,
                                 reason="条件单入场",
                                 rejected_reason=f"持仓数上限 {cfg.max_positions}：已持有 {held} 个标的"),
                    skipped, notes,
                )
                continue
            target, why = size_target(order, equity=equity, cash=state.cash, cfg=cfg)
            if why:
                self._reject_advice(
                    order,
                    PlannedOrder(code=order.code, side="buy", shares=0.0,
                                 price=float(signal.price or 0.0), amount=0.0,
                                 reason="条件单入场", rejected_reason=why),
                    skipped, notes,
                )
                continue
            planned = self._advice_guard.plan_buy(
                code=order.code, target_amount=target, snapshot=snap, cash=state.cash,
                reason=f"条件单触发：{signal.note}", reference_price=signal.price,
            )
            if not planned.ok:
                self._reject_advice(order, planned, skipped, notes)
                continue
            fee = self._fill_buy(
                state, order.code, snap, planned, decision, trade_date,
                reference_price=signal.price, costs=self._advice_costs,
            )
            if fee is None:
                self._reject_advice(order, planned, skipped, notes)
                continue
            order.status = "filled"
            order.fill_date = trade_date
            order.fill_price = float(planned.price)
            order.filled_shares = float(planned.shares)
            order.cost_basis = fee.gross + fee.total
            order.fees = fee.total
            order.target_amount = target
            order.remaining_fraction = 1.0
            order.tier = 0
            order.bars_held = 0
            order.running_max = max(
                float(snap.high if snap and snap.high is not None else planned.price),
                float(planned.price),
            )
            order.notes = _append_note(order.notes, signal.note)
            executed.append(planned)
            filled_today.append(order)
            notes.append(
                f"{order.code} {signal.note}；买 {planned.shares:g} 份 @ {planned.price:g}"
                f"（目标 {target:.0f} 元）"
            )
            equity = self._mark_to_market(state, trade_date)

        # ---- ③ 当日买入又当日触发出场：T+1 卖不掉，显式记拒单 ----
        for order in filled_today:
            if order.status != "filled":
                continue
            snap = self.market.snapshot(order.code, trade_date)
            self._advice_exit_pass(state, order, snap, trade_date, decision, executed, skipped, notes)

        # 清掉零持仓（与 _execute 一致）
        for code in [c for c, p in state.positions.items() if p.shares <= 1e-9]:
            state.positions.pop(code, None)
        return executed, skipped, "；".join(notes)

    def _advice_exit_pass(
        self,
        state: AccountState,
        order: AdviceOrder,
        snap: MarketSnapshot | None,
        trade_date: date,
        decision: StrategyDecision,
        executed: list[PlannedOrder],
        skipped: list[PlannedOrder],
        notes: list[str],
    ) -> None:
        """评估并执行一张已成交单的出场（逐档止盈允许同日连穿多档）。"""
        pos = state.positions.get(order.code)
        if pos is None or pos.shares <= 1e-9:
            return
        # 循环上限 = 档数 + 1：每档成交后 tier 前进，止损/吊灯/时间止损直接平仓，
        # 不会无限循环（被拒时立即退出，次日重新评估）。
        for _ in range(len(order.tiers) + 1):
            signal = exit_signal(order, snap)
            if signal.kind == "hold":
                return
            shares_wanted = (
                order.filled_shares * signal.fraction if signal.kind == "tier" else pos.shares
            )
            planned = self._advice_guard.plan_sell(
                code=order.code, shares_wanted=shares_wanted, snapshot=snap,
                sellable=pos.sellable, reason=signal.note, reference_price=signal.price,
            )
            if not planned.ok:
                self._reject_advice(order, planned, skipped, notes)
                return
            fee = self._fill_sell(
                state, pos, planned, decision, trade_date,
                reference_price=signal.price, costs=self._advice_costs,
            )
            executed.append(planned)
            self._settle_advice_sell(order, planned, fee, signal.kind, signal.stop_after,
                                     signal.tier_index, trade_date, pos)
            notes.append(f"{order.code} {signal.note}；卖 {planned.shares:g} 份 @ {planned.price:g}")
            if order.status != "filled" or pos.shares <= 1e-9:
                return

    def _settle_advice_sell(
        self,
        order: AdviceOrder,
        planned: PlannedOrder,
        fee: FeeBreakdown,
        kind: str,
        stop_after: float | None,
        tier_index: int | None,
        trade_date: date,
        pos: SimPositionState,
    ) -> None:
        """按**真实现金流**记账：净回款 − 对应比例的买入成本 = 已实现盈亏。

        不用追踪报告那种"分档加权等效结算价"——模拟仓有真实成交与费用流水，
        等效价只是为了复用回放的扣费口径，这里不需要。
        """
        initial = float(order.filled_shares or 0.0)
        portion = float(planned.shares) / initial if initial > 0 else 1.0
        cost_part = float(order.cost_basis or 0.0) * portion
        order.realized_amount = float(order.realized_amount or 0.0) + (fee.gross - fee.total) - cost_part
        order.fees = float(order.fees or 0.0) + fee.total
        order.remaining_fraction = max(0.0, float(order.remaining_fraction) - portion)
        order.resolve_date = trade_date
        order.resolve_price = float(planned.price)
        if kind == "tier":
            order.tier = int(tier_index if tier_index is not None else order.tier) + 1
            if stop_after and stop_after > 0:
                order.effective_stop = float(stop_after)
        if pos.shares <= 1e-9 or order.remaining_fraction <= 1e-6:
            order.status = "closed"
            order.remaining_fraction = 0.0
            order.outcome = EXIT_OUTCOMES.get(kind, "stopped")
            basis = float(order.cost_basis or 0.0)
            order.realized_pct = float(order.realized_amount or 0.0) / basis if basis > 1e-9 else None

    def _reject_advice(
        self,
        order: AdviceOrder,
        planned: PlannedOrder,
        skipped: list[PlannedOrder],
        notes: list[str],
    ) -> None:
        """拒单必须显式记账：单据计数 + 台账 skipped_json（诊断分类的原料）。"""
        order.reject_count += 1
        order.last_reject_reason = planned.rejected_reason
        skipped.append(planned)
        notes.append(f"{order.code} 被拒：{planned.rejected_reason}")

    def _fill_buy(
        self,
        state: AccountState,
        code: str,
        snap: MarketSnapshot | None,
        order: PlannedOrder,
        decision: StrategyDecision,
        trade_date: date,
        *,
        reference_price: float | None = None,
        costs: TradingCostSettings | None = None,
    ) -> FeeBreakdown | None:
        """成交一笔买入。返回费用明细；**None = 成交阶段被拒**（M-18）。

        调用方必须根据返回值决定把 order 放进 `executed` 还是 `skipped`——
        放进 executed 的订单会被当成"成交"落进 sim_trade。

        Args:
            reference_price: 成交价覆盖（条件单用触发价/跳空开盘价）。
                None = 当日收盘价，与历史行为逐位一致。
            costs: 成本模型覆盖（条件单用零滑点副本）。None = `self.costs`。
        """
        from app.sim.broker import compute_fees, fund_share_class

        costs = costs or self.costs
        reference = reference_price or (snap.close if snap and snap.close else order.price)
        fill_price, fee = compute_fees(
            side="buy", price=reference, shares=order.shares,
            asset_type=snap.asset_type if snap else "etf", costs=costs,
            share_class=fund_share_class(snap.name if snap else code),
        )
        cost = fee.gross + fee.total
        if cost > state.cash + 1e-6:
            order.shares = 0.0
            order.amount = 0.0
            order.rejected_reason = f"现金不足（需 {cost:.2f}，有 {state.cash:.2f}）"
            return None

        state.cash -= cost
        pos = state.positions.get(code)
        if pos is None:
            pos = SimPositionState(
                code=code,
                name=(self.market.names.get(code, code) if self.market else code),
                asset_type=snap.asset_type if snap else "etf",
                shares=0.0,
                sellable=0.0,
                cost_price=fill_price,
                open_date=trade_date,
                highest_price=fill_price,
            )
            state.positions[code] = pos
        total_shares = pos.shares + order.shares
        pos.cost_price = (pos.cost_price * pos.shares + cost) / total_shares if total_shares > 0 else fill_price
        pos.shares = total_shares
        pos.sellable = max(0.0, pos.sellable)  # 今天买的不可卖
        pos.highest_price = max(pos.highest_price or fill_price, fill_price)
        if pos.open_date is None:
            pos.open_date = trade_date
        # L-6：记录买入批次，赎回时按每批持有期分别计费。
        pos.lots.append((trade_date, float(order.shares)))

        order.price = fill_price
        order.amount = fee.gross
        self._record_trade(
            state, trade_date, code, "buy", fill_price, order.shares, fee,
            reason=order.reason, regime=state.regime, pnl=None,
        )
        return fee

    def _fill_sell(
        self,
        state: AccountState,
        pos: SimPositionState,
        order: PlannedOrder,
        decision: StrategyDecision,
        trade_date: date,
        *,
        reference_price: float | None = None,
        costs: TradingCostSettings | None = None,
    ) -> FeeBreakdown:
        """成交一笔卖出，返回费用明细（条件单据此按真实现金流记已实现盈亏）。

        `reference_price` / `costs` 的含义同 `_fill_buy`；都不传时行为与历史逐位一致。
        """
        from app.sim.broker import compute_fees, fund_share_class

        costs = costs or self.costs
        snap = self.market.snapshot(pos.code, trade_date) if self.market else None
        reference = reference_price or (snap.close if snap and snap.close else order.price)
        # 场外基金赎回费按**持有期**决定（持够久免费）。用建仓日算持有自然日数，
        # 不做这一步就会一直按短期费率扣，把长期持有算得过贵。
        holding_days: int | None = None
        if pos.asset_type == "fund" and pos.open_date is not None:
            holding_days = (trade_date - pos.open_date).days
        if pos.asset_type == "fund" and pos.lots:
            # L-6：按 FIFO 批次分别计算赎回费。早先统一用最早建仓日，
            # 分批买入后新批次不足 30 天也被当成早已满期而免赎回费。
            fill_price = reference
            # gross 必须从 0 开始、由各批次累加。早先先赋了「全额」再累加
            # 各批次（批次之和又等于全额）→ gross 翻倍、卖出回款近乎翻倍。
            # ETF 没有 lots、不走本分支，所以只有场外基金账户暴露（2026-11-13 修）。
            fee = FeeBreakdown()
            for portion, days in pos.take_lots(order.shares, trade_date):
                _, part = compute_fees(
                    side="sell", price=reference, shares=portion,
                    asset_type="fund", costs=costs,
                    holding_days=days, share_class=fund_share_class(pos.name),
                )
                fee.gross += part.gross
                fee.commission += part.commission
                fee.stamp_tax += part.stamp_tax
                fee.transfer_fee += part.transfer_fee
                fee.slippage_cost += part.slippage_cost
        else:
            fill_price, fee = compute_fees(
                side="sell", price=reference, shares=order.shares,
                asset_type=pos.asset_type, costs=costs,
                holding_days=holding_days, share_class=fund_share_class(pos.name),
            )
        proceeds = fee.gross - fee.total
        pnl = (fill_price - pos.cost_price) * order.shares - fee.total

        state.cash += proceeds
        pos.shares -= order.shares
        pos.sellable = max(0.0, pos.sellable - order.shares)
        if pos.shares <= 1e-9:
            state.positions.pop(pos.code, None)

        order.price = fill_price
        order.amount = fee.gross
        self._record_trade(
            state, trade_date, pos.code, "sell", fill_price, order.shares, fee,
            reason=order.reason, regime=state.regime, pnl=pnl,
        )
        return fee

    def _record_trade(
        self,
        state: AccountState,
        trade_date: date,
        code: str,
        side: str,
        price: float,
        shares: float,
        fee: Any,
        *,
        reason: str,
        regime: str,
        pnl: float | None,
    ) -> None:
        """把成交记进内存台账（落库在 persist 阶段统一做）。"""
        self._trades_buffer.setdefault(state.account_id, []).append(
            {
                "account_id": state.account_id,
                "trade_date": trade_date,
                "code": code,
                "name": (self.market.names.get(code, "") if self.market else ""),
                "side": side,
                "price": round(price, 6),
                "shares": round(shares, 6),
                "amount": round(fee.gross, 6),
                "commission": round(fee.commission, 6),
                "stamp_tax": round(fee.stamp_tax, 6),
                "transfer_fee": round(fee.transfer_fee, 6),
                "total_fee": round(fee.total, 6),
                "pnl": None if pnl is None else round(pnl, 6),
                "reason": reason,
                "regime": regime,
            }
        )

    # -- 批量运行 -----------------------------------------------------------

    def run(
        self,
        account_id: str,
        days: Sequence[date],
        *,
        persist: bool = True,
        on_day: Callable[[DayResult], None] | None = None,
        on_before_day: Callable[[date], None] | None = None,
    ) -> RunReport:
        """按交易日序列运行一个账户。

        Args:
            on_before_day: 每个交易日 `step()` **之前**回调。条件单跟单账户用它
                逐日采纳推荐——采纳必须发生在推进之前，且去重要按当天的在挂
                单据判定（一次性全采纳会把历史上同一标的的后续推荐全判成重复）。
        """
        state = self.accounts[account_id]
        strategy = self._strategies[account_id]
        report = RunReport(
            account_id=account_id,
            strategy=state.strategy_name,
            initial_cash=state.initial_cash,
        )
        # **每次 run 都从空缓冲区开始**。
        # 早先 `_trades_buffer` 是类属性（跨实例共享）且从不清空，
        # 于是同一引擎连续 run 两次会累加（实测 22 笔 -> 40 笔），
        # 而费用占比/换手率/胜率都来自这张表 —— 数字会翻倍。
        self._trades_buffer[account_id] = []

        for day in days:
            if on_before_day is not None:
                on_before_day(day)
            # 状态切换时给策略一次调整参数的机会（"与时俱进"的落点）
            result = self.step(account_id, day)
            if result.decision is not None and not result.decision.adaptations:
                pass
            report.days += 1
            report.regime_counts[result.regime] = report.regime_counts.get(result.regime, 0) + 1
            if report.start is None:
                report.start = day
            report.end = day
            if persist:
                self._persist_day(result)
            if on_day is not None:
                on_day(result)

        # L-33：只统计**当前账户**的缓冲。早先 sum 所有账户，persist=False
        # 时其他账户的残留成交会把本账户的 trades 计数抬高。
        report.trades = len(self._trades_buffer.get(account_id, []))
        report.final_equity = self._mark_to_market(state, report.end) if report.end else state.cash
        if persist:
            self._persist_account(state, strategy)
        return report

    # -- 落库 ---------------------------------------------------------------

    def _persist_day(self, result: DayResult) -> None:
        engine = get_engine(self.settings)
        decision = result.decision
        with transaction(engine) as conn:
            conn.execute(
                sim_decision.delete().where(
                    (sim_decision.c.account_id == result.account_id)
                    & (sim_decision.c.trade_date == result.trade_date)
                )
            )
            upsert(
                sim_decision,
                [
                    {
                        "account_id": result.account_id,
                        "trade_date": result.trade_date,
                        "regime": result.regime,
                        "target_json": json.dumps(decision.targets, ensure_ascii=False) if decision else None,
                        "orders_json": json.dumps(
                            [{"code": o.code, "side": o.side, "shares": o.shares, "price": o.price,
                              "amount": o.amount, "reason": o.reason} for o in result.orders],
                            ensure_ascii=False,
                        ),
                        "skipped_json": json.dumps(
                            [{"code": o.code, "side": o.side, "reason": o.rejected_reason}
                             for o in result.skipped],
                            ensure_ascii=False,
                        ),
                        "equity": result.equity,
                        "drawdown": result.drawdown,
                        "notes": _decision_notes(decision, result.notes),
                    }
                ],
                ["account_id", "trade_date"],
                conn=conn,
            )
            upsert(
                sim_equity,
                [
                    {
                        "account_id": result.account_id,
                        "trade_date": result.trade_date,
                        "cash": self.accounts[result.account_id].cash,
                        "market_value": result.equity - self.accounts[result.account_id].cash,
                        "equity": result.equity,
                        "drawdown": result.drawdown,
                        "position_count": len(self.accounts[result.account_id].snapshot_positions()),
                        # ADR-5：逐日分红入账，单位净值口径 = 权益 − 累计分红（020）
                        "dividend_credited": result.dividend_credited,
                    }
                ],
                ["account_id", "trade_date"],
                conn=conn,
            )
            # E 账户：条件单状态与决策/净值**同一个事务**落库。
            # 分两个事务会出现"成交落了、单据状态没落"的半截状态，
            # 跨进程续跑时那张单会被当成从未成交而重复下单。
            if self.accounts[result.account_id].strategy_name == ADVICE_STRATEGY:
                persist_orders(
                    self.settings,
                    result.account_id,
                    self._advice.get(result.account_id, []),
                    conn=conn,
                )

    def _persist_account(self, state: AccountState, strategy: Any) -> None:
        """把账户与持仓快照落库（水位 + 可续跑状态）。"""
        engine = get_engine(self.settings)
        with transaction(engine) as conn:
            upsert(
                sim_account,
                [
                    {
                        "id": state.account_id,
                        "name": state.name,
                        "strategy": state.strategy_name,
                        "initial_cash": state.initial_cash,
                        "cash": state.cash,
                        "last_settle_date": state.last_settle_date,
                        "equity": state.equity,
                        "peak_equity": state.peak_equity,
                        "status": "active",
                        "params_json": json.dumps(strategy.params, ensure_ascii=False),
                        "regime": state.regime,
                        "universe_json": state.universe_json or None,
                    }
                ],
                ["id"],
                conn=conn,
            )
            conn.execute(sim_position.delete().where(sim_position.c.account_id == state.account_id))
            rows = [
                {
                    "account_id": state.account_id,
                    "code": pos.code,
                    "name": pos.name,
                    "asset_type": pos.asset_type,
                    "shares": pos.shares,
                    "sellable": pos.sellable,
                    "cost_price": pos.cost_price,
                    "open_date": pos.open_date,
                    "highest_price": pos.highest_price,
                    "lots_json": lots_to_json(pos.lots),
                }
                for pos in state.snapshot_positions()
            ]
            if rows:
                upsert(sim_position, rows, ["account_id", "code"], conn=conn)

        trades = self._trades_buffer.pop(state.account_id, [])
        if trades:
            with transaction(engine) as conn:
                for chunk in _chunks(trades, 500):
                    conn.execute(sim_trade.insert(), chunk)


def _sell_reason(
    decision: StrategyDecision, code: str, shares_wanted: float, pos: SimPositionState
) -> str:
    """给卖出单选一句**说得通**的理由。

    为什么需要这个函数
    ------------------
    策略在 `decision.reasons[code]` 里给的是"这只标的**为什么进/出目标组合**"，
    而引擎可能因为**持仓漂移超过死区**去卖出——这时策略那句话可能完全不是
    卖出理由。实测 `trend-guard` 在非调仓日把持仓标的目标权重设为当前权重，
    原因写「持有中（未到调仓日，不重新论证趋势）」；但价格一跌，
    实际权重偏离超过死区，引擎就去卖——于是台账里出现：

        sell 009267 ... 理由「MA60 > MA120，价格在上方」（这是**买入**理由）

    这种记录会让用户以为策略自相矛盾。这里做两件事：
      ① 策略明确给了退出理由（含"退出/清仓/止损/减仓"等字样）时直接用；
      ② 否则按**实际动作**生成实话：全部卖掉叫"清仓"，
         部分卖掉叫"减仓"，并说明是权重偏离触发的。
    """
    strategy_reason = (decision.reasons.get(code) or "").strip()
    exit_words = ("退出", "清仓", "止损", "减仓", "止盈", "卖出", "失效")
    if strategy_reason and any(word in strategy_reason for word in exit_words):
        return strategy_reason

    total = pos.shares
    is_full = total > 0 and shares_wanted >= total - 1e-9
    action = "清仓" if is_full else "减仓"
    tail = f"（{strategy_reason}）" if strategy_reason else ""
    return f"权重偏离死区触发{action}，目标已调低{tail}"


def _append_note(existing: str, extra: str) -> str:
    """把一句说明追加到单据 notes（保留采纳时写下的假设与退化说明）。"""
    if not extra:
        return existing
    return f"{existing}；{extra}" if existing else extra


def _decision_notes(decision: StrategyDecision | None, fallback: str) -> str:
    if decision is None:
        return fallback
    parts = [fallback]
    if decision.adaptations:
        why = decision.adaptations.get("why")
        parts.append(f"【自适应】{decision.adaptations.get('regime_label', '')}：{why or ''}")
    if decision.force_flat:
        parts.append("【风控】触发强制清仓")
    return " ".join(p for p in parts if p)


def _chunks(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


__all__ = [
    "MarketData",
    "load_market_data",
    "AccountState",
    "DayResult",
    "RunReport",
    "SimEngine",
]
