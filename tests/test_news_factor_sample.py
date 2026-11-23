"""事件因子"有事件的天数"口径测试。

为什么单独测这个数：它同时是页面 KPI、D 账户闸门与评估结论的分母。
上一版各查各的（不过滤提示词版本、不管当天事件数），
财经早餐的逐日汇总帖把样本注水到 260 天、30 天闸门假性通过，
而真实可用的盘中新闻样本只有 1 天。这些测试锁住三件事：

1. 一天少于 `MIN_EVENTS_PER_DAY` 条事件 → 不物化（单条恒等于 ±1.0）；
2. 重建时把这类历史行从派生表清掉（否则闸门继续被注水）；
3. 页面、闸门、评估读同一个 `sample_days()`，且只读当前提示词版本。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date

import pandas as pd
import pytest

from app.analysis import news_factor as nf


def _event(direction: int, magnitude: int = 2, certainty: str = "confirmed") -> dict:
    return {"direction": direction, "magnitude": magnitude, "certainty": certainty}


# ---------------------------------------------------------------------------
# 纯口径函数
# ---------------------------------------------------------------------------


def test_single_event_day_is_not_materialized() -> None:
    grouped = {
        date(2026, 10, 20): [_event(1)],
        date(2026, 10, 21): [_event(1), _event(-1)],
    }

    rows, skipped = nf.factor_rows_from_days(grouped, version="v4")

    assert skipped == 1
    assert [row["trade_date"] for row in rows] == [date(2026, 10, 21)]
    assert rows[0]["n_events"] >= nf.MIN_EVENTS_PER_DAY
    assert rows[0]["source_version"] == "news_event@v4"


def test_two_opposing_events_cancel_instead_of_reporting_full_signal() -> None:
    """两条方向相反、强度相同的事件 → 因子 0，而不是被单条事件顶成 ±1.0。"""
    grouped = {date(2026, 10, 21): [_event(1), _event(-1)]}

    rows, _ = nf.factor_rows_from_days(grouped, version="v4")

    assert rows[0]["value"] == pytest.approx(0.0)


def test_min_events_per_day_is_at_least_two() -> None:
    """这个常量等于 1 就等于退回注水口径，所以显式钉住。"""
    assert nf.MIN_EVENTS_PER_DAY >= 2


# ---------------------------------------------------------------------------
# 重建与清理（打桩，不连库）
# ---------------------------------------------------------------------------


class _RecordingConnection:
    def __init__(self) -> None:
        self.statements: list[tuple[str, dict]] = []

    def execute(self, stmt, params=None):
        self.statements.append((str(stmt), dict(params or {})))

        class _Result:
            rowcount = 3

        return _Result()


@pytest.fixture
def rebuild_stub(monkeypatch):
    """把 `build_factors` 的库操作全部换成替身，记录 SQL 与参数。"""
    connection = _RecordingConnection()

    events = [
        {"news_date": date(2026, 10, 20), **_event(1)},
        {"news_date": date(2026, 10, 21), **_event(1)},
        {"news_date": date(2026, 10, 21), **_event(1, magnitude=3)},
    ]
    monkeypatch.setattr(
        "app.analysis.event_eval.load_event_rows",
        lambda settings, *, start=None, end=None, prompt_version=None: list(events),
    )
    monkeypatch.setattr("app.db.get_engine", lambda *a, **k: object())
    # 桩签名与真实 `app.db.upsert` 对齐（不吃 **kwargs）：多传/少传参数要在这里炸，
    # 而不是等真实环境才报 TypeError。
    monkeypatch.setattr(
        "app.db.upsert",
        lambda table, rows, conflict_cols, update_cols=None, *, conn=None, engine=None, do_nothing=False, chunk_size=500: len(rows),
    )

    @contextmanager
    def fake_transaction(engine=None, *, settings=None):
        yield connection

    monkeypatch.setattr("app.db.transaction", fake_transaction)
    return connection


def test_build_factors_prunes_below_min_rows(rebuild_stub) -> None:
    from app.data.news_event import NEWS_EVENT_PROMPT

    report = nf.build_factors(object())

    assert report.days == 1
    assert report.skipped_days == 1
    assert report.pruned_days == 3

    deletes = [(sql, params) for sql, params in rebuild_stub.statements if sql.strip().upper().startswith("DELETE")]
    assert len(deletes) == 1
    sql, params = deletes[0]
    assert "n_events < :minimum" in sql
    assert "source_version = :version" in sql
    assert params == {
        "factor": nf.FACTOR_MARKET_DIR,
        "version": f"news_event@{NEWS_EVENT_PROMPT.version}",
        "minimum": nf.MIN_EVENTS_PER_DAY,
    }


def test_sample_days_query_is_scoped(rebuild_stub, monkeypatch) -> None:  # noqa: ARG001 - 只要不真连库
    captured: dict[str, object] = {}

    def fake_fetch_scalar(stmt, params=None, *, engine=None):
        captured["sql"] = str(stmt)
        captured["params"] = dict(params or {})
        return 7

    from app.data.news_event import NEWS_EVENT_PROMPT

    monkeypatch.setattr("app.db.fetch_scalar", fake_fetch_scalar)

    assert nf.sample_days(object()) == 7
    assert "COUNT(DISTINCT trade_date)" in captured["sql"]
    assert "source_version = :version" in captured["sql"]
    assert "n_events >= :minimum" in captured["sql"]
    assert captured["params"] == {
        "factor": nf.FACTOR_MARKET_DIR,
        "version": f"news_event@{NEWS_EVENT_PROMPT.version}",
        "minimum": nf.MIN_EVENTS_PER_DAY,
    }


def test_gate_reads_the_same_sample_days(monkeypatch) -> None:
    """闸门与页面 KPI 必须同一个数，否则会出现"页面说满了、评估说不足"。"""
    from app.web import api_evidence

    monkeypatch.setattr(nf, "sample_days", lambda *a, **k: 2)
    # `_gate` 里的 `read_df` 是模块级绑定的，只能patch api_evidence 上那一份
    monkeypatch.setattr(api_evidence, "read_df", lambda *a, **k: pd.DataFrame())

    gate = api_evidence._gate(object())

    sample = next(item for item in gate["reasons"] if item["key"] == "sample_days")
    assert sample["current"] == 2
    assert sample["status"] == "fail"


def test_evaluate_event_factor_defaults_to_current_prompt_version(monkeypatch) -> None:
    from app.analysis import event_eval
    from app.data.news_event import NEWS_EVENT_PROMPT

    seen: dict[str, object] = {}

    def fake_load(settings, *, start=None, end=None, prompt_version=None):
        seen["prompt_version"] = prompt_version
        return []

    monkeypatch.setattr(event_eval, "load_event_rows", fake_load)

    evaluation = event_eval.evaluate_event_factor(object())

    assert seen["prompt_version"] == NEWS_EVENT_PROMPT.version
    assert evaluation.verdict == "inconclusive"
    assert any(NEWS_EVENT_PROMPT.version in reason for reason in evaluation.reasons)
