"""雪球（xueqiu）正式取数源。

能力边界（必须显式声明，不允许静默返回空）
------------------------------------------
* 股票：日线，**仅前复权**（`type=before`），成交量单位与库内一致（股/份）。
* ETF：日线，**仅前复权**；这是本次接入的核心动机——东财链路被重置时，
  雪球仍能给出与库内一致的 qfq 序列。
* 指数：日线，指数本身不复权，统一按 none 标签返回（数值等同原始指数）。
* 场外基金净值：**不支持**。基金净值仍由 akshare 负责；调用会抛
  ``NotImplementedError``，由注册表跳过，不会伪装成"无数据"。

降级位置
--------
默认顺序 ``baostock -> akshare -> xueqiu -> efinance``。雪球排在 akshare 之后：
东财/新浪链路正常时不额外请求雪球；东财连接被重置时由雪球兜底。
efinance 与 akshare 同源东财，放在最后。

判定语义
--------
* HTTP 失败、非 JSON、error_code：``SourceError``（失败，可重试，保留水位）。
* 正常应答但整段没有记录：``NoDataError``（真无数据）。
* 空响应不会被单独当成"无数据"——本模块只有拿到完整应答后才下这个结论。
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time
from typing import Any

import pandas as pd

from app.config import normalize_code
from app.data.sources.base import BaseSource, DailyBar, frame_to_bars, normalize_frame
from app.utils.retry import NoDataError, SourceError

_BJT = timezone(timedelta(hours=8))
_KLINE_URL = "https://stock.xueqiu.com/v5/stock/chart/kline.json"
_PAGE_SIZE = 1000
_MAX_PAGES = 12


def _index_symbol(code: str) -> str | None:
    """指数 symbol：上证 000/950 开头，深证 399 开头，其余不确定。"""
    if code.startswith(("000", "950")):
        return f"SH{code}"
    if code.startswith("399"):
        return f"SZ{code}"
    return None


def _bar_symbol(code: str, asset_type: str) -> str | None:
    if asset_type == "index":
        if code[:2].lower() in {"sh", "sz", "bj"}:
            return code.upper()
        return _index_symbol(code)
    if asset_type == "stock":
        # 雪球的个股覆盖沪深；北交所 4/8/920 段不在正式覆盖内，
        # 交给 baostock / 东财兜底（不要把它们拼成 SH/SZ 去撞空响应）。
        if code.startswith(("6", "5", "900")):
            return f"SH{code}"
        if code.startswith(("0", "3")):
            return f"SZ{code}"
        return None
    from app.data.etf_backfill import exchange_of

    prefix = exchange_of(code)
    if prefix not in {"sh", "sz"}:
        return None
    return f"{prefix.upper()}{code}"


class XueqiuSource(BaseSource):
    name = "xueqiu"
    label = "雪球（前复权）"
    supported = ("stock", "etf", "index")
    adjust = "qfq"

    def __init__(self, **kwargs: Any) -> None:
        self.timeout = float(kwargs.get("timeout") or 15.0)
        self.request_interval = float(kwargs.get("request_interval") or 0.3)

    def is_available(self) -> bool:
        try:
            import requests  # noqa: F401
        except ModuleNotFoundError:
            return False
        return True

    def fetch_daily_bars(
        self,
        code: str,
        start: date,
        end: date,
        *,
        asset_type: str = "stock",
        adjust: str | None = None,
    ) -> list[DailyBar]:
        raw_code = str(code).strip()
        if asset_type == "index" and raw_code[:2].lower() in {"sh", "sz", "bj"}:
            code = raw_code  # 保留交易所前缀，000016 无法只靠数字判断
        else:
            code = normalize_code(raw_code)
        adjust = adjust or "qfq"
        # 指数本身不复权：雪球的 type=before 对指数数值等同原始指数，
        # 但库里必须统一标 none，否则会与 akshare/baostock 的 none 序列
        # 在 (code, trade_date, adjust) 唯一键下并存两套行。
        out_adjust = "none" if asset_type == "index" else "qfq"
        if asset_type != "index" and adjust != "qfq":
            raise NotImplementedError(
                f"雪球正式源只提供前复权（type=before），不支持 {adjust} 口径"
            )
        symbol = _bar_symbol(code, asset_type)
        if symbol is None:
            raise NotImplementedError(f"雪球不支持该交易所/资产类型：{asset_type} {code}")

        items = self._fetch_items(symbol, start)
        if not items:
            raise NoDataError(f"雪球无 {code} 的日线记录（已正常应答）")

        rows = []
        for item in items:
            if len(item) < 6:
                continue
            try:
                day = datetime.fromtimestamp(int(item[0]) / 1000, _BJT).date()
            except (TypeError, ValueError, OSError):
                continue
            rows.append(
                {
                    "trade_date": day,
                    "volume": item[1],
                    "open": item[2],
                    "high": item[3],
                    "low": item[4],
                    "close": item[5],
                    "amount": item[9] if len(item) > 9 else None,
                }
            )
        if not rows:
            raise NoDataError(f"雪球 {code} 返回的记录无法解析")
        frame = normalize_frame(pd.DataFrame(rows), source=self.name)
        frame = frame[(frame["trade_date"] >= start) & (frame["trade_date"] <= end)]
        bars = frame_to_bars(frame, code, adjust=out_adjust, source=self.name)
        if not bars:
            raise NoDataError(
                f"雪球 {code} 在 {start.isoformat()}~{end.isoformat()} 区间内无记录（已正常应答）"
            )
        return bars

    def fetch_fund_nav(self, code: str, start: date, end: date):
        raise NotImplementedError("雪球不提供场外基金净值/累计净值，基金净值请走 akshare")

    # -- 内部实现 ---------------------------------------------------------

    def _fetch_items(self, symbol: str, start: date) -> list[list]:
        from app.data.etf_backfill import _xueqiu_session

        session = _xueqiu_session()
        start_ms = int(
            datetime.combine(start, dt_time.min).replace(tzinfo=_BJT).timestamp() * 1000
        )
        items: list[list] = []
        begin: int | None = None
        for _ in range(_MAX_PAGES):
            try:
                response = session.get(
                    _KLINE_URL,
                    params={
                        "symbol": symbol,
                        "begin": str(begin or int(time.time() * 1000)),
                        "period": "day",
                        "type": "before",  # 前复权
                        "count": str(-_PAGE_SIZE),
                        "indicator": "kline",
                    },
                    headers={"Referer": "https://xueqiu.com/"},
                    timeout=self.timeout,
                )
                response.raise_for_status()
            except Exception as exc:  # noqa: BLE001 - 传输层失败不能当成无数据
                raise SourceError(f"雪球请求 {symbol} 失败：{type(exc).__name__}: {exc}") from exc

            try:
                payload = response.json() or {}
            except ValueError as exc:
                raise SourceError(f"雪球 {symbol} 返回非 JSON（可能被反爬拦截）") from exc
            if payload.get("error_code"):
                raise SourceError(
                    f"雪球 {symbol} 返回错误 {payload.get('error_code')}: "
                    f"{payload.get('error_description')}"
                )

            page = (payload.get("data") or {}).get("item") or []
            if not page:
                break  # 正常应答且没有更多记录
            items.extend(page)
            oldest = min(int(row[0]) for row in page if row)
            if oldest <= start_ms:
                break
            begin = oldest - 1
            time.sleep(self.request_interval)
        return items
