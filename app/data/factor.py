"""后复权阶梯因子与人情口径（方案 A，2026-11-24）。

037 数据包的「后复权因子」是**逐日序列**（后复权价 / 不复权价），实测逐日波动，
按 qfq = raw × f / f(last) 现算会把因子噪声注入所有指标（docs/design/
data-package-import.md §7.2：20 日动量差 14.8%、60 日波动差 14.3%）。
方案 A 改用 baostock `query_adjust_factor` 的**除权除息日阶梯因子**：

    hfq(t) = raw(t) × backAdjustFactor(t)
    qfq(t) = raw(t) × f(t) / f(last)

它与库内既有 qfq 的价格相对差中位数 9.3e-8（50 只样本），可验证、可增量维护：
除权除息日之外的日期因子不变，所以只存阶梯行（每代码十几到几十行）。

本模块只做三件事：
* 抓取 / 落库阶梯因子（adj_factor_step）与重建台账（adj_factor_build）；
* 按日期取「不晚于该日」的最近因子（`factor_for`，等价 SQL 的 asof join）；
* 把不复权价按因子折算成前复权（`apply_qfq`）。

注意：baostock 的因子并非严格单调（000002 在 1991-04-02、1991-04-16、
2020-11-19、2025-01-09 出现下降），这是源数据事实；库内既有 qfq 本来就含
同样的跳变，所以**不做 cumulative-max 修复**，只在重建台账的 note 里记录。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

from app.config import normalize_code

logger = logging.getLogger(__name__)

#: 写入阶梯行时的来源标记
STEP_SRC = "baostock"

#: 需要按因子折算的价格列（成交量/成交额不复权）
PRICE_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "pre_close")

#: 视为接口「不支持该代码」的错误码（北交所 bj. 前缀在 baostock 无数据）
UNSUPPORTED_ERROR_CODES: frozenset[str] = frozenset({"10004011"})

_SOURCE: Any = None


def _source() -> Any:
    """延迟构造 BaostockSource 单例（导入 baostock 很贵，测试不一定要用）。"""
    global _SOURCE
    if _SOURCE is None:
        from app.data.sources.baostock_source import BaostockSource

        _SOURCE = BaostockSource()
    return _SOURCE


def logout_source() -> None:
    """释放 baostock 会话（脚本收尾用）。"""
    global _SOURCE
    if _SOURCE is not None:
        try:
            _SOURCE.logout()
        finally:
            _SOURCE = None


def fetch_adjust_steps(
    code: str,
    asset_type: str = "stock",
    *,
    start: date | None = None,
    end: date | None = None,
) -> list[tuple[date, Decimal]]:
    """抓取一只标的的阶梯因子；返回按日期升序的 [(除权除息日, 累计因子)]。"""
    return _source().fetch_adjust_factors(code, asset_type, start=start, end=end)


def fetch_daily_steps(day: date) -> list[tuple[str, date, Decimal]]:
    """某一天全市场的除权除息事件：[(baostock 代码, 事件日, 累计因子)]。

    一次调用覆盖全市场，日更维护用它（见 `maintain_daily_factors`）。
    """
    return _source().fetch_daily_adjust_factors(day)


# ---------------------------------------------------------------------------
# 落库
# ---------------------------------------------------------------------------


def load_steps(engine: Engine, code: str, asset_type: str) -> pd.Series:
    """读取阶梯因子；索引是除权除息日（DatetimeIndex），值是 float 因子。"""
    sql = text(
        "SELECT trade_date, hfq_factor FROM adj_factor_step "
        "WHERE code = :code AND asset_type = :asset_type ORDER BY trade_date"
    )
    with engine.connect() as conn:
        rows = conn.execute(sql, {"code": normalize_code(code), "asset_type": asset_type}).all()
    if not rows:
        return pd.Series(dtype="float64")
    index = pd.to_datetime([row[0] for row in rows])
    values = [float(row[1]) for row in rows]
    return pd.Series(values, index=index, dtype="float64", name="hfq_factor")


def save_steps(
    engine: Engine,
    code: str,
    asset_type: str,
    steps: Sequence[tuple[date, Decimal | float]],
    *,
    src: str = STEP_SRC,
    replace: bool = True,
) -> int:
    """写入阶梯因子（同一代码先删后插，整体一个事务）。

    空列表 + replace=True 只删除旧阶梯行，不写入任何内容（无公司行动 = 因子 1.0）。
    """
    code = normalize_code(code)
    rows = [
        {
            "code": code,
            "asset_type": asset_type,
            "trade_date": day,
            "hfq_factor": Decimal(str(factor)),
            "src": src,
        }
        for day, factor in steps
    ]
    with engine.begin() as conn:
        if replace:
            conn.execute(
                text("DELETE FROM adj_factor_step WHERE code = :code AND asset_type = :asset_type"),
                {"code": code, "asset_type": asset_type},
            )
        if rows:
            conn.execute(
                text(
                    "INSERT INTO adj_factor_step (code, asset_type, trade_date, hfq_factor, src) "
                    "VALUES (:code, :asset_type, :trade_date, :hfq_factor, :src) "
                    "ON CONFLICT (code, asset_type, trade_date) DO UPDATE SET "
                    "hfq_factor = EXCLUDED.hfq_factor, src = EXCLUDED.src, "
                    "updated_at = CURRENT_TIMESTAMP"
                ),
                rows,
            )
    return len(rows)


def save_build(
    engine: Engine,
    code: str,
    asset_type: str,
    *,
    status: str,
    n_steps: int = 0,
    first_date: date | None = None,
    last_date: date | None = None,
    note: str | None = None,
    bump_attempts: bool = True,
) -> None:
    """写入/更新重建台账（默认 attempts 每次 +1；日更维护传 False）。"""
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO adj_factor_build "
                "(code, asset_type, status, n_steps, first_date, last_date, note, attempts) "
                "VALUES (:code, :asset_type, :status, :n_steps, :first_date, :last_date, :note, 1) "
                "ON CONFLICT (code, asset_type) DO UPDATE SET "
                "status = EXCLUDED.status, n_steps = EXCLUDED.n_steps, "
                "first_date = EXCLUDED.first_date, last_date = EXCLUDED.last_date, "
                "note = EXCLUDED.note, attempts = adj_factor_build.attempts + :bump, "
                "updated_at = CURRENT_TIMESTAMP"
            ),
            {
                "code": normalize_code(code),
                "asset_type": asset_type,
                "status": status,
                "n_steps": n_steps,
                "first_date": first_date,
                "last_date": last_date,
                "note": note,
                "bump": 1 if bump_attempts else 0,
            },
        )


def load_build(engine: Engine) -> dict[tuple[str, str], dict[str, Any]]:
    """读取全部台账行：{(code, asset_type): {status, n_steps, attempts, ...}}。"""
    sql = text(
        "SELECT code, asset_type, status, n_steps, first_date, last_date, note, attempts "
        "FROM adj_factor_build"
    )
    with engine.connect() as conn:
        rows = conn.execute(sql).mappings().all()
    return {(row["code"], row["asset_type"]): dict(row) for row in rows}


# ---------------------------------------------------------------------------
# 日更维护（全市场除权除息事件）
# ---------------------------------------------------------------------------

#: 复权因子日更水位的载体（复用 sync_state，不额外建表）
DAILY_STATE_CODE = "__adj_factor__"
DAILY_STATE_TYPE = "adj_factor"

#: 只在 EFT/LOF 代码段出现的后缀（无法从 instruments 判定时的兜底）
_ETF_PREFIXES: tuple[str, ...] = ("15", "16", "18", "50", "51", "52", "56", "58")


def load_sync_day(engine: Engine) -> date | None:
    """读日更水位（已抓到哪一天的除权除息事件）。"""
    sql = text(
        "SELECT last_date FROM sync_state WHERE code = :code AND data_type = :data_type "
        "AND adjust = 'none'"
    )
    with engine.connect() as conn:
        value = conn.execute(
            sql, {"code": DAILY_STATE_CODE, "data_type": DAILY_STATE_TYPE}
        ).scalar()
    return _as_date(value)  # SQLite 不返回 date 对象，统一走字符串兜底


def save_sync_day(engine: Engine, day: date) -> None:
    """推进日更水位（只进不退）。"""
    params = {"code": DAILY_STATE_CODE, "data_type": DAILY_STATE_TYPE, "day": day}
    with engine.begin() as conn:
        result = conn.execute(
            text(
                "UPDATE sync_state SET "
                "last_date = CASE WHEN last_date IS NULL OR last_date < :day "
                "THEN :day ELSE last_date END, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE code = :code AND data_type = :data_type AND adjust = 'none'"
            ),
            params,
        )
        if not result.rowcount:
            conn.execute(
                text(
                    "INSERT INTO sync_state (code, data_type, adjust, last_date) "
                    "VALUES (:code, :data_type, 'none', :day)"
                ),
                params,
            )


def _guess_asset_type(code: str) -> str:
    return "etf" if code.startswith(_ETF_PREFIXES) else "stock"


def resolve_asset_types(engine: Engine, codes: Iterable[str]) -> dict[str, str]:
    """按 instruments 判定代码的资产类型，查不到时按代码段兜底。"""
    wanted = sorted({normalize_code(code) for code in codes if code})
    if not wanted:
        return {}
    sql = text(
        "SELECT code, asset_type FROM instruments "
        "WHERE code IN :codes AND asset_type IN ('stock', 'etf')"
    ).bindparams(bindparam("codes", expanding=True))
    with engine.connect() as conn:
        rows = conn.execute(sql, {"codes": wanted}).all()
    out = {str(row[0]): str(row[1]) for row in rows}
    for code in wanted:
        out.setdefault(code, _guess_asset_type(code))
    return out


def upsert_step(
    engine: Engine,
    code: str,
    asset_type: str,
    trade_date: date,
    factor: Decimal | float,
    *,
    src: str = STEP_SRC,
) -> None:
    """写入单个阶梯行（同键覆盖；日更只追加事件日，不重写整段）。"""
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO adj_factor_step (code, asset_type, trade_date, hfq_factor, src) "
                "VALUES (:code, :asset_type, :trade_date, :hfq_factor, :src) "
                "ON CONFLICT (code, asset_type, trade_date) DO UPDATE SET "
                "hfq_factor = EXCLUDED.hfq_factor, src = EXCLUDED.src, "
                "updated_at = CURRENT_TIMESTAMP"
            ),
            {
                "code": normalize_code(code),
                "asset_type": asset_type,
                "trade_date": trade_date,
                # 按原类型绑定（Decimal 给 psycopg、float 给 SQLite 测试），
                # 统一转 Decimal 会让 SQLite 无法绑定参数。
                "hfq_factor": factor,
                "src": src,
            },
        )


def _as_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def refresh_build_row(engine: Engine, code: str, asset_type: str) -> int:
    """按库里实际阶梯行重算台账（日更后调用，不计重建次数）。"""
    sql = text(
        "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM adj_factor_step "
        "WHERE code = :code AND asset_type = :asset_type"
    )
    with engine.connect() as conn:
        row = conn.execute(
            sql, {"code": normalize_code(code), "asset_type": asset_type}
        ).one()
    n_steps = int(row[0] or 0)
    save_build(
        engine,
        code,
        asset_type,
        status="done" if n_steps else "no_events",
        n_steps=n_steps,
        first_date=_as_date(row[1]),
        last_date=_as_date(row[2]),
        note="日更维护",
        bump_attempts=False,
    )
    return n_steps


def _date_range(start: date, end: date) -> Iterable[date]:
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def maintain_daily_factors(
    engine: Engine,
    *,
    end: date | None = None,
    max_days: int = 90,
    should_stop: Any = None,
) -> dict[str, Any]:
    """把「日更水位 + 1」到 `end` 的除权除息事件补进 adj_factor_step。

    每个工作日一次 `query_daily_adjust_factor`（全市场一次调用）。失败的那天
    水位不推进，下次重跑会从它继续；最多补 `max_days` 个工作日，剩下的下一轮接上。
    返回摘要（days/events/codes/errors/watermark_before/after）。
    """
    end = end or date.today()
    watermark = load_sync_day(engine)
    start = (watermark + timedelta(days=1)) if watermark else end - timedelta(days=7)
    summary: dict[str, Any] = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "watermark_before": watermark.isoformat() if watermark else None,
        "watermark_after": None,
        "days": 0,
        "events": 0,
        "codes": 0,
        "truncated": False,
        "errors": [],
    }
    if start > end:
        summary["skipped"] = "已是最新"
        return summary

    days = [day for day in _date_range(start, end) if day.weekday() < 5]
    if len(days) > max_days:
        days = days[:max_days]
        summary["truncated"] = True

    last_ok = watermark
    for day in days:
        if should_stop is not None and should_stop():
            summary["stopped"] = True
            break
        try:
            events = fetch_daily_steps(day)
        except Exception as exc:  # noqa: BLE001 - 单日失败不推进水位，下次重试
            logger.warning(f"[复权因子] {day} 拉取失败：{type(exc).__name__}: {exc}")
            summary["errors"].append(f"{day.isoformat()}: {exc}")
            break

        parsed: list[tuple[str, date, Decimal]] = []
        for symbol, event_day, factor in events:
            code = symbol.split(".", 1)[-1] if "." in symbol else symbol
            parsed.append((normalize_code(code), event_day, factor))

        types = resolve_asset_types(engine, [code for code, _, _ in parsed])
        touched: set[tuple[str, str]] = set()
        for code, event_day, factor in parsed:
            asset_type = types.get(code) or _guess_asset_type(code)
            upsert_step(engine, code, asset_type, event_day, factor)
            touched.add((code, asset_type))
        for code, asset_type in sorted(touched):
            refresh_build_row(engine, code, asset_type)

        summary["days"] += 1
        summary["events"] += len(parsed)
        summary["codes"] += len(touched)
        last_ok = day
        if parsed:
            logger.info(f"[复权因子] {day} 除权除息 {len(parsed)} 条，覆盖 {len(touched)} 只")

    if last_ok is not None and last_ok != watermark:
        save_sync_day(engine, last_ok)
        summary["watermark_after"] = last_ok.isoformat()
    return summary


# ---------------------------------------------------------------------------
# 计算
# ---------------------------------------------------------------------------


def factor_for(dates: Iterable[Any], steps: pd.Series | None) -> np.ndarray:
    """取每个日期「不晚于该日」的最近阶梯因子。

    早于首个阶梯的日期用**首条阶梯因子**兜底，而不是 1.0：厂商（baostock）
    的因子表可能从首个可追溯事件才开始，把此前视作 1.0 会在首条阶梯当天
    造出一个量级为 f1/f_last 的假跳变（510500 曾出现 −67% 的一天）。
    """
    values = pd.to_datetime(pd.Series(list(dates)), errors="coerce")
    n = len(values)
    out = np.ones(n, dtype="float64")
    if n == 0 or steps is None or len(steps) == 0:
        return out

    right = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(steps.index),
            "factor": steps.to_numpy(dtype="float64"),
        }
    ).dropna(subset=["trade_date"])
    right = right[right["factor"] > 0].sort_values("trade_date")
    if right.empty:
        return out

    left = pd.DataFrame({"trade_date": values, "pos": np.arange(n, dtype="int64")})
    left = left.dropna(subset=["trade_date"]).sort_values("trade_date")
    if left.empty:
        return out
    merged = pd.merge_asof(left, right, on="trade_date", direction="backward")
    baseline = float(right["factor"].iloc[0])
    out[merged["pos"].to_numpy(dtype="int64")] = (
        merged["factor"].fillna(baseline).to_numpy(dtype="float64")
    )
    return out


def apply_qfq(frame: pd.DataFrame, steps: pd.Series | None) -> pd.DataFrame:
    """把不复权价按阶梯因子折成前复权（qfq = raw × f / f(last)）。

    只改 PRICE_COLUMNS 里的价格列；frame 需含 trade_date 列，建议按日期升序。
    """
    if frame is None or frame.empty:
        return frame
    out = frame.copy()
    dates = pd.to_datetime(out["trade_date"], errors="coerce")
    factors = factor_for(dates, steps)
    last_factor = float(factor_for([dates.max()], steps)[0]) if dates.notna().any() else 1.0
    if not np.isfinite(last_factor) or last_factor <= 0:
        last_factor = 1.0
    scale = factors / last_factor
    for column in PRICE_COLUMNS:
        if column in out.columns:
            out[column] = out[column].astype("float64") * scale
    out.attrs["adjust"] = "qfq"
    out.attrs["factor_last"] = last_factor
    out.attrs["factor_steps"] = 0 if steps is None else len(steps)
    return out


def factor_decreases(steps: Sequence[tuple[date, Decimal | float]]) -> list[date]:
    """列出阶梯因子的下降点（源数据异常，仅记录，不修复）。"""
    out: list[date] = []
    previous: float | None = None
    for day, factor in steps:
        value = float(factor)
        if previous is not None and value < previous - 1e-9:
            out.append(day)
        previous = value
    return out


__all__ = [
    "STEP_SRC",
    "UNSUPPORTED_ERROR_CODES",
    "PRICE_COLUMNS",
    "DAILY_STATE_CODE",
    "DAILY_STATE_TYPE",
    "fetch_adjust_steps",
    "fetch_daily_steps",
    "logout_source",
    "load_steps",
    "save_steps",
    "save_build",
    "load_build",
    "load_sync_day",
    "save_sync_day",
    "resolve_asset_types",
    "upsert_step",
    "refresh_build_row",
    "maintain_daily_factors",
    "factor_for",
    "apply_qfq",
    "factor_decreases",
]
