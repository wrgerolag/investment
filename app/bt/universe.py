"""as-of 宇宙掩码：每天"谁可以被交易"。

设计稿 §6
---------
stock:
  list_date <= D 且 (delist_date 为空或 > D)
  250 日历史、20 日成交额中位数 >= 3000 万、close >= 2 元
  排除疑似未登记公司行动、可选排除 ST
etf:
  list_date <= D、20 日成交额中位数 >= 300 万

为什么在宽表上算
----------------
宇宙是"日期 x 代码"的布尔矩阵，逐日循环里每行一次布尔索引即可；这样
每日成本只与当日候选数相关，与历史长度无关。

已知近似（报告必须声明）
------------------------
* ST 只有"当前名字"这一份快照，--exclude-st 的使用是**前视**的；
* 退市股行情覆盖率决定幸存者偏差大小；
* ETF 清盘标的不在库里，ETF 池本身有幸存者偏差。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import bindparam, text

from app.bt.panel import Panel
from app.data.tradable import is_b_share, is_bse_stock
from app.db import read_df

#: 宇宙参数默认值（设计稿 §6）
DEFAULT_MIN_HISTORY = 250
DEFAULT_MIN_ADV_STOCK = 3_000.0 * 10_000.0
DEFAULT_MIN_ADV_ETF = 300.0 * 10_000.0
DEFAULT_MIN_CLOSE = 2.0


@dataclass(frozen=True)
class UniverseSpec:
    """宇宙参数（写进 bt_run.universe_spec，参与复现）。"""

    min_history: int = DEFAULT_MIN_HISTORY
    min_adv_stock: float = DEFAULT_MIN_ADV_STOCK
    min_adv_etf: float = DEFAULT_MIN_ADV_ETF
    min_close: float = DEFAULT_MIN_CLOSE
    exclude_st: bool = False
    exclude_bse: bool = True
    exclude_anomalies: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_history": self.min_history,
            "min_adv_stock": self.min_adv_stock,
            "min_adv_etf": self.min_adv_etf,
            "min_close": self.min_close,
            "exclude_st": self.exclude_st,
            "exclude_bse": self.exclude_bse,
            "exclude_anomalies": self.exclude_anomalies,
        }


def load_instruments(asset_types: Iterable[str] = ("stock", "etf"), *, engine: Any | None = None) -> pd.DataFrame:
    """读 instruments 的静态属性（只用于"谁能被交易"，不用于"当时是什么状态"）。"""
    types = list(asset_types)
    frame = read_df(
        text(
            "SELECT code, asset_type, name, status, tradable, list_date, delist_date "
            "FROM instruments WHERE asset_type IN :types"
        ).bindparams(bindparam("types", expanding=True)),
        {"types": types},
        engine=engine,
    )
    if frame.empty:
        return frame
    frame["code"] = frame["code"].astype(str)
    frame["list_date"] = pd.to_datetime(frame["list_date"], errors="coerce")
    frame["delist_date"] = pd.to_datetime(frame["delist_date"], errors="coerce")
    frame["is_st"] = frame["name"].fillna("").str.contains("ST", case=False, regex=False)
    return frame


DEFAULT_ANOMALY_THRESHOLD = 0.35
DEFAULT_ANOMALY_COOLDOWN = 120


def detect_anomalies(
    panel: Panel,
    *,
    threshold: float = DEFAULT_ANOMALY_THRESHOLD,
    cooldown: int = DEFAULT_ANOMALY_COOLDOWN,
) -> set[tuple[str, date]]:
    """找出疑似未登记公司行动/份额折算，并给出冷却期。

    不复权收盘单日 |ret| 超过 threshold（默认 35%）且没有阶梯因子解释时，
    基本只可能是数据缺陷或未登记的除权/折算。这些点会污染动量因子：
    假跳变后 120 日内排名虚高，因此按动量窗口长度冷却。
    """
    raw = panel.raw_close
    if raw.empty:
        return set()
    rets = raw.pct_change(fill_method=None).to_numpy(dtype="float64")
    bad = np.abs(np.nan_to_num(rets, nan=0.0)) > threshold
    factor_changes = getattr(panel, "adjustment_changes", None)
    if factor_changes:
        adjusted = panel.close.pct_change(fill_method=None).to_numpy(dtype="float64")
        for code, day in factor_changes:
            i, j = panel.day_index.get(day), panel.code_index.get(code)
            if i is not None and j is not None and np.isfinite(adjusted[i, j]) and abs(adjusted[i, j]) <= threshold:
                bad[i, j] = False
    days = list(panel.dates)
    out: set[tuple[str, date]] = set()
    for j, code in enumerate(panel.codes):
        for i in np.flatnonzero(bad[:, j]):
            stop = min(len(days), i + cooldown + 1)
            for day in days[i:stop]:
                out.add((code, day))
    return out


@dataclass
class UniverseMask:
    """宇宙掩码与其统计。"""

    mask: pd.DataFrame
    spec: UniverseSpec
    stats: dict[str, Any] = field(default_factory=dict)

    def candidates(self, day: date) -> pd.Index:
        """某日可交易代码索引。"""
        row = self.mask.loc[pd.Timestamp(day)]
        return row[row.fillna(False)].index

    def on(self, day: date) -> pd.Series:
        return self.mask.loc[pd.Timestamp(day)]


def pit_universe(
    panel: Panel,
    instruments: pd.DataFrame,
    spec: UniverseSpec | None = None,
    *,
    anomalies: set[tuple[str, date]] | None = None,
) -> UniverseMask:
    """构造 as-of 宇宙掩码（日期 x 代码 的 bool 表）。

    Args:
        panel: 价格面板。
        instruments: load_instruments() 的结果。
        spec: 宇宙参数。
        anomalies: {(code, day)} —— 疑似未登记公司行动/份额折算日，标为不可交易。
    """
    index = panel.close.index
    codes = list(panel.codes)
    n_days = len(index)
    n_codes = len(codes)

    info = instruments.set_index(["code", "asset_type"]) if not instruments.empty else None

    list_dates: list[pd.Timestamp] = []
    delist_dates: list[pd.Timestamp] = []
    is_st: list[bool] = []
    for code in codes:
        asset_type = panel.asset_types[code]
        list_date = pd.NaT
        delist_date = pd.NaT
        st = False
        if info is not None and (code, asset_type) in info.index:
            row = info.loc[(code, asset_type)]
            if isinstance(row, pd.DataFrame):
                row = row.iloc[0]
            list_date = row["list_date"] if pd.notna(row["list_date"]) else pd.NaT
            delist_date = row["delist_date"] if pd.notna(row["delist_date"]) else pd.NaT
            st = bool(row["is_st"])
        if pd.isna(list_date):
            first_bar = panel.close[code].first_valid_index()
            list_date = first_bar if first_bar is not None else pd.Timestamp(index[0])
        list_dates.append(pd.Timestamp(list_date))
        delist_dates.append(pd.Timestamp(delist_date) if pd.notna(delist_date) else pd.Timestamp("2100-01-01"))
        is_st.append(st)

    days = index.to_numpy(dtype="datetime64[ns]")
    listed = days[:, None] >= np.array(list_dates, dtype="datetime64[ns]")[None, :]
    alive = days[:, None] <= np.array(delist_dates, dtype="datetime64[ns]")[None, :]
    mask = listed & alive

    # 历史长度：至少 min_history 个有效收盘
    if spec.min_history > 0:
        hist = panel.close.notna().rolling(spec.min_history, min_periods=spec.min_history).count()
        mask &= (hist >= spec.min_history).to_numpy()

    # 流动性：按资产类型给不同阈值
    adv = panel.adv20
    thresholds = np.array(
        [spec.min_adv_etf if panel.asset_types[c] == "etf" else spec.min_adv_stock for c in codes],
        dtype="float64",
    )
    mask &= (adv.to_numpy(dtype="float64") >= thresholds[None, :])

    # 价格下限（只对股票；ETF 面值退市规则不同，不设）
    price_floor = np.array(
        [0.0 if panel.asset_types[c] == "etf" else spec.min_close for c in codes], dtype="float64"
    )
    mask &= panel.close.to_numpy(dtype="float64") >= np.where(price_floor > 0, price_floor, -np.inf)[None, :]

    excluded_bse = 0
    if spec.exclude_bse:
        for j, code in enumerate(codes):
            if is_bse_stock(code, panel.asset_types[code]):
                mask[:, j] = False
                excluded_bse += 1

    # B 股（200xxx/900xxx）外币计价，始终排除：混进人民币组合会产生假收益。
    excluded_b = 0
    for j, code in enumerate(codes):
        if is_b_share(code, panel.asset_types[code]):
            mask[:, j] = False
            excluded_b += 1

    if spec.exclude_st:
        for j, st in enumerate(is_st):
            if st:
                mask[:, j] = False

    if anomalies:
        for code, day in anomalies:
            if code not in panel.code_index:
                continue
            if day not in panel.day_index:
                continue
            mask[panel.day_index[day], panel.code_index[code]] = False

    frame = pd.DataFrame(mask, index=index, columns=codes)
    stats = {
        "days": n_days,
        "codes": n_codes,
        "excluded_bse": excluded_bse,
        "excluded_b_share": excluded_b,
        "excluded_st": int(sum(1 for s in is_st if s)) if spec.exclude_st else 0,
        "avg_candidates": float(frame.sum(axis=1).mean()),
        "max_candidates": int(frame.sum(axis=1).max()),
        "anomaly_days": len(anomalies or ()),
    }
    return UniverseMask(mask=frame, spec=spec, stats=stats)


__all__ = [
    "DEFAULT_MIN_ADV_ETF",
    "DEFAULT_MIN_ADV_STOCK",
    "DEFAULT_MIN_CLOSE",
    "DEFAULT_MIN_HISTORY",
    "UniverseMask",
    "UniverseSpec",
    "load_instruments",
    "pit_universe",
]
