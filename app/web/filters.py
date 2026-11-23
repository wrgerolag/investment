"""Jinja2 模板过滤器：统一数字/日期格式，避免在各模板里重复写格式化逻辑。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from jinja2 import Environment


def num(value: Any, digits: int = 2, default: str = "-") -> str:
    """数字千分位格式化。"""
    if value is None or value == "":
        return default
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def money(value: Any, digits: int = 2, default: str = "-") -> str:
    """金额（元），带千分位。"""
    return num(value, digits, default)


def pct(value: Any, digits: int = 2, default: str = "-") -> str:
    """把 0-1 的比例格式化成百分比。"""
    if value is None or value == "":
        return default
    try:
        return f"{float(value) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return str(value)


def signed(value: Any, digits: int = 2, default: str = "-") -> str:
    """带正负号的数字（用于盈亏）。"""
    if value is None or value == "":
        return default
    try:
        return f"{float(value):+,.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def datefmt(value: Any, fmt: str = "%Y-%m-%d", default: str = "-") -> str:
    """日期格式化。"""
    if value is None or value == "":
        return default
    if isinstance(value, datetime):
        return value.strftime(fmt)
    if isinstance(value, date):
        return value.strftime(fmt)
    text = str(value)
    return text[:10] if len(text) >= 10 else text


def score_color(value: Any) -> str:
    """市场温度对应的颜色：>=70 红（进攻），>=40 黄（均衡），其余绿（防守）。"""
    try:
        total = float(value)
    except (TypeError, ValueError):
        return "secondary"
    if total >= 70:
        return "danger"
    if total >= 40:
        return "warning"
    return "success"


def signal_badge(signal_type: str) -> tuple[str, str]:
    """信号类型 -> (Bootstrap 颜色, 中文)。"""
    mapping = {
        "buy": ("danger", "买入"),
        "sell": ("success", "卖出"),
        "hold": ("secondary", "持有"),
        "rebalance": ("warning", "调仓"),
    }
    return mapping.get(str(signal_type), ("secondary", str(signal_type)))


def register_filters(target: Environment | Any) -> None:
    """把过滤器注册到 Jinja2 环境。

    同时接受 `jinja2.Environment` 与 Starlette 的 `Jinja2Templates`
    （后者把环境挂在 `.env` 上），这样 Web 应用与测试都能直接调用。
    """
    env: Environment = getattr(target, "env", target)
    env.filters["num"] = num
    env.filters["money"] = money
    env.filters["pct"] = pct
    env.filters["signed"] = signed
    env.filters["datefmt"] = datefmt
    env.filters["score_color"] = score_color
    env.filters["signal_badge"] = signal_badge


__all__ = [
    "num",
    "money",
    "pct",
    "signed",
    "datefmt",
    "score_color",
    "signal_badge",
    "register_filters",
]
