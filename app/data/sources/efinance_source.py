"""efinance 数据源（备用，走东方财富公开接口）。

定位：AKShare 失败时的**第一顺位降级源**。
efinance 直接请求东财行情接口，与 AKShare 的东财链路是同一数据源但实现不同，
因此当 AKShare 因解析/版本问题失败时，efinance 往往还能用；反之亦然。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from loguru import logger

from app.config import normalize_code
from app.data.sources.base import (
    BaseSource,
    DailyBar,
    FundNav,
    InstrumentInfo,
    frame_to_bars,
    lots_to_shares,
    normalize_frame,
)
from app.utils.retry import GLOBAL_LIMITER, NoDataError, SourceError, retry_call


class EfinanceSource(BaseSource):
    """基于 efinance 的数据源。"""

    name = "efinance"
    label = "efinance（东方财富）"
    supported = ("stock", "etf", "fund")

    def is_available(self) -> bool:
        try:
            import efinance  # noqa: F401

            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"efinance 不可用：{exc}")
            return False

    def supports(self, asset_type: str) -> bool:
        # 场外基金净值 efinance 没有对应接口，交给 akshare。
        # **指数也不支持**：`ef.stock.get_quote_history` 只按证券代码查，
        # 无法区分指数与个股——实测 000905 返回的是「厦门港务」7.79 元，
        # 而中证 500 指数同日收 6283.01。静默取错标的比取不到更危险，
        # 所以直接让注册表跳过（指数由 akshare 东财/新浪与 baostock 覆盖）。
        return asset_type in ("stock", "etf")

    # -- 日线 ---------------------------------------------------------------

    def fetch_daily_bars(
        self,
        code: str,
        start: date,
        end: date,
        *,
        asset_type: str = "stock",
        adjust: str | None = None,
    ) -> list[DailyBar]:
        adjust = adjust or self.adjust
        code = normalize_code(code)
        fqt = {"none": 0, "qfq": 1, "hfq": 2}.get(adjust, 1)
        beg, fin = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")

        import efinance as ef

        if asset_type == "etf":
            # 注意：efinance.fund.get_quote_history 只接受 fund_code，无区间参数、
            # **也没有复权参数**（fqt 只对 stock.get_quote_history 生效）。
            # M-12：请求复权口径时不能拿它的不复权数据冒充，直接报错；
            # 只有 none 请求才走这条路（由 registry 的其它源补复权数据）。
            if adjust != "none":
                raise NoDataError(
                    f"efinance 的基金/ETF 行情接口不支持复权（请求 {adjust}），"
                    "拒绝用不复权数据冒充；请让其它数据源（东财）提供复权口径"
                )
            try:
                frame = retry_call(
                    ef.fund.get_quote_history,
                    code,
                    max_retries=2,
                    base_delay=1.0,
                    limiter=GLOBAL_LIMITER,
                    what=f"efinance.fund.get_quote_history({code})",
                )
                frame = self._slice(frame, start, end)
            except Exception as exc:  # noqa: BLE001
                raise SourceError(f"efinance 基金/ETF 行情失败：{type(exc).__name__}: {exc}") from exc
            frame = normalize_frame(frame, source=self.name)
            # 实测：对 ETF 代码这个接口返回的是**基金净值帧**
            # （日期/单位净值/累计净值/涨跌幅），没有 close 列。
            # normalize_frame 会因 unit_nav 非空而保留行，frame_to_bars 于是产出
            # 三千多条 close=None/volume=None 的空 bar。这里显式拒绝，
            # 让注册表降级到其它源，绝不入库无价格的 bar。
            if "close" not in frame.columns or not frame["close"].notna().any():
                raise NoDataError(
                    f"efinance 未返回 {code} 的 ETF 收盘价（接口给的是基金净值帧），"
                    "拒绝产出无价格的 bar；请让其它数据源提供 ETF 日线"
                )
            bars = frame_to_bars(lots_to_shares(frame), code, adjust=adjust, source=self.name)
            if not bars:
                raise NoDataError(f"efinance 未返回 {code} 在 {beg}~{fin} 的行情")
            return bars

        try:
            frame = retry_call(
                ef.stock.get_quote_history,
                code,
                beg=beg,
                end=fin,
                klt=101,  # 日线
                fqt=fqt,
                max_retries=2,
                base_delay=1.0,
                limiter=GLOBAL_LIMITER,
                what=f"efinance.stock.get_quote_history({code})",
            )
        except Exception as exc:  # noqa: BLE001
            raise SourceError(f"efinance stock.get_quote_history 失败：{type(exc).__name__}: {exc}") from exc

        if isinstance(frame, dict):  # 传入列表时才返回 dict，这里兼容一下
            frame = next(iter(frame.values()), None)
        # 东财返回「手」，库内契约是股/份
        bars = frame_to_bars(
            lots_to_shares(normalize_frame(frame, source=self.name)),
            code,
            adjust=adjust,
            source=self.name,
        )
        if not bars:
            raise NoDataError(f"efinance 未返回 {code} 在 {beg}~{fin} 的日线")
        return bars

    @staticmethod
    def _slice(frame: Any, start: date, end: date) -> Any:
        """本地按日期区间裁剪（数据源不支持区间参数时用）。"""
        import pandas as pd

        if frame is None or len(frame) == 0:
            return frame
        date_col = next((c for c in frame.columns if str(c) in ("日期", "date", "净值日期")), None)
        if date_col is None:
            return frame
        parsed = pd.to_datetime(frame[date_col], errors="coerce")
        mask = (parsed.dt.date >= start) & (parsed.dt.date <= end)
        return frame.loc[mask]

    # -- 净值（efinance 无场外基金净值接口，显式不支持 -> 注册表自动跳过） ----

    def fetch_fund_nav(self, code: str, start: date, end: date) -> list[FundNav]:
        raise NotImplementedError("efinance 不提供场外基金净值接口")

    # -- 名称 ---------------------------------------------------------------

    def fetch_instruments(self, asset_type: str = "stock") -> list[InstrumentInfo]:
        import efinance as ef

        try:
            if asset_type == "fund":
                frame = retry_call(
                    ef.fund.get_fund_codes,
                    limiter=GLOBAL_LIMITER,
                    what="efinance.fund.get_fund_codes",
                )
            else:
                frame = retry_call(
                    ef.stock.get_realtime_quotes,
                    limiter=GLOBAL_LIMITER,
                    what="efinance.stock.get_realtime_quotes",
                )
        except Exception as exc:  # noqa: BLE001
            raise SourceError(f"efinance 名录拉取失败：{type(exc).__name__}: {exc}") from exc

        out: list[InstrumentInfo] = []
        columns = {str(c): c for c in frame.columns}
        code_col: Any = next(
            (columns[k] for k in ("股票代码", "基金代码", "代码") if k in columns),
            frame.columns[0],
        )
        name_col: Any = next(
            (columns[k] for k in ("股票名称", "基金简称", "名称") if k in columns),
            frame.columns[1],
        )
        for record in frame.to_dict("records"):
            code = normalize_code(record.get(code_col))
            if not code:
                continue
            out.append(
                InstrumentInfo(
                    code=code,
                    name=str(record.get(name_col) or "").strip(),
                    asset_type="fund" if asset_type == "fund" else "stock",
                    market="SH" if code.startswith(("6", "9")) else "SZ",
                )
            )
        return out


__all__ = ["EfinanceSource"]
