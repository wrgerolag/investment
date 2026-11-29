"""数据体检（data-health）：只读巡检全市场数据覆盖、缺口、异常与台账。

六项检查（对应 docs/design/data-gap-fill-and-daily-refresh.md §2.6）：

1. 覆盖率：各资产类型「最新交易日有行」/ active 标的比例；
2. 退市覆盖：交易所名录里的标的，本地行情是否覆盖到退市日附近；
3. 行情缺口：active 标的按交易日算落后全市场最新日 > 5 天；
4. 价格异常：近 N 天 |日收益| > 35% 且当天没有因子阶梯（折算/除权未建模）；
5. 因子台账：adj_factor_build 状态分布 + 因子水位 vs 行情最新日；
6. 快照水位：`__snapshot__`（每日全市场快照）。

**只读**：不写行情、不写因子，只生成 `data/reports/data_health_<stamp>.md/.json`。
"""

from __future__ import annotations

import json
import time
from bisect import bisect_right
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy import text

from app.data.tradable import is_b_share, is_bse_stock, is_out_of_scope_stock
from app.db import read_df

#: 覆盖率低于此值判 warn
COVERAGE_WARN = 0.98
#: 落后全市场最新日超过这么多个交易日 → 记为缺口
GAP_TRADING_DAYS = 5
#: 单日收益绝对值超过此值算价格异常。取 35% 而不是 20%：科创板/创业板日限 20%、
#: 北交所日限 30%，这些是制度内的真实波动，20% 会把它们全报成异常（实测 108 处）；
#: 35% 以上基本只剩未建模的除权/份额折算/重新上市等数据事件。
ANOMALY_RETURN = 0.35
#: 价格异常回看天数
ANOMALY_LOOKBACK_DAYS = 60
#: 报告最多列出的明细行数
TOP_ROWS = 20
#: 报告默认目录
REPORT_DIR = Path("data/reports")


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    stamp = pd.Timestamp(value)
    return None if pd.isna(stamp) else stamp.date()


def market_last(engine: Any) -> dict[str, date]:
    """各资产类型不复权日线的最新交易日。"""
    frame = read_df(
        text(
            "select asset_type, max(trade_date) as last_date from daily_bars "
            "where adjust = 'none' group by asset_type"
        ),
        engine=engine,
    )
    return {str(row["asset_type"]): _as_date(row["last_date"]) for _, row in frame.iterrows()}


def coverage(engine: Any, market: dict[str, date] | None = None) -> dict[str, dict[str, Any]]:
    """各资产类型 active 标的在最新交易日的覆盖率。

    北交所标的与 B 股不参与选股与交易（app.data.tradable），同步链路也跳过
    它们，因此**不计入分母**：356 只 920xxx 会把股票覆盖率永久压在 93%，
    让体检永远报 warn，掩盖真正的缺口；B 股则是外币计价，混入会破坏人民币口径。
    """
    market = market or market_last(engine)
    out: dict[str, dict[str, Any]] = {}
    for asset_type, last_date in sorted(market.items()):
        frame = read_df(
            text(
                "select code from instruments "
                "where asset_type = :asset_type and lifecycle_status = 'active'"
            ),
            {"asset_type": asset_type},
            engine=engine,
        )
        codes = {str(code) for code in frame["code"]}
        excluded_bse = {code for code in codes if is_bse_stock(code, asset_type)}
        excluded_b = {code for code in codes if is_b_share(code, asset_type)}
        active = codes - excluded_bse - excluded_b
        have = 0
        if last_date is not None and active:
            frame = read_df(
                text(
                    "select distinct code from daily_bars "
                    "where asset_type = :asset_type and adjust = 'none' "
                    "and trade_date = :trade_date"
                ),
                {"asset_type": asset_type, "trade_date": last_date},
                engine=engine,
            )
            bars = {str(code) for code in frame["code"]}
            have = len(active & bars)
        out[asset_type] = {
            "active": len(active),
            "with_bar": have,
            "ratio": round(have / len(active), 4) if active else None,
            "last_date": last_date.isoformat() if last_date else None,
            "excluded_bse": len(excluded_bse),
            "excluded_b_share": len(excluded_b),
        }
    return out


def _last_bars(engine: Any) -> dict[tuple[str, str], date]:
    frame = read_df(
        text(
            "select asset_type, code, max(trade_date) as last_bar from daily_bars "
            "where adjust = 'none' group by asset_type, code"
        ),
        engine=engine,
    )
    out: dict[tuple[str, str], date] = {}
    for _, row in frame.iterrows():
        out[(str(row["asset_type"]), str(row["code"]))] = _as_date(row["last_bar"])
    return out


def delisted_coverage(
    engine: Any, last_bars: dict[tuple[str, str], date] | None = None
) -> dict[str, Any]:
    """退市标的的行情覆盖：有行情的比例、以及覆盖到退市日附近的比例。"""
    last_bars = last_bars if last_bars is not None else _last_bars(engine)
    frame = read_df(
        text(
            "select code, asset_type, max(delist_date) as delist_date "
            "from (select code, asset_type, delist_date from instruments "
            "      where lifecycle_status = 'delisted' "
            "      union all select code, 'stock', delist_date from instrument_delistings) AS listings "
            "group by code, asset_type"
        ),
        engine=engine,
    )
    total = len(frame)
    with_bars = 0
    covered = 0
    missing: list[dict[str, Any]] = []
    excluded = 0
    excluded_b = 0
    for _, row in frame.iterrows():
        code, asset_type = str(row["code"]), str(row["asset_type"])
        if is_out_of_scope_stock(code, asset_type):
            if is_b_share(code, asset_type):
                excluded_b += 1
            else:
                excluded += 1
            continue
        delist = _as_date(row["delist_date"])
        last = last_bars.get((asset_type, code))
        if last is None:
            missing.append({"code": code, "delist_date": str(delist) if delist else None})
            continue
        with_bars += 1
        if delist is None or last >= delist - timedelta(days=7):
            covered += 1
    return {
        "total": total,
        "with_bars": with_bars,
        "covered_near_delist": covered,
        "missing": missing[:TOP_ROWS],
        "missing_count": len(missing),
        "excluded_bse": excluded,
        "excluded_b_share": excluded_b,
    }


def stale_codes(
    engine: Any,
    market: dict[str, date] | None = None,
    last_bars: dict[tuple[str, str], date] | None = None,
) -> list[dict[str, Any]]:
    """active 标的里，落后全市场最新日超过 GAP_TRADING_DAYS 个交易日的清单。"""
    market = market or market_last(engine)
    last_bars = last_bars if last_bars is not None else _last_bars(engine)
    frame = read_df(
        text(
            "select code, asset_type from instruments "
            "where lifecycle_status = 'active'"
        ),
        engine=engine,
    )
    calendar_rows = read_df(
        text("select trade_date from trade_calendar where is_open order by trade_date"),
        engine=engine,
    )
    trading_days = [_as_date(v) for v in calendar_rows["trade_date"]]
    trading_days = [d for d in trading_days if d is not None]

    stale: list[dict[str, Any]] = []
    for _, row in frame.iterrows():
        code, asset_type = str(row["code"]), str(row["asset_type"])
        if is_out_of_scope_stock(code, asset_type):
            continue
        latest = market.get(asset_type)
        last = last_bars.get((asset_type, code))
        if latest is None:
            continue
        if last is None:
            stale.append({"code": code, "asset_type": asset_type, "last_bar": None, "lag": None})
            continue
        lag = bisect_right(trading_days, latest) - bisect_right(trading_days, last)
        if lag > GAP_TRADING_DAYS:
            stale.append(
                {"code": code, "asset_type": asset_type, "last_bar": last.isoformat(), "lag": lag}
            )
    stale.sort(key=lambda item: (-(item["lag"] or 10**6)))
    return stale


def price_anomalies(
    engine: Any, *, since: date, threshold: float = ANOMALY_RETURN
) -> dict[str, Any]:
    """近 N 天单日 |收益| > threshold 的行，以及当天是否有因子阶梯。"""
    frame = read_df(
        text(
            """
            with bars as (
                select code, asset_type, trade_date, close,
                       lag(close) over (
                           partition by asset_type, code order by trade_date
                       ) as prev_close
                from daily_bars
                where adjust = 'none' and trade_date >= :since
            )
            select code, asset_type, trade_date, prev_close, close
            from bars
            where prev_close is not null and prev_close > 0
              and abs(close / prev_close - 1) > :threshold
            order by abs(close / prev_close - 1) desc
            """
        ),
        {"since": since, "threshold": threshold},
        engine=engine,
    )
    steps = read_df(
        text(
            "select code, asset_type, trade_date from adj_factor_step "
            "where trade_date >= :since"
        ),
        {"since": since},
        engine=engine,
    )
    step_dates = {
        (str(row["code"]), str(row["asset_type"]), _as_date(row["trade_date"]))
        for _, row in steps.iterrows()
    }
    rows: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    for _, row in frame.iterrows():
        code, asset_type = str(row["code"]), str(row["asset_type"])
        if is_out_of_scope_stock(code, asset_type):
            continue
        day = _as_date(row["trade_date"])
        prev, close = float(row["prev_close"]), float(row["close"])
        item = {
            "code": code,
            "asset_type": asset_type,
            "trade_date": day.isoformat() if day else None,
            "ret": round(close / prev - 1, 4),
            "has_step": (code, asset_type, day) in step_dates,
        }
        rows.append(item)
        if not item["has_step"]:
            unresolved.append(item)
    return {
        "window": {"since": since.isoformat(), "threshold": threshold},
        "count": len(rows),
        "unresolved_count": len(unresolved),
        "rows": rows[:TOP_ROWS],
        "unresolved": unresolved[:TOP_ROWS],
    }


def factor_status(engine: Any, market: dict[str, date] | None = None) -> dict[str, Any]:
    """因子台账状态分布 + 因子水位 vs 行情最新日。"""
    market = market or market_last(engine)
    frame = read_df(
        text("select status, count(*) as n from adj_factor_build group by status order by n desc"),
        engine=engine,
    )
    builds = {str(row["status"]): int(row["n"]) for _, row in frame.iterrows()}
    frame = read_df(
        text(
            "select last_date from sync_state "
            "where data_type = 'adj_factor' and adjust = 'none' "
            "order by last_date desc nulls last limit 1"
        ),
        engine=engine,
    )
    watermark = _as_date(frame.iloc[0]["last_date"]) if not frame.empty else None
    stock_last = market.get("stock")
    return {
        "builds": builds,
        "watermark": watermark.isoformat() if watermark else None,
        "stock_last": stock_last.isoformat() if stock_last else None,
        "lag_days": (stock_last - watermark).days if watermark and stock_last else None,
    }


def snapshot_status(engine: Any) -> dict[str, Any]:
    """每日全市场快照的水位。"""
    frame = read_df(
        text(
            "select last_date, last_success_at from sync_state "
            "where code = '__snapshot__' and data_type = 'stock_spot'"
        ),
        engine=engine,
    )
    if frame.empty:
        return {"watermark": None, "last_success_at": None}
    row = frame.iloc[0]
    return {
        "watermark": str(row["last_date"])[:10] if row["last_date"] is not None else None,
        "last_success_at": str(row["last_success_at"])[:19] if row["last_success_at"] is not None else None,
    }


def _issues(summary: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    for asset_type, row in summary["coverage"].items():
        ratio = row.get("ratio")
        if ratio is not None and ratio < COVERAGE_WARN:
            issues.append(
                f"{asset_type} 最新日覆盖率 {ratio:.2%}（{row['with_bar']}/{row['active']}）低于 {COVERAGE_WARN:.0%}"
            )
    if summary["delisted"]["missing_count"]:
        issues.append(
            f"{summary['delisted']['missing_count']} 只退市标的没有任何本地日线（幸存者偏差缺口）"
        )
    gaps = [item for item in summary["stale"] if item.get("lag")]
    if gaps:
        issues.append(f"{len(gaps)} 只 active 标的行情落后超过 {GAP_TRADING_DAYS} 个交易日")
    if summary["anomalies"]["unresolved_count"]:
        issues.append(
            f"{summary['anomalies']['unresolved_count']} 处单日涨跌超过 {ANOMALY_RETURN:.0%} 且没有因子阶梯"
        )
    lag = summary["factor"].get("lag_days")
    if lag is not None and lag > 0:
        issues.append(f"因子水位落后行情最新日 {lag} 天")
    return issues


def collect(
    settings: Any = None,
    *,
    engine: Any = None,
    now: datetime | None = None,
    since_days: int = ANOMALY_LOOKBACK_DAYS,
) -> dict[str, Any]:
    """跑全部检查，返回可直接写 JSON 的汇总。"""
    started = time.perf_counter()
    now = now or datetime.now()
    if engine is None:
        from app.config import load_settings
        from app.db import get_engine

        settings = settings or load_settings()
        engine = get_engine(settings)

    market = market_last(engine)
    last_bars = _last_bars(engine)
    summary: dict[str, Any] = {
        "generated_at": now.isoformat(timespec="seconds"),
        "market_last": {k: v.isoformat() for k, v in market.items()},
        "coverage": coverage(engine, market),
        "delisted": delisted_coverage(engine, last_bars),
        "stale": stale_codes(engine, market, last_bars),
        "anomalies": price_anomalies(engine, since=now.date() - timedelta(days=since_days)),
        "factor": factor_status(engine, market),
        "snapshot": snapshot_status(engine),
    }
    summary["issues"] = _issues(summary)
    low_coverage = [
        asset_type
        for asset_type, row in summary["coverage"].items()
        if asset_type == "stock" and row.get("ratio") is not None and row["ratio"] < 0.9
    ]
    if low_coverage:
        summary["verdict"] = "fail"
    elif summary["issues"]:
        summary["verdict"] = "warn"
    else:
        summary["verdict"] = "ok"
    summary["elapsed_seconds"] = round(time.perf_counter() - started, 1)
    return summary


def _markdown(summary: dict[str, Any]) -> str:
    lines = [
        f"# 数据体检 {summary['generated_at']}",
        "",
        f"**结论：{summary['verdict']}**（耗时 {summary['elapsed_seconds']}s）",
        "",
    ]
    if summary["issues"]:
        lines += ["## 问题", ""]
        lines += [f"- {item}" for item in summary["issues"]]
        lines.append("")
    lines += [
        "## 覆盖",
        "",
        "| 资产 | active | 最新日有行 | 覆盖率 | 最新日 |",
        "|------|-------:|-----------:|-------:|--------|",
    ]
    for asset_type, row in summary["coverage"].items():
        ratio = "-" if row["ratio"] is None else f"{row['ratio']:.2%}"
        lines.append(
            f"| {asset_type} | {row['active']} | {row['with_bar']} | {ratio} | {row['last_date'] or '-'} |"
        )
    excluded_bse = sum(int(row.get("excluded_bse") or 0) for row in summary["coverage"].values())
    excluded_b = sum(int(row.get("excluded_b_share") or 0) for row in summary["coverage"].values())
    if excluded_bse:
        lines += [
            "",
            f"北交所标的 {excluded_bse} 只不计入覆盖率（不参与选股与交易，同步链路也不推进其行情）。",
        ]
    if excluded_b:
        lines += [
            f"B 股 {excluded_b} 只不计入覆盖率（港币/美元计价，不进入人民币组合）。",
        ]
    delisted = summary["delisted"]
    delisted_b = int(delisted.get("excluded_b_share") or 0)
    lines += [
        "",
        "## 退市覆盖",
        "",
        f"- 名录退市标的 {delisted['total']} 只，有本地日线 {delisted['with_bars']} 只，"
        f"覆盖到退市日附近 {delisted['covered_near_delist']} 只",
        f"- 完全无行情 {delisted['missing_count']} 只（幸存者偏差的真实缺口）",
    ]
    if delisted_b:
        lines.append(
            f"- B 股 {delisted_b} 只不计入退市覆盖（港币/美元计价，只保留历史前复权行）"
        )
    lines += [
        "",
        "## 行情缺口（落后 > 5 个交易日）",
        "",
    ]
    stale = [item for item in summary["stale"] if item.get("lag")]
    if stale:
        lines += ["| 代码 | 类型 | 最后一根 | 落后交易日 |", "|------|------|----------|-----------:|"]
        for item in stale[:TOP_ROWS]:
            lines.append(
                f"| {item['code']} | {item['asset_type']} | {item['last_bar']} | {item['lag']} |"
            )
    else:
        lines.append("无")
    anomalies = summary["anomalies"]
    lines += [
        "",
        f"## 价格异常（|日收益| > {anomalies['window']['threshold']:.0%}，"
        f"自 {anomalies['window']['since']} 起）",
        "",
        f"- 共 {anomalies['count']} 处，其中无因子阶梯 {anomalies['unresolved_count']} 处",
        "",
    ]
    if anomalies["unresolved"]:
        lines += ["| 代码 | 类型 | 日期 | 日收益 |", "|------|------|------|-------:|"]
        for item in anomalies["unresolved"]:
            lines.append(
                f"| {item['code']} | {item['asset_type']} | {item['trade_date']} | {item['ret']:.2%} |"
            )
    factor = summary["factor"]
    snapshot = summary["snapshot"]
    lines += [
        "",
        "## 因子与快照台账",
        "",
        f"- adj_factor_build：{factor['builds']}",
        f"- 因子水位：{factor['watermark'] or '-'}（行情最新日 {factor['stock_last'] or '-'}，"
        f"落后 {factor['lag_days'] if factor['lag_days'] is not None else '-'} 天）",
        f"- 快照水位：{snapshot['watermark'] or '-'}（最近成功 {snapshot['last_success_at'] or '-'}）",
        "",
    ]
    return "\n".join(lines)


def write_report(
    summary: dict[str, Any], *, out_dir: Path | None = None, now: datetime | None = None
) -> tuple[Path, Path]:
    """写 `data_health_<stamp>.md/.json`，返回两个路径。"""
    out_dir = out_dir or REPORT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    md_path = out_dir / f"data_health_{stamp}.md"
    json_path = out_dir / f"data_health_{stamp}.json"
    md_path.write_text(_markdown(summary), encoding="utf-8")
    json_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    return md_path, json_path


__all__ = [
    "ANOMALY_LOOKBACK_DAYS",
    "ANOMALY_RETURN",
    "COVERAGE_WARN",
    "GAP_TRADING_DAYS",
    "collect",
    "coverage",
    "delisted_coverage",
    "factor_status",
    "market_last",
    "price_anomalies",
    "snapshot_status",
    "stale_codes",
    "write_report",
]
