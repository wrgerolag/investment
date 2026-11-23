"""表述层与数字守卫的离线测试。

数字守卫是整个 L3 里唯一"能证明自己有效"的东西：
它不判断文笔好不好，只判断**输出里的每个数字是否来自输入**。
所以测试重点是：允许的换算要放行，编造的数字必须拦下，符号不能丢。
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from app.llm import LLMResult
from app.llm import narrative as nar

DAY = date(2026, 10, 20)


# ---------------------------------------------------------------------------
# 数字抽取
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("回撤 13.8%", {13.8}),
        ("权益 41,234.56 元", {41234.56}),
        ("温度 0.138", {0.138}),
        ("亏损 -13.8%", {-13.8}),
        ("1 238 点", {1238.0}),  # 空格千分位
    ],
)
def test_extract_numbers(text: str, expected: set[float]) -> None:
    assert nar.extract_numbers(text) == expected


def test_extract_numbers_ignores_non_numeric_text() -> None:
    assert nar.extract_numbers("没有数字，只有汉字") == set()


# ---------------------------------------------------------------------------
# 数字守卫
# ---------------------------------------------------------------------------


def test_guard_passes_when_numbers_are_subset() -> None:
    source = json.dumps(
        {"temperature": 41.5, "month_return": 0.138, "equity": 41234.56}, ensure_ascii=False
    )
    output = "市场温度 41.5，本月收益 13.8%，权益 41,234.56 元。"

    assert nar.number_violations(output, source) == []


def test_guard_catches_fabricated_number() -> None:
    source = json.dumps({"drawdown": -0.138})
    output = "账户回撤 18.3%，需要减仓。"

    assert nar.number_violations(output, source) == ["18.3"]


def test_guard_treats_percent_and_decimal_as_same_fact() -> None:
    """输入 0.138、输出 13.8% 是同一个事实，不该误杀。"""
    assert nar.number_violations("回撤 13.8%", json.dumps({"drawdown": 0.138})) == []


def test_guard_is_strict_about_sign() -> None:
    """漏写负号必须被拦：'回撤 13.8%' 与 '-13.8%' 不是同一个意思。"""
    violations = nar.number_violations("收益 13.8%", json.dumps({"drawdown": -0.138}))

    assert violations == ["13.8"]


def test_guard_reports_each_bad_token_once() -> None:
    violations = nar.number_violations("上涨 9.9%，又涨了 9.9%", json.dumps({"temperature": 41.5}))

    assert violations == ["9.9"]


# ---------------------------------------------------------------------------
# 生成流程
# ---------------------------------------------------------------------------


class FakeGateway:
    def __init__(self, result: LLMResult) -> None:
        self._result = result
        self.calls = 0

    def complete(self, task: str, payload=None, *, trade_date=None) -> LLMResult:  # noqa: ARG002
        self.calls += 1
        return self._result


FACTS = {"总温度": 41.5, "建议": "均衡", "账户权益": 41234.56}


def test_narrate_returns_text_when_guard_passes() -> None:
    gateway = FakeGateway(
        LLMResult(task="narrative", text="市场温度 41.5，处于均衡档位，账户权益 41,234.56 元。")
    )

    result = nar.narrate(object(), DAY, gateway=gateway, facts=FACTS)

    assert result.ok is True
    assert "41.5" in result.text
    assert result.violations == []
    assert gateway.calls == 1


def test_narrate_rejects_whole_paragraph_on_violation() -> None:
    gateway = FakeGateway(LLMResult(task="narrative", text="市场温度 68.2，建议加仓。"))

    result = nar.narrate(object(), DAY, gateway=gateway, facts=FACTS)

    assert result.ok is False
    assert result.violations == ["68.2"]
    assert "数字守卫" in result.reason


def test_narrate_degrades_when_model_unavailable() -> None:
    gateway = FakeGateway(LLMResult(task="narrative", fallback=True, error="HTTP 503：busy"))

    result = nar.narrate(object(), DAY, gateway=gateway, facts=FACTS)

    assert result.ok is False
    assert result.fallback is True
    assert "503" in result.reason


def test_narrate_without_facts() -> None:
    result = nar.narrate(object(), DAY, gateway=FakeGateway(LLMResult(task="narrative")), facts={})

    assert result.ok is False
    assert "没有结构化日报" in result.reason


def test_round_facts_strips_float_noise() -> None:
    """日报 JSON 里是 0.733317790373243 这种原始浮点，必须先收敛再发给模型。"""
    facts = {
        "weight": 0.733317790373243,
        "amount": 10191.25804600399,
        "count": 3,
        "flag": True,
        "items": [{"ratio": 0.123456789}],
    }

    rounded = nar._round_facts(facts)

    assert rounded["weight"] == 0.7333
    assert rounded["amount"] == 10191.26
    assert rounded["count"] == 3
    assert rounded["flag"] is True
    assert rounded["items"][0]["ratio"] == 0.1235


def test_narrate_uses_rounded_facts_for_the_guard() -> None:
    gateway = FakeGateway(LLMResult(task="narrative", text="组合权重 0.7333，金额 10191.26。"))

    result = nar.narrate(object(), DAY, gateway=gateway, facts={"weight": 0.733317790373243, "amount": 10191.25804600399})

    assert result.ok is True
    assert result.violations == []


def test_compact_facts_caps_long_lists() -> None:
    """实测日报里 signals 一项占 87% 的体积；截断后成本降一个数量级。"""
    facts = {
        "signals": [{"code": f"{i:06d}"} for i in range(50)],
        "small": [1, 2],
        "score": 34.1887,
        "nested": {"items": list(range(20))},
    }

    compact = nar._compact_facts(facts)

    assert compact["signals"]["count"] == 50
    assert len(compact["signals"]["items"]) == 12
    assert compact["small"] == [1, 2]
    assert compact["score"] == 34.19
    # 嵌套的长列表同样被包成 {count, items}
    assert compact["nested"]["items"]["count"] == 20
    assert len(compact["nested"]["items"]["items"]) == 12


def test_compact_facts_keeps_short_lists_as_lists() -> None:
    compact = nar._compact_facts({"codes": ["510300", "510500"]})

    assert compact["codes"] == ["510300", "510500"]


def test_narrative_prompt_is_registered() -> None:
    from app.llm.prompts import get_prompt

    spec = get_prompt("narrative")
    assert spec.version == "v1"
    assert spec.expects_json is False
