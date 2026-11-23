"""数据源包：多源自动降级。

`SOURCE_CLASSES` 是注册表的唯一入口；`build_registry()` 按配置优先级实例化。

优先级建议（config.yaml -> data_sources.priority）
--------------------------------------------------
1. baostock  —— 独立数据源，个股/指数日线稳定，首选
2. akshare   —— 覆盖面最广（股票/ETF/指数/基金净值/日历）
3. xueqiu    —— 前复权（type=before）兜底，东财链路被重置时仍可取股票/ETF/指数
4. efinance  —— 同为东财数据，接口易被重置，排最后
"""

from __future__ import annotations

from app.data.sources.akshare_source import AkshareSource
from app.data.sources.baostock_source import BaostockSource
from app.data.sources.base import (
    BaseSource,
    DailyBar,
    FetchAttempt,
    FetchResult,
    FundNav,
    InstrumentInfo,
    SourceRegistry,
    build_registry,
    data_type_of,
    normalize_frame,
)
from app.data.sources.efinance_source import EfinanceSource
from app.data.sources.xueqiu_source import XueqiuSource

#: 源名 -> 实现类（按默认优先级排列）
SOURCE_CLASSES: dict[str, type[BaseSource]] = {
    "baostock": BaostockSource,
    "akshare": AkshareSource,
    "xueqiu": XueqiuSource,
    "efinance": EfinanceSource,
}

__all__ = [
    "SOURCE_CLASSES",
    "AkshareSource",
    "EfinanceSource",
    "BaostockSource",
    "XueqiuSource",
    "BaseSource",
    "SourceRegistry",
    "build_registry",
    "DailyBar",
    "FundNav",
    "InstrumentInfo",
    "FetchAttempt",
    "FetchResult",
    "data_type_of",
    "normalize_frame",
]
