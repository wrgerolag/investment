"""baostock 数据源（备用，证券宝）。

特点
----
* 接口稳定、字段是英文小写（date/open/high/low/close/volume/amount/pctChg），
  但需要显式 `login()/logout()`，且**全局 session 非线程安全**，故加锁串行化。
* 复权参数是数字：1 后复权 / 2 前复权 / 3 不复权。
* 指数与个股共用同一接口，代码格式为 `sh.600519` / `sz.000001`。
"""

from __future__ import annotations

import threading
from datetime import date
from decimal import Decimal

import pandas as pd
from loguru import logger

from app.config import normalize_code
from app.data.sources.base import (
    BaseSource,
    DailyBar,
    InstrumentInfo,
    frame_to_bars,
    normalize_frame,
)
from app.utils.retry import GLOBAL_LIMITER, NoDataError, SourceError

#: baostock 全局 session 锁：query 必须串行
_BS_LOCK = threading.RLock()

#: 内部 adjust -> baostock adjustflag
_ADJUST_FLAG = {"hfq": "1", "qfq": "2", "none": "3"}


def bs_code(code: str, asset_type: str = "stock") -> str:
    """6 位代码 -> baostock 代码（sh.600519 / sz.000001 / sh.000300）。

    指数代码前缀不能只按首位数字判断：
    `000300`（沪深300）与 `000001`（平安银行）首位相同，但前者在**上交所**、
    后者在深交所，因此必须结合资产类型判断。
    """
    code = normalize_code(code)
    if asset_type == "index":
        # 中证/上证系列指数（000xxx、950xxx）走 sh，国证/深证系列（399xxx）走 sz
        return f"sz.{code}" if code.startswith("399") else f"sh.{code}"
    if code.startswith(("6", "9", "5")):
        return f"sh.{code}"
    if code.startswith(("4", "8")):
        return f"bj.{code}"
    return f"sz.{code}"


class BaostockSource(BaseSource):
    """基于 baostock 的数据源。"""

    name = "baostock"
    label = "baostock（证券宝）"
    supported = ("stock", "etf", "index")

    def __init__(self, *, timeout: int = 15, adjust: str = "qfq") -> None:
        super().__init__(timeout=timeout, adjust=adjust)
        self._logged_in = False

    def is_available(self) -> bool:
        try:
            import baostock  # noqa: F401

            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"baostock 不可用：{exc}")
            return False

    # -- 会话管理 -----------------------------------------------------------

    def login(self) -> None:
        """登录（幂等）。"""
        import baostock as bs

        with _BS_LOCK:
            if self._logged_in:
                return
            result = bs.login()
            if getattr(result, "error_code", "1") != "0":
                raise SourceError(f"baostock 登录失败：{result.error_code} {result.error_msg}")
            self._logged_in = True
            logger.debug("baostock 已登录")

    def logout(self) -> None:
        """登出（幂等）。"""
        import baostock as bs

        with _BS_LOCK:
            if not self._logged_in:
                return
            try:
                bs.logout()
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"baostock 登出异常（忽略）：{exc}")
            finally:
                self._logged_in = False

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
        if asset_type == "index":
            # 指数没有分红，一律不复权（baostock 对指数也不给复权）。
            # ETF 不在此列：M-12 起 ETF 按请求口径（baostock 的 adjustflag
            # 对 ETF 有效），除息日假跌与此前的分红修正 bug 是同一类问题。
            adjust = "none"
        code = normalize_code(code)
        flag = _ADJUST_FLAG.get(adjust, "2")
        fields = "date,code,open,high,low,close,volume,amount,pctChg"

        try:
            frame = self._query(
                bs_code(code, asset_type),
                fields,
                start.strftime("%Y-%m-%d"),
                end.strftime("%Y-%m-%d"),
                flag,
            )
        except NoDataError:
            raise
        except Exception as exc:  # noqa: BLE001
            # 传输/接口故障不是「无数据」：包成 NoDataError 会让同步层推进水位，
            # 这一段从此不再被请求（永久缺失）。
            raise SourceError(f"baostock 查询失败：{type(exc).__name__}: {exc}") from exc

        if frame is None or frame.empty:
            raise NoDataError(f"baostock 未返回 {code} 在 {start}~{end} 的日线")

        bars = frame_to_bars(normalize_frame(frame, source=self.name), code, adjust=adjust, source=self.name)
        if not bars:
            raise NoDataError(f"baostock 返回的 {code} 数据无法解析")
        return bars

    def _query(self, bs_symbol: str, fields: str, start: str, end: str, flag: str) -> pd.DataFrame:
        """执行一次 query 并落地成 DataFrame（全程持锁，串行访问）。"""
        import baostock as bs

        self.login()
        with _BS_LOCK:
            GLOBAL_LIMITER.acquire()
            result = bs.query_history_k_data_plus(
                bs_symbol,
                fields,
                start_date=start,
                end_date=end,
                frequency="d",
                adjustflag=flag,
            )
            if getattr(result, "error_code", "1") != "0":
                # baostock 的「无数据」是 error_code=0 + 空结果集；非 0 一律是接口/会话故障。
                raise SourceError(f"baostock 查询错误：{result.error_code} {result.error_msg}")
            names = list(result.fields)
            rows: list[list[str]] = []
            while result.next():
                rows.append(result.get_row_data())
        return pd.DataFrame(rows, columns=names)

    # -- 复权因子 -----------------------------------------------------------

    def fetch_adjust_factors(
        self,
        code: str,
        asset_type: str = "stock",
        *,
        start: date | None = None,
        end: date | None = None,
    ) -> list[tuple[date, Decimal]]:
        """后复权**阶梯**因子（`query_adjust_factor`，只在除权除息日一行）。

        hfq = raw × backAdjustFactor；返回按日期升序的 [(除权除息日, 累计因子)]。
        空列表 = 源没有该标的的公司行动（因子恒 1.0）；北交所（bj.）返回
        error_code=10004011，抛 SourceError 由调用方标记 unsupported。
        """
        import baostock as bs

        self.login()
        symbol = bs_code(code, asset_type)
        start_s = (start or date(1990, 1, 1)).strftime("%Y-%m-%d")
        end_s = (end or date.today()).strftime("%Y-%m-%d")
        with _BS_LOCK:
            GLOBAL_LIMITER.acquire()
            result = bs.query_adjust_factor(code=symbol, start_date=start_s, end_date=end_s)
            error_code = getattr(result, "error_code", "1")
            if error_code != "0":
                if error_code not in {"10004011"}:
                    # 会话/接口故障：强制下次重新登录；10004011 是「不支持该代码」，不必重置。
                    self._logged_in = False
                raise SourceError(f"baostock 复权因子查询错误：{error_code} {result.error_msg}")
            names = list(result.fields)
            rows: list[list[str]] = []
            while result.next():
                rows.append(result.get_row_data())

        out: list[tuple[date, Decimal]] = []
        for record in (dict(zip(names, row)) for row in rows):
            try:
                day = date.fromisoformat(str(record.get("dividOperateDate") or "")[:10])
                factor = Decimal(str(record.get("backAdjustFactor") or ""))
            except (TypeError, ValueError):
                continue
            if factor > 0:
                out.append((day, factor))
        return sorted(out, key=lambda item: item[0])

    def fetch_daily_adjust_factors(self, day: date) -> list[tuple[str, date, Decimal]]:
        """某一天**全市场**的除权除息事件（`query_daily_adjust_factor`）。

        与 `fetch_adjust_factors` 同一份字段，但按日期取全市场：
        返回 [(baostock 代码, 除权除息日, 累计后复权因子)]，北交所（bj.）跳过。
        每天一次调用即可拿到当天所有阶梯变化，日更维护只花 1 次配额。
        """
        import baostock as bs

        self.login()
        with _BS_LOCK:
            GLOBAL_LIMITER.acquire()
            result = bs.query_daily_adjust_factor(date=day.strftime("%Y-%m-%d"))
            error_code = getattr(result, "error_code", "1")
            if error_code != "0":
                self._logged_in = False
                raise SourceError(
                    f"baostock 每日复权因子查询错误：{error_code} {result.error_msg}"
                )
            names = list(result.fields)
            rows: list[list[str]] = []
            while result.next():
                rows.append(result.get_row_data())

        out: list[tuple[str, date, Decimal]] = []
        for record in (dict(zip(names, row)) for row in rows):
            symbol = str(record.get("code") or "").strip()
            if not symbol or symbol.startswith("bj."):
                # 北交所 baostock 不支持（10004011），这里直接跳过。
                continue
            try:
                trade_date = date.fromisoformat(str(record.get("dividOperateDate") or "")[:10])
                factor = Decimal(str(record.get("backAdjustFactor") or ""))
            except (TypeError, ValueError):
                continue
            if factor > 0:
                out.append((symbol, trade_date, factor))
        return out

    # -- 名称 ---------------------------------------------------------------

    def fetch_instruments(self, asset_type: str = "stock") -> list[InstrumentInfo]:
        import baostock as bs

        self.login()
        try:
            with _BS_LOCK:
                GLOBAL_LIMITER.acquire()
                result = bs.query_all_stock(day=date.today().strftime("%Y-%m-%d"))
                if getattr(result, "error_code", "1") != "0":
                    raise SourceError(f"baostock 名录查询失败：{result.error_msg}")
                rows = []
                while result.next():
                    rows.append(result.get_row_data())
                names = list(result.fields)
        finally:
            pass  # 会话保留，进程退出时统一 logout

        frame = pd.DataFrame(rows, columns=names)
        out: list[InstrumentInfo] = []
        for record in frame.to_dict("records"):
            raw_code = str(record.get("code") or "")
            if "." in raw_code:
                prefix, digits = raw_code.split(".", 1)
            else:
                prefix, digits = "", raw_code
            code = normalize_code(digits)
            if not code:
                continue
            # 只保留 A 股（sh.6/sz.0/sz.3），过滤指数与 B 股
            if prefix == "sh" and not code.startswith("6"):
                continue
            if prefix == "sz" and not code.startswith(("0", "3")):
                continue
            out.append(
                InstrumentInfo(
                    code=code,
                    name=str(record.get("code_name") or "").strip(),
                    asset_type="stock",
                    market=prefix.upper() or "SH",
                )
            )
        return out


__all__ = ["BaostockSource", "bs_code"]
