"""给 ETF 补区间收益数据（让「商品」腿可用）。

为什么需要
----------
`fund_open_fund_rank_em`（基金排行）**不覆盖 ETF**，所以 universe 里
1683 只 ETF 全部没有区间收益，筛选器据此把「商品」类判为"无可投标的"，
10% 的商品预算只能空置——那不是保守，是**配置残缺**。

数据来源
--------
东财 `ak.fund_etf_hist_em`（**支持复权**，M-12 起默认 qfq：ETF 有年度分红，
除息日假跌与场外基金分红 bug 是同一类问题）；东财不通时退新浪
`ak.fund_etf_hist_sina`（只有不复权数据，退用时会明确记进口径降级）。
两者都要带交易所前缀的代码（新浪），而库里存的是纯 6 位数字。

交易所判定用**代码段**（公开常识，非本项目私有约定）：
    51xxxx / 56xxxx / 58xxxx -> 上交所 sh
    15xxxx / 16xxxx          -> 深交所 sz
实测 8/8 只代表 ETF（黄金/国债/宽基/创业板）全部取数成功。

成本控制
--------
只对**精选的一小批** ETF 取历史（不遍历 1683 只）：
商品/债券/宽基这些"配置用"品种，加上用户自选池里的 ETF。
每只一次请求，秒级完成，且结果落库（`daily_bars`）供策略与回测复用。

落库只到「已确认日」
--------------------
东财盘中会把**当天的实时快照**当成一根日线返回（成交量只有全日的零头）。
因此写库与算收益前都先过 `drop_unconfirmed_bars`，截止日用全库同一口径
`freshness.expected_trade_date`——否则「最新行情日」会跳到未收盘的今天，
温度/信号/日报据此补算，等于用半天数据冒充收盘结论。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import inspect, text

from app.config import AppSettings
from app.data.sources.base import lots_to_shares, normalize_frame
from app.data.universe import sanitize_return
from app.db import get_engine, read_df, transaction, upsert
from app.models import CONFLICT_KEYS, daily_bars, instruments, universe

#: 雪球时间戳是北京时间零点，按 UTC 取日期会整体早一天（实测 600000 差一日，
#: 导致「同日对比」比的是相邻交易日，误判成两个源口径不一致）。
_BJT = timezone(timedelta(hours=8))

#: 区间收益的窗口起点容差（自然日）。首根行情晚于「窗口起点 + 容差」，
#: 说明该窗口的历史根本不完整，这个收益是「上市以来」而不是「近 N 个月」，
#: 必须留空。容差给 10 天：覆盖周末与长假导致的窗口边界偏差。
_WINDOW_START_TOLERANCE_DAYS = 10

#: 默认补数的 ETF 精选清单（配置用品种，非全市场遍历）
#:
#: 覆盖四类配置需求：
#:   * 商品（黄金）—— 与股债低相关，是真正的大类分散腿
#:   * 固收（国债）—— 防守腿，比场外债基更透明、费率更低
#:   * 权益宽基   —— 进攻腿的基准品种
DEFAULT_ETF_CODES: tuple[str, ...] = (
    # 商品：黄金（三只主流）
    "518880", "518800", "159934",
    # 固收：国债 / 十年国债 / 政金债
    "511010", "511260", "511270", "159972",
    # 权益宽基
    "510300", "510500", "510050", "159915", "588000", "512100",
)


@dataclass
class EtfBackfillReport:
    """一次 ETF 补数的结果。"""

    requested: int = 0
    fetched: int = 0
    written_bars: int = 0
    updated_returns: int = 0
    failed: dict[str, str] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    #: 疑似份额折算/异常跳变（只告警，绝不自动改数）
    split_candidates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "请求": self.requested,
            "取到历史": self.fetched,
            "写入日线": self.written_bars,
            "更新收益": self.updated_returns,
            "失败": self.failed,
            "跳过": self.skipped,
            "疑似折算": self.split_candidates,
            "说明": self.notes,
        }


def exchange_of(code: str) -> str | None:
    """按代码段判断交易所前缀（sh/sz）。

    Returns:
        "sh" / "sz"，无法判定时 None（调用方必须显式处理，**不要瞎猜**）。
    """
    text_code = str(code).strip()
    # 上交所基金：50x（老 LOF）/51x /52x /53x /55x /56x /58x（科创 ETF）
    # 深交所基金：15x /16x /18x
    # 2024 年后新增的 52x/53x/55x/56x/58x 段原先没覆盖，导致 284 只缺口标的
    # 被判成「代码段无法判定交易所」直接跳过——那不是没数据，是我们没去取。
    if text_code.startswith(("50", "51", "52", "53", "55", "56", "58")):
        return "sh"
    if text_code.startswith(("15", "16", "18")):
        return "sz"
    return None


# ---------------------------------------------------------------------------
# 雪球：东财复权链路的对等替代（实测与东财 qfq 逐日一致）
# ---------------------------------------------------------------------------
#
# 为什么加它
# ----------
# 2026-11-18 全量补 ETF 时，东财 `push2his`（历史 K 线）对 ETF 与股票
# **同时** `RemoteDisconnected`，而 `push2` 实时行情、基金名录、行情页都正常
# ——不是额度耗尽，是该端点对本机 IP 的阻断。新浪兜底只有**不复权**数据，
# 补出来的收益与日线口径不一致。
#
# 实测（2026-11-18）：
# * 雪球 `type=before`（前复权）与本地东财 qfq 收盘价**逐日完全一致**
#   （600000 / 510300 的 11-12~11-18 全部相同）；
# * 510300 可回溯到 2012-05-28（3,518 根），159915 到 2011-12-08；
# * 连续 60 次请求 0 失败（14.8 秒）；缺口池 284 只全扫 71.5 秒、0 错误。
#
# 但深历史的分红处理与东财有差异（510300 2012 年比值 0.79、2026 年 1.0），
# 所以：**近端可互换，深历史不要混写同一序列**。
#
# qfq 是「锚定最新价」的序列，任何增量追加都会得到内部不一致的曲线，
# 因此雪球链路**整段重取**（分页取全历史），不做增量。

_XQ_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}
#: 雪球 kline 每页上限（实测 -1000 有效）
_XQ_PAGE_SIZE = 1000
#: 单只最多翻多少页（约 4,000 个交易日，足够覆盖 2005 年至今）
_XQ_MAX_PAGES = 8
_XQ_SESSION: Any = None


def _xueqiu_session() -> Any:
    """复用同一个 session：`xq_a_token` cookie 只需取一次。

    雪球 kline 需要首页 cookie，否则返回 400/空。session 是进程级缓存，
    不在每只标的上重复握手（1,700 只各握一次会慢十几分钟）。
    """
    global _XQ_SESSION
    if _XQ_SESSION is not None:
        return _XQ_SESSION
    import requests

    session = requests.Session()
    session.headers.update(_XQ_HEADERS)
    session.get("https://xueqiu.com/", timeout=15)
    _XQ_SESSION = session
    return session


def _xueqiu_symbol(code: str) -> str | None:
    """雪球 symbol：SH/SZ + 6 位。判不出交易所返回 None。"""
    prefix = exchange_of(code)
    if prefix is None:
        return None
    return f"{prefix.upper()}{code}"


def _xq_page(code: str, begin: int | None, count: int = -_XQ_PAGE_SIZE) -> list[list]:
    """取一页 kline；`begin` 是毫秒时间戳，返回按时间倒序。"""
    session = _xueqiu_session()
    symbol = _xueqiu_symbol(code)
    if symbol is None:
        return []
    response = session.get(
        "https://stock.xueqiu.com/v5/stock/chart/kline.json",
        params={
            "symbol": symbol,
            "begin": str(begin or int(time.time() * 1000)),
            "period": "day",
            "type": "before",  # 前复权
            "count": str(count),
            "indicator": "kline",
        },
        headers={"Referer": "https://xueqiu.com/"},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json() or {}
    if payload.get("error_code"):
        raise RuntimeError(f"雪球返回错误 {payload.get('error_code')}: {payload.get('error_description')}")
    return (payload.get("data") or {}).get("item") or []


def xueqiu_quote(code: str) -> dict[str, Any] | None:
    """查单只标的的快照（用于区分「未上市」与「取数失败」）。

    Returns:
        `{"name", "current", "status"}`；标的在雪球不存在时返回 None。
    """
    session = _xueqiu_session()
    symbol = _xueqiu_symbol(code)
    if symbol is None:
        return None
    try:
        response = session.get(
            "https://stock.xueqiu.com/v5/stock/quote.json",
            params={"symbol": symbol, "extend": "detail"},
            headers={"Referer": "https://xueqiu.com/"},
            timeout=15,
        )
        response.raise_for_status()
        quote = ((response.json() or {}).get("data") or {}).get("quote") or {}
    except Exception as exc:  # noqa: BLE001 - 探测失败不能当成「确认未上市」
        logger.debug(f"[ETF 补数] {code} 雪球 quote 探测失败：{exc}")
        return None
    if not quote:
        return None
    return {
        "name": quote.get("name"),
        "current": quote.get("current"),
        "status": quote.get("status"),
    }


def fetch_etf_history_xueqiu(code: str) -> tuple[pd.DataFrame | None, str]:
    """取单只 ETF 的**前复权**全历史（雪球 `type=before`）。返回 (归一化帧, "qfq")。

    整段重取、分页到没有数据为止：qfq 锚点随最新价移动，增量追加会得到
    内部不一致的序列（本地 18 只东财 qfq 就踩过：510050 有 108 根 0 价）。
    """
    items: list[list] = []
    begin: int | None = None
    for _ in range(_XQ_MAX_PAGES):
        page = _xq_page(code, begin)
        if not page:
            break
        items.extend(page)
        if len(page) < _XQ_PAGE_SIZE:
            break
        begin = int(page[0][0]) - 1
        time.sleep(0.15)
    if not items:
        return None, "qfq"

    # 列序（实测 column 字段）：timestamp, volume, open, high, low, close, chg, ...
    # 时间戳是**北京时间零点**，直接按 UTC 取日期会整体早一天。
    rows = []
    for item in items:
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
        return None, "qfq"
    frame = pd.DataFrame(rows).drop_duplicates(subset=["trade_date"], keep="last")
    frame = frame.sort_values("trade_date").reset_index(drop=True)
    # 雪球成交量已是股/份（与新浪同口径），**不能**再乘 100
    return normalize_frame(frame, source="xueqiu"), "qfq"


def fetch_etf_history(code: str, *, adjust: str = "qfq") -> tuple[pd.DataFrame | None, str]:
    """取单只 ETF 的日线历史。返回 (**归一化列名**的帧, 实际使用的口径)。

    M-12：ETF 有年度分红，默认按 qfq 取（东财 `fund_etf_hist_em` 支持复权）。
    东财失败时退到新浪 `fund_etf_hist_sina`——它**只有不复权数据**，
    这时把口径降级为 "none" 并如实返回，由调用方记录；
    绝不把不复权数据贴上 qfq 标签（口径欺诈比没有数据更糟）。

    两条链路出口都过 `normalize_frame`：东财给的是中文列名
    （日期/开盘/收盘/成交量…），新浪给英文列名。早先直接把原始帧丢给
    `_save_bars`（按 `date` 取值）→ 东财链路**静默写 0 行**，
    丢给 `compute_interval_returns`（按 `data["date"]`）→ **KeyError**。
    成交量单位也在这里统一：东财是「手」要 ×100，新浪实测已是股/份**不换算**。
    """
    import akshare as ak

    prefix = exchange_of(code)
    if prefix is None:
        return None, "none"

    try:
        frame = ak.fund_etf_hist_em(
            symbol=code, period="daily", start_date="19900101", end_date="20991231",
            adjust=adjust,
        )
        if frame is not None and not frame.empty:
            return lots_to_shares(normalize_frame(frame, source="akshare")), adjust
        logger.debug(f"[ETF 补数] {code} 东财({adjust}) 返回空，退雪球")
    except Exception as exc:  # noqa: BLE001 - 退雪球链路
        logger.debug(f"[ETF 补数] {code} 东财({adjust}) 失败，退雪球：{type(exc).__name__}: {exc}")

    # 雪球：前复权，实测与东财 qfq 逐日一致；东财历史 K 线端点被阻断时的对等源。
    # 只在请求口径是复权时使用——请求 none 还去拿 qfq 就是换了口径。
    if adjust != "none":
        try:
            xq_frame, xq_adjust = fetch_etf_history_xueqiu(code)
        except Exception as exc:  # noqa: BLE001 - 退新浪
            logger.debug(f"[ETF 补数] {code} 雪球失败，退新浪：{type(exc).__name__}: {exc}")
            xq_frame, xq_adjust = None, "qfq"
        if xq_frame is not None and not xq_frame.empty:
            return xq_frame, xq_adjust
        logger.debug(f"[ETF 补数] {code} 雪球返回空，退新浪")

    frame = ak.fund_etf_hist_sina(symbol=f"{prefix}{code}")
    if frame is None or frame.empty:
        return None, "none"
    if adjust != "none":
        logger.warning(
            f"[ETF 补数] {code} 东财复权取数失败，已退新浪**不复权**数据"
            f"（请求口径 {adjust} 未满足）——区间收益与日线均为不复权口径"
        )
    return normalize_frame(frame, source="akshare"), "none"


def compute_interval_returns(frame: pd.DataFrame, as_of: date | None = None) -> dict[str, float | None]:
    """从**归一化**日线序列（`trade_date` / `close`）算各窗口区间收益（小数）。

    窗口用**自然日回看**（如近1年 = 回看 365 天），与排行接口的口径
    不完全相同（排行可能用交易日）。这是**已知的口径差异**，
    已在文档里标注，不假装两者一致。

    缺列时明确报错：早先直接 `data["date"]`，东财中文列名帧进来就是
    一句 `KeyError: 'date'`，看不出是"没归一化"还是"数据真的缺"。
    """
    if frame is None or frame.empty:
        return {}
    missing = [c for c in ("trade_date", "close") if c not in frame.columns]
    if missing:
        raise ValueError(
            f"compute_interval_returns 需要归一化帧，缺列 {missing}；"
            f"实际列 {list(frame.columns)}。请先过 normalize_frame"
        )
    data = frame.copy()
    data["trade_date"] = pd.to_datetime(data["trade_date"])
    data = data.sort_values("trade_date")
    closes = pd.to_numeric(data["close"], errors="coerce")
    data = data.assign(close=closes).dropna(subset=["close"])
    if data.empty:
        return {}

    last_day = data["trade_date"].iloc[-1].date()
    end_date = as_of or last_day
    windows = {
        "ret_1w": 7,
        "ret_1m": 30,
        "ret_3m": 91,
        "ret_6m": 182,
        "ret_1y": 365,
        "ret_3y": 365 * 3,
        "ret_ytd": None,  # 年初至今单独处理
    }
    out: dict[str, float | None] = {}
    last_close = float(data["close"].iloc[-1])
    first_day = data["trade_date"].iloc[0].date()

    for name, days in windows.items():
        if days is None:
            start = date(end_date.year, 1, 1)
        else:
            start = end_date - timedelta(days=days)
        # 历史覆盖不到窗口起点时，窗口内第一根是**上市首日**——用它当基准
        # 算出来的不是「近 1 年收益」，而是「上市以来收益」。
        # 实测 561970 上市 6 个交易日，被算成 ret_1y=-10.4%（实际是 6 天涨跌），
        # 这类假收益会让新发 ETF 霸占排序榜首。宁可留空，也不给假数。
        if first_day > start + timedelta(days=_WINDOW_START_TOLERANCE_DAYS):
            out[name] = None
            continue
        window = data[data["trade_date"].dt.date >= start]
        if len(window) < 5:
            out[name] = None
            continue
        base = float(window["close"].iloc[0])
        out[name] = (last_close / base - 1.0) if base > 0 else None
    return out


def drop_unconfirmed_bars(frame: pd.DataFrame, cutoff: date) -> tuple[pd.DataFrame, list[date]]:
    """丢掉 `cutoff` 之后的行，返回 (保留帧, 被丢掉的日期)。

    为什么必须有这道闸门：东财 `fund_etf_hist_em` 在**盘中**会把当天的实时
    快照当成一根日线返回。实测 2026-11-18 10:31 取 13 只 ETF，每只都多出一行
    当日数据，成交量只有全日的 9%（510300：1.78e8 vs 前一日 2.01e9）。
    把它写进 `daily_bars` 会让「最新行情日」跳到**未收盘的今天**，
    启动补算据此生成当天的温度/信号/日报，区间收益与 nav 也按半天价格算——
    等于用盘中快照冒充收盘结论。

    `cutoff` 由调用方用 `freshness.expected_trade_date` 给出（全库同一口径：
    收盘并到同步时间后才算当天已确认），本函数只做纯过滤，不自己判时间。
    """
    if frame is None or frame.empty:
        return frame, []
    days = pd.to_datetime(frame["trade_date"]).dt.date
    keep = days <= cutoff
    dropped = sorted(set(days[~keep]))
    return frame[keep].reset_index(drop=True), dropped


def backfill_etf_returns(
    settings: AppSettings,
    *,
    only_missing: bool = True,
    limit: int | None = None,
) -> dict[str, int]:
    """从**本地 daily_bars** 的 qfq 收盘价回填 ETF 区间收益（不联网）。

    解决 H-6：universe 里 1687 只 ETF 只有 13 只有 ret_1y，而 daily_bars
    已有 5240 只 qfq 日线——数据够算，只是从没写回。shortlist() 硬要求
    ret_1y IS NOT NULL，99.2% 的 ETF 因此在 SQL 阶段就被静默挡掉。

    口径与 compute_interval_returns 完全一致（自然日回看、单口径 qfq），
    并填 returns_as_of = 该代码最新交易日，供新鲜度判定使用。
    etf_return_coverage() 读的就是 ret_1y，回填后覆盖率会自动反映真实值。

    Args:
        only_missing: True 时只处理 ret_1y 为空的行，不覆盖已有收益。
        limit: 最多处理多少只（验收 / 试跑用，避免一次动全库）。

    Returns:
        {"scanned": 进入计算的代码数, "updated": 写回行数, "failed": 失败行数}
    """
    engine = get_engine(settings)
    result: dict[str, int] = {"scanned": 0, "updated": 0, "failed": 0}

    # 1) 目标代码：universe 里 asset_type='etf' 的行。
    #    SELECT * 兼容没有 returns_as_of / status 的 SQLite 镜像。
    try:
        universe_frame = read_df(
            text("SELECT * FROM universe WHERE asset_type = 'etf'"),
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001 - 读不到就安全退出，不影响主流程
        logger.warning(f"[ETF 收益回填] 读 universe 失败：{type(exc).__name__}: {exc}")
        return result

    if universe_frame.empty:
        return result

    codes: list[str] = []
    for _, row in universe_frame.iterrows():
        code = str(row.get("code") or "").strip()
        if not code:
            continue
        if only_missing:
            existing = row.get("ret_1y") if "ret_1y" in universe_frame.columns else None
            if existing is not None and not pd.isna(existing):
                continue  # 已有收益，不覆盖
        codes.append(code)
    if limit is not None and limit > 0:
        codes = codes[: int(limit)]
    if not codes:
        return result

    # 2) 一次查询取全部目标代码的 qfq 日线（不逐只跑 SQL）。
    #    单口径 qfq，避免 none/qfq 混用造成的复权污染（H-2）。
    placeholders = ", ".join(f":c{i}" for i in range(len(codes)))
    params: dict[str, Any] = {f"c{i}": c for i, c in enumerate(codes)}
    params["adjust"] = "qfq"
    try:
        bars = read_df(
            text(
                "SELECT code, trade_date, close FROM daily_bars "
                f"WHERE adjust = :adjust AND asset_type = 'etf' "
                f"AND code IN ({placeholders}) "
                "AND close IS NOT NULL ORDER BY code, trade_date"
            ),
            params,
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ETF 收益回填] 读 daily_bars 失败：{type(exc).__name__}: {exc}")
        return result

    if bars.empty:
        # 目标代码一只都没有本地日线：如实计入 failed，别让它们静默消失
        result["failed"] = len(codes)
        return result

    # 3) 逐代码算区间收益（纯内存分组，复用既有口径）。
    payload: list[dict[str, Any]] = []
    covered: set[str] = set()
    for code, group in bars.groupby("code"):
        code = str(code).strip()
        covered.add(code)
        result["scanned"] += 1
        if len(group) < 5:
            result["failed"] += 1
            continue
        frame = group[["trade_date", "close"]]
        returns = compute_interval_returns(frame)
        payload_row: dict[str, Any] = {"code": code, "asset_type": "etf"}
        for ret_field in ("ret_1m", "ret_3m", "ret_6m", "ret_1y", "ret_3y"):
            clean, why = sanitize_return(ret_field, returns.get(ret_field))
            if why:
                logger.debug(f"[ETF 收益回填] {code} {why}，已置空")
            payload_row[ret_field] = clean
        payload_row["returns_as_of"] = pd.Timestamp(group["trade_date"].max()).date()
        payload.append(payload_row)

    # 目标代码里完全没有日线的，不能静默消失（漏斗留痕，避免"全 0 看着像没事"）
    result["failed"] += sum(1 for c in codes if c not in covered)
    if not payload:
        return result

    # 4) 幂等写回：upsert（键 code, asset_type），只更新收益列与 returns_as_of。
    try:
        with transaction(engine) as conn:
            update_cols = ["ret_1m", "ret_3m", "ret_6m", "ret_1y", "ret_3y"]
            try:
                columns = {c["name"] for c in inspect(conn).get_columns("universe")}
            except Exception:  # 探测不到列信息时按缺列兜底
                columns = set()
            if "returns_as_of" in columns:
                update_cols.append("returns_as_of")
            else:
                for item in payload:
                    item.pop("returns_as_of", None)
            upsert(universe, payload, ["code", "asset_type"], update_cols, conn=conn)
        result["updated"] = len(payload)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ETF 收益回填] 写回 universe 失败：{type(exc).__name__}: {exc}")
        result["failed"] += len(payload)
    return result


def backfill_etf_history(
    settings: AppSettings,
    codes: Iterable[str] | None = None,
    *,
    persist_bars: bool = True,
    update_universe: bool = True,
    progress: Callable[[int, int, str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> EtfBackfillReport:
    """【联网补数】给 ETF 补历史日线与区间收益，并更新 universe 表。

    这是**联网**版本（抓东财 / 新浪历史日线），只覆盖精选清单与自选池 ETF。
    另有 `backfill_etf_returns` 走**本地 daily_bars** 批量回填全市场 ETF 收益，
    不联网。两者用途不同，别混用。
    """
    report = EtfBackfillReport()
    wanted = list(codes) if codes else list(DEFAULT_ETF_CODES)

    # 自选池里的 ETF 也一起补（用户自己加的可能不在默认清单里）
    try:
        watch_etfs = [str(c) for c in (settings.watchlist.etfs or [])]
        for code in watch_etfs:
            if code not in wanted:
                wanted.append(code)
    except Exception as exc:  # noqa: BLE001 - 自选池读失败不影响主流程
        logger.debug(f"读取自选 ETF 失败（忽略）：{exc}")

    report.requested = len(wanted)
    unlisted: list[dict[str, Any]] = []

    # 「已确认日」用全库同一口径（收盘且到同步时间后才算当天），
    # 日历覆盖不到时保守退到昨天：当天盘中快照绝不能当收盘价落库。
    from app.data.freshness import expected_trade_date

    confirmed = expected_trade_date(settings)
    cutoff = confirmed if confirmed is not None else date.today() - timedelta(days=1)

    for index, code in enumerate(wanted, start=1):
        if should_stop is not None and should_stop():
            report.skipped["__cancelled__"] = "已按请求停止"
            break
        if progress is not None:
            progress(index, len(wanted), code)
        if exchange_of(code) is None:
            report.skipped[code] = "代码段无法判定交易所（不是 51/56/58/15/16 开头）"
            continue
        try:
            frame, used_adjust = fetch_etf_history(code)
        except Exception as exc:  # noqa: BLE001 - 单只失败不中断整体
            report.failed[code] = f"{type(exc).__name__}: {exc}"
            logger.warning(f"[ETF 补数] {code} 取数失败：{type(exc).__name__}")
            continue
        if frame is None or frame.empty:
            # 三个源都取不到时，必须区分「未上市」与「取数失败」：
            # 雪球有代码、有名称但 current 为空 = 还没上市交易（确认状态）；
            # 探测不到 = 只能说未确认，不能瞎标。
            quote = xueqiu_quote(code)
            if quote and quote.get("name") and quote.get("current") in (None, 0):
                report.skipped[code] = f"未上市（雪球有代码无行情：{quote.get('name')}）"
                unlisted.append(
                    {
                        "code": code,
                        "asset_type": "etf",
                        "status": "unlisted",
                        "reason": (
                            f"雪球返回名称「{quote.get('name')}」但无任何行情"
                            f"（current={quote.get('current')}），东财/新浪同样无数据"
                        ),
                    }
                )
            else:
                report.failed[code] = "返回空数据"
            continue
        frame, dropped = drop_unconfirmed_bars(frame, cutoff)
        if dropped:
            report.notes.append(
                f"{code} 丢弃未确认的当日快照 {dropped[0]}"
                f"（{len(dropped)} 天，已确认日 {cutoff}）"
            )
        if frame.empty:
            report.failed[code] = f"只有未确认的当日快照（已确认日 {cutoff}），无可用日线"
            continue
        report.fetched += 1
        if used_adjust == "none":
            # 口径降级要留痕：复权请求没满足，收益与日线都是不复权口径
            report.notes.append(f"{code} 退用新浪不复权数据（东财复权取数失败）")

        # **登记到 instruments**——否则读路径查不到它的资产类型，
        # 会退回 config.yaml 自选池（默认判成 "stock"），
        # 进而用错复权口径（qfq vs none）而**静默返回空序列**。
        # 实测 518880 等 11 个标的就卡在这一步。
        _register_etf(settings, code)

        # 折算检测放在落库前：命中也只告警，不改写的日线（是否折算要人工复查）
        if used_adjust == "qfq":
            _check_split_candidates(settings, code, frame, report)

        if persist_bars:
            report.written_bars += _save_bars(settings, code, frame, adjust=used_adjust)

        if update_universe:
            returns = compute_interval_returns(frame)
            report.updated_returns += _update_universe(settings, code, frame, returns, report)

    logger.info(
        f"[ETF 补数] 取到 {report.fetched}/{report.requested} 只，"
        f"写入日线 {report.written_bars} 行，更新收益 {report.updated_returns} 只"
    )
    if unlisted:
        # 把「源确认无行情」落库：全集闸门据此判定，而不是每次重新猜。
        try:
            from app.data.universe import mark_data_status

            mark_data_status(settings, unlisted)
            report.notes.append(f"{len(unlisted)} 只确认为未上市/无行情，已写入源侧状态")
        except Exception as exc:  # noqa: BLE001 - 状态写入失败不推翻补数结果
            logger.warning(f"[ETF 补数] 写入未上市状态失败：{type(exc).__name__}: {exc}")
    if report.skipped:
        report.notes.append(
            f"{len(report.skipped)} 只被跳过（未上市/无行情或代码段无法判定交易所，见 skipped 字段）"
        )
    if report.failed:
        report.notes.append(f"{len(report.failed)} 只取数失败（见 failed 字段）")
    if report.split_candidates:
        report.notes.append(
            f"{len(report.split_candidates)} 起疑似份额折算/异常跳变已记录，"
            "**未自动改数**——需按公告与净值复查后再决定（见 疑似折算）"
        )
    report.notes.append(
        "区间收益按**自然日**回看计算，与排行接口的交易日口径可能略有差异，"
        "这是已知差异，不假装两者一致"
    )
    # ETF 的区间收益写进了 universe，筛选结果因此变了，缓存要失效。
    if update_universe and report.updated_returns:
        from app.utils.cache import clear

        clear("ETF 收益已补数")
    return report


def _etf_name(settings: AppSettings, code: str) -> str:
    """取 ETF 名称（判定 10%/20% 涨跌幅品种要用，取不到返回空）。"""
    try:
        frame = read_df(
            text("SELECT name FROM universe WHERE code = :code AND asset_type = 'etf' LIMIT 1"),
            {"code": code},
            engine=get_engine(settings),
        )
        return "" if frame.empty else str(frame.iloc[0]["name"] or "")
    except Exception as exc:  # noqa: BLE001 - 名称不影响主流程
        logger.debug(f"[ETF 补数] 取 {code} 名称失败：{exc}")
        return ""


def _check_split_candidates(
    settings: AppSettings, code: str, frame: pd.DataFrame, report: EtfBackfillReport
) -> None:
    """补数收尾时扫一次超限跳变：只告警，**不自动改数**。

    雪球/东财的 qfq 都只处理分红，不处理份额折算；159381 就是因此把
    `ret_1y` 从 -4.9% 打成 -52%。折算必须有人复查（公告/净值依据）后再决定，
    这里只负责让它「浮出水面」。
    """
    from app.data.splits import detect_candidates

    try:
        hits = detect_candidates(frame, code, _etf_name(settings, code))
    except Exception as exc:  # noqa: BLE001 - 检测失败不推翻补数结果
        logger.warning(f"[ETF 补数] {code} 折算检测失败：{type(exc).__name__}: {exc}")
        return
    if not hits:
        return
    detail = "、".join(f"{hit.trade_date} {-hit.drop:.1%}" for hit in hits)
    report.split_candidates.extend(hit.to_dict() for hit in hits)
    logger.warning(
        f"[ETF 补数] {code} 疑似份额折算/异常跳变：{detail}"
        "（未自动改数，需按公告/净值复查）"
    )
    report.notes.append(f"{code} 疑似折算 {len(hits)} 起（{detail}），未自动改数，需人工复查")


def _register_etf(settings: AppSettings, code: str) -> int:
    """把 ETF 登记到 instruments（读路径据此解析资产类型与复权口径）。

    名称从 `universe` 取（ETF 快照抓过），取不到就留空——名称不影响读取。
    """
    name = ""
    try:
        frame = read_df(
            text(
                "SELECT name FROM universe WHERE code = :code AND asset_type = 'etf' LIMIT 1"
            ),
            {"code": code},
            engine=get_engine(settings),
        )
        if not frame.empty and frame.iloc[0]["name"]:
            name = str(frame.iloc[0]["name"])
    except Exception as exc:  # noqa: BLE001 - 名称拿不到不影响登记
        logger.debug(f"[ETF 补数] 取 {code} 名称失败：{exc}")

    row = {
        "code": code,
        "name": name,
        "asset_type": "etf",
        # 交易所前缀决定 market，判不出来就交给数据源自己试
        "market": (exchange_of(code) or "SH").upper(),
        "status": "active",
    }
    try:
        with transaction(get_engine(settings)) as conn:
            return upsert(
                instruments,
                [row],
                ["code", "asset_type"],
                ["name", "asset_type", "market"],
                conn=conn,
            )
    except Exception as exc:  # noqa: BLE001 - 登记失败不该中断补数
        logger.warning(f"[ETF 补数] 登记 {code} 到 instruments 失败：{exc}")
        return 0


def _save_bars(settings: AppSettings, code: str, frame: pd.DataFrame, *, adjust: str = "qfq") -> int:
    """把**归一化**的 ETF 日线写入 daily_bars（口径由调用方按实际取数结果传入，M-12）。

    `source` 写适配器名 `akshare`，与库内既有取值一致（baostock/akshare/efinance）；
    东财还是新浪由 `adjust`（qfq=东财复权 / none=新浪降级）与 report.notes 承载。
    早先这里按 `item.get("date")` 取值且不写 source：东财中文列名帧进来
    **一行都写不进**（实测 0/3517），新浪写进来的 33,862 行 source 全是 NULL。
    """
    rows: list[dict[str, Any]] = []
    for item in frame.to_dict("records"):
        day = item.get("trade_date")
        if day is None or pd.isna(day):
            continue
        rows.append(
            {
                "code": code,
                "trade_date": pd.Timestamp(day).date(),
                "open": _f(item.get("open")),
                "high": _f(item.get("high")),
                "low": _f(item.get("low")),
                "close": _f(item.get("close")),
                "volume": _f(item.get("volume")),
                "amount": _f(item.get("amount")),
                # M-12：ETF 有年度分红，默认 qfq；只有退新浪时才是不复权
                "adjust": adjust,
                # 写入路径必须显式给行情归属（034 起列无默认值）
                "asset_type": "etf",
                "source": str(item.get("source") or "akshare"),
            }
        )
    if not rows:
        return 0
    written = 0
    with transaction(get_engine(settings)) as conn:
        for chunk in _chunks(rows, 500):
            written += upsert(
                daily_bars,
                chunk,
                # 036 起的唯一键含 asset_type（同码股票/指数可以并存）；
                # 方案 A 后 qfq 行只作归档回退，正常增量由 sync 写 none。
                # 列从 models.CONFLICT_KEYS 取，避免改键时漏掉这条路径。
                CONFLICT_KEYS["daily_bars"],
                ["open", "high", "low", "close", "volume", "amount", "source"],
                conn=conn,
            )
    return written


def _update_universe(
    settings: AppSettings,
    code: str,
    frame: pd.DataFrame,
    returns: dict[str, float | None],
    report: EtfBackfillReport,
) -> int:
    """把算出的区间收益、nav 与口径日写回 universe（同样过数据质量闸门）。"""
    payload: dict[str, Any] = {"code": code, "asset_type": "etf"}
    for field_name, value in returns.items():
        clean, why = sanitize_return(field_name, value)
        if why:
            logger.debug(f"[ETF 补数] {code} {why}，已置空")
        payload[field_name] = clean

    # 用最后一天收盘价补 nav（没有净值时至少有个价格刻度）
    try:
        payload["nav"] = float(frame.sort_values("trade_date")["close"].iloc[-1])
    except Exception:  # noqa: BLE001
        pass

    # 收益与 nav 都出自这份帧，口径日必须跟着帧走。留着排行快照的旧日期
    # 会让新鲜度闸门把刚算出的收益误判成陈旧（与 save_universe 同一约定）。
    payload["returns_as_of"] = pd.Timestamp(frame["trade_date"].max()).date()

    engine = get_engine(settings)
    with transaction(engine) as conn:
        # 旧库 / SQLite 镜像可能没有 returns_as_of 列，缺列就剥掉该键
        try:
            columns = {c["name"] for c in inspect(conn).get_columns("universe")}
        except Exception:  # noqa: BLE001 - 探测不到按缺列兜底
            columns = set()
        if "returns_as_of" not in columns:
            payload.pop("returns_as_of", None)
        # 只更新已存在的 (code, 'etf') 行；不存在则不新建（避免造出孤立标的）
        result = conn.execute(
            universe.update()
            .where((universe.c.code == code) & (universe.c.asset_type == "etf"))
            .values(**payload)
        )
        return int(result.rowcount or 0)


def _chunks(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _f(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if pd.notna(result) else None


def etf_return_coverage(settings: AppSettings) -> dict[str, Any]:
    """ETF 收益数据覆盖情况（用于确认商品腿是否真的补上了）。"""
    frame = read_df(
        text(
            """
            SELECT category,
                   count(*) AS 总数,
                   count(ret_1y) AS 有近1年,
                   count(ret_6m) AS 有近6月
            FROM universe WHERE asset_type = 'etf'
            GROUP BY category ORDER BY 总数 DESC
            """
        ),
        engine=get_engine(settings),
    )
    if frame.empty:
        return {"总数": 0, "明细": []}
    return {
        "总数": int(frame["总数"].sum()),
        "有收益数据的": int(frame["有近1年"].sum()),
        "明细": frame.to_dict("records"),
    }


__all__ = [
    "DEFAULT_ETF_CODES",
    "EtfBackfillReport",
    "exchange_of",
    "fetch_etf_history",
    "compute_interval_returns",
    "drop_unconfirmed_bars",
    "backfill_etf_history",
    "backfill_etf_returns",
    "etf_return_coverage",
]
