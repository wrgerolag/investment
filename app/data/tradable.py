"""北交所 / B 股 / 不可交易标的的统一判定与过滤。

规则只作用于 `asset_type='stock'`：`88` 前缀里还有 12 条场外基金，
按段位一刀切会误伤（有测试盯着）。

B 股（深市 200xxx、沪市 900xxx）以港币/美元计价，本系统统一按人民币
计价与结算，混入组合会在不换汇的情况下凭空产生汇率损益；国内账户也
需要单独的外汇账户才能交易。因此与北交所一样统一排除：同步链路不推进
其行情、数据体检不计入覆盖率与退市覆盖、回测宇宙不使用。
"""

from __future__ import annotations

from typing import Any

BSE_STOCK_PREFIXES = ("43", "83", "87", "88", "92")
EXCLUDE_REASON = "北交所标的不参与选股与交易"
B_SHARE_PREFIXES = ("200", "900")
B_SHARE_EXCLUDE_REASON = "B 股以港币/美元计价，不进入人民币组合"
EXCLUDE_SOURCE = "policy"


def is_bse_stock(code: Any, asset_type: Any) -> bool:
    """正常上市但本系统不交易的北交所股票。"""
    if str(asset_type) != "stock":
        return False
    text_code = str(code or "").strip()
    return text_code.startswith(BSE_STOCK_PREFIXES)


def is_b_share(code: Any, asset_type: Any) -> bool:
    """深市 B 股（200xxx）/ 沪市 B 股（900xxx）：外币计价，不进入人民币组合。"""
    if str(asset_type) != "stock":
        return False
    text_code = str(code or "").strip()
    return text_code.startswith(B_SHARE_PREFIXES)


def is_out_of_scope_stock(code: Any, asset_type: Any) -> bool:
    """本系统既不交易也不要求行情的股票（北交所 + B 股）。"""
    return is_bse_stock(code, asset_type) or is_b_share(code, asset_type)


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


__all__ = [
    "BSE_STOCK_PREFIXES",
    "B_SHARE_PREFIXES",
    "B_SHARE_EXCLUDE_REASON",
    "EXCLUDE_REASON",
    "EXCLUDE_SOURCE",
    "filter_tradable_frame",
    "has_tradable_column",
    "is_b_share",
    "is_bse_stock",
    "is_out_of_scope_stock",
    "tradable_sql",
]
