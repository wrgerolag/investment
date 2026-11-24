"""场外基金「全市场同类排名」（**已停用**，ETF-only 迁移的兼容桩）。

历史上这里接同花顺的收益/排名接口，为 4433 法则补上"这只基金在同类型几百只里
排第几"的分子分母，并把快照写进 `fund_peer_rank` 表。

ETF-only 之后场外基金全面停用，`fund_peer_rank` 表已在删除计划中，
因此本模块只保留**签名兼容**的空实现：

* `is_available()` 恒为 False —— 调用方（`app/analysis/fund.py`）会走
  "同类排名不可用"的兼容分支，并在结果里写明原因；
* `refresh_fund_ranks()` 返回带 `reason` 的空报告，不发起任何网络请求；
* `load_peer_ranks()` 恒返回空字典；
* `WindowRank` / `FundPeerRank` / `RankRefreshReport` 保留结构，
  仅为外部类型标注与展示代码不崩。

不冒充原则不变：拿不到就是拿不到，调用方仍要把"同类排名不可用（原因）"
写进 `reasons`，不能把池内分位当同类分位展示。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from app.config import AppSettings


@dataclass(frozen=True)
class WindowRank:
    """单个窗口的同类排名（历史结构；已无数据源写入）。"""

    window: str  # 6m / 1y / 2y / 3y
    ret: float | None = None  # 区间收益率（小数，0.1966 = 19.66%）
    rank: int | None = None  # 同类排名，1 最好
    total: int | None = None  # 参与排名的基金总数
    peer_avg: float | None = None  # 同类平均收益（小数）

    @property
    def percentile(self) -> float | None:
        """分位 = 排名 / 总数。缺任一则为 None（**不要用 0 冒充**）。"""
        if self.rank and self.total and self.total > 0:
            return self.rank / self.total
        return None

    def describe(self) -> str:
        if self.rank is None or self.total is None:
            return "同类排名缺失"
        pct = self.percentile or 0.0
        # 860 只里排第 1 时 1/860 = 0.12%，四舍五入成 "前 0%" 会让人以为算错了
        shown = "<1%" if 0 < pct < 0.01 else f"{pct * 100:.0f}%"
        return f"第 {self.rank}/{self.total} 名（同类前 {shown}）"


@dataclass
class FundPeerRank:
    """一只基金的全市场同类排名快照（历史结构；已无数据源写入）。

    `as_of` 是抓取日，`data_as_of` 是上游排名数据的统计截止日。
    """

    code: str
    as_of: date
    thscode: str = ""
    data_as_of: date | None = None
    windows: dict[str, WindowRank] = field(default_factory=dict)
    fetched_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def window(self, name: str) -> WindowRank | None:
        return self.windows.get(name)


@dataclass
class RankRefreshReport:
    """一次批量刷新的结果，用来给 CLI 输出人话。"""

    ok: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def total(self) -> int:
        return len(self.ok) + len(self.failed) + len(self.skipped)

    def summary(self) -> str:
        """只描述数量。失败/中止的**原因**由调用方单独展示，避免同一句话打印两遍。"""
        parts = [f"成功 {len(self.ok)} 只"]
        if self.failed:
            parts.append(f"失败 {len(self.failed)} 只")
        if self.skipped:
            parts.append(f"跳过 {len(self.skipped)} 只")
        return "，".join(parts)


#: 停用原因：所有入口都返回它，调用方据此降级并写进 reasons。
_DISABLED_REASON = "场外基金已停用（ETF-only），不再提供全市场同类排名"


def is_available(settings: AppSettings) -> bool:
    """[已停用] 同类排名能力整体下线，恒返回 False。"""
    del settings
    return False


def unavailable_reason(settings: AppSettings) -> str:
    """给人看的"为什么不可用"，直接进 `reasons`。"""
    del settings
    return _DISABLED_REASON


def fetch_peer_rank(
    settings: AppSettings,
    code: str,
    *,
    asset_type: str = "fund",
) -> FundPeerRank | None:
    """[已停用] 不再请求上游排名接口，恒返回 None（"没有排名"是正常结果）。"""
    del settings, code, asset_type
    return None


def save_peer_ranks(settings: AppSettings, ranks: list[FundPeerRank]) -> int:
    """[已停用] `fund_peer_rank` 表已不再写入，恒返回 0 行。"""
    del settings, ranks
    return 0


def refresh_fund_ranks(
    settings: AppSettings,
    codes: list[str] | None = None,
    *,
    candidate_pool: Any = None,
    persist: bool = True,
) -> RankRefreshReport:
    """[已停用] 批量刷新同类排名：不联网、不入库，返回带原因的空报告。"""
    del settings, codes, candidate_pool, persist
    report = RankRefreshReport()
    report.reason = _DISABLED_REASON
    return report


def load_peer_ranks(
    settings: AppSettings,
    codes: list[str] | None = None,
    *,
    max_age_days: int | None = None,
) -> dict[str, FundPeerRank]:
    """[已停用] `fund_peer_rank` 表已不再读取，恒返回空字典。"""
    del settings, codes, max_age_days
    return {}


__all__ = [
    "WindowRank",
    "FundPeerRank",
    "RankRefreshReport",
    "is_available",
    "unavailable_reason",
    "fetch_peer_rank",
    "save_peer_ranks",
    "refresh_fund_ranks",
    "load_peer_ranks",
]
