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

from collections.abc import Iterable, Sequence
from datetime import date
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.config import normalize_code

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
) -> None:
    """写入/更新重建台账（attempts 每次 +1）。"""
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO adj_factor_build "
                "(code, asset_type, status, n_steps, first_date, last_date, note, attempts) "
                "VALUES (:code, :asset_type, :status, :n_steps, :first_date, :last_date, :note, 1) "
                "ON CONFLICT (code, asset_type) DO UPDATE SET "
                "status = EXCLUDED.status, n_steps = EXCLUDED.n_steps, "
                "first_date = EXCLUDED.first_date, last_date = EXCLUDED.last_date, "
                "note = EXCLUDED.note, attempts = adj_factor_build.attempts + 1, "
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
# 计算
# ---------------------------------------------------------------------------


def factor_for(dates: Iterable[Any], steps: pd.Series | None) -> np.ndarray:
    """取每个日期「不晚于该日」的最近阶梯因子；早于首个阶梯或没有阶梯时取 1.0。"""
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
    out[merged["pos"].to_numpy(dtype="int64")] = (
        merged["factor"].fillna(1.0).to_numpy(dtype="float64")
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
    "fetch_adjust_steps",
    "logout_source",
    "load_steps",
    "save_steps",
    "save_build",
    "load_build",
    "factor_for",
    "apply_qfq",
    "factor_decreases",
]
