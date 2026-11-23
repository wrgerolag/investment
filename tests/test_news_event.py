"""新闻事件抽取的离线测试（不联网、不连库）。

这里测的是**契约**：
* 结构不合法的输出不能被当事件（枚举、范围、布尔值陷阱）；
* 引用必须真的来自原文（防模型编造）；
* 实体只做精确映射（错映射比不映射危险）；
* 抽取失败分三类记账（采纳/丢弃/降级），互不混淆。
"""

from __future__ import annotations

from datetime import date

import pytest

from app.data import news_event as ne
from app.llm import LLMResult

DAY = date(2026, 10, 20)

TITLE = "央行宣布全面降准0.5个百分点"
SUMMARY = "中国人民银行决定于下周起下调金融机构存款准备金率0.5个百分点，释放长期资金约1万亿元。"


def _item(**overrides):
    base = {
        "id": 1,
        "news_date": DAY,
        "source": "cls",
        "title": TITLE,
        "summary": SUMMARY,
        "importance": 88,
    }
    base.update(overrides)
    return base


def _payload(**overrides):
    base = {
        "event_type": "货币政策",
        "direction": 1,
        "magnitude": 3,
        "certainty": "confirmed",
        "horizon_days": 5,
        "entities": [],
        "evidence_span": "央行宣布全面降准0.5个百分点",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 结构校验
# ---------------------------------------------------------------------------


def test_valid_payload_is_coerced() -> None:
    data = ne.coerce_event_payload(_payload())

    assert data["event_type"] == "货币政策"
    assert data["direction"] == 1
    assert data["magnitude"] == 3
    assert data["certainty"] == "confirmed"
    assert data["horizon_days"] == 5


def test_numeric_strings_are_accepted_but_booleans_are_not() -> None:
    """模型常把 1 写成 "1"——这是表示形式问题，可以宽容；
    但 True 会被 Python 当成 1，必须拒绝，否则"方向"就悄悄变成了布尔值。"""
    assert ne.coerce_event_payload(_payload(direction="1"))["direction"] == 1
    assert ne.coerce_event_payload(_payload(magnitude="3"))["magnitude"] == 3

    with pytest.raises(ne.EventValidationError):
        ne.coerce_event_payload(_payload(direction=True))


@pytest.mark.parametrize(
    "overrides",
    [
        {"event_type": "利好"},
        {"event_type": ""},
        {"direction": 2},
        {"direction": -3},
        {"magnitude": 4},
        {"magnitude": 0},
        {"certainty": "maybe"},
        {"horizon_days": 7},
        {"horizon_days": 0},
        {"evidence_span": ""},
        {"evidence_span": None},
    ],
)
def test_invalid_fields_are_rejected(overrides) -> None:
    with pytest.raises(ne.EventValidationError):
        ne.coerce_event_payload(_payload(**overrides))


def test_entities_accept_comma_string_and_are_capped() -> None:
    data = ne.coerce_event_payload(_payload(entities="银行, 地产、半导体"))
    assert data["entities"] == ["银行", "地产", "半导体"]

    many = [f"实体{i}" for i in range(30)]
    assert len(ne.coerce_event_payload(_payload(entities=many))["entities"]) == 10


def test_entities_reject_bad_type() -> None:
    with pytest.raises(ne.EventValidationError):
        ne.coerce_event_payload(_payload(entities=123))


# ---------------------------------------------------------------------------
# 引用校验（防幻觉的最后一道闸）
# ---------------------------------------------------------------------------


def test_normalize_text_handles_width_and_whitespace() -> None:
    assert ne.normalize_text("Ａ　Ｂ Ｃ") == "abc"
    assert ne.normalize_text("降准 0.5 个 百分点") == "降准0.5个百分点"


@pytest.mark.parametrize(
    "span",
    [
        "央行宣布全面降准0.5个百分点",
        "央行宣布全面降准 0.5 个百分点",  # 空白差异
        "央行宣布全面降准０.５个百分点",  # 全角数字
    ],
)
def test_evidence_ok_accepts_verbatim_quotes(span: str) -> None:
    assert ne.evidence_ok(span, f"{TITLE}\n{SUMMARY}")


def test_evidence_ok_rejects_rewritten_or_missing_quotes() -> None:
    assert not ne.evidence_ok("央行决定大幅降低存款准备金率", f"{TITLE}\n{SUMMARY}")
    assert not ne.evidence_ok("完全不存在的一句话", f"{TITLE}\n{SUMMARY}")
    assert not ne.evidence_ok("降准", f"{TITLE}\n{SUMMARY}")  # 太短，没有校验意义


# ---------------------------------------------------------------------------
# 实体映射
# ---------------------------------------------------------------------------


def test_map_entities_is_exact_match_only() -> None:
    known = {"华能国际": "600011", "银行": "BK0475"}
    assert ne.map_entities(["华能国际", "银行"], known) == ["600011", "BK0475"]
    # 不做模糊匹配：错映射比不映射危险
    assert ne.map_entities(["华能"], known) == []
    assert ne.map_entities(["华能国际", "华能国际"], known) == ["600011"]


# ---------------------------------------------------------------------------
# build_event
# ---------------------------------------------------------------------------


def test_build_event_accepts_valid_quote_and_maps_codes() -> None:
    event = ne.build_event(
        _item(),
        _payload(entities=["华能国际"]),
        model="fake-model",
        prompt_version="v1",
        name_to_code={"华能国际": "600011"},
    )

    assert event.news_id == 1
    assert event.event_type == "货币政策"
    assert event.codes == ["600011"]
    assert event.title_hash == ne.sha256_hex(TITLE)
    assert event.to_row()["prompt_version"] == "v1"


def test_build_event_rejects_fabricated_quote() -> None:
    with pytest.raises(ne.EventValidationError):
        ne.build_event(
            _item(),
            _payload(evidence_span="央行宣布降息50个基点"),
            model="m",
            prompt_version="v1",
        )


# ---------------------------------------------------------------------------
# 因子聚合
# ---------------------------------------------------------------------------


def test_event_strength_weights_certainty() -> None:
    assert ne.event_strength(3, "confirmed") > ne.event_strength(3, "analyst")
    assert ne.event_strength(3, "analyst") > ne.event_strength(3, "rumor")


def test_market_factor_bounds_and_empty_day() -> None:
    bullish = [ne.NewsEvent(**{**_event_kwargs(), "direction": 1}) for _ in range(3)]
    bearish = [ne.NewsEvent(**{**_event_kwargs(), "direction": -1}) for _ in range(3)]

    assert ne.market_factor(bullish) == pytest.approx(1.0)
    assert ne.market_factor(bearish) == pytest.approx(-1.0)
    assert ne.market_factor([]) is None  # 没有数据 ≠ 中性


def test_market_factor_dilutes_with_neutral_news() -> None:
    """一堆中性新闻说明"没什么事"：因子应该被稀释，而不是只挑那条利好的。"""
    mixed = [
        ne.NewsEvent(**{**_event_kwargs(), "direction": 1}),
        ne.NewsEvent(**{**_event_kwargs(), "direction": 0}),
        ne.NewsEvent(**{**_event_kwargs(), "direction": 0}),
    ]
    assert ne.market_factor(mixed) == pytest.approx(1 / 3, rel=1e-6)


def _event_kwargs(**overrides):
    base = {
        "news_id": 1,
        "news_date": DAY,
        "source": "cls",
        "title": TITLE,
        "title_hash": "h",
        "event_type": "货币政策",
        "direction": 0,
        "magnitude": 3,
        "certainty": "confirmed",
        "horizon_days": 5,
        "entities": [],
        "codes": [],
        "evidence_span": "x",
        "model": "m",
        "prompt_version": "v1",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 抽取流程：三类失败必须分开记账
# ---------------------------------------------------------------------------


class FakeGateway:
    """按顺序返回预设结果的假网关。"""

    def __init__(self, results: list[LLMResult]) -> None:
        self._results = list(results)
        self.calls: list[tuple[str, dict]] = []

    def complete(self, task: str, payload=None, *, trade_date=None) -> LLMResult:  # noqa: ARG002
        self.calls.append((task, dict(payload or {})))
        return self._results.pop(0)


def test_extract_day_separates_accepted_rejected_and_fallback(monkeypatch) -> None:
    items = [
        _item(id=1),
        _item(id=2, title="第二条新闻标题", summary="内容。"),
        _item(id=3, title="第三条新闻标题", summary="内容。"),
    ]
    monkeypatch.setattr(ne, "pending_news_items", lambda *args, **kwargs: items)
    monkeypatch.setattr(ne, "load_instrument_names", lambda settings: {})
    saved: list[ne.NewsEvent] = []
    monkeypatch.setattr(ne, "save_events", lambda settings, events: saved.extend(events) or len(events))

    gateway = FakeGateway(
        [
            # 1) 正常
            LLMResult(task="news_event", payload=_payload(), model="m", prompt_version="v1"),
            # 2) 结构合法但引用是编的
            LLMResult(
                task="news_event",
                payload=_payload(evidence_span="一句原文里没有的话"),
                model="m",
                prompt_version="v1",
            ),
            # 3) 模型不可用
            LLMResult(task="news_event", fallback=True, error="HTTP 503：busy", model="m", prompt_version="v1"),
        ]
    )

    report = ne.extract_day(object(), day=DAY, limit=10, gateway=gateway)

    assert report.candidates == 3
    assert report.accepted == 1
    assert report.rejected == 1
    assert report.fallback == 1
    assert report.written == 1
    assert saved and saved[0].news_id == 1
    assert sum(report.reject_reasons.values()) == 1
    assert sum(report.fallback_reasons.values()) == 1


def test_extract_day_dry_run_does_not_write(monkeypatch) -> None:
    monkeypatch.setattr(ne, "pending_news_items", lambda *args, **kwargs: [_item()])
    monkeypatch.setattr(ne, "load_instrument_names", lambda settings: {})
    monkeypatch.setattr(ne, "save_events", lambda settings, events: 999)  # 被调用就说明写库了

    gateway = FakeGateway([LLMResult(task="news_event", payload=_payload(), model="m", prompt_version="v1")])
    report = ne.extract_day(object(), day=DAY, dry_run=True, gateway=gateway)

    assert report.accepted == 1
    assert report.written == 0


def test_extract_day_without_candidates_returns_empty_report(monkeypatch) -> None:
    monkeypatch.setattr(ne, "pending_news_items", lambda *args, **kwargs: [])
    report = ne.extract_day(object(), day=DAY, gateway=FakeGateway([]))

    assert report.candidates == 0
    assert report.accepted == 0


# ---------------------------------------------------------------------------
# 任务注册（延迟加载机制）
# ---------------------------------------------------------------------------


def test_news_event_prompt_is_registered_lazily() -> None:
    from app.llm.prompts import describe_prompts, get_prompt

    spec = get_prompt(ne.TASK_NAME)
    assert spec.version == ne.NEWS_EVENT_PROMPT.version
    assert spec.version >= "v1"
    assert spec.validator is not None
    names = {item["name"] for item in describe_prompts()}
    assert {ne.TASK_NAME, "ping"} <= names


def test_backfill_rejects_unknown_source() -> None:
    from app.data.news import backfill_archive

    with pytest.raises(ValueError, match="不支持的归档源"):
        backfill_archive(object(), days=10, source="nope")
