"""数据新鲜度：**你现在看到的分析，用的数据是哪一天的？**

为什么需要这个东西
==================
这是本项目最容易被忽略、后果又最直接的风险：

    策略、信号、交易计划、持仓建议——全部建立在 `daily_bars` 之上。
    如果同步停了三天，页面照样正常渲染、图表照样好看、计划照样给出
    "什么价格买入"，**但它是在三天前的价格上算的**。

这类问题**不会报错**。用户唯一能察觉的方式，是自己去看一眼日期——
而人在看结论时通常不会去看数据日期。

所以把"数据到哪一天了、落后几个交易日"做成**页面顶部的显式提示**。

判断逻辑（难点在于"应该到哪一天"）
==================================
不能简单地拿「今天」比：

  * 周末和节假日不该算落后（用交易日历）
  * **今天若是交易日，15:30 之前当日数据本来就没有**，不算落后
  * 15:30 之后当日数据应当已经有了，此时缺失才算落后

所以 `expected`（应当已到位的交易日）按下面的规则定：

    今天是交易日 且 已过收盘更新时间  -> today
    今天是交易日 但 还没到更新时间    -> 上一个交易日
    今天不是交易日                    -> 不晚于今天的最后一个交易日

`lag` = `expected` 与 `actual` 之间的**交易日**个数（不含 actual 本身）。

多源：横幅不能只对行情说实话（H-1）
==================================
`daily_bars`（行情）只是**一条**评分输入。选股/选基页的打分、反追高、
周期位置全部读 `universe.ret_*` 快照，选基还读 `fund_nav`、
`fund_peer_rank`。这些表各有独立的数据日期，可能比行情旧很多
（实测快照落后 24 个交易日）。只查 `daily_bars` 会得出「数据已是最新」，
而评分其实建立在旧快照上——横幅说了假话。

所以 `check_freshness()` 对每条评分输入源分别取最新日期、按同一交易日历
算落后交易日，整体 `level` 取**所有源里最差**的，`message` 点名落后者。
任一源取不到（缺表/缺列/查失败）只把该源标 `unknown`，绝不让横幅 500：
数据库是 PostgreSQL，但测试用内存 SQLite 镜像，镜像表可能没有新列。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import text

from app.config import AppSettings
from app.data.tradable import tradable_sql

#: 落后几个交易日算「明显滞后」。1 个交易日只是"今天还没同步"，属提示级别。
STALE_TRADING_DAYS = 2

#: stale 态必须出现的固定声明句（api.py / 前端横幅 / 测试共用同一句）。
#: 这句只用于**执行层**与「冻结新开仓」的场合——那里它说的是真话。
STALE_DISCLAIMER = "所有信号与交易计划都建立在这批旧数据上"

#: 排名层（全市场快照）落后时的声明句。**不能沿用上面那句**：
#: 2026-11-17 起交易计划走执行层硬闸（`check_execution_freshness`），
#: 排名层落后只降级为披露，不冻结计划。说「所有交易计划都建立在旧数据上」
#: 会把一个软闸描述成硬闸，用户照着它去等一个不会发生的冻结。
RANKING_STALE_DISCLAIMER = "选股/选基的排名与区间收益结论建立在这批旧快照上"

FreshnessLevel = Literal["ok", "warn", "stale", "unknown"]

#: level 严重度，用来在多个源里取「最差」。unknown 比 ok 差、比 warn 轻：
#: 查不到的源不能冒充"新鲜"，但也不至于凭空冻结开仓。
_LEVEL_RANK: dict[str, int] = {"ok": 0, "unknown": 1, "warn": 2, "stale": 3}

#: 评分输入源的中文键（顺序即 message 里的点名顺序）。
_SOURCE_NAMES: tuple[str, ...] = ("行情", "收益快照", "基金净值", "同类排名")

#: 除行情外的评分输入源 -> 取最新日期的候选 SQL，按优先级逐条尝试。
#: 逐条 try：某条因缺列/缺表失败就试下一条，全部失败该源标 unknown。
#: 同类排名优先用真正的「数据日」data_as_of，缺列时回退 as_of。
_EXTRA_SOURCE_QUERIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # 019：不能用全表 max。universe 是「多资产类型共用一张快照表」，
    # 少数新行（例如回填 7 只 ETF 的 2026-11-13）会把整源的上报日期拉高，
    # 而 5193 只股票的收益快照仍停在 2026-10-20 —— 恰好漏报选股线最需要
    # 报警的那批数据。按 asset_type 分组取各组 max，再取其中最旧的日期，
    # 与「新鲜度取链路最旧输入」的口径一致。
    (
        "收益快照",
        (
            "SELECT min(per_type_max) AS d FROM ("
            " SELECT asset_type, max(returns_as_of) AS per_type_max"
            " FROM universe GROUP BY asset_type"
            ") t",
            "SELECT max(returns_as_of) AS d FROM universe",
            "SELECT max(updated_at) AS d FROM universe",
        ),
    ),
    ("基金净值", ("SELECT max(nav_date) AS d FROM fund_nav",)),
    (
        "同类排名",
        (
            "SELECT max(coalesce(data_as_of, as_of)) AS d FROM fund_peer_rank",
            "SELECT max(as_of) AS d FROM fund_peer_rank",
        ),
    ),
)


@dataclass
class DataFreshness:
    """数据新鲜度快照（可直接交给模板）。"""

    #: 库里最新行情交易日
    latest_trade_date: date | None = None
    #: 按当前时间**应当**已到位的交易日
    expected_trade_date: date | None = None
    #: 行情落后多少个交易日（0 = 最新）
    lag_trading_days: int = 0
    level: FreshnessLevel = "unknown"
    #: 给用户看的一句人话
    message: str = ""
    #: 各评分输入源明细：{源名: {"date": ISO|null, "lag": int, "level": ...}}
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def is_stale(self) -> bool:
        """是否属于需要用户采取行动的状态。"""
        return self.level == "stale"

    def to_dict(self) -> dict[str, Any]:
        return {
            "latest_trade_date": (
                str(self.latest_trade_date) if self.latest_trade_date else None
            ),
            "expected_trade_date": (
                str(self.expected_trade_date) if self.expected_trade_date else None
            ),
            "lag_trading_days": self.lag_trading_days,
            "level": self.level,
            "message": self.message,
            "is_stale": self.is_stale,
            "sources": self.sources,
        }


def _parse_hhmm(value: str, fallback: time) -> time:
    """把 `"15:30"` 解析成 `time`；坏数据退回默认值（不要让提示功能自己崩掉）。"""
    try:
        hour, minute = str(value).split(":")[:2]
        return time(int(hour), int(minute))
    except (ValueError, AttributeError):
        return fallback


def expected_trade_date(
    settings: AppSettings,
    *,
    now: datetime | None = None,
    calendar: Any = None,
) -> date | None:
    """算出「按当前时间，库里应当已经有的最新交易日」。

    规则见模块文档。返回 None 表示交易日历覆盖不到（极罕见）。

    Args:
        calendar: 交易日历。None = 用全局 `get_calendar()`。
            **显式传入主要是为了可测**：全局日历是进程级缓存，
            它的覆盖区间随 `date.today()` 变化，测试里直接依赖它
            会受别的测试影响（实测：单独跑通过、全量跑失败）。
    """
    if calendar is None:
        from app.data.calendar import get_calendar

        calendar = get_calendar()
    tz = ZoneInfo(settings.timezone)
    moment = now.astimezone(tz) if now is not None else datetime.now(tz)
    today = moment.date()

    # 收盘后多久数据才算"该有了"——用配置里的同步时间，而不是写死 15:30
    settle = _parse_hhmm(getattr(settings.schedule, "update_time", "15:30"), time(15, 30))

    if calendar.is_trading_day(today):
        if moment.time() >= settle:
            return today
        # 今天还没收盘/还没到同步时间 -> 昨天的数据才应该已经在
        return calendar.prev_trading_day(today)
    return calendar.latest_open_on_or_before(today)


def _coerce_date(value: Any) -> date | None:
    """把库里读到的日期（date/datetime/Timestamp/str/None/NaN）统一成 date。

    pandas 读 PG 的 DATE 列可能给 date，读 SQLite 可能给字符串，
    空值可能是 None/NaN/NaT——全部收敛，别让横幅自己崩掉。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw_text = str(value).strip()
    if not raw_text or raw_text.lower() in {"nan", "nat", "none", "<na>"}:
        return None
    try:
        return date.fromisoformat(raw_text[:10])
    except ValueError:
        return None


def _lag_trading_days(src: date, expected: date, calendar: Any) -> int:
    """(src, expected] 之间的交易日个数（不含 src 自己），复用同一份日历。"""
    if src >= expected:
        return 0
    return len([d for d in calendar.trading_days(src, expected) if d > src])


def _level_for_lag(lag: int) -> FreshnessLevel:
    if lag <= 0:
        return "ok"
    if lag == 1:
        return "warn"
    return "stale"


def _source_result(value: date | None, expected: date | None, calendar: Any) -> dict[str, Any]:
    """单个源的结果：日期取不到 / 日历覆盖不到都标 unknown，不臆测落后天数。"""
    if value is None or expected is None:
        return {"date": None, "lag": 0, "level": "unknown"}
    lag = _lag_trading_days(value, expected, calendar)
    return {"date": value.isoformat(), "lag": lag, "level": _level_for_lag(lag)}


def _fetch_max_date(
    engine: Any,
    sqls: tuple[str, ...],
    params: dict[str, Any] | None = None,
) -> tuple[date | None, Exception | None]:
    """逐条尝试候选 SQL，返回 (最新日期, 最后一次异常)。

    日期 None 且异常 None = 表存在但没数据；所有候选都失败时返回最后一次异常，
    供调用方记日志并标 unknown。**单源查不出来绝不能让整个横幅 500**。
    """
    from app.db import read_df

    last_error: Exception | None = None
    for sql in sqls:
        try:
            frame = read_df(text(sql), params or {}, engine=engine)  # noqa: S608 - sql 为本模块常量/固定字面量
            if frame.empty:
                return None, None
            return _coerce_date(frame.iloc[0, 0]), None
        except Exception as exc:  # noqa: BLE001 - 逐源降级，不影响其他源
            last_error = exc
            logger.debug(f"[新鲜度] 日期查询失败，尝试下一种口径：{exc}")
    return None, last_error


def _base_sources(multi_source: bool, *, bars_date: date | None = None) -> dict[str, dict[str, Any]]:
    """早返回（fail-closed）分支用的一份全 unknown sources。"""
    all_unknown = {name: {"date": None, "lag": 0, "level": "unknown"} for name in _SOURCE_NAMES}
    sources = all_unknown if multi_source else {"行情": all_unknown["行情"]}
    if bars_date is not None:
        sources["行情"]["date"] = bars_date.isoformat()
    return sources


def _worst_level(sources: dict[str, dict[str, Any]]) -> FreshnessLevel:
    """整体 level 取所有源里最差的（stale > warn > unknown > ok）。"""
    worst = max(sources.values(), key=lambda s: _LEVEL_RANK.get(str(s["level"]), 1))
    return cast(FreshnessLevel, worst["level"])


def _build_message(
    sources: dict[str, dict[str, Any]],
    latest: date,
    overall: FreshnessLevel,
) -> str:
    """综合文案：点名落后源各自截至哪天、未取到的源，stale 时带固定声明句。"""
    if overall == "ok":
        return f"数据已是最新交易日 {latest}。"

    lagged: list[str] = []
    unknown: list[str] = []
    for name, info in sources.items():
        if info["level"] == "unknown":
            unknown.append(name)
        elif info["level"] in ("warn", "stale"):
            lagged.append(f"{name} 截至 {info['date']}（落后 {info['lag']} 个交易日）")
    parts: list[str] = []
    if lagged:
        parts.append("；".join(lagged))
    if unknown:
        parts.append("、".join(unknown) + " 未取到（缺表/缺列或查询失败）")
    body = "；".join(parts) or "部分输入源无法判定"

    if any(info["level"] == "stale" for info in sources.values()):
        return (
            f"**数据新鲜度告警（排名层）**：{body}。"
            f"{RANKING_STALE_DISCLAIMER}，请到「运维」页执行「全市场行情同步」并重建收益快照后再使用排名结论。"
            "交易计划另有**执行层硬闸**（持仓/在途条件单/候选的最新日线），不随本告警冻结。"
        )
    if overall == "warn":
        return f"数据新鲜度提示：{body}。可能只是还没同步——到「运维」页点一次「全市场行情同步」。"
    return f"数据新鲜度无法完全判定：{body}。（按未知处理，不开新仓）。"


def _extra_source_queries(engine: Any) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """sqlite 镜像/旧库没有 tradable 列时保持原查询。"""
    from app.data.tradable import has_tradable_column

    if not has_tradable_column(engine):
        return _EXTRA_SOURCE_QUERIES
    return tuple(
        (
            name,
            tuple(
                s.replace(" FROM universe ", " FROM universe WHERE COALESCE(tradable, TRUE) ")
                for s in sqls
            ),
        )
        for name, sqls in _EXTRA_SOURCE_QUERIES
    )



def check_freshness(
    settings: AppSettings,
    *,
    now: datetime | None = None,
    asset_type: str | None = "stock",
    calendar: Any = None,
    multi_source: bool = True,
) -> DataFreshness:
    """检查本地**所有评分输入源**的新鲜度。

    `to_dict()` 的前 6 个键语义与键名不变：`latest_trade_date` /
    `expected_trade_date` / `lag_trading_days` 仍描述**行情**（daily_bars）；
    新增 `sources` 给出每个源的明细。整体 `level` / `is_stale` 取所有源里
    最差的，`message` 点名哪一源落后、各自截至哪天。

    Args:
        asset_type: 行情只统计某一类标的；None = 全部。
            **默认只看股票**：基金的净值披露比股票晚一天很常见，
            混合统计会把"净值还没出"误报成"行情落后"。
        calendar: 交易日历（None = 全局）。见 `expected_trade_date`。
        multi_source: 是否纳入行情以外的三个评分输入源（默认开启）。
            关闭后完全退回「只看 daily_bars」的旧口径，便于回退对比。
    """
    from app.db import get_engine

    if calendar is None:
        try:
            from app.data.calendar import get_calendar

            calendar = get_calendar()
        except Exception as exc:  # noqa: BLE001 - 拿不到日历也不能让横幅 500
            logger.warning(f"读取交易日历失败：{exc}")
            return DataFreshness(
                level="unknown",
                message="无法读取交易日历（数据日期未取到，数据库可能没启动）。",
                sources=_base_sources(multi_source),
            )
    expected = expected_trade_date(settings, now=now, calendar=calendar)

    try:
        engine = get_engine(settings)
    except Exception as exc:  # noqa: BLE001 - 连不上库不能让横幅 500
        logger.warning(f"连接数据库失败：{exc}")
        return DataFreshness(
            level="unknown",
            message="无法连接数据库（数据日期未取到）。",
            sources=_base_sources(multi_source),
        )

    # ---- 行情源：沿用原来的参数化 SQL（where 由本函数构造，值走 :asset_type）----
    # 019：用 `universe` 的资产类型判定，而不是 `instruments`。
    # 实测 `instruments` 里有 384 只 ETF/基金被标成 stock（register_all_stocks
    # 按代码前缀猜类型），它们的 11-13 日线会把「行情」源的整体日期拉到 11-13，
    # 而真实 5193 只个股停在 10-21 —— 横幅因此漏报最关键的落后。
    params: dict[str, Any] = {}
    if asset_type:
        # 取「每只标的最新日期的众数」而不是全表 max：
        # 5193 只个股里绝大多数停在 10-21，少数（含被误标的 ETF）到 11-13，
        # 全表 max 会被少数行拉高，横幅就漏报整体落后。众数能代表多数标的。
        #
        # **逐只取 max，不能用 `code IN (...) GROUP BY code`**：
        # 后者对 870 万行的 daily_bars 做并行 seq scan（实测 300k buffers、
        # 1.75~2.2 秒），而 `/api/freshness` 是每页都会请求的接口。
        # 改成相关子查询后走 `idx_daily_bars_code_date` 的 index-only scan，
        # 5,193 次单点查约 **0.09 秒**，结果逐位相同（stock/fund/etf 实跑比对）。
        bars_sql = (
            "SELECT t.mx AS d FROM ("
            "  SELECT (SELECT max(b.trade_date) FROM daily_bars b"
            "          WHERE b.code = u.code AND b.asset_type = u.asset_type) AS mx"
            "  FROM universe u WHERE u.asset_type = :asset_type"
            + (tradable_sql(engine, alias="u") if tradable_sql(engine) else "")
            + ") t WHERE t.mx IS NOT NULL"
            " GROUP BY t.mx ORDER BY count(*) DESC LIMIT 1"
        )
        params["asset_type"] = asset_type
    else:
        bars_sql = "SELECT max(b.trade_date) AS d FROM daily_bars b"
    bars_date, bars_error = _fetch_max_date(engine, (bars_sql,), params)
    if bars_error is not None:
        logger.warning(f"读取行情新鲜度失败：{bars_error}")
        return DataFreshness(
            level="unknown",
            message="无法读取行情日期（数据未取到，数据库可能没启动）。",
            sources=_base_sources(multi_source),
        )
    if bars_date is None:
        sources = _base_sources(multi_source)
        sources["行情"] = {"date": None, "lag": 0, "level": "stale"}
        return DataFreshness(
            expected_trade_date=expected,
            level="stale",
            message=(
                f"**还没有任何行情数据**。{STALE_DISCLAIMER}，"
                "请到「运维」页点「全市场行情同步」拉取。"
            ),
            sources=sources,
        )
    latest = bars_date

    if expected is None:
        # F09-1：日历覆盖不到时**不能**判为 ok —— 那等于把「不知道」当成
        # 「数据新鲜」。未知一律 fail-closed：下游闸门会按 stale 冻结新开仓。
        return DataFreshness(
            latest_trade_date=latest,
            level="unknown",
            message=(
                f"数据截至 {latest}；交易日历覆盖不到今天，"
                "**无法判断数据新鲜度**（按未知处理，不开新仓）。"
            ),
            sources=_base_sources(multi_source, bars_date=latest),
        )

    # ---- 逐源采集：行情已经拿到，再查收益快照 / 基金净值 / 同类排名 ----
    sources = {"行情": _source_result(latest, expected, calendar)}
    if multi_source:
        for name, sqls in _extra_source_queries(engine):
            value, error = _fetch_max_date(engine, sqls)
            if error is not None:
                logger.debug(f"[新鲜度] {name} 未取到：{error}")
            sources[name] = _source_result(value, expected, calendar)

    overall = _worst_level(sources)
    return DataFreshness(
        latest_trade_date=latest,
        expected_trade_date=expected,
        lag_trading_days=sources["行情"]["lag"],
        level=overall,
        message=_build_message(sources, latest, overall),
        sources=sources,
    )


def check_execution_freshness(
    settings: AppSettings,
    *,
    now: datetime | None = None,
    calendar: Any = None,
) -> DataFreshness:
    """**执行层**新鲜度：持仓 / 在途条件单 / 模拟仓持仓的最新行情与净值。

    与 `check_freshness` 的分工（P0-E 分层闸门）
    ------------------------------------------
    `check_freshness` 的「行情」源取全市场 5193 只个股的**众数**，代表排名层
    输入（universe 快照）的整体新旧。全市场同步实测约 2 小时，塞不进每日流水线，
    于是众数长期落后 -> 整体 stale -> 计划整月不生成 -> 模拟仓拿不到新推荐。

    但**触发价 / 止损 / 止盈 / ATR / 数量只依赖执行层那几十只标的**。
    所以硬闸锚定本函数：执行层不新鲜才冻结；排名层落后改为显式披露，不冻结。

    取值口径是**逐只取 max 再取 min**（最旧的那只决定整体）：
    执行层是「每一只都必须可安全定价」，不能用众数或均值把落后的那只掩盖掉。

    **要求日按资产类型分**（P1-O，与 `_refresh_candidates` 同口径）：
    场内标的要求 `expected`（T 日），场外基金要求 `prev_trading_day(expected)`（T-1）。
    两类共用同一个 T 日会同时造成两种错误：基金净值按时到位也被判落后 1 天
    （执行层只要含场外基金就永久 warn），而基金真落后 1 天时被算成落后 2 天
    → stale → 硬闸冻结本不该冻结的计划。每个源的要求日随 `sources[*].expected`
    一起返回，下游（`apply_plan_gates`）据此判「本标的自己是否落后」，不再另算一份。
    """
    from app.data.sync import execution_layer_codes
    from app.db import get_engine

    if calendar is None:
        try:
            from app.data.calendar import get_calendar

            calendar = get_calendar()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"读取交易日历失败：{exc}")
            return DataFreshness(level="unknown", message="无法读取交易日历（执行层新鲜度未判定）。")

    expected = expected_trade_date(settings, now=now, calendar=calendar)
    try:
        engine = get_engine(settings)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"连接数据库失败：{exc}")
        return DataFreshness(level="unknown", message="无法连接数据库（执行层新鲜度未判定）。")

    codes = execution_layer_codes(engine)
    if not codes:
        return DataFreshness(
            expected_trade_date=expected,
            level="ok",
            message="当前没有持仓、在途条件单或模拟仓持仓，执行层无需判定。",
        )

    bars_codes = sorted({c for c, t in codes if t in ("stock", "etf", "index")})
    nav_codes = sorted({c for c, t in codes if t == "fund"})
    # 场外基金净值 T-1 披露是常态，要求日与候选精算（trade_plan._refresh_candidates）一致。
    nav_expected = expected
    if expected is not None:
        try:
            nav_expected = calendar.prev_trading_day(expected) or expected
        except Exception as exc:  # noqa: BLE001 - 日历推不出 T-1 就退回 T 日，不臆测
            logger.warning(f"[新鲜度] 推算场外基金 T-1 要求日失败，退回 T 日：{exc}")
    sources: dict[str, dict[str, Any]] = {}
    worst_codes: list[str] = []

    for name, table, date_col, group, required in (
        ("执行层行情", "daily_bars", "trade_date", bars_codes, expected),
        ("执行层净值", "fund_nav", "nav_date", nav_codes, nav_expected),
    ):
        if not group:
            continue
        # 代码来自库里且已 normalize_code（6 位数字），仍走绑定参数，不拼字面量。
        placeholders = ", ".join(f":c{i}" for i in range(len(group)))
        params = {f"c{i}": code for i, code in enumerate(group)}
        sql = (
            f"SELECT t.mx AS d FROM ("  # noqa: S608 - 表名/列名为本模块常量
            f"  SELECT max(b.{date_col}) AS mx"
            f"  FROM {table} b WHERE b.code IN ({placeholders}) GROUP BY b.code"
            f") t ORDER BY t.mx ASC NULLS FIRST LIMIT 1"
        )
        value, error = _fetch_max_date(engine, (sql,), params)
        if error is not None:
            logger.debug(f"[新鲜度] {name} 未取到：{error}")
        required_iso = required.isoformat() if required is not None else None
        # 完全没有任何记录的执行层标的：比「落后」更严重，必须点名。
        missing = _codes_without_rows(engine, table, date_col, group, params)
        if missing:
            worst_codes.extend(missing)
            sources[name] = {
                "date": None,
                "lag": 0,
                "level": "stale",
                "missing": missing,
                "expected": required_iso,
            }
            continue
        sources[name] = _source_result(value, required, calendar)
        sources[name]["expected"] = required_iso
        if value is not None and sources[name]["level"] in ("warn", "stale"):
            worst_codes.append(_oldest_code(engine, table, date_col, group, params, value))

    if not sources:
        return DataFreshness(
            expected_trade_date=expected, level="unknown", message="执行层标的类型无法识别。"
        )

    overall = _worst_level(sources)
    dated = [s["date"] for s in sources.values() if s["date"]]
    latest = _coerce_date(min(dated)) if dated else None
    lag = max(int(s["lag"]) for s in sources.values())
    parts: list[str] = []
    for name, info in sources.items():
        if info["date"]:
            basis = "，场外基金 T-1 口径" if name == "执行层净值" else ""
            parts.append(f"{name} 截至 {info['date']}（落后 {info['lag']} 个交易日{basis}）")
        else:
            parts.append(f"{name} 无记录（{'、'.join(info.get('missing') or []) or '未取到'}）")
    detail = "；".join(parts)
    if overall == "ok":
        message = f"执行层数据已按各自口径到位（{len(codes)} 只持仓/在途标的）：{detail}。"
    elif overall == "stale":
        message = (
            f"**执行层数据告警**：{detail}。涉及 {'、'.join(worst_codes[:8]) or '执行层标的'}；"
            f"{STALE_DISCLAIMER}，请先同步这些标的再使用条件单参数。"
        )
    elif overall == "warn":
        message = f"执行层数据提示：{detail}。可能只是还没同步——到「运维」页点一次「全市场行情同步」。"
    else:
        message = f"执行层新鲜度无法完全判定：{detail}。（按未知处理，不开新仓）。"

    return DataFreshness(
        latest_trade_date=latest,
        expected_trade_date=expected,
        lag_trading_days=lag,
        level=overall,
        message=message,
        sources=sources,
    )


def execution_payload(settings: AppSettings) -> dict[str, Any]:
    """执行层快照的**传输层共用形状**（REST `/api/freshness` 与 SSE `hello` 都用它）。

    两条通道必须给同一个形状：SSE 的 hello 会整体覆盖前端 `["freshness"]` 缓存，
    少一个键就会让「生成计划」按钮在每次重连后突然变灰。
    查不出来按 unknown（fail-closed）且不抛：横幅与按钮都要能解释原因。
    """
    try:
        return check_execution_freshness(settings).to_dict()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[新鲜度] 执行层快照失败，按 unknown 处理：{exc}")
        return DataFreshness(level="unknown", message=f"无法读取执行层新鲜度：{exc}").to_dict()


def _codes_without_rows(
    engine: Any, table: str, date_col: str, group: list[str], params: dict[str, Any]
) -> list[str]:
    """执行层里**一条记录都没有**的标的（新加持仓还没同步过）。"""
    placeholders = ", ".join(f":c{i}" for i in range(len(group)))
    sql = (
        f"SELECT DISTINCT b.code FROM {table} b WHERE b.code IN ({placeholders})"  # noqa: S608
    )
    try:
        from app.db import read_df

        frame = read_df(text(sql), params, engine=engine)
        found = {str(v) for v in frame.iloc[:, 0].tolist()} if not frame.empty else set()
    except Exception as exc:  # noqa: BLE001 - 查不出来按「都有记录」处理，交给日期判定
        logger.debug(f"[新鲜度] 执行层记录存在性查询失败：{exc}")
        return []
    return [c for c in group if c not in found]


def _oldest_code(
    engine: Any,
    table: str,
    date_col: str,
    group: list[str],
    params: dict[str, Any],
    value: date,
) -> str:
    """点名最旧的那只标的，便于用户直接定位要同步谁。"""
    placeholders = ", ".join(f":c{i}" for i in range(len(group)))
    sql = (
        f"SELECT b.code FROM {table} b WHERE b.code IN ({placeholders})"  # noqa: S608
        f" GROUP BY b.code HAVING max(b.{date_col}) = :d ORDER BY b.code LIMIT 1"
    )
    try:
        from app.db import read_df

        frame = read_df(text(sql), {**params, "d": value}, engine=engine)
        if not frame.empty:
            return str(frame.iloc[0, 0])
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[新鲜度] 执行层最旧标的查询失败：{exc}")
    return group[0]


__all__ = [
    "STALE_TRADING_DAYS",
    "STALE_DISCLAIMER",
    "RANKING_STALE_DISCLAIMER",
    "DataFreshness",
    "FreshnessLevel",
    "check_freshness",
    "check_execution_freshness",
    "execution_payload",
    "expected_trade_date",
]
