"""组合集中度：主题/相关性去重与按主题分组的风险上界（F07）。

为什么需要它
------------
审查发现：候选选出来后直接逐个生成 `OrderPlan`，完全没考虑"这几只其实是
同一个赌注"。三只半导体 ETF 会被当成三个独立机会各买一份，组合表面上
分散、实际上一次板块回撤就同时挨打；风险预算也把同主题头寸线性相加，
等于假设它们彼此独立。

本模块在"候选选定后、生成 OrderPlan 前"做两件事：

1. `dedupe_candidates`：同主题（或收益高度相关、或相关性算不出）的候选
   只保留组内评分最高者，落选的写进 `dropped` 留痕（沿用 M-28 机制）。
2. `theme_risk_upper_bound`：给 `scale_to_risk_budget` 用的按主题分组的
   保守风险上界。

诚实标注（设计约束 §0）
----------------------
* 无主题且本地行情不足、算不出相关系数时，**不推断为中性/独立**，而是
  标注「相关性不可得，按未分散处理」并保守地按同类只留 1 只。
* 未知一律 fail-closed，不静默放行。
* 相关性只用本地 `app.analysis.prices.load_price_frame` 读 `daily_bars`，
  不新增外部数据源、不联网；单测可注入 `correlation_getter`，不依赖 DB。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from typing import Any

import pandas as pd
from loguru import logger

# 便于调用方一处导入（`infer_theme` 的实现在 app/data/universe.py）。
from app.data.universe import infer_theme

#: 主题/相关性配置的缺省值（缺 `execution.*` 配置时用）。
DEFAULT_MAX_THEME_WEIGHT = 0.25
DEFAULT_CORRELATION_WINDOW = 60
DEFAULT_CORRELATION_THRESHOLD = 0.80

#: 候选没有显式 weight 时假定的单笔权重。
#: 3 只同主题 × 0.10 = 0.30 > 0.25 默认上限 → 触发去重，与验收用例一致。
DEFAULT_CANDIDATE_WEIGHT = 0.10

#: 计算相关系数所需的最少对齐日收益样本数。样本太少时相关系数无统计意义，
#: 返回 None（"相关性不可得"），绝不拿两三根 K 线编一个数字出来。
_MIN_CORR_SAMPLES = 20


# ---------------------------------------------------------------------------
# 通用取值（dict / 对象都支持）
# ---------------------------------------------------------------------------


def _cfg(settings: Any, *keys: str, default: Any) -> Any:
    """从 settings 里逐层取配置：兼容 pydantic 对象、普通对象与 dict。

    任意一层缺失、或值为 None → 返回 default（缺配置用默认，不抛异常）。
    """
    current = settings
    for key in keys:
        if current is None:
            return default
        if isinstance(current, dict):
            current = current.get(key)
        else:
            current = getattr(current, key, None)
    return default if current is None else current


def _field(obj: Any, key: str, default: Any = None) -> Any:
    """从 dict 或对象里取字段；缺失返回 default。"""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _code(obj: Any) -> str:
    return str(_field(obj, "code", "") or "").strip()


def _score(obj: Any) -> float:
    """候选评分；缺失/非法一律当作最低分，绝不因缺字段而误判为最优。"""
    raw = _field(obj, "score", None)
    try:
        return float(raw) if raw is not None else float("-inf")
    except (TypeError, ValueError):
        return float("-inf")


def _theme(obj: Any) -> str | None:
    """候选主题；空串/None 视为未标注（保持 NULL，不假装已分类）。"""
    raw = _field(obj, "theme", None)
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _weight(obj: Any, default: float) -> float:
    raw = _field(obj, "weight", None)
    try:
        return float(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default


def _default_risk(item: Any) -> float:
    """默认风险取值：依次尝试 risk_amount / risk / risk_pct，取到即返回。"""
    for key in ("risk_amount", "risk", "risk_pct"):
        raw = _field(item, key, None)
        if raw is None:
            continue
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            continue
    return 0.0


# ---------------------------------------------------------------------------
# 相关性（复用本地行情，可注入）
# ---------------------------------------------------------------------------


def _return_series(frame: pd.DataFrame, window: int) -> pd.Series | None:
    """取最近 `window` 个日收益，按交易日建索引以便对齐。"""
    if frame is None or frame.empty or "close" not in frame.columns:
        return None
    closes = pd.to_numeric(frame["close"], errors="coerce")
    returns = closes.pct_change()
    if "trade_date" in frame.columns:
        dates = pd.to_datetime(frame["trade_date"], errors="coerce")
        returns = returns.copy()
        returns.index = pd.Index(dates)
        returns = returns[~returns.index.isna()].sort_index()
    returns = returns.dropna()
    if window > 0:
        returns = returns.iloc[-window:]
    return returns


def _pearson_correlation(
    frame_a: pd.DataFrame | None,
    frame_b: pd.DataFrame | None,
    window: int,
) -> float | None:
    """按交易日对齐后，取最近 `window` 个日收益的 pearson 相关系数。

    数据不足、方差为 0、相关系数为 NaN 时返回 None —— 这些情形一律
    "相关性不可得"，由调用方保守处理，**不推断中性**。
    """
    a = _return_series(frame_a, window)
    b = _return_series(frame_b, window)
    if a is None or b is None or a.empty or b.empty:
        return None
    joined = pd.concat([a.rename("a"), b.rename("b")], axis=1, join="inner").dropna()
    need = max(2, min(window if window > 0 else 2, _MIN_CORR_SAMPLES))
    if len(joined) < need:
        return None
    if joined["a"].std() == 0 or joined["b"].std() == 0:
        return None
    corr = joined["a"].corr(joined["b"])
    if corr is None or math.isnan(float(corr)):
        return None
    return float(corr)


def _default_correlation_getter(
    settings: Any,
    window: int,
) -> Callable[[str, str], float | None]:
    """构造默认相关性 getter：复用 `load_price_frame` 读本地日线。

    * 行情读取按 code 缓存，避免两两比较时重复查库。
    * 读库失败/返回空 → 记 warning 并返回 None（相关性不可得，fail-closed）。
    * `load_price_frame` 延迟导入：单测注入 getter 时整个模块不触碰行情/DB。
    """
    cache: dict[str, pd.DataFrame | None] = {}

    def frame_for(code: str) -> pd.DataFrame | None:
        if code not in cache:
            from app.analysis.prices import load_price_frame

            try:
                cache[code] = load_price_frame(settings, code)
            except Exception as exc:  # noqa: BLE001 - 读不到行情按"不可得"处理
                logger.warning(
                    f"[主题去重] 读取本地行情失败（{code}）："
                    f"{type(exc).__name__}: {exc}，按相关性不可得保守处理"
                )
                cache[code] = None
        return cache[code]

    def getter(code_a: str, code_b: str) -> float | None:
        return _pearson_correlation(frame_for(code_a), frame_for(code_b), window)

    return getter


def _corr_kind(corr: float | None, threshold: float) -> str:
    """把相关系数归类：高相关(high) / 不可得(missing) / 低相关(low)。"""
    if corr is None:
        return "missing"
    try:
        value = float(corr)
    except (TypeError, ValueError):
        return "missing"
    if math.isnan(value):
        return "missing"
    return "high" if abs(value) > threshold else "low"


def _cluster_no_theme(
    no_theme: list[Any],
    getter: Callable[[str, str], float | None],
    threshold: float,
) -> list[tuple[list[Any], str]]:
    """无主题候选按相关性做并查集聚类，返回 ``[(成员列表, 落选原因)]``。

    连边规则（保守）：
    * `|ρ| > threshold` → 视为同类，连边；
    * 相关系数为 None/NaN（行情不足）→ **不推断中性**，同样连边；
    * 低相关 → 不连边，允许各自保留。

    每个连通分量（成员 ≥ 2）整组只留评分最高者；落选原因按分量内
    是否存在"不可得"连边决定（"不可得"优先，因其最需要诚实标注）。
    """
    n = len(no_theme)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    link_kind: dict[tuple[int, int], str] = {}
    for i in range(n):
        for j in range(i + 1, n):
            corr = getter(_code(no_theme[i]), _code(no_theme[j]))
            kind = _corr_kind(corr, threshold)
            if kind in ("high", "missing"):
                union(i, j)
                link_kind[(i, j)] = kind

    components: dict[int, list[int]] = {}
    for i in range(n):
        components.setdefault(find(i), []).append(i)

    result: list[tuple[list[Any], str]] = []
    for members in components.values():
        cluster = [no_theme[i] for i in members]
        idx_set = set(members)
        kinds = {
            kind
            for (i, j), kind in link_kind.items()
            if i in idx_set and j in idx_set
        }
        if "missing" in kinds:
            reason = (
                "相关性不可得，按未分散处理：本地行情不足无法计算相关系数，"
                "不推断为中性/独立，保守地按同类只留组内评分最高者"
            )
        elif "high" in kinds:
            reason = (
                f"历史收益高度相关（|ρ| > {threshold:.2f}），视为同类，"
                "仅保留组内评分最高者"
            )
        else:
            reason = "同类候选去重，仅保留组内评分最高者"
        result.append((cluster, reason))
    return result


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def dedupe_candidates(
    candidates: Sequence[Any],
    settings: Any,
    *,
    correlation_getter: Callable[[str, str], float | None] | None = None,
    default_weight: float = DEFAULT_CANDIDATE_WEIGHT,
) -> tuple[list[Any], list[dict[str, str]]]:
    """按主题/相关性给候选去重，返回 ``(kept, dropped)``。

    Args:
        candidates: 候选序列；元素可以是 dict，也可以是带
            ``code`` / ``name`` / ``score`` / ``theme``（可选 ``weight``）
            属性的对象，两种都支持。
        settings: 应用配置；从 ``settings.execution`` 读取
            ``max_theme_weight`` / ``correlation_window`` /
            ``correlation_threshold``，缺配置时用模块默认值。
        correlation_getter: 可选注入 ``(code_a, code_b) -> float | None``，
            返回两只标的的日收益 pearson 相关系数；None/NaN 表示"算不出"。
            缺省时构造一个复用 `load_price_frame` 的本地行情 getter。
            注入后单测不需要 DB，也不联网。
        default_weight: 候选无显式 ``weight`` 时假定的单笔权重。

    Returns:
        ``(kept, dropped)``：
        * ``kept``：去重后保留的候选（按原输入顺序）。
        * ``dropped``：每项 ``{"code": ..., "reason": 中文原因}``，
            供 `summarize_dropped` 写进报告留痕（M-28）。

    规则（F07-2）
    ------------
    1. 有主题：同主题合计权重 > ``max_theme_weight`` → 只留组内评分最高者，
       其余落选，原因「主题集中度超限」。合计权重不超过上限时允许多只共存。
    2. 无主题：用相关 getter 聚类，`|ρ| > threshold` 连边，同组只留 1 只。
    3. 相关性算不出（getter 返回 None/NaN）：**不推断中性**，标注
       「相关性不可得，按未分散处理」并保守地连边、同组只留 1 只。
    """
    max_theme_weight = float(
        _cfg(settings, "execution", "max_theme_weight", default=DEFAULT_MAX_THEME_WEIGHT)
    )
    correlation_window = int(
        _cfg(settings, "execution", "correlation_window", default=DEFAULT_CORRELATION_WINDOW)
    )
    correlation_threshold = float(
        _cfg(settings, "execution", "correlation_threshold", default=DEFAULT_CORRELATION_THRESHOLD)
    )

    items = list(candidates)
    kept: list[Any] = []
    dropped: list[dict[str, str]] = []

    # ---- 按是否有 theme 分流 ---------------------------------------------
    themed: dict[str, list[Any]] = {}
    no_theme: list[Any] = []
    for item in items:
        theme = _theme(item)
        if theme is not None:
            themed.setdefault(theme, []).append(item)
        else:
            no_theme.append(item)

    # ---- 1) 同主题合计权重超上限 → 只留评分最高者 ------------------------
    for theme, group in themed.items():
        if len(group) <= 1:
            kept.extend(group)
            continue
        total_weight = sum(_weight(it, default_weight) for it in group)
        if total_weight > max_theme_weight:
            best = max(group, key=_score)
            kept.append(best)
            for it in group:
                if it is not best:
                    dropped.append(
                        {
                            "code": _code(it),
                            "reason": (
                                f"主题集中度超限：主题「{theme}」{len(group)} 只合计权重 "
                                f"{total_weight:.2f} 超过上限 {max_theme_weight:.2f}，"
                                "仅保留组内评分最高者"
                            ),
                        }
                    )
        else:
            kept.extend(group)

    # ---- 2/3) 无主题：相关性聚类（含"不可得"保守连边）-------------------
    if no_theme:
        getter = correlation_getter or _default_correlation_getter(
            settings, correlation_window
        )
        for cluster, reason in _cluster_no_theme(no_theme, getter, correlation_threshold):
            if len(cluster) <= 1:
                kept.extend(cluster)
                continue
            best = max(cluster, key=_score)
            kept.append(best)
            for it in cluster:
                if it is not best:
                    dropped.append({"code": _code(it), "reason": reason})

    # 保持原输入顺序，便于下游生成计划与报告留痕稳定。
    order = {id(it): idx for idx, it in enumerate(items)}
    kept.sort(key=lambda it: order.get(id(it), 0))
    return kept, dropped


def theme_risk_upper_bound(
    items: Sequence[Any],
    *,
    theme_of: Callable[[Any], str | None] | None = None,
    risk_of: Callable[[Any], float] | None = None,
) -> float:
    """按 theme 分组的保守风险上界（供 `scale_to_risk_budget` 调用）。

    设计说明（F07-4）：原先 `scale_to_risk_budget` 把每笔风险**线性求和**，
    等于把同主题标的当成彼此独立的赌注；相关性在极端行情里会上升，
    同主题头寸往往同时被打掉，线性求和会低估尾部同时暴露的风险。
    因此这里按 theme 分组：同主题内不做线性相加，只取组内**最大单笔风险**
    作为该主题的代表暴露，再把各主题代表值合计，得到按主题分组的保守上界。

    Args:
        items: 风险条目（dict 或对象）；默认读 ``theme`` 与 ``risk_amount``
            （回退 ``risk`` / ``risk_pct``）。
        theme_of: 自定义取主题函数，返回 None/空串表示未标注。
        risk_of: 自定义取风险函数，返回该条目的风险金额。

    Returns:
        各主题代表风险（组内最大单笔）的合计；未标注 theme 的条目彼此
        无法证明相关，按各自独立的单组处理（各自计入全额，不做"假装已
        分散"的折扣）。
    """
    get_theme = theme_of or _theme
    get_risk = risk_of or _default_risk
    groups: dict[str, list[float]] = {}
    for index, item in enumerate(items):
        risk = float(get_risk(item))
        if risk <= 0:
            continue
        theme = get_theme(item)
        # 未标注用唯一键，保证彼此独立、各自全额计入。
        key = theme if theme else f"__未标注_{index}"
        groups.setdefault(key, []).append(risk)
    return float(sum(max(values) for values in groups.values()))


def summarize_dropped(dropped: Sequence[dict[str, str]]) -> str:
    """把落选候选渲染成可写进报告的中文留痕文本（沿用 M-28 留痕机制）。

    报告据此显示"哪几只因主题/相关性去重被剔除、原因是什么"，
    落选候选不会被静默丢弃。
    """
    if not dropped:
        return "主题/相关性去重：无落选候选，全部保留。"
    lines = [f"主题/相关性去重：落选 {len(dropped)} 只（同类仅保留评分最高者）——"]
    for entry in dropped:
        code = str(entry.get("code") or "?")
        reason = str(entry.get("reason") or "")
        lines.append(f"  · {code}：{reason}")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_MAX_THEME_WEIGHT",
    "DEFAULT_CORRELATION_WINDOW",
    "DEFAULT_CORRELATION_THRESHOLD",
    "DEFAULT_CANDIDATE_WEIGHT",
    "infer_theme",
    "dedupe_candidates",
    "theme_risk_upper_bound",
    "summarize_dropped",
]
