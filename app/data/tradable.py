"""北交所 / 不可交易标的的统一判定与过滤。

规则只作用于 `asset_type='stock'`：`88` 前缀里还有 12 条场外基金，
按段位一刀切会误伤（有测试盯着）。
"""

from __future__ import annotations

from typing import Any

BSE_STOCK_PREFIXES = ("43", "83", "87", "88", "92")
EXCLUDE_REASON = "北交所标的不参与选股与交易"
EXCLUDE_SOURCE = "policy"


def is_bse_stock(code: Any, asset_type: Any) -> bool:
    """正常上市但本系统不交易的北交所股票。"""
    if str(asset_type) != "stock":
        return False
    text_code = str(code or "").strip()
    return text_code.startswith(BSE_STOCK_PREFIXES)


def filter_tradable_frame(frame: Any) -> Any:
    """DataFrame 侧过滤；没有 tradable 列（旧库/测试镜像）时原样返回。

    不用 ``astype(bool)``：SQLite 镜像可能把布尔值读成字符串，
    pandas 的布尔转换会直接抛 TypeError。
    """
    if frame is None or not hasattr(frame, "columns") or "tradable" not in frame.columns:
        return frame
    if len(frame) == 0:
        return frame

    def _tradable(value: Any) -> bool:
        if value is None or value != value:  # NaN
            return True
        if isinstance(value, str):
            return value.strip().lower() not in {"false", "0", "f", "no", "n"}
        return bool(value)

    return frame[frame["tradable"].map(_tradable)]


def has_tradable_column(engine: Any, table: str = "universe") -> bool:
    """旧库或内存 SQLite 镜像可能还没有 tradable 列。"""
    from sqlalchemy import inspect

    try:
        return "tradable" in {col["name"] for col in inspect(engine).get_columns(table)}
    except Exception:  # noqa: BLE001
        return False


def tradable_sql(engine: Any, table: str = "universe", alias: str = "") -> str:
    """返回可直接拼进 WHERE 的条件；无列时返回空串。"""
    if not has_tradable_column(engine, table):
        return ""
    prefix = f"{alias}." if alias else ""
    return f" AND COALESCE({prefix}tradable, TRUE)"

