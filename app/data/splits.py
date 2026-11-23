"""份额折算 / 拆分：只识别候选，复查后才允许还原（三档流程）。

为什么需要它
------------
ETF 做**份额折算**（把净值折回 1 元附近）或**份额拆分**时，价格会在一天内
跳掉一大截（实测 159381 于 2026-06-03 从 2.625 跌到 1.406，-46.4%）。
雪球与东财的 qfq 都**只处理分红，不处理折算**，于是这条断崖留在序列里：
近 1 年收益从 +17% 变成 -52%，排序被彻底带偏。

三档处理（本模块的硬约束）
--------------------------
1. **候选**：`detect_candidates()` 只把「单日跌幅超过该品种涨跌幅上限」的
   跳变列出来，**不改任何数据**。
2. **复查**：`review_split()` 用可核对的外部依据（基金公告里的分拆/折算比例、
   单位净值与累计净值是否背离）判断。证据齐全 → `confirmed`，给出还原因子。
   证据显示是真实行情 → `real_move`；价格断崖与净值对不上 → `data_suspect`；
   没有依据 → `insufficient`。后三者统称「未确认」，**一律不改数**，
   留清单交人工判断。
3. **还原**：只有调用方拿到 `confirmed` 才调用 `apply_split()`。

品种判定（宁可漏判，不可误判）
------------------------------
* 主板 / 债券 / 黄金 ETF：10%
* 创业板 / 科创板 / 双创 / 创科技等 20% 品种：20%
  （名称关键词必须覆盖「创科技」，否则 159777 这种 -19.54% 的真实跌停
   会被当成超过 10% 的折算——这是已经踩过的坑）
* 跨境 QDII、商品：不套用固定阈值，改用「孤立断崖」规则
  （跌幅 ≥30%，且前一日、后一日涨跌幅都不超过 10%）
* 数据保护：价格 < 0.05 元、因子 > 5、两个相邻 bar 间隔 > 10 个自然日
  （数据断档）都不进入候选。

还原方向
--------
qfq 是「锚定最新价」的序列，所以把**断崖之前**的价格除以因子
`factor = 断崖前收 / 断崖当收`，成交量乘同一因子（份额变多），成交额不变。
因子优先用公告给出的分拆/折算比例（份额比例才是真因子）；价格比值会把
当天的真实涨跌一并吞掉，只作兜底。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import pandas as pd

#: 有涨跌幅限制的品种：跌幅超过「上限 + 缓冲」才进入候选
_LIMIT_BUFFER = 0.01
#: 无涨跌幅限制品种（跨境/商品）的断崖门槛
_NO_LIMIT_DROP = 0.30
#: 无涨跌幅限制品种的「孤立」判定：前后一日涨跌幅不得超过它
_NO_LIMIT_NEIGHBOUR = 0.10
#: 至少这么多根日线才做判定
_MIN_BARS = 30
#: 低于此价格视为脏数据，不做折算判定
_MIN_PRICE = 0.05
#: 合理因子区间（跌幅 16.7% ~ 80%）
_MIN_FACTOR = 1.2
_MAX_FACTOR = 5.0
#: 相邻两根 bar 间隔超过这么多自然日，视为数据断档，不当作单日跳变
_MAX_GAP_DAYS = 10

#: 20% 涨跌幅的品种特征（创业板系 / 科创板 / 双创）
_LIMIT_20_KEYWORDS = (
    "创业板", "创业大盘", "创业综", "创业成长", "创业蓝筹",
    "科创", "双创", "注册制",
    "创科技", "创成长", "创蓝筹", "创50", "创100", "创中盘",
    "创业板50", "创业50",
)
#: 无涨跌幅限制的跨境品种特征
_CROSS_BORDER_KEYWORDS = (
    "纳斯达克", "纳指", "标普", "道琼斯", "道指", "恒生", "港股", "恒指",
    "香港", "美国", "美股", "日本", "日经", "东证", "德国", "法国", "英国",
    "欧洲", "东南亚", "越南", "沙特", "印度", "中概", "海外", "全球", "亚太",
    "QDII", "国际", "H股",
)
#: 无涨跌幅限制的商品品种特征
_COMMODITY_KEYWORDS = (
    "黄金", "白银", "原油", "豆粕", "商品", "能源化工", "有色金属期货", "沪金", "沪银",
)
#: 公告里的分拆/折算比例，例如「每份基金份额分拆2.0份」
_NOTICE_SPLIT = re.compile(r"(?:分拆|拆分|折算)\s*([0-9]+(?:\.[0-9]+)?)\s*份")


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except ValueError:
        return None


@dataclass
class SplitCandidate:
    """一次「超过涨跌幅上限」的跳变，只是候选，不是结论。"""

    code: str
    name: str
    trade_date: str  # 断崖当日（折算后第一根）
    prev_date: str
    prev_close: float
    close: float
    price_factor: float  # 前收 / 当收
    limit: float | None
    prev_ret: float
    next_ret: float
    basis: str
    #: OHLC 全等且成交量为 0，随后一日回补 —— 数据源占位行，不是真实成交
    placeholder: bool = False

    @property
    def drop(self) -> float:
        return 1 - self.close / self.prev_close

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "trade_date": self.trade_date,
            "prev_date": self.prev_date,
            "prev_close": round(self.prev_close, 6),
            "close": round(self.close, 6),
            "drop": round(self.drop, 6),
            "price_factor": round(self.price_factor, 6),
            "limit": self.limit,
            "prev_ret": round(self.prev_ret, 6),
            "next_ret": round(self.next_ret, 6),
            "basis": self.basis,
            "placeholder": self.placeholder,
        }


@dataclass
class SplitReview:
    """复查结论。status 只有 confirmed 才允许改数。"""

    candidate: SplitCandidate
    status: str  # confirmed / real_move / data_suspect / insufficient
    factor: float | None
    evidence: list[str]

    @property
    def confirmed(self) -> bool:
        return self.status == "confirmed"

    def to_dict(self) -> dict[str, Any]:
        payload = self.candidate.to_dict()
        payload.update(
            {
                "status": self.status,
                "factor": None if self.factor is None else round(self.factor, 6),
                "evidence": list(self.evidence),
            }
        )
        return payload


def price_limit(code: str, name: str = "") -> float | None:
    """按品种判定单日涨跌幅上限；无固定限制返回 None。

    跨境与商品 ETF 的溢价/折价与结算日错位会让单日波动失真，不套用 10%
    阈值，改用「孤立断崖」规则；这一步只决定**怎么判候选**，是否折算仍由
    复查结论决定。
    """
    text = f"{name} {code}"
    if any(k in text for k in _CROSS_BORDER_KEYWORDS):
        return None
    if any(k in text for k in _COMMODITY_KEYWORDS):
        return None
    # 债券 ETF（含「科创债」）按 10%：名称里的「科创」说的是标的指数，不是股票涨跌幅
    if "债" in name:
        return 0.10
    if any(k in text for k in _LIMIT_20_KEYWORDS):
        return 0.20
    # 588/589 是科创板 ETF 段位（名称缺失时的兜底）
    if str(code).startswith(("588", "589")):
        return 0.20
    return 0.10


def detect_candidates(
    frame: pd.DataFrame, code: str, name: str = ""
) -> list[SplitCandidate]:
    """从一条日线序列里找出超过涨跌幅上限的跳变（候选，不判定折算）。

    Args:
        frame: 归一化帧，需含 `trade_date` / `close`，按日期升序。
    """
    if frame is None or len(frame) < _MIN_BARS:
        return []
    wanted = ["trade_date", "close"] + [
        c for c in ("open", "high", "low", "volume") if c in frame.columns
    ]
    data = frame[wanted].copy()
    data["close"] = pd.to_numeric(data["close"], errors="coerce")
    data = data.dropna(subset=["close"]).reset_index(drop=True)
    if len(data) < _MIN_BARS:
        return []

    numeric = {
        column: pd.to_numeric(data[column], errors="coerce").tolist()
        for column in ("open", "high", "low", "volume")
        if column in data.columns
    }

    limit = price_limit(code, name)
    closes = data["close"].astype(float).tolist()
    days = [str(d)[:10] for d in data["trade_date"]]
    stamps = [_as_date(d) for d in days]
    out: list[SplitCandidate] = []
    last_event_index = -10

    for i in range(2, len(closes)):
        prev_close, close = closes[i - 1], closes[i]
        if prev_close <= 0 or close <= 0:
            continue
        if min(prev_close, close) < _MIN_PRICE:
            continue  # 脏数据不参与判定
        if stamps[i] and stamps[i - 1] and (stamps[i] - stamps[i - 1]).days > _MAX_GAP_DAYS:
            continue  # 数据断档，不是单日跳变
        ret = close / prev_close - 1.0
        if ret >= 0:
            continue
        drop = -ret
        prev_ret = closes[i - 1] / closes[i - 2] - 1.0
        next_ret = (closes[i + 1] / close - 1.0) if i + 1 < len(closes) else 0.0

        if limit is not None:
            if drop <= limit + _LIMIT_BUFFER:
                continue
            basis = f"跌幅 {drop:.2%} 超过 {limit:.0%} 涨跌幅上限"
        else:
            if drop < _NO_LIMIT_DROP:
                continue
            if abs(prev_ret) > _NO_LIMIT_NEIGHBOUR or abs(next_ret) > _NO_LIMIT_NEIGHBOUR:
                continue
            basis = (
                f"无涨跌幅限制品种，孤立断崖 {drop:.2%}"
                f"（前一日 {prev_ret:+.2%}、后一日 {next_ret:+.2%} 均未超 10%）"
            )
        factor = prev_close / close
        if not (_MIN_FACTOR <= factor <= _MAX_FACTOR):
            continue
        if i - last_event_index <= 2:
            continue  # 同一次折算的相邻断崖不重复计数
        placeholder = False
        if {"open", "high", "low", "volume"} <= numeric.keys():
            same = all(
                numeric[column][i] == close for column in ("open", "high", "low")
            )
            placeholder = bool(same and numeric["volume"][i] == 0)
        out.append(
            SplitCandidate(
                code=str(code),
                name=name or "",
                trade_date=days[i],
                prev_date=days[i - 1],
                prev_close=prev_close,
                close=close,
                price_factor=factor,
                limit=limit,
                prev_ret=prev_ret,
                next_ret=next_ret,
                basis=basis,
                placeholder=placeholder,
            )
        )
        last_event_index = i
    return out


def _near_rows(nav_rows: Iterable[dict[str, Any]], day: date) -> list[dict[str, Any]]:
    """取事件日前后 7 个自然日内的净值行（价格除权日常比净值折算日晚一天）。"""
    out = []
    for row in nav_rows or []:
        nav_day = _as_date(row.get("date"))
        if nav_day is None or not row.get("unit"):
            continue
        if abs((nav_day - day).days) <= 7:
            out.append(row)
    return sorted(out, key=lambda r: str(r["date"]))


def _largest_drop_pair(rows: list[dict[str, Any]]) -> tuple[dict, dict, float] | None:
    """相邻净值行里单位净值跌幅最大的一对。"""
    best: tuple[dict, dict, float] | None = None
    for prev, cur in zip(rows, rows[1:], strict=False):
        try:
            ret = float(cur["unit"]) / float(prev["unit"]) - 1.0
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        if best is None or ret < best[2]:
            best = (prev, cur, ret)
    return best


def review_split(
    candidate: SplitCandidate, nav_rows: Iterable[dict[str, Any]] | None = None
) -> SplitReview:
    """用净值/公告复查一起候选，给出三档结论之一。

    Args:
        nav_rows: 天天基金历史净值行，字段 `date` / `unit` / `acc` / `notice`。
            取不到就传空，结论会是 `insufficient`（不改数）。
    """
    day = _as_date(candidate.trade_date)
    rows = _near_rows(nav_rows or [], day) if day else []

    if candidate.placeholder:
        return SplitReview(
            candidate,
            "data_suspect",
            None,
            [
                "当日 OHLC 全等且成交量为 0，次一交易日价格又跳回断崖前水平",
                "属数据源占位行（多为折算基准日停牌时用净值填充），不是真实成交",
                "不改数；建议人工确认后在数据层删除该行或回补真实成交",
            ],
        )

    # ① 公告明确写了分拆/折算比例 —— 最硬的依据
    for row in rows:
        notice = str(row.get("notice") or "")
        match = _NOTICE_SPLIT.search(notice)
        if not match:
            continue
        ratio = float(match.group(1))
        if _MIN_FACTOR <= ratio <= _MAX_FACTOR:
            return SplitReview(
                candidate,
                "confirmed",
                ratio,
                [
                    f"天天基金 {row['date']} 公告「{notice}」",
                    f"份额比例 {ratio:g}，价格跳变 {candidate.drop:.2%}"
                    f"（价格因子 {candidate.price_factor:.4f}，差异来自当日真实涨跌）",
                ],
            )

    # ② 单位净值跳变、累计净值连续 —— 折算会重置单位净值但累计收益连续
    pair = _largest_drop_pair(rows)
    if pair is not None:
        prev, cur, unit_ret = pair
        unit_prev, unit_cur = float(prev["unit"]), float(cur["unit"])
        acc_ret = None
        try:
            acc_ret = float(cur["acc"]) / float(prev["acc"]) - 1.0
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            acc_ret = None
        if unit_ret <= -0.15 and acc_ret is not None and abs(acc_ret) <= 0.05:
            factor = unit_prev / unit_cur
            return SplitReview(
                candidate,
                "confirmed",
                factor if _MIN_FACTOR <= factor <= _MAX_FACTOR else candidate.price_factor,
                [
                    f"单位净值 {prev['date']} {unit_prev:.4f} → {cur['date']} {unit_cur:.4f}"
                    f"（{unit_ret:+.2%}）",
                    f"累计净值同步区间 {acc_ret:+.2%}，基本连续 → 份额重置而非亏损",
                    f"还原比例 {factor:.4f}（价格因子 {candidate.price_factor:.4f}）",
                ],
            )
        if unit_ret <= -0.15:
            return SplitReview(
                candidate,
                "real_move",
                None,
                [
                    f"单位净值 {prev['date']} {unit_prev:.4f} → {cur['date']} {unit_cur:.4f}"
                    f"（{unit_ret:+.2%}）",
                    f"累计净值同向变动 {0 if acc_ret is None else acc_ret:+.2%}，属真实亏损，不是折算",
                ],
            )
        # 净值没有出现与之匹配的断崖
        if abs(unit_ret) <= 0.10:
            return SplitReview(
                candidate,
                "data_suspect",
                None,
                [
                    f"价格断崖 {candidate.drop:.2%}，但同期单位净值仅 {unit_ret:+.2%}",
                    "两者不匹配，可能是价格数据错误（如未复权/串号/单位错误），不改数",
                ],
            )
        cap = f"，涨跌幅上限 {candidate.limit:.0%}" if candidate.limit else ""
        return SplitReview(
            candidate,
            "real_move",
            None,
            [
                f"同期单位净值 {unit_ret:+.2%}，未出现折算级跳变{cap}",
                "判定为真实行情（价格跌幅大于净值跌幅来自溢价收敛）",
            ],
        )

    return SplitReview(
        candidate,
        "insufficient",
        None,
        ["取不到事件前后的基金净值/公告，无法确认是否为份额折算，不改数"],
    )


def review_splits(
    candidates: Iterable[SplitCandidate],
    nav_by_code: dict[str, list[dict[str, Any]]] | None = None,
) -> list[SplitReview]:
    """批量复查；同一标的多次跳变各自独立判定。"""
    nav_by_code = nav_by_code or {}
    return [
        review_split(candidate, nav_by_code.get(candidate.code, []))
        for candidate in candidates
    ]


def apply_split(frame: pd.DataFrame, trade_date: str, factor: float) -> pd.DataFrame:
    """把断崖之前的价格除以因子、成交量乘因子，返回新帧（不改原帧）。"""
    data = frame.copy()
    data["trade_date"] = pd.to_datetime(data["trade_date"])
    mask = data["trade_date"] < pd.Timestamp(trade_date)
    for column in ("open", "high", "low", "close"):
        if column in data.columns:
            data.loc[mask, column] = pd.to_numeric(
                data.loc[mask, column], errors="coerce"
            ) / factor
    if "volume" in data.columns:
        data.loc[mask, "volume"] = pd.to_numeric(
            data.loc[mask, "volume"], errors="coerce"
        ) * factor
    return data


def apply_splits(frame: pd.DataFrame, plan: Iterable[tuple[str, float]]) -> pd.DataFrame:
    """按 (日期, 因子) 列表依次还原；多个事件互不重叠，顺序无关。"""
    data = frame
    for trade_date, factor in plan:
        data = apply_split(data, trade_date, factor)
    return data
