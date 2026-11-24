"""场外基金资料核查（**已停用**，ETF-only 迁移的兼容桩）。

历史上这里做「这只基金今天能不能买」的执行可行性闸门：
读 akshare 的申购状态快照 + 基金基本概况，写入 `fund_profile` 表，
再按申购状态 / 日限额 / 规模 / 最短持有期给出 blocked / warn。

ETF-only 之后场外基金全面停用，`fund_profile` 表已在删除计划中，
因此本模块只保留**签名兼容**的空实现：外部调用方（CLI 的 fund 命令、
方案与条件单的执行闸门）照旧 import 不会崩，但一律「没有资料、没有风险」。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

#: 风险等级（保留取值，外部仍按字符串比较 level）
LEVEL_BLOCKED = "blocked"
LEVEL_WARN = "warn"

#: 资料过期阈值（保留常量，兼容旧的默认参数写法）
MAX_PROFILE_AGE_DAYS = 7


def fmt_money(amount: float | None) -> str:
    """金额的中文可读形式（用于风险提示）。"""
    if amount is None:
        return "未知"
    value = float(amount)
    if abs(value) >= 1e8:
        return f"{value / 1e8:.2f} 亿"
    if abs(value) >= 1e4:
        return f"{value / 1e4:.2f} 万"
    return f"{value:,.2f} 元"


# ---------------------------------------------------------------------------
# 数据对象（**不再入库**，仅为外部类型标注与展示保留结构）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FundProfile:
    """一只场外基金的资料快照（历史结构；已无数据源写入）。"""

    code: str
    name: str = ""
    fund_type: str = ""
    company: str = ""
    manager: str = ""
    scale_cny: float | None = None
    inception_date: date | None = None
    purchase_status: str = "unknown"
    redeem_status: str = "unknown"
    daily_limit_cny: float | None = None
    min_purchase_cny: float | None = None
    fee_rate: float | None = None
    lock_days: int = 0
    source: str = ""
    fetched_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionRisk:
    """一条执行风险。`blocked` 表示**这条建议今天做不了**。"""

    code: str
    level: str
    reason: str

    @property
    def blocked(self) -> bool:
        return self.level == LEVEL_BLOCKED

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "level": self.level, "reason": self.reason}


# ---------------------------------------------------------------------------
# 兼容接口（全部返回空结果）
# ---------------------------------------------------------------------------


def assess_execution_risk(
    profile: FundProfile,
    *,
    planned_amount: float | None = None,
    today: date | None = None,
    max_age_days: int = MAX_PROFILE_AGE_DAYS,
) -> list[ExecutionRisk]:
    """[已停用] 场外基金不再做执行可行性判定，恒返回空列表。"""
    del profile, planned_amount, today, max_age_days
    return []


def collect_profiles(codes: Iterable[str]) -> tuple[list[FundProfile], dict[str, str]]:
    """[已停用] 场外基金已无资料源，返回空结果。"""
    del codes
    return [], {}


def save_profiles(settings: Any, profiles: list[FundProfile]) -> int:
    """[已停用] `fund_profile` 表已不再写入，恒返回新增 0 只。"""
    del settings, profiles
    return 0


def load_profiles(settings: Any, codes: Iterable[str] | None = None) -> dict[str, FundProfile]:
    """[已停用] `fund_profile` 表已不再读取，恒返回空字典。"""
    del settings, codes
    return {}


__all__ = [
    "LEVEL_BLOCKED",
    "LEVEL_WARN",
    "MAX_PROFILE_AGE_DAYS",
    "FundProfile",
    "ExecutionRisk",
    "fmt_money",
    "assess_execution_risk",
    "collect_profiles",
    "save_profiles",
    "load_profiles",
]
