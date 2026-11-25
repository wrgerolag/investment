"""A 股制度规则：涨跌停、印花税、滑点分档（回测用，纯函数）。

为什么放在代码里而不是数据库表
----------------------------
设计稿 §4 原本提出建 price_limit_rules 表，落地时改成**代码常量表**：

* 规则是**制度事实**（主板 10% 自 1996-12-16、创业板 20% 自 2020-08-24 …），
  不会每天变化，放进代码可以随 code_version 一起钉住；
* 建表就要迁移 + 种子 + 读取三层，收益只是"可改"，而回测最怕的恰恰是
  事后改规则。

所有函数都是纯函数，不读配置、不查库，便于单测与复现。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

#: 印花税下调日（2023-08-28 起由 0.1% 减半为 0.05%）
STAMP_TAX_CUT_DATE = date(2023, 8, 28)
STAMP_TAX_BEFORE = 0.001
STAMP_TAX_AFTER = 0.0005

#: 主板涨跌停起点（1996-12-16 起实施 10%）
MAIN_LIMIT_START = date(1996, 12, 16)
#: 创业板开板日与 20% 改革日（改革前 10%）
CHINEXT_START = date(2009, 10, 30)
CHINEXT_20_DATE = date(2020, 8, 24)
#: 科创板开板日（自始 20%）
STAR_START = date(2019, 7, 22)
#: 北交所（自始 30%）
BSE_START = date(2021, 11, 15)


@dataclass(frozen=True)
class LimitRule:
    """一条涨跌停规则：某板块在某区间内的涨跌幅限制。"""

    board: str
    start: date
    end: date | None
    pct: float
    note: str = ""


#: 制度规则表（区间左闭右开；end=None 表示至今）
PRICE_LIMIT_RULES: tuple[LimitRule, ...] = (
    LimitRule("main", MAIN_LIMIT_START, None, 0.10, "主板 10%"),
    LimitRule("chinext", CHINEXT_START, CHINEXT_20_DATE, 0.10, "创业板改革前 10%"),
    LimitRule("chinext", CHINEXT_20_DATE, None, 0.20, "创业板注册制 20%"),
    LimitRule("star", STAR_START, None, 0.20, "科创板 20%"),
    LimitRule("bse", BSE_START, None, 0.30, "北交所 30%"),
    LimitRule("etf", date(1998, 1, 1), None, 0.10, "ETF 10%"),
)

#: 无涨跌停阶段（1996-12-16 之前主板）按 100% 处理，等价于"不拦"
NO_LIMIT_PCT = 1.0


def board_of(code: str, asset_type: str) -> str:
    """判定板块：main / chinext / star / bse / non_stock。"""
    if asset_type == "etf":
        return "etf"
    if asset_type == "index":
        return "index"
    code = str(code)
    if code.startswith(("300", "301")):
        return "chinext"
    if code.startswith(("688", "689")):
        return "star"
    if code.startswith(("4", "8")) or code.startswith("92"):
        return "bse"
    return "main"


def limit_pct(code: str, asset_type: str, day: date, *, is_st: bool = False) -> float:
    """某标的某日的涨跌幅限制（小数）。

    * ST 股按 5%（沪深主板口径；创业板/科创板 ST 为 20%，这里保守取 5%，
      因为回测里 ST 只有"当前名字"这一近似，不宜再精细化）；
    * 1996-12-16 之前的主板按无限制处理（返回 1.0，等价于不拦）；
    * 指数不设涨跌停。
    """
    board = board_of(code, asset_type)
    if board == "index":
        return NO_LIMIT_PCT
    if is_st and board == "main":
        return 0.05
    for rule in PRICE_LIMIT_RULES:
        if rule.board != board:
            continue
        if day < rule.start:
            continue
        if rule.end is not None and day >= rule.end:
            continue
        return rule.pct
    # 板块尚未开板或规则缺失：主板早期返回无限制，其余按 10% 兜底
    return NO_LIMIT_PCT if board == "main" and day < MAIN_LIMIT_START else 0.10


def limit_prices(
    prev_close: float, code: str, asset_type: str, day: date, *, is_st: bool = False
) -> tuple[float, float]:
    """返回 (涨停价, 跌停价)，按 0.01 元最小变动单位四舍五入。"""
    pct = limit_pct(code, asset_type, day, is_st=is_st)
    if pct >= NO_LIMIT_PCT - 1e-12:
        return float("inf"), 0.0
    up = round(prev_close * (1.0 + pct), 2)
    down = round(max(prev_close * (1.0 - pct), 0.0), 2)
    return up, down


def stamp_tax_rate(day: date) -> float:
    """卖出印花税：2023-08-28 前 0.1%，之后 0.05%。"""
    return STAMP_TAX_BEFORE if day < STAMP_TAX_CUT_DATE else STAMP_TAX_AFTER


def slippage_bps(adv20_amount: float | None) -> float:
    """按 20 日成交额中位数分档滑点（基点）：>=5 亿 5bps，>=1 亿 10bps，否则 20bps。

    依据：成交额越大冲击越小；小票给 20bps 是对"容量"的保守补偿。
    成交额缺失时按最保守的 20bps。
    """
    if adv20_amount is None or adv20_amount <= 0:
        return 20.0
    if adv20_amount >= 5e8:
        return 5.0
    if adv20_amount >= 1e8:
        return 10.0
    return 20.0


__all__ = [
    "STAMP_TAX_CUT_DATE",
    "STAMP_TAX_BEFORE",
    "STAMP_TAX_AFTER",
    "MAIN_LIMIT_START",
    "CHINEXT_20_DATE",
    "PRICE_LIMIT_RULES",
    "NO_LIMIT_PCT",
    "LimitRule",
    "board_of",
    "limit_pct",
    "limit_prices",
    "stamp_tax_rate",
    "slippage_bps",
]
