"""小工具：把 pandas / SQL 里五花八门的"空值"统一成 None。

为什么需要这个模块
------------------
`read_df` 走 pandas，SQL 的 **NULL 会被读成 float('nan')**。而 Python 里：

    bool(float('nan'))  ->  True
    float('nan') is None ->  False

于是所有 `if row["x"]:` 形式的"有没有值"判断，**在 NULL 上全都会误判为"有值"**，
接着 f-string 就把 `nan` 打印到用户面前。

这个坑在本项目里已经踩过三次（目标权重、持仓数值、方案金额），
所以提成公共函数，**所有从库里读出来的可选数值都必须过这道闸**。
"""

from __future__ import annotations

import math
from typing import Any

#: A 股一年交易日数（约 242-244）。全库统一从这里取，避免各模块各写一个 244。
TRADING_DAYS_PER_YEAR = 244


def finite(value: Any) -> float | None:
    """把非有限数值（None / NaN / inf / 空串）统一成 None。

    Args:
        value: 任意可能是 NULL、NaN、空串或数值的输入。

    Returns:
        有限浮点数，或 None。

    Examples:
        >>> finite(None), finite(float('nan')), finite('')
        (None, None, None)
        >>> finite('1.5'), finite(3)
        (1.5, 3.0)
    """
    if value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(result) or math.isinf(result):
        return None
    return result


def has_value(value: Any) -> bool:
    """判断一个值是否"真的有内容"（NULL/NaN/空串都算没有）。

    这是 `if row["x"]:` 的**安全替代**，专治 `bool(nan) == True` 的误判。
    """
    return finite(value) is not None or (
        value is not None and not isinstance(value, (int, float)) and str(value).strip() != ""
    )


def fmt(value: Any, template: str = "{:,.0f}", default: str = "") -> str:
    """按模板格式化可选数值；空值返回 default（而不是打印 nan）。

    Args:
        value: 待格式化值。
        template: 非空时使用的格式串，例如 "{:,.0f}" 或 "{:.1%}"。
        default: 空值时的占位文本。

    Examples:
        >>> fmt(None), fmt(1234.5), fmt(float('nan'), default='—')
        ('', '1,234', '—')
    """
    number = finite(value)
    if number is None:
        return default
    try:
        return template.format(number)
    except (ValueError, KeyError):
        return str(number)


__all__ = ["finite", "has_value", "fmt"]
