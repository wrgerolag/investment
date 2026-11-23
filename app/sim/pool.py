"""标的池：从全市场股票池 / 基金池里冻结出一份「可交易候选集」。

为什么需要这一层
----------------
2026-11 之前，模拟仓的 universe 直接写在 config.yaml 里（每户 2-3 只 ETF）。
策略本身**早就会在 universe 内排序选标的**（`dual_momentum` 按动量取
top_n，`trend_guard` 按趋势确认取前几名），缺的不是选股逻辑，而是
「池子」——账户从来没拿到过全市场候选。这里把池子的构建从策略里拆出来：

    universe 表（全市场清单） + daily_bars / fund_nav（行情）
        --按存续期、可交易性过滤（size=0 时不做流动性截断）--> 冻结的候选池
        --写进 sim_account.universe_json--> 引擎按它限制可交易集合

三条硬约束
----------
1. **不看未来**：过滤与排序只用到 ``as_of`` 当日及之前的数据。
   ``size > 0`` 时按近 N 个交易日**成交额均值**截断，不用历史收益；
   ``size = 0``（生产 S/F 的口径）不做流动性截断，只剔不可交易标的，
   选谁交给策略自己的动量排序。
2. **不静默降级**：选不出任何标的就抛 :class:`PoolError`。
   绝不能退回「全部已装载行情」：`engine._build_context` 在 universe
   为空时就是这么兜底的，那会让策略把基准指数、别的账户的标的当成
   可买对象。
3. **冻结**：``as_of`` 一旦确定就落进 ``universe_json``，之后不再随
   行情漂移。否则同一账户的「历史」会被悄悄改写，120 天前向记录作废。

口径说明
--------
* 股票池：``daily_bars.asset_type = 'stock'``；``size=0`` 时保留全部
  可交易标的（有行情、上市够久、最近 10 个交易日未停牌、非 ST/退）。
* 基金池：场内 ETF（``asset_type = 'etf'``，有日线）在前；
  场外基金（``asset_type = 'fund'``，走 ``fund_nav``）默认不占槽位，
  需要时用 ``otc_slots`` 显式给名额——场外基金全库只有 67 只有净值序列。
* **代码重码**：000016 / 000411 / 000960 同时是股票与场外基金代码，
  引擎行情字典以 code 为键，无法同时装载两份，构建基金池时会把它们
  从场外槽位剔除（``stats.otc_collisions``）。
* ``min_bars`` 用候选标的截至 as_of 的真实日线条数（不是 universe 的
  ``bars_5y``：后者对 ETF/场外基金基本为空）。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import bindparam, text

from app.config import AppSettings, normalize_code
from app.db import get_engine, read_df

#: 支持的池子类型
POOL_SOURCES = ("stock", "fund", "mixed")

#: 每种池子从 universe 里取哪些 asset_type
_SOURCE_TYPES: dict[str, tuple[str, ...]] = {
    "stock": ("stock",),
    "fund": ("etf", "fund"),
    "mixed": ("stock", "etf", "fund"),
}

#: 冻结前用多少个交易日判断「还在正常交易」（停牌过滤）
_ACTIVE_LOOKBACK_DAYS = 10


class PoolError(RuntimeError):
    """候选池构建失败（选不出标的 / 配置非法）。

    刻意不继承 ValueError：调用方需要把「池子坏了」和「参数写错了」
    分开处理，且池子失败必须中断运行，不能静默降级成「不限标的」。
    """


def _as_date(value: Any) -> date | None:
    """把 str / datetime / date 统一成 date。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


@dataclass
class PoolSpec:
    """一次候选池的构建参数（会原样冻结进 universe_json，便于复现）。"""

    #: stock（股票池）/ fund（基金池）/ mixed（股票+场内基金）
    source: str = "stock"
    #: 最终保留多少只；0 = 全市场（只做可交易性过滤，不按流动性截断）
    size: int = 40
    #: 冻结日；None 表示「用最新行情日」（不建议：会让池子随运行漂移）
    as_of: date | None = None
    #: 至少要有多少根日线（截至 as_of）
    min_bars: int = 250
    #: 上市/成立至少多少自然日（用首根日线近似，universe.listing_date 不可靠）
    min_listing_days: int = 365
    #: 近 liquidity_window 日平均成交额下限（元；场外基金不适用）
    min_amount: float = 1e7
    #: 单一 category 最多留几只（0 = 不限）
    per_category_cap: int = 0
    #: 只保留这些 category（空 = 不限）
    categories: tuple[str, ...] = ()
    #: 是否剔除 ST / 退市整理（按名称，universe.status 之外再兜一层）
    exclude_st: bool = True
    #: 流动性窗口（交易日）
    liquidity_window: int = 20
    #: 场外基金槽位（仅 fund / mixed 生效；0 = 不要场外基金）
    otc_slots: int = 0

    def __post_init__(self) -> None:
        self.source = str(self.source or "stock").strip().lower()
        if self.source not in POOL_SOURCES:
            raise PoolError(
                f"pool.source 必须是 {'/'.join(POOL_SOURCES)} 之一，收到 {self.source!r}"
            )
        self.size = int(self.size)
        if not 0 <= self.size <= 20000:
            raise PoolError(f"pool.size 必须在 0-20000 之间（0 = 全市场），收到 {self.size}")
        self.min_bars = max(0, int(self.min_bars))
        self.min_listing_days = max(0, int(self.min_listing_days))
        self.min_amount = max(0.0, float(self.min_amount))
        self.per_category_cap = max(0, int(self.per_category_cap))
        self.liquidity_window = max(1, int(self.liquidity_window))
        self.otc_slots = max(0, int(self.otc_slots))
        if self.otc_slots and self.source not in ("fund", "mixed"):
            # 股票池里配场外基金槽位是配置错误，不要静默忽略
            raise PoolError("otc_slots 只对 pool.source=fund/mixed 有意义")
        self.categories = tuple(str(c) for c in (self.categories or ()) if str(c))
        self.as_of = _as_date(self.as_of)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> PoolSpec:
        """从 config.yaml 的 ``pool:`` 字典构造；未知字段直接报错（防拼写错误）。"""
        raw = dict(data or {})
        allowed = {
            "source",
            "size",
            "as_of",
            "min_bars",
            "min_listing_days",
            "min_amount",
            "per_category_cap",
            "categories",
            "exclude_st",
            "liquidity_window",
            "otc_slots",
        }
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise PoolError(f"pool 配置里有未知字段：{', '.join(unknown)}")
        return cls(**raw)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "size": self.size,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "min_bars": self.min_bars,
            "min_listing_days": self.min_listing_days,
            "min_amount": self.min_amount,
            "per_category_cap": self.per_category_cap,
            "categories": list(self.categories),
            "exclude_st": self.exclude_st,
            "liquidity_window": self.liquidity_window,
            "otc_slots": self.otc_slots,
        }

    def resolve_as_of(self, settings: AppSettings | None = None) -> date:
        """冻结日：显式指定 > 最新行情日 > 今天。"""
        if self.as_of is not None:
            return self.as_of
        if settings is not None:
            try:
                frame = read_df(
                    text("SELECT MAX(trade_date) AS d FROM daily_bars"),
                    engine=get_engine(settings),
                )
                value = frame["d"].iloc[0] if not frame.empty else None
                if value is not None:
                    return _as_date(value) or date.today()
            except Exception as exc:  # noqa: BLE001 - 没有行情库时退回今天
                logger.warning(f"[标的池] 取最新行情日失败，退回今天：{exc}")
        return date.today()


@dataclass
class PoolMember:
    """池成员（含 UI 展示需要的名称/类型/流动性）。"""

    code: str
    name: str = ""
    asset_type: str = "stock"
    category: str | None = None
    amount_avg: float = 0.0
    bars: int = 0
    first_date: date | None = None
    last_date: date | None = None
    #: bars（交易所日线）/ nav（场外基金净值）
    source: str = "bars"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "asset_type": self.asset_type,
            "category": self.category,
            "amount_avg": round(float(self.amount_avg), 2),
            "bars": int(self.bars),
            "first_date": self.first_date.isoformat() if self.first_date else None,
            "last_date": self.last_date.isoformat() if self.last_date else None,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PoolMember:
        return cls(
            code=str(data["code"]),
            name=str(data.get("name") or ""),
            asset_type=str(data.get("asset_type") or "stock"),
            category=(str(data["category"]) if data.get("category") else None),
            amount_avg=float(data.get("amount_avg") or 0.0),
            bars=int(data.get("bars") or 0),
            first_date=_as_date(data.get("first_date")),
            last_date=_as_date(data.get("last_date")),
            source=str(data.get("source") or "bars"),
        )


@dataclass
class PoolResult:
    """冻结后的候选池。``to_json`` 即 sim_account.universe_json 的内容。"""

    codes: list[str]
    members: list[PoolMember]
    spec: PoolSpec
    as_of: date
    stats: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.codes = [normalize_code(c) for c in self.codes]

    def asset_types(self) -> dict[str, str]:
        """code -> asset_type，引擎装载行情时直接用它，不再 resolve_asset_type 猜。"""
        return {m.code: m.asset_type for m in self.members}

    def member(self, code: str) -> PoolMember | None:
        wanted = normalize_code(code)
        for item in self.members:
            if item.code == wanted:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "as_of": self.as_of.isoformat(),
            "spec": self.spec.to_dict(),
            "codes": list(self.codes),
            "asset_types": self.asset_types(),
            "members": [m.to_dict() for m in self.members],
            "stats": dict(self.stats),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PoolResult:
        payload = dict(data)
        spec = PoolSpec.from_dict(payload.get("spec") or {})
        as_of = _as_date(payload.get("as_of")) or date.today()
        members = [PoolMember.from_dict(m) for m in (payload.get("members") or [])]
        codes = [str(c) for c in (payload.get("codes") or [m.code for m in members])]
        return cls(
            codes=codes,
            members=members,
            spec=spec,
            as_of=as_of,
            stats=dict(payload.get("stats") or {}),
        )

    @classmethod
    def from_json(cls, raw: str | dict[str, Any] | None) -> PoolResult | None:
        if not raw:
            return None
        if isinstance(raw, str):
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                return None
        else:
            payload = raw
        if not isinstance(payload, dict) or not payload.get("codes"):
            return None
        return cls.from_dict(payload)


def _trading_day_before(engine: Any, as_of: date, count: int) -> date | None:
    """as_of 之前第 count 个交易日（含日历缺失时返回 None，由调用方兜底）。"""
    if count <= 0:
        return as_of
    try:
        frame = read_df(
            text(
                """
                SELECT trade_date FROM trade_calendar
                WHERE is_open AND trade_date < :as_of
                ORDER BY trade_date DESC
                LIMIT :count
                """
            ),
            {"as_of": as_of, "count": int(count)},
            engine=engine,
        )
    except Exception:  # noqa: BLE001 - 日历表不存在时退回自然日
        return None
    if len(frame) < count:
        return None
    return _as_date(frame["trade_date"].iloc[-1])


def _load_universe(engine: Any, types: Iterable[str], spec: PoolSpec) -> list[dict[str, Any]]:
    """universe 里可参与选池的清单（不含量化过滤）。"""
    stmt = text(
        """
        SELECT code, name, asset_type, category, status
        FROM universe
        WHERE asset_type IN :types AND tradable = true
        """
    ).bindparams(bindparam("types", expanding=True))
    frame = read_df(stmt, {"types": list(types)}, engine=engine)
    rows: list[dict[str, Any]] = []
    wanted = set(spec.categories)
    for row in frame.to_dict("records"):
        code = normalize_code(row["code"])
        name = str(row.get("name") or "")
        if not code:
            continue
        if str(row.get("status") or "active") != "active":
            continue
        if spec.exclude_st and ("ST" in name.upper() or "退" in name):
            continue
        category = str(row["category"]) if row.get("category") else None
        if wanted and (category or "") not in wanted:
            continue
        rows.append(
            {
                "code": code,
                "name": name,
                "asset_type": str(row.get("asset_type") or ""),
                "category": category,
            }
        )
    return rows


def _load_liquidity(
    engine: Any, as_of: date, window_start: date, types: Iterable[str]
) -> dict[tuple[str, str], dict[str, Any]]:
    """近 window_start..as_of 的日均成交额（股票/ETF）。

    返回键是 **(code, asset_type)** 而不是 code：A 股与基金代码空间重码，
    同一个 6 位代码可能在 daily_bars 里同时是股票和 ETF；只有带上
    asset_type 才能保证引擎按正确的表装载行情（engine.load_market_data
    用 (code -> asset_type) 决定读 daily_bars 还是 fund_nav）。
    """
    stmt = text(
        """
        SELECT code, asset_type, AVG(amount) AS amount_avg, COUNT(amount) AS bars,
               MAX(trade_date) AS last_date
        FROM daily_bars
        WHERE trade_date BETWEEN :window_start AND :as_of
          AND asset_type IN :types
          AND amount IS NOT NULL
        GROUP BY code, asset_type
        """
    ).bindparams(bindparam("types", expanding=True))
    frame = read_df(
        stmt,
        {"window_start": window_start, "as_of": as_of, "types": list(types)},
        engine=engine,
    )
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in frame.to_dict("records"):
        key = (normalize_code(row["code"]), str(row.get("asset_type") or ""))
        out[key] = {
            "amount_avg": float(row.get("amount_avg") or 0.0),
            "bars": int(row.get("bars") or 0),
            "last_date": _as_date(row.get("last_date")),
        }
    return out


def _load_bar_detail(engine: Any, codes: list[str], as_of: date) -> dict[tuple[str, str], dict[str, Any]]:
    """候选标的的日线条数/首末日期（用真实行情，不依赖 universe.bars_5y）。"""
    if not codes:
        return {}
    stmt = text(
        """
        SELECT code, asset_type, COUNT(*) AS bars, MIN(trade_date) AS first_date,
               MAX(trade_date) AS last_date
        FROM daily_bars
        WHERE code IN :codes AND trade_date <= :as_of
        GROUP BY code, asset_type
        """
    ).bindparams(bindparam("codes", expanding=True))
    frame = read_df(stmt, {"codes": codes, "as_of": as_of}, engine=engine)
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in frame.to_dict("records"):
        key = (normalize_code(row["code"]), str(row.get("asset_type") or ""))
        out[key] = {
            "bars": int(row.get("bars") or 0),
            "first_date": _as_date(row.get("first_date")),
            "last_date": _as_date(row.get("last_date")),
        }
    return out


def _load_otc_funds(engine: Any, as_of: date, spec: PoolSpec) -> list[dict[str, Any]]:
    """场外基金：按净值条数排序（没有成交额，用存续长度近似可投性）。"""
    try:
        frame = read_df(
            text(
                """
                SELECT code, COUNT(*) AS bars, MIN(nav_date) AS first_date, MAX(nav_date) AS last_date
                FROM fund_nav
                WHERE nav_date <= :as_of AND unit_nav IS NOT NULL
                GROUP BY code
                """
            ),
            {"as_of": as_of},
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001 - 没有场外净值时基金池只用 ETF
        logger.warning(f"[标的池] 读取 fund_nav 失败，场外基金槽位留空：{exc}")
        return []
    rows = []
    for row in frame.to_dict("records"):
        bars = int(row.get("bars") or 0)
        if bars < spec.min_bars:
            continue
        rows.append(
            {
                "code": normalize_code(row["code"]),
                "bars": bars,
                "first_date": _as_date(row.get("first_date")),
                "last_date": _as_date(row.get("last_date")),
            }
        )
    rows.sort(key=lambda r: (-r["bars"], r["code"]))
    return rows


def _stock_codes(engine: Any, codes: Iterable[str]) -> set[str]:
    """这些代码里，哪些同时是股票（用于剔除场外基金与股票的重码）。

    只查代码维度、不查价格：同一 6 位数字在 A 股基金/股票两个命名空间
    同时存在是合法数据，但引擎的行情字典只有 code 一个键。
    """
    wanted = sorted({normalize_code(c) for c in codes if c})
    if not wanted:
        return set()
    try:
        frame = read_df(
            text(
                """
                SELECT DISTINCT code FROM daily_bars
                WHERE asset_type = 'stock' AND code = ANY(:codes)
                """
            ),
            {"codes": wanted},
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001 - 查不到就按「不重码」处理，不阻塞建池
        logger.warning(f"[标的池] 检查股票代码重码失败（按不重码处理）：{exc}")
        return set()
    if frame.empty:
        return set()
    return {normalize_code(c) for c in frame["code"].tolist()}


def _apply_category_cap(members: list[PoolMember], cap: int) -> list[PoolMember]:
    if cap <= 0:
        return members
    seen: dict[str, int] = {}
    kept: list[PoolMember] = []
    for item in members:
        key = item.category or "未分类"
        if seen.get(key, 0) >= cap:
            continue
        seen[key] = seen.get(key, 0) + 1
        kept.append(item)
    return kept


def build_pool(
    settings: AppSettings,
    spec: PoolSpec,
    *,
    as_of: date | None = None,
) -> PoolResult:
    """构建并冻结候选池。

    Args:
        spec: 池子参数；``as_of`` 为空时用传参 as_of，再退回最新行情日。
        as_of: 冻结日（账户起始日）。**必须显式传**，否则池子会随运行漂移。

    Raises:
        PoolError: 池子里一只标的都选不出来，或配置非法。
    """
    engine = get_engine(settings)
    as_of = _as_date(as_of) or spec.resolve_as_of(settings)
    spec.as_of = as_of

    types = _SOURCE_TYPES[spec.source]
    universe_rows = _load_universe(engine, types, spec)

    # 停牌判定：最近一根日线必须落在 as_of 前 10 个交易日内
    active_cutoff = _trading_day_before(engine, as_of, _ACTIVE_LOOKBACK_DAYS)
    if active_cutoff is None:
        active_cutoff = as_of - timedelta(days=20)

    window_start = _trading_day_before(engine, as_of, spec.liquidity_window)
    if window_start is None:
        window_start = as_of - timedelta(days=spec.liquidity_window * 3)

    bar_types = tuple(t for t in types if t in ("stock", "etf"))
    liquidity = _load_liquidity(engine, as_of, window_start, bar_types) if bar_types else {}

    # universe 清单按 (code, asset_type) 索引；同时留一份 code 兜底。
    # 生产里 universe 的 asset_type 偶有滞后（ETF 记成 fund），因此**以日线里
    # 的 asset_type 为准**：引擎按它决定读 daily_bars 还是 fund_nav，
    # 类型错了就一行行情都装不进来。
    uni_by_pair = {(row["code"], row["asset_type"]): row for row in universe_rows}
    uni_by_code: dict[str, dict[str, Any]] = {}
    for row in universe_rows:
        uni_by_code.setdefault(row["code"], row)

    candidates: list[PoolMember] = []
    bar_codes: set[str] = set()
    for (code, asset_type), liq in liquidity.items():
        uni = uni_by_pair.get((code, asset_type)) or uni_by_code.get(code)
        if uni is None:
            continue  # 不在 universe 清单里的行情（如基准指数）不进池
        bar_codes.add(code)
        if liq["amount_avg"] < spec.min_amount:
            continue
        if liq["last_date"] is not None and liq["last_date"] < active_cutoff:
            continue
        candidates.append(
            PoolMember(
                code=code,
                name=uni["name"],
                asset_type=asset_type,
                category=uni["category"],
                amount_avg=liq["amount_avg"],
                bars=liq["bars"],
                last_date=liq["last_date"],
                source="bars",
            )
        )
    candidates.sort(key=lambda m: (-m.amount_avg, m.code))

    # 只对「流动性靠前的一批」做精确的存续期检查，避免扫全市场日线；
    # size=0 表示全市场，没有「靠前」可言，逐只做精确检查。
    oversample = len(candidates) if spec.size == 0 else min(500, max(spec.size * 6, spec.size + 40))
    probe = candidates[:oversample]
    detail = _load_bar_detail(engine, [m.code for m in probe], as_of)
    listing_before = as_of - timedelta(days=spec.min_listing_days)
    selected: list[PoolMember] = []
    seen_codes: set[str] = set()
    for member in probe:
        info = detail.get((member.code, member.asset_type))
        if not info:
            continue
        if info["bars"] < spec.min_bars:
            continue
        if info["first_date"] is not None and info["first_date"] > listing_before:
            continue
        if member.code in seen_codes:
            continue
        seen_codes.add(member.code)
        member.bars = info["bars"]
        member.first_date = info["first_date"]
        if info["last_date"] is not None:
            member.last_date = info["last_date"]
        selected.append(member)

    # 场外基金槽位（默认 0）：只补「没有日线」的那批，避免和 ETF 重码
    otc: list[PoolMember] = []
    otc_collisions = 0
    if spec.otc_slots and spec.source in ("fund", "mixed"):
        otc_rows = _load_otc_funds(engine, as_of, spec)
        # 基金与股票共用 6 位代码，而引擎行情以 code 为键：同一代码既当股票
        # 又当基金会让两个账户读到同一份行情。股票代码已在场内池里的场外基金
        # 必须让位（股票池账户先占位），否则基金账户会拿到股票价格。
        stock_codes = _stock_codes(engine, [row["code"] for row in otc_rows])
        for row in otc_rows:
            if row["code"] in bar_codes or row["code"] in seen_codes:
                continue
            if row["code"] in stock_codes:
                otc_collisions += 1
                logger.warning(
                    f"[标的池] 场外基金 {row['code']} 与股票代码重码，已从基金池剔除"
                    "（引擎行情以 code 为键，无法同时装载两份）"
                )
                continue
            uni = uni_by_pair.get((row["code"], "fund")) or uni_by_code.get(row["code"])
            if uni is None:
                continue
            otc.append(
                PoolMember(
                    code=row["code"],
                    name=uni["name"],
                    asset_type="fund",
                    category=uni["category"],
                    amount_avg=0.0,
                    bars=row["bars"],
                    first_date=row["first_date"],
                    last_date=row["last_date"],
                    source="nav",
                )
            )
            seen_codes.add(row["code"])
            if len(otc) >= spec.otc_slots:
                break

    # 场内按流动性排序；场外名额追加在后面（额度本身就是上限）
    chosen = selected + otc
    chosen = _apply_category_cap(chosen, spec.per_category_cap)
    if spec.size > 0:
        chosen = chosen[: spec.size]
    if not chosen:
        raise PoolError(
            f"候选池为空：source={spec.source} as_of={as_of} size={spec.size} "
            f"min_bars={spec.min_bars} min_amount={spec.min_amount:g}。"
            "请放宽条件或检查行情是否同步；**不会退回全市场**。"
        )

    stats = {
        "universe_candidates": len(universe_rows),
        "with_liquidity": len(liquidity),
        "after_amount_active": len(candidates),
        "probed": len(probe),
        "after_bars_listing": len(selected),
        "otc": len(otc),
        "otc_collisions": otc_collisions,
        "final": len(chosen),
        "size_cap": spec.size,
        "by_asset_type": {t: sum(1 for m in chosen if m.asset_type == t) for t in types},
        "window_start": window_start.isoformat(),
        "active_cutoff": active_cutoff.isoformat(),
        "rule": (
            "全市场：只做可交易性过滤（有行情/存续/非 ST/非停牌），不按流动性截断"
            if spec.size == 0
            else "流动性（近N日成交额均值）排序取前 N，非历史收益"
        ),
    }
    logger.info(
        f"[标的池] {spec.source} as_of={as_of} 选出 {len(chosen)} 只 "
        f"（universe {len(universe_rows)} → 有流动性 {len(candidates)} → 存续达标 {len(selected)}）"
    )
    return PoolResult(codes=[m.code for m in chosen], members=chosen, spec=spec, as_of=as_of, stats=stats)


def pool_from_account(account: Any) -> PoolSpec | None:
    """从 SimAccountConfig 读池子配置；没有 pool 返回 None。"""
    raw = getattr(account, "pool", None)
    if not raw:
        return None
    return PoolSpec.from_dict(raw)


def account_start(account: Any) -> date | None:
    """SimAccountConfig.start_date（兼容 str/date）。"""
    return _as_date(getattr(account, "start_date", None))


def build_account_pool(
    settings: AppSettings,
    account: Any,
    *,
    as_of: date | None = None,
) -> PoolResult | None:
    """按账户配置构建池子；无 pool 配置返回 None。

    冻结日优先用账户自己的 ``start_date``：同一账户每次运行都得到同一份
    池子，前向记录才可比。只有账户没配 start_date 时才退回最新行情日。
    """
    spec = pool_from_account(account)
    if spec is None:
        return None
    frozen_at = as_of or spec.as_of or account_start(account)
    return build_pool(settings, spec, as_of=frozen_at)
