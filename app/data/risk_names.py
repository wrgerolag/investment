"""ST（风险警示）与退市整理名单判定——全库唯一口径。

为什么需要独立模块
------------------
选股层的「非正常状态」兜底早先是 `str.contains("ST|退")`，这个正则有两个错：

1. **把名字里恰好有拉丁字母 st 的正常标的当成 ST**（BEST、EAST、STONE…）。
   同一个坑 `price_limit_pct` 的注释里已经记过一次（L-23），但选股层没跟上——
   于是会出现「ST 名单里混着正常股」的假剔除，且数量随新股上市缓慢增加。
2. **创业板/科创板的 ST 股涨跌幅仍是 ±20%**，主板 ST 才是 ±5%。
   只判"是不是 ST"不够，调用方还需要知道是哪种风险才能决定剔除还是只标记。

所以本模块只做两件事：
* 用**名称前缀**判 ST（`ST` / `*ST` / `SST` / `S*ST`），不用子串；
* 用**精确形态**判退市整理（`退市XX` 前缀，或 `XX退` 后缀）。

不做的事：不猜代码规则（`688`/`300` 的板块判定在
`app.analysis.indicators.price_limit_pct` 里），不访问数据库、不读行情。
纯函数，可以在任何进程里单测。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 只为类型注解；模块本身不依赖 pandas（撮合层会轻量导入它）
    import pandas as pd

#: ST / 风险警示的名称前缀（按长度降序，便于文档阅读；startswith 本身不依赖顺序）
ST_PREFIXES: tuple[str, ...] = ("*ST", "S*ST", "SST", "ST")

#: 退市整理期的名称前缀（`退市海润` 这类老式命名）
DELISTING_PREFIXES: tuple[str, ...] = ("退市",)

#: 退市整理期的名称后缀（`XX退` 这类现行命名）
DELISTING_SUFFIXES: tuple[str, ...] = ("退",)

#: 标签常量（对外可见文案，报告与剔除理由共用一份，避免各处自造同义词）
LABEL_ST = "风险警示(ST)"
LABEL_DELISTING = "退市整理"

#: 剔除理由（写进 screener.reject_notes / 报告原因列）
EXCLUDE_REASON_ST = "风险警示（ST/*ST）标的不纳入正式选股推荐"
EXCLUDE_REASON_DELISTING = "退市整理期标的不参与选股与交易"

#: 名称列缺失时的默认列名
NAME_COLUMN = "name"


def _clean(name: object) -> str:
    """名称归一：转字符串、去空白、拉丁字母转大写。

    只对**拉丁字母**转大写，中文不受影响；`*` 与空格保留原位，
    因为 `*ST` 与 `S*ST` 的判定依赖它们。
    """
    if name is None:
        return ""
    text = str(name).strip()
    if not text or text.lower() in {"nan", "none"}:
        return ""
    return text.upper()


def _st_match(text: str) -> bool:
    """文本是否形如 ST 风险警示：前缀命中，且余下部分不是**拉丁字母开头**。

    为什么还要看余下部分
    --------------------
    只做前缀匹配仍会误杀 `STONE` / `STAR` / `STELLA` 这类英文名——它们同样
    以 `ST` 开头。而 A 股真实的 ST 简称，`ST` 后面接的是中文（或数字），
    例如 `ST泰禾`、`*ST新纺`、`SST华新`。所以额外要求：去掉 ST 前缀后，
    首字符不能是 ASCII 字母。

    这条规则宁可"漏判一个极其罕见的 ST 英文名"，也不要"把正常英文名
    永久关进风险名单"——前者会被人一眼看出，后者只会悄悄少一批候选。
    """
    if not text:
        return False
    for prefix in ST_PREFIXES:
        if text.startswith(prefix):
            rest = text[len(prefix) :]
            if not rest:
                return False
            first = rest[0]
            if first.isascii() and first.isalpha():
                return False
            return True
    return False


def is_st_name(name: object) -> bool:
    """是否 ST / *ST / SST / S*ST（按名称前缀判定，不做子串匹配）。

    >>> is_st_name("ST泰禾"), is_st_name("*ST新纺"), is_st_name("上海机场")
    (True, True, False)
    >>> is_st_name("BEST"), is_st_name("STONE")   # 子串/纯前缀匹配会误杀，这里必须是 False
    (False, False)
    """
    return _st_match(_clean(name))


def _delisting_match(text: str) -> bool:
    """文本是否退市整理期形态（`退市XX` 前缀或 `XX退` 后缀）。"""
    if not text:
        return False
    return text.startswith(DELISTING_PREFIXES) or text.endswith(DELISTING_SUFFIXES)


def is_delisting_name(name: object) -> bool:
    """是否退市整理期（`退市XX` 前缀或 `XX退` 后缀）。

    退市整理期只有 15 个交易日、单日跌幅可达 -10% 以上，买入即出货窗口，
    任何策略都不该把它当普通标的处理。

    >>> is_delisting_name("退市海润"), is_delisting_name("海润退"), is_delisting_name("紫金矿业")
    (True, True, False)
    """
    return _delisting_match(_clean(name))


def risk_labels(name: object) -> tuple[str, ...]:
    """返回该名称命中的风险标签（可能同时命中 ST 与退市整理）。

    >>> risk_labels("*ST海润退")
    ('风险警示(ST)', '退市整理')
    """
    labels: list[str] = []
    if is_st_name(name):
        labels.append(LABEL_ST)
    if is_delisting_name(name):
        labels.append(LABEL_DELISTING)
    return tuple(labels)


def is_risk_name(name: object) -> bool:
    """是否是任一风险名单（选股层「直接剔除」用的总开关）。"""
    return bool(risk_labels(name))


def exclude_reason(labels: Iterable[str]) -> str:
    """把标签翻译成剔除理由文案（多条用「；」连接）。"""
    parts: list[str] = []
    for label in labels:
        if label == LABEL_ST:
            parts.append(EXCLUDE_REASON_ST)
        elif label == LABEL_DELISTING:
            parts.append(EXCLUDE_REASON_DELISTING)
    return "；".join(parts)


def risk_name_mask(
    names: pd.Series,
    *,
    drop_st: bool = True,
    drop_delisting: bool = True,
) -> pd.Series:
    """对名称列返回「应剔除」布尔掩码（与入参同索引）。

    Args:
        drop_st: 是否把 ST/*ST 计入剔除。
        drop_delisting: 是否把退市整理期计入剔除。

    ``drop_st=False, drop_delisting=True`` 是「只挡退市整理」的宽松口径，
    用于 ETF/指数标的池（它们不会带 ST 前缀，但挡一下退市整理没有副作用）。
    """
    import pandas as pd

    if names is None:
        return pd.Series(dtype=bool)
    cleaned = names.map(_clean)
    mask = pd.Series(False, index=cleaned.index, dtype=bool)
    if drop_st:
        mask = mask | cleaned.map(_st_match)
    if drop_delisting:
        mask = mask | cleaned.map(_delisting_match)
    return mask


def filter_risk_frame(
    frame: pd.DataFrame,
    *,
    column: str = NAME_COLUMN,
    drop_st: bool = True,
    drop_delisting: bool = True,
) -> pd.DataFrame:
    """按风险名单过滤 DataFrame；没有名称列时原样返回（不静默丢行）。"""
    if frame is None or frame.empty or column not in frame.columns:
        return frame
    mask = risk_name_mask(frame[column], drop_st=drop_st, drop_delisting=drop_delisting)
    if not mask.any():
        return frame
    return frame[~mask]


__all__ = [
    "ST_PREFIXES",
    "DELISTING_PREFIXES",
    "DELISTING_SUFFIXES",
    "LABEL_ST",
    "LABEL_DELISTING",
    "EXCLUDE_REASON_ST",
    "EXCLUDE_REASON_DELISTING",
    "is_st_name",
    "is_delisting_name",
    "risk_labels",
    "is_risk_name",
    "exclude_reason",
    "risk_name_mask",
    "filter_risk_frame",
]
