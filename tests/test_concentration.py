"""F07 组合集中度：主题/相关性去重、主题推断与分组风险上界的离线单测。

约束：不连真实 DB、不联网。相关性一律通过注入的 `correlation_getter`
提供假行情；配置用 SimpleNamespace 构造。
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from app.analysis.concentration import (
    dedupe_candidates,
    summarize_dropped,
    theme_risk_upper_bound,
)
from app.data.universe import infer_theme


@dataclass
class _Cand:
    """候选（对象形态）；字段与 dedupe_candidates 约定一致。"""

    code: str
    name: str = ""
    score: float = 0.0
    theme: str | None = None
    weight: float | None = None


@dataclass
class _RiskItem:
    """风险条目（对象形态），用于验证自定义 theme_of / risk_of。"""

    tag: str | None
    amount: float


def _settings(**overrides: float) -> SimpleNamespace:
    """构造带 `execution.*` 的假 settings；缺字段时用设计默认值。"""
    execution = SimpleNamespace(
        max_theme_weight=overrides.get("max_theme_weight", 0.25),
        correlation_window=overrides.get("correlation_window", 60),
        correlation_threshold=overrides.get("correlation_threshold", 0.80),
    )
    return SimpleNamespace(execution=execution)


# ---------------------------------------------------------------------------
# dedupe_candidates · 主题分组
# ---------------------------------------------------------------------------


def test_three_same_theme_keep_only_best_with_trace() -> None:
    """3 只同主题候选只留评分最高者，其余落选并写进报告留痕。"""
    candidates = [
        _Cand("A1", "半导体A", score=0.9, theme="半导体"),
        _Cand("A2", "半导体B", score=0.5, theme="半导体"),
        _Cand("A3", "半导体C", score=0.7, theme="半导体"),
    ]
    kept, dropped = dedupe_candidates(candidates, _settings())

    assert [c.code for c in kept] == ["A1"]
    assert len(dropped) == 2
    assert {d["code"] for d in dropped} == {"A2", "A3"}
    assert all("主题集中度超限" in d["reason"] for d in dropped)

    summary = summarize_dropped(dropped)
    assert "落选 2 只" in summary
    assert "A2" in summary and "A3" in summary
    assert "主题集中度超限" in summary


def test_dict_candidates_supported() -> None:
    """候选为 dict 形态时同样生效（与对象形态二选一都要支持）。"""
    candidates = [
        {"code": "A1", "name": "半导体A", "score": 0.9, "theme": "半导体"},
        {"code": "A2", "name": "半导体B", "score": 0.5, "theme": "半导体"},
        {"code": "A3", "name": "半导体C", "score": 0.7, "theme": "半导体"},
    ]
    kept, dropped = dedupe_candidates(candidates, _settings())
    assert [c["code"] for c in kept] == ["A1"]
    assert len(dropped) == 2


def test_max_theme_weight_config_takes_effect() -> None:
    """改 `execution.max_theme_weight` 行为随之变化；缺配置时用默认值。"""
    candidates = [
        _Cand("A1", "半导体A", score=0.9, theme="半导体"),
        _Cand("A2", "半导体B", score=0.5, theme="半导体"),
        _Cand("A3", "半导体C", score=0.7, theme="半导体"),
    ]
    # 默认 0.25：3 只合计权重 0.30 > 0.25 → 只留 1 只
    kept_default, _ = dedupe_candidates(candidates, _settings())
    assert len(kept_default) == 1

    # 放宽到 1.0：0.30 不超限 → 3 只全留
    kept_loose, dropped_loose = dedupe_candidates(
        candidates, _settings(max_theme_weight=1.0)
    )
    assert len(kept_loose) == 3
    assert dropped_loose == []

    # settings 完全没有 execution 节 → 回退默认 0.25，只留 1 只
    kept_missing, _ = dedupe_candidates(candidates, SimpleNamespace())
    assert len(kept_missing) == 1


# ---------------------------------------------------------------------------
# dedupe_candidates · 无主题相关性聚类
# ---------------------------------------------------------------------------


def test_high_correlation_two_deduped_via_injected_getter() -> None:
    """注入相关系数 0.9 的假行情 → 两只无主题候选只留评分最高者。"""
    candidates = [
        _Cand("X1", "无名A", score=0.9, theme=None),
        _Cand("X2", "无名B", score=0.4, theme=None),
    ]
    calls: list[tuple[str, str]] = []

    def getter(code_a: str, code_b: str) -> float:
        calls.append((code_a, code_b))
        return 0.9

    kept, dropped = dedupe_candidates(
        candidates, _settings(), correlation_getter=getter
    )
    assert [c.code for c in kept] == ["X1"]
    assert len(dropped) == 1
    assert dropped[0]["code"] == "X2"
    assert "相关" in dropped[0]["reason"]
    assert calls == [("X1", "X2")]


def test_low_correlation_keeps_both() -> None:
    """低相关（0.1）不连边，两只都保留（证明聚类并非无脑全砍）。"""
    candidates = [
        _Cand("X1", "无名A", score=0.9, theme=None),
        _Cand("X2", "无名B", score=0.4, theme=None),
    ]
    kept, dropped = dedupe_candidates(
        candidates, _settings(), correlation_getter=lambda *_: 0.1
    )
    assert len(kept) == 2
    assert dropped == []


def test_missing_correlation_conservative() -> None:
    """行情缺失算不出相关 → 不推断中性，保守只留 1 只且原因含「相关性不可得」。"""
    candidates = [
        _Cand("X1", "无名A", score=0.9, theme=None),
        _Cand("X2", "无名B", score=0.4, theme=None),
    ]
    kept, dropped = dedupe_candidates(
        candidates, _settings(), correlation_getter=lambda *_: None
    )
    assert [c.code for c in kept] == ["X1"]
    assert len(dropped) == 1
    assert "相关性不可得" in dropped[0]["reason"]


def test_summarize_dropped_empty() -> None:
    """无落选时给出明确文案，不留空字符串。"""
    assert "全部保留" in summarize_dropped([])


# ---------------------------------------------------------------------------
# infer_theme
# ---------------------------------------------------------------------------


def test_infer_theme_manual_priority() -> None:
    """人工标注 existing 无条件优先，直接返回 (theme, "manual")。"""
    assert infer_theme("600519", "贵州茅台", existing="核心资产") == (
        "核心资产",
        "manual",
    )
    # 即使名称能命中 keyword，manual 仍优先
    assert infer_theme("512480", "半导体ETF", existing="人工指定") == (
        "人工指定",
        "manual",
    )


def test_infer_theme_keyword_hits() -> None:
    """常见 A 股 / ETF 主题均能按名称/代码关键词命中，并标注 keyword。"""
    cases = [
        ("512480", "国联安半导体ETF", "半导体"),
        ("600519", "贵州茅台", "消费"),
        ("000001", "平安银行", "银行"),
        ("000300", "沪深300", "宽基"),
        ("518880", "黄金ETF", "黄金"),
        ("511010", "国债ETF", "债券"),
        ("000198", "货币基金", "货币"),
        ("159920", "恒生ETF", "港股"),
        ("510880", "红利ETF", "红利低波"),
        ("515220", "煤炭ETF", "煤炭"),
        ("159819", "人工智能ETF", "人工智能"),
        ("512000", "券商ETF", "券商"),
        ("512660", "军工ETF", "军工"),
        ("159915", "创业板ETF", "宽基"),
    ]
    for code, name, expected in cases:
        theme, source = infer_theme(code, name)
        assert theme == expected, f"{code} {name} -> {theme}，期望 {expected}"
        assert source == "keyword"


def test_infer_theme_unknown_returns_none() -> None:
    """无法判断返回 (None, None)：保持 NULL，不假装已分类、不推断中性。"""
    assert infer_theme("000000", "某不知名标的") == (None, None)
    assert infer_theme("", "") == (None, None)


def test_infer_theme_empty_manual_falls_through() -> None:
    """existing 为空/空白时视为未提供，落到关键词推断。"""
    assert infer_theme("600519", "贵州茅台", existing="   ") == ("消费", "keyword")


# ---------------------------------------------------------------------------
# theme_risk_upper_bound
# ---------------------------------------------------------------------------


def test_theme_risk_upper_bound_group_max_not_sum() -> None:
    """同主题内取最大单笔而非线性求和；未标注各自独立计入全额。"""
    items = [
        {"theme": "半导体", "risk_amount": 0.02},
        {"theme": "半导体", "risk_amount": 0.03},  # 组内 max=0.03，不是求和 0.05
        {"theme": "银行", "risk_amount": 0.04},
        {"theme": None, "risk_amount": 0.01},  # 未标注：各自独立
        {"theme": None, "risk_amount": 0.02},
    ]
    bound = theme_risk_upper_bound(items)
    # 0.03(半导体最大单笔) + 0.04(银行) + 0.01 + 0.02(未标注) = 0.10
    assert bound == pytest.approx(0.10)
    # 不是把所有条目线性相加（0.12）
    assert bound < 0.12


def test_theme_risk_upper_bound_custom_getters_and_objects() -> None:
    """支持对象形态与自定义 theme_of / risk_of 取值函数。"""
    items = [
        _RiskItem("A", 0.05),
        _RiskItem("A", 0.02),
        _RiskItem("B", 0.03),
    ]
    bound = theme_risk_upper_bound(
        items,
        theme_of=lambda it: it.tag,
        risk_of=lambda it: it.amount,
    )
    assert bound == pytest.approx(0.08)  # max(A)=0.05 + max(B)=0.03
