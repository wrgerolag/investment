"""复权宽表面板：一次读取全市场日线，按方案 A 现算前复权。

为什么要有面板
--------------
回测每天要算"全市场在当日是否可交易、分数多少"。如果按标的逐只 SQL，
5,000 只 x 5,000 天会退化成几十万次查询；这里一次性把区间内的不复权
日线读成 日期 x 代码 的宽表，再按阶梯因子现算前复权，后续全部向量化。

口径（与 app/analysis/prices.py 的 load_bars 保持一致）
------------------------------------------------------
* 库里只存不复权价（方案 A）：qfq(t) = raw(t) * f(t) / f(last)；
* f(last) 取"该标的面板内最后一个交易日"对应的阶梯因子；
* 早于首个阶梯的日期用首条阶梯因子兜底（factor_for 已实现）；
* 2000 年前存量 qfq 不回拼（回测最早从 2000-04-03 起，见设计稿 §4）；
* 量、额不做复权。

精度
----
宽表用 float32 存（内存约为 float64 的一半）。收益/持仓市值在每日循环里
转成 float64 参与计算，单日误差量级 1e-7 相对值，报告里不需要四舍五入。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger
from sqlalchemy import bindparam, text

from app.db import read_df

#: 面板字段（宽表名 -> daily_bars 列）
PRICE_FIELDS = ("open", "close")
SIZE_FIELDS = ("volume", "amount")


@dataclass
class Panel:
    """全市场复权面板。

    Attributes:
        dates: 交易日（升序）。
        codes: 标的代码。
        asset_types: code -> asset_type。
        close / open: 前复权价（float32 宽表）。
        raw_close / raw_open: 不复权价，用于涨跌停判定。
        volume / amount: 成交量（股/份）、成交额（元），不复权。
    """

    dates: list[date]
    codes: list[str]
    asset_types: dict[str, str]
    close: pd.DataFrame
    open: pd.DataFrame
    raw_close: pd.DataFrame
    raw_open: pd.DataFrame
    volume: pd.DataFrame
    amount: pd.DataFrame
    raw_high: pd.DataFrame | None = None
    raw_low: pd.DataFrame | None = None
    raw_pre_close: pd.DataFrame | None = None
    adjustment_changes: set[tuple[str, date]] | None = None
    data_version: str | None = None

    def __post_init__(self) -> None:
        self.day_index: dict[date, int] = {d: i for i, d in enumerate(self.dates)}
        self.code_index: dict[str, int] = {c: i for i, c in enumerate(self.codes)}
        self._adv20: pd.DataFrame | None = None

    # ---- 查询辅助 ----

    def at(self, day: date) -> pd.Series:
        """某日的前复权收盘价（Series，index=代码）。"""
        return self.close.iloc[self.day_index[day]]

    def row(self, frame: pd.DataFrame, day: date) -> pd.Series:
        """取任意宽表某日的行（按日索引）。"""
        return frame.iloc[self.day_index[day]]

    def price(self, frame: pd.DataFrame, day: date, code: str) -> float | None:
        """取某标的某日某价；缺失返回 None。"""
        try:
            value = frame.at[pd.Timestamp(day), code]
        except KeyError:
            return None
        if value is None or (isinstance(value, float) and not np.isfinite(value)):
            return None
        return float(value)

    @property
    def adv20(self) -> pd.DataFrame:
        """20 日成交额中位数（元）。懒计算并缓存。"""
        if self._adv20 is None:
            self._adv20 = (
                self.amount.rolling(20, min_periods=5).median().astype("float32")
            )
        return self._adv20

    def subset(self, codes: Sequence[str]) -> Panel:
        """按代码子集裁剪面板（对账/小样本用）。"""
        keep = [c for c in codes if c in self.code_index]
        return Panel(
            dates=list(self.dates),
            codes=keep,
            asset_types={c: self.asset_types[c] for c in keep},
            close=self.close[keep],
            open=self.open[keep],
            raw_close=self.raw_close[keep],
            raw_open=self.raw_open[keep],
            volume=self.volume[keep],
            amount=self.amount[keep],
            raw_high=self.raw_high[keep] if self.raw_high is not None else None,
            raw_low=self.raw_low[keep] if self.raw_low is not None else None,
            raw_pre_close=self.raw_pre_close[keep] if self.raw_pre_close is not None else None,
            adjustment_changes={item for item in self.adjustment_changes or () if item[0] in keep},
            data_version=self.data_version,
        )

    def summary(self) -> dict[str, Any]:
        """面板概况（写进 bt_run.summary 与报告）。"""
        counts = pd.Series([self.asset_types[c] for c in self.codes]).value_counts().to_dict()
        return {
            "dates": len(self.dates),
            "codes": len(self.codes),
            "by_asset_type": {str(k): int(v) for k, v in counts.items()},
            "start": self.dates[0].isoformat() if self.dates else None,
            "end": self.dates[-1].isoformat() if self.dates else None,
        }


def _bars_sql(asset_types: Sequence[str], with_codes: bool) -> Any:
    sql = (
        "SELECT code, asset_type, trade_date, open, high, low, close, pre_close, volume, amount "
        "FROM daily_bars WHERE adjust = 'none' AND trade_date >= :start "
        "AND trade_date <= :end AND asset_type IN :types"
    )
    if with_codes:
        sql += " AND code IN :codes"
    return text(sql).bindparams(bindparam("types", expanding=True), *( [bindparam("codes", expanding=True)] if with_codes else []))


def _load_steps(asset_types: Sequence[str], engine: Any | None) -> pd.DataFrame:
    """一次读出全部阶梯因子（code/asset_type/trade_date/hfq_factor）。

    全库阶梯只有几万行，一次读全比逐只查询快两个数量级。
    """
    frame = read_df(
        text(
            "SELECT code, asset_type, trade_date, hfq_factor FROM adj_factor_step "
            "WHERE asset_type IN :types ORDER BY trade_date"
        ).bindparams(bindparam("types", expanding=True)),
        {"types": list(asset_types)},
        engine=engine,
    )
    if frame.empty:
        return frame
    frame = frame.copy()
    frame["code"] = frame["code"].astype(str)
    frame["asset_type"] = frame["asset_type"].astype(str)
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    frame["hfq_factor"] = pd.to_numeric(frame["hfq_factor"], errors="coerce")
    return frame.dropna(subset=["hfq_factor"]).sort_values("trade_date").reset_index(drop=True)


def _apply_qfq_to_frame(frame: pd.DataFrame, steps: pd.DataFrame) -> np.ndarray:
    """给一帧不复权行情算复权比例 f(t)/f(last)，返回与 frame 行序一致的数组。

    实现要点：按 (code, asset_type) 分组后用 np.searchsorted 取阶梯，
    而不是逐只调 factor_for（后者每只建一次 DataFrame，7,800 只实测 2 分钟）。
    分组只用一次 groupby，组内是纯 numpy 运算。

    * 首个阶梯之前：用该标的首条阶梯因子兜底（与 factor_for 语义一致，
      避免首条阶梯当天出现 f1/f_last 倍假跳变）；
    * f(last)：该标的面板内最后一个交易日的因子。
    """
    scale = np.ones(len(frame), dtype="float64")
    if steps is None or steps.empty or frame.empty:
        return scale

    arrays: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for (code, asset_type), part in steps.groupby(["code", "asset_type"], sort=False):
        dates = part["trade_date"].to_numpy(dtype="datetime64[ns]").astype("int64")
        factors = part["hfq_factor"].to_numpy(dtype="float64")
        order = np.argsort(dates)
        arrays[f"{code}|{asset_type}"] = (dates[order], factors[order])

    keys = pd.Series(
        [
            f"{code}|{asset_type}"
            for code, asset_type in zip(
                frame["code"].astype(str).to_numpy(),
                frame["asset_type"].astype(str).to_numpy(),
                strict=True,
            )
        ],
        dtype="object",
    )
    day_ns = frame["trade_date"].to_numpy(dtype="datetime64[ns]").astype("int64")

    for key, positions in keys.groupby(keys, sort=False).indices.items():
        pair = arrays.get(key)
        if pair is None:
            continue
        pos = np.sort(np.asarray(positions, dtype="int64"))
        step_dates, step_factors = pair
        idx = np.searchsorted(step_dates, day_ns[pos], side="right") - 1
        factor = np.where(idx >= 0, step_factors[np.clip(idx, 0, None)], step_factors[0])
        last_factor = float(factor[-1])
        if not np.isfinite(last_factor) or last_factor <= 0:
            continue
        scale[pos] = factor / last_factor
    return scale



# ---------------------------------------------------------------------------
# 磁盘缓存
#
# 2018-2026 全市场面板一次构建约 2 分钟（瓶颈在读 1,000 万行与 6 次 pivot），
# 参数扫描时每次重建不可接受。缓存为 .npz（float32，不做压缩，读写快）+
# 同名 .json 元数据；用 daily_bars 的 max(trade_date) 做数据版本校验，
# 数据更新后自动失效。
# ---------------------------------------------------------------------------

CACHE_DIR = Path("data/cache/bt")


def _data_version(asset_types: Sequence[str], engine: Any | None) -> str:
    params = {"types": list(asset_types)}
    # PostgreSQL xmin identifies changed rows even when upsert keeps updated_at.
    # Include the connection's database identity so parallel research databases never share a cache.
    pg = engine is not None and getattr(getattr(engine, "dialect", None), "name", None) == "postgresql"
    row_version = ", sum(xmin::text::numeric) AS mutation_id" if pg else ""
    identity = getattr(engine, "url", None)
    digest = hashlib.sha256()
    for table, where in (("daily_bars", "AND adjust = 'none'"), ("adj_factor_step", "")):
        query = text(
            f"SELECT count(*) AS n, max(trade_date) AS last_date, max(updated_at) AS updated{row_version} "
            f"FROM {table} WHERE asset_type IN :types {where}"
        ).bindparams(bindparam("types", expanding=True))
        digest.update(read_df(query, params, engine=engine).to_json().encode())
    if identity:
        digest.update(str((identity.host, identity.port, identity.database)).encode())
    return digest.hexdigest()


def _cache_key(
    dates: Sequence[date],
    asset_types: Sequence[str],
    codes: Sequence[str] | None,
    version: str,
) -> str:
    payload = "|".join(
        [
            min(dates).isoformat(),
            max(dates).isoformat(),
            ",".join(sorted(asset_types)),
            ",".join(sorted(codes)) if codes is not None else "ALL",
            version,
        ]
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _load_cache(path: Path, key: str) -> Panel | None:
    npz = path / f"panel_{key}.npz"
    meta_file = path / f"panel_{key}.json"
    if not npz.is_file() or not meta_file.is_file():
        return None
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        data = np.load(npz)
        index = pd.DatetimeIndex([pd.Timestamp(d) for d in meta["dates"]])
        codes = list(meta["codes"])

        def frame(name: str) -> pd.DataFrame:
            return pd.DataFrame(data[name], index=index, columns=codes)

        panel = Panel(
            dates=[date.fromisoformat(d) for d in meta["dates"]],
            codes=codes,
            asset_types={c: meta["asset_types"][c] for c in codes},
            close=frame("close"),
            open=frame("open"),
            raw_close=frame("raw_close"),
            raw_open=frame("raw_open"),
            volume=frame("volume"),
            amount=frame("amount"),
            raw_high=frame("raw_high"),
            raw_low=frame("raw_low"),
            raw_pre_close=frame("raw_pre_close"),
            adjustment_changes={(c, date.fromisoformat(d)) for c, d in meta["adjustment_changes"]},
            data_version=meta["data_version"],
        )
        logger.info(f"[回测面板] 命中缓存 {npz.name}（{len(codes)} 只 / {len(panel.dates)} 日）")
        return panel
    except Exception as exc:  # noqa: BLE001 - 缓存坏了就当没有，重建即可
        logger.warning(f"[回测面板] 缓存 {npz.name} 读取失败，重建：{exc}")
        return None


def _save_cache(panel: Panel, path: Path, key: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    npz = path / f"panel_{key}.npz"
    meta_file = path / f"panel_{key}.json"
    np.savez(
        npz,
        close=panel.close.to_numpy(dtype="float32"),
        open=panel.open.to_numpy(dtype="float32"),
        raw_close=panel.raw_close.to_numpy(dtype="float32"),
        raw_open=panel.raw_open.to_numpy(dtype="float32"),
        volume=panel.volume.to_numpy(dtype="float32"),
        amount=panel.amount.to_numpy(dtype="float32"),
        raw_high=panel.raw_high.to_numpy(dtype="float32"),
        raw_low=panel.raw_low.to_numpy(dtype="float32"),
        raw_pre_close=panel.raw_pre_close.to_numpy(dtype="float32"),
    )
    meta = {
        "dates": [d.isoformat() for d in panel.dates],
        "codes": panel.codes,
        "asset_types": panel.asset_types,
        "adjustment_changes": [(c, d.isoformat()) for c, d in sorted(panel.adjustment_changes or ())],
        "data_version": panel.data_version,
    }
    meta_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    logger.info(f"[回测面板] 已写缓存 {npz.name}（{npz.stat().st_size / 1e6:.0f} MB）")


def load_panel(
    dates: Sequence[date],
    *,
    asset_types: Sequence[str] = ("stock", "etf"),
    codes: Sequence[str] | None = None,
    engine: Any | None = None,
    cache: bool = True,
    cache_dir: str | Path = CACHE_DIR,
    refresh: bool = False,
) -> Panel:
    """读取 [dates 首日, dates 末日] 的全市场面板。

    Args:
        dates: 交易日列表（升序，来自交易日历）。
        asset_types: 参与的资产类型，默认股票 + ETF。
        codes: 可选代码白名单（小样本 / 对账用）。
        engine: SQLAlchemy Engine；默认全局业务库。

    Returns:
        Panel。区间内没有任何日线的标的会被丢弃。
    """
    if not dates:
        raise ValueError("load_panel 需要至少一个交易日")
    start, end = min(dates), max(dates)

    cache_path = Path(cache_dir)
    version = _data_version(asset_types, engine) if cache else None
    key = ""
    if cache:
        key = _cache_key(dates, asset_types, codes, version)
        if not refresh:
            cached = _load_cache(cache_path, key)
            if cached is not None:
                return cached
    params: dict[str, Any] = {
        "start": start,
        "end": end,
        "types": list(asset_types),
    }
    if codes is not None:
        params["codes"] = list(codes)
    bars = read_df(_bars_sql(asset_types, codes is not None), params, engine=engine)
    if bars.empty:
        raise ValueError(f"区间 {start}..{end} 没有任何不复权日线，无法构建面板")

    bars = bars.copy()
    bars["trade_date"] = pd.to_datetime(bars["trade_date"])
    for column in ("open", "high", "low", "close", "pre_close", "volume", "amount"):
        if column not in bars:
            bars[column] = np.nan
        bars[column] = pd.to_numeric(bars[column], errors="coerce")
    bars = bars.dropna(subset=["close"]).sort_values(["trade_date", "code"]).reset_index(drop=True)

    steps = _load_steps(asset_types, engine)
    scale = _apply_qfq_to_frame(bars, steps)
    bars["open_qfq"] = bars["open"].to_numpy(dtype="float64") * scale
    bars["close_qfq"] = bars["close"].to_numpy(dtype="float64") * scale

    index = pd.DatetimeIndex([pd.Timestamp(d) for d in dates])
    # Mixed historical panels can contain the same six-digit identity in two asset classes.
    # This engine indexes by code. Reject ambiguity rather than combine unrelated prices.
    if bars.duplicated(["trade_date", "code"]).any() or bars.groupby("code")["asset_type"].nunique().gt(1).any():
        raise ValueError("回测范围存在股票与 ETF 重码，请分别回测两类资产")
    present = sorted(set(bars["code"].astype(str)))
    asset_types_of = (
        bars.drop_duplicates("code").set_index("code")["asset_type"].astype(str).to_dict()
    )

    def wide(column: str, *, source: str = "code") -> pd.DataFrame:
        frame = bars.pivot(index="trade_date", columns=source, values=column)
        frame = frame.reindex(index=index, columns=present)
        return frame.astype("float32")

    panel = Panel(
        dates=[d for d in dates],
        codes=[str(c) for c in present],
        asset_types={str(c): asset_types_of[str(c)] for c in present},
        close=wide("close_qfq"),
        open=wide("open_qfq"),
        raw_close=wide("close"),
        raw_open=wide("open"),
        volume=wide("volume"),
        amount=wide("amount"),
        raw_high=wide("high"),
        raw_low=wide("low"),
        raw_pre_close=wide("pre_close"),
        adjustment_changes={
            (str(row.code), row.trade_date.date()) for row in steps.itertuples(index=False)
            if str(row.code) in asset_types_of
            and asset_types_of[str(row.code)] == row.asset_type
            and start <= row.trade_date.date() <= end
        },
        data_version=version,
    )
    logger.info(
        f"[回测面板] {panel.summary()['start']}..{panel.summary()['end']} "
        f"{len(panel.codes)} 只 / {len(panel.dates)} 个交易日"
    )
    if cache:
        _save_cache(panel, cache_path, key)
    return panel


__all__ = ["Panel", "PRICE_FIELDS", "SIZE_FIELDS", "load_panel"]
