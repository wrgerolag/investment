"""场外基金模块（已停用）——ETF-only 迁移后的兼容 shim。

2026-11-23 起本项目为 ETF-only：场外基金（OTC fund）不再进入主链路，
`fund_nav` / `fund_profile` / `fund_peer_rank` 三张表与 `FundNavSchema`
暂时保留，待 039 迁移 DROP。本模块原有的 4433 法则筛选、同类排名、
场外净值序列、定投/网格回测、质量打分等约 870 行功能全部随迁移删除，
只保留以下几类兼容符号，避免调用方一次性大面积 ImportError：

* 从 `app.analysis.series` re-export 的通用价格序列指标（ETF 也在用；
  `fund_metrics` 是 `price_metrics` 的历史别名）；
* 常量 `WINDOWS_4433` / `MIN_POOL_SIZE` / 质量门槛（历史调用方仍在 import）；
* **空结果桩** `screen_funds` / `fund_summary` / `annotate_peer_4433`：CLI、
  Web 页面与日报链路仍会调用，返回空结果不至于让它们崩；
* **显式抛错桩** `load_nav_series` / `fund_performance` / `compare_funds` /
  `fund_dca_backtest` / `fund_grid_backtest` / `fund_quality_score` /
  4433 内部辅助：只有真正的场外基金口径下才有意义，被调用即说明调用方漏改。

新代码请直接用 `app.analysis.series`，不要 import 本模块。
"""

from __future__ import annotations

from typing import Any

from app.analysis.prices import TRADING_DAYS_PER_YEAR
from app.analysis.series import MIN_DAYS_FOR_ANNUALIZED, price_metrics, window_return

#: 历史别名：`price_metrics` 原先就住在基金模块里，ETF 路径仍在用这个名字。
fund_metrics = price_metrics

#: 4433 各窗口：字段名 -> (月数, 排名分位上限, 说明)。
#: ETF-only 后不再有同类排名，常量只为兼容旧调用方 import。
WINDOWS_4433: dict[str, tuple[int, float, str]] = {
    "return_1y": (12, 0.40, "近 1 年前 40%"),
    "return_2y": (24, 0.33, "近 2 年前 33%"),
    "return_3y": (36, 0.33, "近 3 年前 33%"),
    "return_6m": (6, 0.33, "近 6 个月前 33%"),
}

#: 判定排名是否有意义的最小候选池规模（场外基金已停用，保留常量兼容）。
MIN_POOL_SIZE = 10

#: 基金质量门槛：场外基金质量打分随迁移删除，常量保留兼容历史 import。
FUND_MIN_DAYS_FOR_QUALITY: int = TRADING_DAYS_PER_YEAR  # 一个完整自然年的交易日
FUND_MAX_DRAWDOWN: float = 0.40
FUND_MIN_SHARPE: float = 0.30
FUND_MIN_ANNUAL_RETURN: float = 0.02

#: 豁免年化下限的类别（防守腿）
RETURN_FLOOR_EXEMPT_CATEGORIES: frozenset[str] = frozenset({"固收", "货币"})

_DISABLED = "场外基金已停用（ETF-only）"


def screen_funds(*_args: Any, **_kwargs: Any) -> list[Any]:
    """场外基金 4433 筛选（已停用）：返回空列表，不抛错。"""
    return []


def fund_summary(*_args: Any, **_kwargs: Any) -> list[Any]:
    """场外基金池概览（已停用）：返回空列表。"""
    return []


def annotate_peer_4433(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    """同类排名 4433 标注（已停用）：返回空字典。"""
    return {}


def load_nav_series(*_args: Any, **_kwargs: Any) -> Any:
    """读场外基金净值序列（已停用）。"""
    raise RuntimeError(_DISABLED)


def fund_performance(*_args: Any, **_kwargs: Any) -> Any:
    """单只场外基金的历史表现（已停用）。"""
    raise RuntimeError(_DISABLED)


def compare_funds(*_args: Any, **_kwargs: Any) -> Any:
    """多只场外基金横向对比（已停用）。"""
    raise RuntimeError(_DISABLED)


def fund_dca_backtest(*_args: Any, **_kwargs: Any) -> Any:
    """场外基金定投回测（已停用）。"""
    raise RuntimeError(_DISABLED)


def fund_grid_backtest(*_args: Any, **_kwargs: Any) -> Any:
    """场外基金网格回测（已停用）。"""
    raise RuntimeError(_DISABLED)


def fund_quality_score(*_args: Any, **_kwargs: Any) -> Any:
    """场外基金质量打分（已停用）。"""
    raise RuntimeError(_DISABLED)


def _passes_4433(*_args: Any, **_kwargs: Any) -> Any:
    """4433 池内判定（已停用）。"""
    raise RuntimeError(_DISABLED)


def _apply_quality_gate(*_args: Any, **_kwargs: Any) -> Any:
    """质量闸门（已停用）。"""
    raise RuntimeError(_DISABLED)


def _peer_fallback_reason(*_args: Any, **_kwargs: Any) -> Any:
    """同类排名缺失原因（已停用）：测试仍按模块属性访问。"""
    raise RuntimeError(_DISABLED)


def _apply_peer_4433(*_args: Any, **_kwargs: Any) -> Any:
    """同类排名 4433 过滤（已停用）。"""
    raise RuntimeError(_DISABLED)


def _apply_pool_4433(*_args: Any, **_kwargs: Any) -> Any:
    """池内 4433 过滤（已停用）。"""
    raise RuntimeError(_DISABLED)


__all__ = [
    "FUND_MAX_DRAWDOWN",
    "FUND_MIN_ANNUAL_RETURN",
    "FUND_MIN_DAYS_FOR_QUALITY",
    "FUND_MIN_SHARPE",
    "MIN_DAYS_FOR_ANNUALIZED",
    "MIN_POOL_SIZE",
    "RETURN_FLOOR_EXEMPT_CATEGORIES",
    "WINDOWS_4433",
    "annotate_peer_4433",
    "compare_funds",
    "fund_dca_backtest",
    "fund_grid_backtest",
    "fund_metrics",
    "fund_performance",
    "fund_quality_score",
    "fund_summary",
    "load_nav_series",
    "screen_funds",
    "window_return",
]
