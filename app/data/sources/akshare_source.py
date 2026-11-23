"""AKShare 数据源（首选）。

覆盖能力
--------
======================  ==========================================  ==================
资产类型                接口                                       说明
======================  ==========================================  ==================
stock 日线              stock_zh_a_hist（东财）/ stock_zh_a_daily（新浪）  东财偶发断连，自动换新浪
etf 日线                fund_etf_hist_em（东财）                      ETF 专用
index 日线              index_zh_a_hist（东财）/ stock_zh_index_daily（新浪）
fund 净值               fund_open_fund_info_em（东财）                单位净值 + 累计净值合并
名称                     stock_info_a_code_name / fund_name_em
======================  ==========================================  ==================

注意：AKShare 是「聚合器」，上游接口（东财 push2his、新浪）会限流甚至直接断连，
因此**每个资产类型都准备两条链路**，一条失败自动换另一条。
"""

from __future__ import annotations

import json
import time
from datetime import date
from typing import Any

import pandas as pd
from loguru import logger

from app.config import normalize_code
from app.data.sources.base import (
    BaseSource,
    DailyBar,
    FundNav,
    InstrumentInfo,
    frame_to_bars,
    frame_to_navs,
    lots_to_shares,
    normalize_frame,
)
from app.utils.retry import GLOBAL_LIMITER, NoDataError, SourceError, no_data_or_failure, retry_call


def _fmt(value: date) -> str:
    return value.strftime("%Y%m%d")


def _is_empty_payload_error(exc: Exception) -> bool:
    """判断异常是不是「源正常应答，但 body 为空/不是 JSON」。

    退市股在新浪经常返回 200 + 空 body，akshare 解析时抛
    `JSONDecodeError: No value to decode`。这是**单只标的**的问题，
    不是端点不可用；必须与连接重置/超时区分开，否则一批退市股能把
    整个端点熔断掉。
    """
    if isinstance(exc, json.JSONDecodeError):
        return True
    text = str(exc)
    return "No value to decode" in text or "Expecting value" in text


#: 内部复权口径 -> AKShare 的表示法
#: 注意：AKShare 用**空字符串**表示不复权，不是 "none"（传 "none" 会 KeyError）。
AK_ADJUST: dict[str, str] = {"qfq": "qfq", "hfq": "hfq", "none": ""}

#: 写入 `DailyBar.source` 的后端标记。
#:
#: 为什么不像以前一样统一写 "akshare"：报告需要知道「这只标的实际走了新浪、
#: 腾讯还是东财」。东财接口经常限流，若入库只剩一个笼统的 "akshare"，
#: 事后无法判断哪一批数据其实来自被限流的链路。
#: 注册表源名仍是 "akshare"（`fund_nav.source` 也保持不变）——只细化日线来源，
#: 不改变多源降级的身份与 `fund_profile` 的信任判定。
SRC_SINA = "akshare:sina"
SRC_TX = "akshare:tx"
SRC_EM = "akshare:em"


def ak_adjust(adjust: str) -> str:
    """把内部口径转成 AKShare 需要的取值。"""
    return AK_ADJUST.get(adjust, "qfq")


def sina_symbol(code: str) -> str:
    """6 位代码 -> 新浪符号（sz000001 / sh600519 / bj920000 / bj430047）。

    北交所：43/83/87/88 段与 2024 年起的统一 920 段走 `bj`。
    **不能把「9 开头」一刀切成 bj**——沪市 B 股 900xxx 仍在 `sh`。
    之前 9 开头全部映射成 sh，导致 356 只 920xxx 每天请求 `sh920000`
    必然失败，行情常年为空（实测 `bj920000` 能取到 11-20）。
    """
    code = normalize_code(code)
    if code.startswith(("4", "8")) or code.startswith("920") or (
        code.startswith("9") and not code.startswith("900")
    ):
        return f"bj{code}"
    if code.startswith(("6", "5", "900")):
        return f"sh{code}"
    return f"sz{code}"


class AkshareSource(BaseSource):
    """基于 AKShare 的数据源。"""

    name = "akshare"
    label = "AKShare（新浪/腾讯 → 东财）"
    supported = ("stock", "etf", "index", "fund")

    # -- 能力 ---------------------------------------------------------------

    def is_available(self) -> bool:
        try:
            import akshare  # noqa: F401

            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"akshare 不可用：{exc}")
            return False

    # -- 内部：限流调用 ------------------------------------------------------

    def _call(self, func: Any, *args: Any, what: str = "", **kwargs: Any) -> Any:
        """统一走限流 + 重试。"""
        return retry_call(
            func,
            *args,
            max_retries=2,
            base_delay=1.0,
            limiter=GLOBAL_LIMITER,
            what=what or getattr(func, "__name__", "akshare"),
            **kwargs,
        )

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
        raw_code = str(code).strip()
        # 指数允许传入带交易所前缀的源符号（如 sh000016）：000016 既是上证50
        # 指数、又是已退市股票，仅凭 6 位数字无法判断交易所。
        prefixed_index = asset_type == "index" and raw_code[:2].lower() in {"sh", "sz", "bj"}
        code = raw_code if prefixed_index else normalize_code(raw_code)
        if asset_type == "index":
            return self._fetch_index_bars(code, start, end)
        if asset_type == "etf":
            # ETF 按请求的复权口径走（M-12：ETF 有年度分红，不能一律 none）；
            # 不支持复权的兜底链路会在内部拒绝而不是冒充
            return self._fetch_etf_bars(code, start, end, adjust)
        if asset_type == "fund":
            # 场外基金没有日线，只有净值
            return self._navs_as_bars(self.fetch_fund_nav(code, start, end))
        return self._fetch_stock_bars(code, start, end, adjust)

    def _fetch_stock_bars(self, code: str, start: date, end: date, adjust: str) -> list[DailyBar]:
        """股票日线：新浪优先，东财兜底。

        东财 `push2his` 在本机经常被限流/断连（`RemoteDisconnected`），
        放第一位会让整条链路卡在重试与熔断里；新浪在 qfq/hfq/none 三种口径
        下都稳定可用，成交量也已经是股（不需要手→股换算）。
        """
        import akshare as ak

        errors: list[str] = []
        transport = False
        instrument_failed = False
        # 链路 1：新浪（支持 qfq/hfq/none）
        try:
            raw = self._call(
                ak.stock_zh_a_daily,
                symbol=sina_symbol(code),
                start_date=_fmt(start),
                end_date=_fmt(end),
                adjust=ak_adjust(adjust),
                what=f"stock_zh_a_daily({code})",
            )
            bars = frame_to_bars(
                normalize_frame(raw, source=SRC_SINA), code, adjust=adjust, source=SRC_SINA
            )
            if bars:
                logger.debug(f"{code} 走新浪链路取得 {len(bars)} 行日线")
                return bars
            transport = True
            instrument_failed = True
            errors.append("stock_zh_a_daily 返回空")
        except Exception as exc:  # noqa: BLE001
            transport = True
            instrument_failed = instrument_failed or _is_empty_payload_error(exc)
            errors.append(f"stock_zh_a_daily: {type(exc).__name__}: {exc}")

        # 链路 2：东财（兜底；成交量单位是「手」，要换算成股）
        try:
            raw = self._call(
                ak.stock_zh_a_hist,
                symbol=code,
                period="daily",
                start_date=_fmt(start),
                end_date=_fmt(end),
                adjust=ak_adjust(adjust),
                what=f"stock_zh_a_hist({code})",
            )
            frame = lots_to_shares(normalize_frame(raw, source=SRC_EM))
            bars = frame_to_bars(frame, code, adjust=adjust, source=SRC_EM)
            if bars:
                return bars
            transport = True  # 空响应不等于"无记录"，保留水位重试
            instrument_failed = True
            errors.append("stock_zh_a_hist 返回空")
        except Exception as exc:  # noqa: BLE001
            transport = True
            instrument_failed = instrument_failed or _is_empty_payload_error(exc)
            errors.append(f"stock_zh_a_hist: {type(exc).__name__}: {exc}")

        failure = no_data_or_failure(
            transport, f"akshare 两条链路均无数据：{'; '.join(errors)}"
        )
        if instrument_failed:
            # 单只标的的空载荷：同步层仍记失败，但注册表不据此熔断端点
            failure.instrument_failed = True
        raise failure

    def _fetch_etf_bars(self, code: str, start: date, end: date, adjust: str = "none") -> list[DailyBar]:
        """ETF 日线：不复权走新浪，复权走东财。

        M-12：ETF 有年度分红，复权口径（默认 qfq）让除息日不再制造假跌。
        **新浪 `fund_etf_hist_sina` 只有不复权数据**，所以：

        * `adjust == "none"`：新浪优先（独立于东财，东财限流时仍可用），
          失败再降级东财；
        * `adjust != "none"`：只能走东财；东财失败时直接报错，**不请求新浪**
          ——拿不复权数据贴 qfq 标签会让 MA/RSI/ATR 全部建立在假价格上，
          而且没人知道。
        """
        import akshare as ak

        errors: list[str] = []
        transport = False
        instrument_failed = False

        # 链路 1：新浪（仅不复权）
        if adjust == "none":
            try:
                raw = self._call(
                    ak.fund_etf_hist_sina,
                    symbol=sina_symbol(code),
                    what=f"fund_etf_hist_sina({code})",
                )
                frame = normalize_frame(raw, source=SRC_SINA)
                if frame.empty or "trade_date" not in frame.columns:
                    # 新浪返回空表同样可能是被限流，不能当作"无记录"
                    transport = True
                    instrument_failed = True
                    errors.append("fund_etf_hist_sina 返回空表（不作为无数据）")
                else:
                    frame = frame[
                        (frame["trade_date"] >= start) & (frame["trade_date"] <= end)
                    ]
                    bars = frame_to_bars(frame, code, adjust="none", source=SRC_SINA)
                    if bars:
                        logger.debug(f"ETF {code} 走新浪链路取得 {len(bars)} 行（不复权）")
                        return bars
                    errors.append("fund_etf_hist_sina 区间内无数据")
            except NoDataError as exc:
                errors.append(str(exc))
            except Exception as exc:  # noqa: BLE001
                transport = True
                instrument_failed = instrument_failed or _is_empty_payload_error(exc)
                errors.append(f"fund_etf_hist_sina: {type(exc).__name__}: {exc}")

        # 链路 2：东财（支持 qfq/hfq/none）
        try:
            raw = self._call(
                ak.fund_etf_hist_em,
                symbol=code,
                period="daily",
                start_date=_fmt(start),
                end_date=_fmt(end),
                adjust=ak_adjust(adjust),
                what=f"fund_etf_hist_em({code})",
            )
            # 东财返回「手」（ETF 为 100 份/手），库内契约是股/份
            frame = lots_to_shares(normalize_frame(raw, source=SRC_EM))
            bars = frame_to_bars(frame, code, adjust=adjust, source=SRC_EM)
            if bars:
                return bars
            transport = True  # 空响应不等于"无记录"
            instrument_failed = True
            errors.append("fund_etf_hist_em 返回空")
        except Exception as exc:  # noqa: BLE001
            transport = True
            instrument_failed = instrument_failed or _is_empty_payload_error(exc)
            errors.append(f"fund_etf_hist_em: {type(exc).__name__}: {exc}")

        if adjust != "none":
            failure = no_data_or_failure(
                transport,
                f"ETF {code} 请求复权口径 {adjust}，但新浪只提供不复权数据、"
                f"不能冒充，东财链路也无数据（{'；'.join(errors)}）",
            )
        else:
            failure = no_data_or_failure(
                transport, f"ETF {code} 两条链路均无数据：{'; '.join(errors)}"
            )
        if instrument_failed:
            failure.instrument_failed = True
        raise failure

    def _fetch_index_bars(self, code: str, start: date, end: date) -> list[DailyBar]:
        """指数日线：新浪 -> 腾讯 -> 东财，依次降级。

        新浪/腾讯返回全历史、本地裁剪，且都**不复权**（指数本来也不复权）；
        东财支持区间参数但经常限流，因此放到最后一档。
        """
        import akshare as ak

        errors: list[str] = []
        transport = False
        instrument_failed = False
        adjusted = "none"  # 指数不复权
        raw_code = str(code).strip()
        prefixed = raw_code[:2].lower() in {"sh", "sz", "bj"} and len(raw_code) > 2
        digits = normalize_code(raw_code)
        symbol = raw_code.lower() if prefixed else sina_symbol(digits)

        # 链路 1/2：新浪、腾讯（全量 + 本地裁剪）
        for func_name, src_name in (
            ("stock_zh_index_daily", SRC_SINA),
            ("stock_zh_index_daily_tx", SRC_TX),
        ):
            func = getattr(ak, func_name, None)
            if func is None:
                continue
            try:
                raw = self._call(func, symbol=symbol, what=f"{func_name}({code})")
                frame = normalize_frame(raw, source=src_name)
                if frame.empty or "trade_date" not in frame.columns:
                    transport = True
                    instrument_failed = True
                    errors.append(f"{func_name} 返回空表（不作为无数据）")
                    continue
                frame = frame[(frame["trade_date"] >= start) & (frame["trade_date"] <= end)]
                bars = frame_to_bars(frame, code, adjust=adjusted, source=src_name)
                if bars:
                    logger.debug(f"指数 {code} 走 {func_name} 链路取得 {len(bars)} 行")
                    return bars
                errors.append(f"{func_name} 区间内无数据")
            except Exception as exc:  # noqa: BLE001
                transport = True
                instrument_failed = instrument_failed or _is_empty_payload_error(exc)
                errors.append(f"{func_name}: {type(exc).__name__}: {exc}")

        # 链路 3：东财（兜底）。带前缀的源符号跳过：其区间接口只认 6 位数字，
        # 无法区分 000016（上证50）与同码已退市股票。
        try:
            if prefixed:
                raise ValueError("带交易所前缀的指数改用新浪/腾讯链路")
            raw = self._call(
                ak.index_zh_a_hist,
                symbol=digits,
                period="daily",
                start_date=_fmt(start),
                end_date=_fmt(end),
                what=f"index_zh_a_hist({code})",
            )
            # 东财返回「手」，库内契约是股/份
            frame = lots_to_shares(normalize_frame(raw, source=SRC_EM))
            bars = frame_to_bars(frame, code, adjust=adjusted, source=SRC_EM)
            if bars:
                return bars
            transport = True  # 空响应不等于"无记录"
            instrument_failed = True
            errors.append("index_zh_a_hist 返回空")
        except Exception as exc:  # noqa: BLE001
            transport = True
            # 「带前缀改走新浪/腾讯」是路由约束，不是端点故障，计入单只失败
            instrument_failed = instrument_failed or isinstance(exc, ValueError) or _is_empty_payload_error(exc)
            errors.append(f"index_zh_a_hist: {type(exc).__name__}: {exc}")

        failure = no_data_or_failure(
            transport, f"指数 {code} 三条链路均无数据：{'; '.join(errors)}"
        )
        if instrument_failed:
            failure.instrument_failed = True
        raise failure

    # -- 基金净值 -----------------------------------------------------------

    def fetch_fund_nav(self, code: str, start: date, end: date) -> list[FundNav]:
        """单位净值 + 累计净值 + 日增长率 合并成一张表。"""
        import akshare as ak

        code = normalize_code(code)

        def _indicator(name: str) -> pd.DataFrame:
            return self._call(
                ak.fund_open_fund_info_em,
                symbol=code,
                indicator=name,
                what=f"fund_open_fund_info_em({code},{name})",
            )

        try:
            unit = _indicator("单位净值走势")
        except Exception as exc:  # noqa: BLE001
            raise SourceError(f"基金 {code} 净值拉取失败：{type(exc).__name__}: {exc}") from exc

        time.sleep(0.2)  # 同一基金连续两个请求，间隔一下更稳
        acc = pd.DataFrame()
        try:
            acc = _indicator("累计净值走势")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"基金 {code} 累计净值获取失败（不影响单位净值）：{exc}")

        frame = normalize_frame(unit, source=self.name)
        if frame.empty:
            raise NoDataError(f"基金 {code} 无净值数据")

        if acc is not None and len(acc):
            acc_frame = normalize_frame(acc, source=self.name)
            if "acc_nav" in acc_frame.columns and "nav_date" in acc_frame.columns:
                frame = frame.merge(
                    acc_frame[["nav_date", "acc_nav"]].drop_duplicates("nav_date"),
                    on="nav_date",
                    how="left",
                )

        frame = frame[(frame["nav_date"] >= start) & (frame["nav_date"] <= end)]
        navs = frame_to_navs(frame, code, source=self.name)
        if not navs:
            raise NoDataError(f"基金 {code} 在 {start} ~ {end} 无净值记录")
        return navs

    @staticmethod
    def _navs_as_bars(navs: list[FundNav]) -> list[DailyBar]:
        """把净值当作「日线」写入（场外基金没有 K 线，用单位净值充当 close）。"""
        return [
            DailyBar(
                code=nav.code,
                trade_date=nav.nav_date,
                open=nav.unit_nav,
                high=nav.unit_nav,
                low=nav.unit_nav,
                close=nav.unit_nav,
                volume=None,
                amount=None,
                pct_chg=nav.daily_return,
                adjust="none",
                source=nav.source,
            )
            for nav in navs
        ]

    # -- 名称 ---------------------------------------------------------------

    def fetch_instruments(self, asset_type: str = "stock") -> list[InstrumentInfo]:
        import akshare as ak

        if asset_type == "fund":
            frame = self._call(ak.fund_name_em, what="fund_name_em")
            out: list[InstrumentInfo] = []
            for record in frame.to_dict("records"):
                code = normalize_code(record.get("基金代码"))
                if not code:
                    continue
                out.append(
                    InstrumentInfo(
                        code=code,
                        name=str(record.get("基金简称") or "").strip(),
                        asset_type="fund",
                        market="OF",
                    )
                )
            return out

        frame = self._call(ak.stock_info_a_code_name, what="stock_info_a_code_name")
        out = []
        for record in frame.to_dict("records"):
            code = normalize_code(record.get("code"))
            if not code:
                continue
            out.append(
                InstrumentInfo(
                    code=code,
                    name=str(record.get("name") or "").strip(),
                    asset_type="stock",
                    market="SH" if code.startswith(("6", "9")) else "SZ",
                )
            )
        return out


__all__ = ["AkshareSource", "sina_symbol"]
