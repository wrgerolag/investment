"""全量股票池 / 基金池的「全集且最新」前置条件。

为什么需要它
============
`InstrumentScreener.shortlist()` 只读 `universe` 表，本身不判断这张快照
是不是旧的。P0-E 之后执行层（持仓/在途/候选）是新鲜的，但全市场快照
可能仍停在几周前——选股/选基的排序于是建立在旧池上，且看起来「正常」。

本模块把「全集 + 最新」变成显式前置条件：
* 校验 `universe` 的资产数量、`returns_as_of`、股票行情众数；
* 不达标时**拒绝返回任何结果**，并给出缺口（哪类、多少只、截至哪天、落后几天）；
* 按缺口选择最小刷新步骤（股票行惰 → 行情；股票收益快照 → 本地重算；
  基金/ETF 快照 → 重建 universe），复用 `refresh_all_jobs` 的编排；
* Web 请求只启动后台刷新并立即返回 409，不阻塞；CLI 可以同步等待。

集成点
======
* `InstrumentScreener.run()`：核心闸门，所有选股/选基调用都经过它；
* `/api/pick`：捕获 `UniverseNotReady`，启动后台刷新并返回 409；
* `pick screen` / `pick plan`：CLI 同步补齐后再筛；
* 计划任务：未就绪时启动刷新并明确阻断，不拿旧池出计划。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import bindparam, inspect, text

from app.config import AppSettings
from app.data.freshness import _lag_trading_days, check_freshness
from app.data.tradable import tradable_sql
from app.db import get_engine, read_df

#: 资产类型 -> 允许的收益快照滞后交易日数。
#: 股票/ETF 有 daily_bars，最新可得日应为 T；场外基金净值按 T-1 披露，
#: 因此基金允许 1 天，不能把正常披露延迟当成「旧池」。
_ALLOWED_RETURNS_LAG = {"stock": 0, "etf": 0, "fund": 1}
_ALL_TYPES = ("stock", "etf", "fund")

#: 「历史不足一年」的判定：首根行情晚于「最后一根 - 355 天」时，近 1 年窗口
#: 根本不完整，`ret_1y` 不能算（`compute_interval_returns` 用同一容差留空）。
_YOUNG_WINDOW_DAYS = 355

#: 「停牌/疑似退市」的判定：最后行情落后 expected 超过这么多个交易日。
#: 定 20 个交易日（约一个月）：正常披露延迟（基金 T-1、ETF 当晚）远小于它，
#: 而真停牌/退市一定会超过它。
_SUSPEND_LAG_TRADING_DAYS = 20

#: 逐标的确定性状态。`ok` 以外都不参与排序，但**只有 unknown 会卡闸门**：
#: insufficient / suspended / unlisted / no_source 都是「已确认无数据」。
_STATUS_LABELS: dict[str, str] = {
    "ok": "有可用数据",
    "insufficient": "历史不足一年（近1年收益天然不可得）",
    "suspended": "停牌/疑似退市（最后行情落后超过 20 个交易日）",
    "unlisted": "未上市（源有代码无行情）",
    "no_source": "源不覆盖该份额（名录存在、净值/排行源未提供）",
    "unknown": "未确认",
}


@dataclass
class UniverseReadiness:
    """一次全量池体检结果。`ready=False` 时不得继续筛选。"""

    ready: bool
    level: str
    message: str
    expected: date | None = None
    counts: dict[str, int] = field(default_factory=dict)
    as_of: dict[str, str | None] = field(default_factory=dict)
    coverage: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: 逐标的状态分布：{asset_type: {status: n}}，口径见 _STATUS_LABELS。
    status: dict[str, dict[str, int]] = field(default_factory=dict)
    #: 未确认清单（只给样本，避免一次吐几万行）；全量可由 status 计数核对。
    unconfirmed: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    refresh_steps: list[str] = field(default_factory=list)
    #: 只能在用户明确点「手动补齐」时执行的重步骤（例如全市场 ETF 补历史）。
    manual_steps: list[str] = field(default_factory=list)
    estimates: dict[str, str] = field(default_factory=dict)
    checked_at: str = ""

    def details(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "level": self.level,
            "message": self.message,
            "expected_trade_date": self.expected.isoformat() if self.expected else None,
            "counts": self.counts,
            "returns_as_of": self.as_of,
            "coverage": self.coverage,
            "status": self.status,
            "unconfirmed": self.unconfirmed,
            "gaps": self.gaps,
            "refresh_steps": self.refresh_steps,
            "manual_steps": self.manual_steps,
            "estimates": self.estimates,
            "checked_at": self.checked_at,
        }


class UniverseNotReady(RuntimeError):
    """全量池未就绪；调用方必须阻断，而不是退回旧池。"""

    def __init__(
        self,
        readiness: UniverseReadiness,
        *,
        refresh_started: bool = False,
        refresh_message: str = "",
    ) -> None:
        self.readiness = readiness
        self.refresh_started = refresh_started
        self.refresh_message = refresh_message
        extra = ""
        if refresh_started:
            extra = f" 已启动补齐：{refresh_message or '后台刷新中'}"
        elif refresh_message:
            extra = f" {refresh_message}"
        super().__init__(readiness.message + extra)

    def details(self) -> dict[str, Any]:
        payload = self.readiness.details()
        payload["refresh"] = {
            "started": self.refresh_started,
            "message": self.refresh_message,
        }
        return payload


def _normalise(asset_types: Iterable[str] | None) -> list[str]:
    if not asset_types:
        return list(_ALL_TYPES)
    wanted = {str(t).strip().lower() for t in asset_types if str(t).strip()}
    return [t for t in _ALL_TYPES if t in wanted]


def _type_snapshot(settings: AppSettings, types: Sequence[str]) -> dict[str, dict[str, Any]]:
    engine = get_engine(settings)
    from app.data.tradable import tradable_sql

    stmt = text(
        "SELECT asset_type, count(*) AS n, max(returns_as_of) AS returns_as_of,"
        " count(returns_as_of) AS with_returns"
        " FROM universe WHERE asset_type IN :types" + tradable_sql(engine)
        + " GROUP BY asset_type"
    ).bindparams(bindparam("types", expanding=True))
    with engine.connect() as conn:
        rows = conn.execute(stmt, {"types": list(types)}).mappings().all()
    return {str(r["asset_type"]): dict(r) for r in rows}


def _stock_bars_mode(settings: AppSettings) -> date | None:
    """多数个股的最新行情日（与 `/api/freshness` 的「行情」口径一致）。"""
    engine = get_engine(settings)
    from app.data.tradable import tradable_sql

    stmt = text(
        "SELECT t.mx AS d FROM ("
        " SELECT (SELECT max(b.trade_date) FROM daily_bars b"
        "          WHERE b.code = u.code AND b.asset_type = u.asset_type) AS mx"
        " FROM universe u WHERE u.asset_type = 'stock'"
        + tradable_sql(engine, alias="u")
        + ") t WHERE t.mx IS NOT NULL GROUP BY t.mx ORDER BY count(*) DESC LIMIT 1"
    )
    with engine.connect() as conn:
        value = conn.execute(stmt).scalar()
    return value if isinstance(value, date) else None


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


_STATUS_COLUMN_CACHE: dict[int, bool] = {}


def _has_status_column(settings: AppSettings) -> bool:
    """`universe.data_status` 是否存在（SQLite 测试镜像可能还没迁移）。"""
    engine = get_engine(settings)
    key = id(engine)
    if key not in _STATUS_COLUMN_CACHE:
        try:
            columns = {c["name"] for c in inspect(engine).get_columns("universe")}
            _STATUS_COLUMN_CACHE[key] = "data_status" in columns
        except Exception:  # noqa: BLE001 - 读不到结构就按旧库处理
            _STATUS_COLUMN_CACHE[key] = False
    return _STATUS_COLUMN_CACHE[key]


def _shift_trading_days(day: date, n: int, calendar: Any) -> date:
    """`day` 往前推 `n` 个交易日。日历不可用时退化为自然日估算。"""
    if calendar is not None:
        try:
            days = [d for d in calendar.trading_days(day - timedelta(days=n * 3 + 15), day) if d <= day]
            if len(days) > n:
                return days[-n - 1]
        except Exception:  # noqa: BLE001
            pass
    return day - timedelta(days=int(n * 1.45) + 1)


def _status_case(settings: AppSettings) -> str:
    """逐标的状态表达式。只对「源侧事实」读 data_status，其余现场推导。"""
    if _has_status_column(settings):
        persisted = (
            "WHEN coalesce(u.data_status, '') IN ('unlisted', 'no_source')"
            " THEN u.data_status "
        )
    else:
        persisted = ""
    return f"""
        CASE
          WHEN u.asset_type = 'fund' THEN
            CASE
              WHEN u.ret_1y IS NOT NULL THEN 'ok'
              WHEN u.returns_as_of IS NOT NULL THEN 'insufficient'
              {persisted}
              WHEN coalesce(u.source, '') = 'fund_name_em' THEN 'no_source'
              ELSE 'unknown'
            END
          ELSE
            CASE
              WHEN b.last_day IS NULL THEN
                CASE {persisted} ELSE 'unknown' END
              WHEN b.last_day < :stale_before THEN 'suspended'
              WHEN b.first_day > b.last_day - :young_days THEN 'insufficient'
              WHEN u.ret_1y IS NOT NULL THEN 'ok'
              ELSE 'unknown'
            END
        END
    """


def _adjust_mix(settings: AppSettings, types: Sequence[str]) -> dict[str, dict[str, int]]:
    """各资产类型的复权口径分布：qfq / 仅不复权 / 无日线。

    为什么闸门要单独说这件事
    ------------------------
    `ok` 只保证「有可用数据」，**不保证已统一前复权**。ETF 有 1,413 只是新浪
    不复权历史，若把它们当成「已按 qfq 补齐」，区间收益会带上分红缺口。
    把口径分布显式暴露，避免用「全绿」误读成「口径统一」。
    """
    stmt = text(
        """
        WITH per_code AS (
            SELECT u.asset_type AS asset_type, u.code AS code,
                   CASE
                     WHEN NOT (u.asset_type IN ('stock', 'etf')) THEN 'no_bars'
                     WHEN bool_or(b.adjust = 'qfq') THEN 'qfq'
                     WHEN bool_or(b.adjust = 'none') THEN 'none_only'
                     ELSE 'no_bars'
                   END AS kind
            FROM universe u
            LEFT JOIN daily_bars b
                   ON b.code = u.code
                  AND b.asset_type = u.asset_type
                  AND u.asset_type IN ('stock', 'etf')
            WHERE u.asset_type IN :types
    """ + tradable_sql(get_engine(settings), alias="u") + """
            GROUP BY u.asset_type, u.code
        )
        SELECT asset_type, kind, count(*) AS n
        FROM per_code GROUP BY asset_type, kind
        """
    ).bindparams(bindparam("types", expanding=True))
    with get_engine(settings).connect() as conn:
        rows = conn.execute(stmt, {"types": list(types)}).mappings().all()
    out: dict[str, dict[str, int]] = {}
    for row in rows:
        bucket = out.setdefault(str(row["asset_type"]), {"qfq": 0, "none_only": 0, "no_bars": 0})
        bucket[str(row["kind"])] = bucket.get(str(row["kind"]), 0) + int(row["n"])
    return out


def _status_breakdown(
    settings: AppSettings,
    types: Sequence[str],
    *,
    stale_before: date,
) -> dict[str, dict[str, int]]:
    """每个资产类型的逐标的状态分布。"""
    stmt = text(
        "WITH bars AS ("
        " SELECT code, asset_type, min(trade_date) AS first_day, max(trade_date) AS last_day"
        " FROM daily_bars GROUP BY code, asset_type"
        ") SELECT u.asset_type AS asset_type,"
        f" ({_status_case(settings)}) AS status, count(*) AS n"
        " FROM universe u LEFT JOIN bars b"
        "   ON b.code = u.code AND b.asset_type = u.asset_type"
        " WHERE u.asset_type IN :types"
        + tradable_sql(get_engine(settings), alias="u")
        + " GROUP BY 1, 2"
    ).bindparams(bindparam("types", expanding=True))
    params = {
        "types": list(types),
        "young_days": _YOUNG_WINDOW_DAYS,
        "stale_before": stale_before,
    }
    with get_engine(settings).connect() as conn:
        rows = conn.execute(stmt, params).mappings().all()
    out: dict[str, dict[str, int]] = {}
    for row in rows:
        out.setdefault(str(row["asset_type"]), {})[str(row["status"])] = int(row["n"])
    return out


def _status_samples(
    settings: AppSettings,
    types: Sequence[str],
    *,
    stale_before: date,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """未确认标的样本（代码 + 名称 + 类型），用于暴露清单而不是只报一个数字。"""
    stmt = text(
        "WITH bars AS ("
        " SELECT code, asset_type, min(trade_date) AS first_day, max(trade_date) AS last_day"
        " FROM daily_bars GROUP BY code, asset_type"
        ") SELECT u.code, u.name, u.asset_type"
        " FROM universe u LEFT JOIN bars b"
        "   ON b.code = u.code AND b.asset_type = u.asset_type"
        " WHERE u.asset_type IN :types"
        + tradable_sql(get_engine(settings), alias="u")
        + f" AND ({_status_case(settings)}) = 'unknown'"
        " ORDER BY u.asset_type, u.code LIMIT :limit"
    ).bindparams(bindparam("types", expanding=True))
    params = {
        "types": list(types),
        "young_days": _YOUNG_WINDOW_DAYS,
        "stale_before": stale_before,
        "limit": int(limit),
    }
    with get_engine(settings).connect() as conn:
        rows = conn.execute(stmt, params).mappings().all()
    return [
        {"code": str(r["code"]), "name": r["name"], "asset_type": str(r["asset_type"])}
        for r in rows
    ]


def check_universe_ready(
    settings: AppSettings, asset_types: Iterable[str] | None = None
) -> UniverseReadiness:
    """只做体检，不刷新、不抛异常；调用方根据 `ready` 决定阻断。"""
    types = _normalise(asset_types)
    checked_at = datetime.now(UTC).isoformat(timespec="seconds")
    freshness = check_freshness(settings, multi_source=True)
    expected = freshness.expected_trade_date
    counts: dict[str, int] = {}
    as_of: dict[str, str | None] = {}
    coverage: dict[str, dict[str, Any]] = {}
    status: dict[str, dict[str, int]] = {}
    unconfirmed: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    steps: list[str] = []
    manual_steps: list[str] = []

    if expected is None:
        gaps.append(
            {
                "asset_type": "all",
                "kind": "calendar",
                "message": "交易日历覆盖不到今天，无法判断全量池是否为最新（按未就绪处理）",
            }
        )
    else:
        try:
            snapshot = _type_snapshot(settings, types)
        except Exception as exc:  # noqa: BLE001 - 体检失败也必须 fail-closed
            logger.warning(f"读取全量池快照失败：{exc}")
            snapshot = {}
            gaps.append(
                {
                    "asset_type": "all",
                    "kind": "database",
                    "message": f"无法读取 universe 快照：{type(exc).__name__}: {exc}",
                }
            )

        calendar = None
        try:
            from app.data.calendar import get_calendar

            calendar = get_calendar()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"读取交易日历失败：{exc}")
            gaps.append(
                {
                    "asset_type": "all",
                    "kind": "calendar",
                    "message": "无法读取交易日历，不能判断全量池是否最新（按未就绪处理）",
                }
            )

        stock_bars = _stock_bars_mode(settings) if "stock" in types else None
        if "stock" in types and calendar is not None:
            if stock_bars is None:
                gaps.append(
                    {
                        "asset_type": "stock",
                        "kind": "bars",
                        "message": "股票池没有任何本地日线行情",
                    }
                )
                steps.append("market")
            else:
                bars_lag = _lag_trading_days(stock_bars, expected, calendar)
                if bars_lag > 0:
                    gaps.append(
                        {
                            "asset_type": "stock",
                            "kind": "bars",
                            "as_of": stock_bars.isoformat(),
                            "lag": bars_lag,
                            "message": (
                                f"股票行情众数 {stock_bars}（落后 {bars_lag} 个交易日），"
                                "全市场扫描会漏掉停更标的"
                            ),
                        }
                    )
                    steps.append("market")

        for asset in types:
            row = snapshot.get(asset) or {}
            count = int(row.get("n") or 0)
            counts[asset] = count
            with_returns = int(row.get("with_returns") or 0)
            ratio = (with_returns / count) if count > 0 else 0.0
            coverage[asset] = {
                "total": count,
                "with_returns": with_returns,
                "ratio": round(ratio, 4),
            }
            raw = row.get("returns_as_of")
            value = _as_date(raw)
            as_of[asset] = value.isoformat() if value else None
            if count <= 0:
                gaps.append(
                    {
                        "asset_type": asset,
                        "kind": "empty",
                        "message": f"{asset} 池为空（universe 没有该资产类型）",
                    }
                )
                continue
            # 全集语义：不看覆盖率百分比，改为逐标的确定性状态（见下方 status 判定）。
            if value is None:
                gaps.append(
                    {
                        "asset_type": asset,
                        "kind": "returns",
                        "count": count,
                        "message": f"{asset} 池 {count:,} 只，但收益快照没有日期",
                    }
                )
                steps.append("universe_stock" if asset == "stock" else "universe_fund")
                continue
            if calendar is None:
                continue
            lag = _lag_trading_days(value, expected, calendar)
            allowed = _ALLOWED_RETURNS_LAG.get(asset, 0)
            if lag > allowed:
                gaps.append(
                    {
                        "asset_type": asset,
                        "kind": "returns",
                        "count": count,
                        "as_of": value.isoformat(),
                        "lag": lag,
                        "allowed_lag": allowed,
                        "message": (
                            f"{asset} 池 {count:,} 只，收益快照截至 {value}"
                            f"（落后 {lag} 个交易日）"
                        ),
                    }
                )
                steps.append("universe_stock" if asset == "stock" else "universe_fund")

        # ---- 逐标的确定性状态（全集语义）--------------------------------
        # 不再用覆盖率百分比：池内每个标的必须有确定状态。ok/insufficient/
        # suspended/unlisted/no_source 都算「已确认」；unknown 一律不达标，
        # 并把未确认清单（样本 + 计数）暴露给调用方。
        stale_before = _shift_trading_days(expected, _SUSPEND_LAG_TRADING_DAYS, calendar)
        try:
            breakdown = _status_breakdown(settings, types, stale_before=stale_before)
        except Exception as exc:  # noqa: BLE001 - 状态算不出来也必须 fail-closed
            logger.warning(f"计算逐标的数据状态失败：{exc}")
            breakdown = {}
            gaps.append(
                {
                    "asset_type": "all",
                    "kind": "database",
                    "message": f"无法计算逐标的数据状态：{type(exc).__name__}: {exc}",
                }
            )
        try:
            adjust_mix = _adjust_mix(settings, types)
        except Exception as exc:  # noqa: BLE001 - 口径分布只做展示，不参与放行
            logger.debug(f"统计复权口径分布失败：{exc}")
            adjust_mix = {}
        for asset, mix in adjust_mix.items():
            if asset in coverage:
                coverage[asset]["adjust"] = mix

        for asset in types:
            counts_by_status = {
                str(k): int(v) for k, v in (breakdown.get(asset) or {}).items()
            }
            status[asset] = counts_by_status
            if asset in coverage:
                coverage[asset]["status"] = counts_by_status
            unknown = counts_by_status.get("unknown", 0)
            if unknown <= 0:
                continue
            samples: list[dict[str, Any]] = []
            try:
                samples = _status_samples(
                    settings, [asset], stale_before=stale_before
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"读取未确认清单失败：{exc}")
            total = counts.get(asset, 0)
            confirmed = total - unknown
            detail = "、".join(
                f"{_STATUS_LABELS.get(k, k)} {v:,}"
                for k, v in sorted(counts_by_status.items(), key=lambda kv: -kv[1])
                if k != "unknown"
            )
            gaps.append(
                {
                    "asset_type": asset,
                    "kind": "unconfirmed",
                    "count": unknown,
                    "total": total,
                    "status": counts_by_status,
                    "samples": samples,
                    "message": (
                        f"{asset} 池 {total:,} 只，{confirmed:,} 只有确定状态"
                        f"（{detail or '无'}），剩余 {unknown:,} 只未确认："
                        "既没有行情，也没有源侧确认（未上市/源不覆盖）。"
                        "未确认不算达标，不会用覆盖率百分比放行"
                    ),
                }
            )
            unconfirmed.extend(samples)
            if asset == "etf":
                # 全市场 ETF 补历史是联网重活，只允许手动触发。
                manual_steps.append("etf_history")
            elif asset == "stock":
                steps.append("market")
            else:
                steps.append("universe_fund")
    ordered = [s for s in ("market", "universe_stock", "universe_fund") if s in steps]
    manual_ordered = [s for s in ("etf_history",) if s in manual_steps]
    if not gaps:
        expected_text = expected.isoformat() if expected else "未知"
        summary = "；".join(
            f"{asset} {counts.get(asset, 0):,} 只（"
            + "、".join(
                f"{_STATUS_LABELS.get(k, k)} {v:,}"
                for k, v in sorted(status.get(asset, {}).items(), key=lambda kv: -kv[1])
            )
            + "）"
            for asset in types
            if counts.get(asset)
        )
        message = (
            f"全量池已是最新且全集状态已确认：{summary or '无'}（目标日 {expected_text}）。"
        )
        return UniverseReadiness(
            ready=True,
            level=freshness.level,
            message=message,
            expected=expected,
            counts=counts,
            as_of=as_of,
            coverage=coverage,
            status=status,
            unconfirmed=unconfirmed,
            refresh_steps=[],
            manual_steps=[],
            checked_at=checked_at,
        )

    gap_text = "；".join(str(g["message"]) for g in gaps)
    estimates = {
        "market": "约 60–120 分钟（5,000+ 标的逐只增量，受数据源限流影响）",
        "universe_stock": "约 10–30 秒（只读本地日线，不联网）",
        "universe_fund": "约 2–6 分钟（重建基金/ETF 全市场池 + 本地重算 ETF 收益）",
        "etf_history": "约 30–120 分钟（1,600+ 只 ETF 逐只联网补历史，受数据源限流影响）",
    }
    all_steps = [*ordered, *manual_ordered]
    estimate_text = "；".join(
        f"{key}: {estimates[key]}" for key in all_steps if key in estimates
    )
    fix_text = " → ".join(all_steps) if all_steps else "重新检查数据源"
    if manual_ordered:
        fix_text += "（其中 etf_history 需手动补齐）"
    message = (
        f"全量池未就绪，已停止筛选（不会退回旧池或子集）：{gap_text}。"
        f"需要先补齐：{fix_text}。"
        + (f"预计耗时（仅供参考）：{estimate_text}。" if estimate_text else "")
    )
    return UniverseReadiness(
        ready=False,
        level="stale" if freshness.level == "ok" else freshness.level,
        message=message,
        expected=expected,
        counts=counts,
        as_of=as_of,
        coverage=coverage,
        status=status,
        unconfirmed=unconfirmed,
        gaps=gaps,
        refresh_steps=ordered,
        manual_steps=manual_ordered,
        estimates={key: estimates[key] for key in all_steps if key in estimates},
        checked_at=checked_at,
    )


def sync_activity(settings: AppSettings, seconds: int = 120) -> dict[str, Any]:
    """最近是否有进程在写 `sync_state`（Web 补齐或外部 CLI 全量同步）。

    返回 ``{"active", "last_activity_at", "age_seconds"}``。异常时按「没有活动」
    返回并记日志——检查失败不应让选股直接 500。
    """
    try:
        with get_engine(settings).connect() as conn:
            last = conn.execute(text("SELECT max(updated_at) FROM sync_state")).scalar()
    except Exception as exc:  # noqa: BLE001 - 检查失败不应让选股直接 500
        logger.warning(f"检查同步活动失败：{exc}")
        return {"active": False, "last_activity_at": None, "age_seconds": None}
    if not isinstance(last, datetime):
        return {"active": False, "last_activity_at": None, "age_seconds": None}
    now = datetime.now(last.tzinfo) if last.tzinfo else datetime.now()
    age = max(0, int((now - last).total_seconds()))
    return {
        "active": age <= seconds,
        "last_activity_at": last.isoformat(timespec="seconds"),
        "age_seconds": age,
    }


def _recent_sync_activity(settings: AppSettings, seconds: int = 120) -> bool:
    """兼容旧调用：只关心「是否正在写入」。"""
    return bool(sync_activity(settings, seconds)["active"])


def start_background_refresh(
    settings: AppSettings,
    readiness: UniverseReadiness,
    *,
    trigger: str = "auto",
    steps: Iterable[str] | None = None,
) -> tuple[bool, str]:
    """启动后台补齐；已有任务/外部同步时返回 False + 可读原因。"""
    wanted = list(steps) if steps is not None else list(readiness.refresh_steps)
    if not wanted:
        return False, "没有可执行的补齐步骤。"
    from app.web.refresh_all_job import refresh_all_jobs

    if refresh_all_jobs.is_running():
        current = refresh_all_jobs.status()
        return False, (
            f"已有一个补齐任务在跑（当前步骤：{current.current_step or '准备中'}，"
            f"已运行 {int(current.elapsed_seconds or 0)} 秒），等它跑完再试。"
        )
    activity = sync_activity(settings)
    if activity["active"]:
        return False, (
            "已有全量同步在写入（sync_state 最近 "
            f"{activity['age_seconds']} 秒内有更新），请等它完成后再试。"
        )

    return refresh_all_jobs.start(settings, steps=wanted, trigger=trigger)


def refresh_now(
    settings: AppSettings,
    readiness: UniverseReadiness,
    *,
    progress: Callable[[str], None] | None = None,
    steps: Iterable[str] | None = None,
) -> None:
    """CLI 用的同步补齐；完成后由调用方重新体检，仍不达标必须报错退出。"""
    say = progress or (lambda _msg: None)
    wanted = list(steps) if steps is not None else [*readiness.refresh_steps, *readiness.manual_steps]
    for step in wanted:
        if step == "market":
            from app.data.sync import sync_watchlist

            say("行情：正在增量同步全市场（持仓/在途/候选会一并刷新）……")
            report = sync_watchlist(
                settings, register=True, reset_backoff=True, all_instruments=True
            )
            say(
                f"行情：完成，更新 {len(report.succeeded)} 只、"
                f"失败 {len(report.failed)} 只（目标日 {report.target_date or '未知'}）"
            )
        elif step == "universe_stock":
            from app.data.universe import sync_stock_universe_from_bars

            say("股票收益快照：正在从本地日线重算……")
            rows = sync_stock_universe_from_bars(settings)
            say(f"股票收益快照：写回 {rows:,} 只")
        elif step == "universe_fund":
            from app.data.etf_backfill import backfill_etf_returns
            from app.data.universe import build_universe

            say("基金/ETF 收益快照：正在重建全市场池……")
            report = build_universe(settings, include_stocks=False)
            by_asset = dict(getattr(report, "by_asset", {}) or {})
            say(
                f"基金/ETF 收益快照：重建完成，基金 {int(by_asset.get('fund', 0) or 0):,} 只、"
                f"ETF {int(by_asset.get('etf', 0) or 0):,} 只；正在用本地日线重算 ETF 收益……"
            )
            etf = backfill_etf_returns(settings, only_missing=False)
            say(
                f"基金/ETF 收益快照：完成，ETF 收益回填 {int(etf.get('updated', 0) or 0):,} 只"
                f"（失败 {int(etf.get('failed', 0) or 0):,} 只）"
            )
        elif step == "etf_history":
            from app.data.etf_backfill import backfill_etf_history

            frame = read_df(
                text(
                    "SELECT code FROM universe"
                    " WHERE asset_type = 'etf' AND ret_1y IS NULL"
                    + tradable_sql(get_engine(settings))
                    + " ORDER BY code"
                ),
                engine=get_engine(settings),
            )
            codes = [str(c) for c in frame["code"].tolist()] if not frame.empty else []
            if not codes:
                say("ETF 历史：没有需要补的标的。")
                continue
            say(f"ETF 历史：正在为 {len(codes):,} 只 ETF 联网补历史（可中断于步骤之间）……")

            def _report(index: int, total: int, code: str) -> None:
                if index == 1 or index % 50 == 0 or index == total:
                    say(f"ETF 历史：{index:,}/{total:,}（{code}）")

            report = backfill_etf_history(settings, codes=codes, progress=_report)
            say(
                f"ETF 历史：完成，写入日线 {int(getattr(report, 'written_bars', 0) or 0):,} 行、"
                f"更新收益 {int(getattr(report, 'updated_returns', 0) or 0):,} 只、"
                f"失败 {len(getattr(report, 'failed', {}) or {}):,} 只"
            )
        else:  # pragma: no cover - 防御性
            raise RuntimeError(f"未知补齐步骤：{step}")


def ensure_universe_ready(
    settings: AppSettings,
    asset_types: Iterable[str] | None = None,
    *,
    wait: bool = False,
    progress: Callable[[str], None] | None = None,
    trigger: str = "auto",
) -> UniverseReadiness:
    """体检并在需要时补齐。

    ``wait=False``（Web）：启动后台刷新后立即抛 `UniverseNotReady`；
    ``wait=True``（CLI）：同步补齐，仍不达标则抛 `UniverseNotReady`，
    绝不降级为旧池/子集继续跑。
    """
    readiness = check_universe_ready(settings, asset_types)
    if readiness.ready:
        return readiness

    activity = sync_activity(settings)
    if activity["active"]:
        raise UniverseNotReady(
            readiness,
            refresh_message=(
                "已有全量同步在写入（sync_state 最近 "
                f"{activity['age_seconds']} 秒内有更新），"
                "请等它完成后再试；不会用旧池出结果。"
            ),
        )

    wanted = [*readiness.refresh_steps]
    if trigger == "manual":
        wanted.extend(readiness.manual_steps)
    if not wait:
        if not wanted:
            raise UniverseNotReady(
                readiness,
                refresh_message=(
                    "没有可自动执行的补齐步骤；"
                    + (
                        f"需要手动补齐：{' → '.join(readiness.manual_steps)}。"
                        if readiness.manual_steps
                        else "请检查数据源与交易日历。"
                    )
                ),
            )
        started, message = start_background_refresh(
            settings, readiness, trigger=trigger, steps=wanted
        )
        raise UniverseNotReady(readiness, refresh_started=started, refresh_message=message)

    refresh_now(settings, readiness, progress=progress, steps=wanted)
    after = check_universe_ready(settings, asset_types)
    if not after.ready:
        raise UniverseNotReady(
            after,
            refresh_message="补齐后仍未达标；请查看缺口，不会用旧池出结果。",
        )
    return after


__all__ = [
    "UniverseNotReady",
    "UniverseReadiness",
    "check_universe_ready",
    "ensure_universe_ready",
    "refresh_now",
    "start_background_refresh",
    "sync_activity",
]
