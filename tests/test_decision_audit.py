"""决策台账 vs 实际成交的一致性审计测试（离线）。

这块的价值在于**当天就能发现问题**，而收益曲线要等几个月。
测试针对三类矛盾，并确保"有拒绝原因"时不算矛盾——
把 T+1、不足一手这些正常限制误报成 bug，会让人很快不再看这个报告。
"""

from __future__ import annotations

import json
from datetime import date

from app.analysis import decision_audit as audit

DAY = date(2026, 10, 20)


def _decision(targets: dict[str, float], *, skipped=None, day=DAY, account="A") -> dict:
    return {
        "account_id": account,
        "trade_date": day,
        "target_json": json.dumps(targets, ensure_ascii=False),
        "skipped_json": json.dumps(skipped or [], ensure_ascii=False),
    }


def _trade(code: str, side: str, shares: float) -> dict:
    return {"account_id": "A", "trade_date": DAY, "code": code, "side": side, "shares": shares}


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def test_parse_targets_tolerates_bad_json() -> None:
    assert audit.parse_targets('{"600011": 0.0473}') == {"600011": 0.0473}
    assert audit.parse_targets({"600011": 0.1}) == {"600011": 0.1}
    # L-8：坏 JSON 返回 None（"解析失败"），与"确实没有目标"（{}）区分开——
    # 早先一律返回 {}，坏数据会被当成"目标已清零"，伪造 exit_but_bought。
    assert audit.parse_targets("不是 JSON") is None
    assert audit.parse_targets(None) == {}
    assert audit.parse_targets("") == {}


def test_parse_skipped_distinguishes_failure_from_empty() -> None:
    assert audit.parse_skipped('[{"code": "600011", "reason": "T+1"}]') == {"600011"}
    assert audit.parse_skipped('["600011"]') == {"600011"}
    assert audit.parse_skipped(None) == set()
    # L-8：解析失败是 None，不是空集——空集意味着"没有拒绝原因"，
    # 把失败当成空集会把有原因的拒绝误报成 target_up_no_action。
    assert audit.parse_skipped("不是 JSON") is None
    assert audit.parse_skipped('{"shape": "unknown"}') is None


def test_net_shares() -> None:
    trades = [_trade("600011", "buy", 1000), _trade("600011", "sell", 400), _trade("510300", "buy", 100)]

    assert audit.net_shares(trades, "600011") == 600
    assert audit.net_shares(trades, "510300") == 100
    assert audit.net_shares(trades, "000001") == 0


# ---------------------------------------------------------------------------
# 三类矛盾
# ---------------------------------------------------------------------------


def test_exit_target_but_bought() -> None:
    previous = _decision({"600011": 0.05})
    current = _decision({})

    findings = audit.audit_day(current, [_trade("600011", "buy", 1000)], previous)

    assert len(findings) == 1
    assert findings[0].kind == "exit_but_bought"
    assert findings[0].code == "600011"


def test_target_up_but_sold() -> None:
    previous = _decision({"600011": 0.05})
    current = _decision({"600011": 0.10})

    findings = audit.audit_day(current, [_trade("600011", "sell", 500)], previous)

    assert [f.kind for f in findings] == ["target_up_but_sold"]


def test_target_up_without_action_or_reason() -> None:
    previous = _decision({"600011": 0.05})
    current = _decision({"600011": 0.10})

    findings = audit.audit_day(current, [], previous)

    assert [f.kind for f in findings] == ["target_up_no_action"]


def test_skip_reason_suppresses_the_finding() -> None:
    """T+1 / 不足一手 / 现金不足是**正常限制**，不该报成矛盾。"""
    previous = _decision({"600011": 0.05})
    current = _decision({"600011": 0.10}, skipped=[{"code": "600011", "reason": "不足 1 手"}])

    assert audit.audit_day(current, [], previous) == []


def test_first_day_has_no_comparison() -> None:
    current = _decision({"600011": 0.10})

    assert audit.audit_day(current, [], None) == []


def test_unchanged_targets_produce_nothing() -> None:
    previous = _decision({"600011": 0.10})
    current = _decision({"600011": 0.10})

    assert audit.audit_day(current, [_trade("600011", "sell", 100)], previous) == []


def test_finding_serializes_for_report() -> None:
    previous = _decision({"600011": 0.05})
    current = _decision({"600011": 0.10})

    finding = audit.audit_day(current, [], previous)[0]
    payload = finding.to_dict()

    assert payload["kind"] == "target_up_no_action"
    assert payload["label"] == audit.KIND_LABELS["target_up_no_action"]
    assert payload["target_weight"] == 0.1


# ---------------------------------------------------------------------------
# L-8：解析失败必须留痕，不能误报
# ---------------------------------------------------------------------------


def test_bad_target_json_does_not_fabricate_exit_but_bought() -> None:
    """坏 target_json + 净买入：早先会伪造 exit_but_bought，现在只报解析失败。"""
    previous = _decision({"600011": 0.05})
    current = _decision({})
    current["target_json"] = "{坏 JSON"

    findings = audit.audit_day(current, [_trade("600011", "buy", 1000)], previous)

    assert [f.kind for f in findings] == ["data_unparseable"], (
        f"坏 JSON 应只报解析失败，实得 {[f.kind for f in findings]}"
    )
    assert "target_json" in findings[0].detail


def test_unparseable_skipped_does_not_report_no_action() -> None:
    """skipped_json 坏掉时不得报 target_up_no_action（无法证明"没有拒绝原因"）。"""
    previous = _decision({"600011": 0.05})
    current = _decision({"600011": 0.10})
    current["skipped_json"] = "[坏 JSON"

    findings = audit.audit_day(current, [], previous)

    kinds = [f.kind for f in findings]
    assert "target_up_no_action" not in kinds, "解析失败时不能断言'没有拒绝原因'"
    assert "data_unparseable" in kinds


def test_empty_skipped_still_reports_no_action() -> None:
    """skipped_json 确实为空（None）时，target_up_no_action 照常判定（不误伤）。"""
    previous = _decision({"600011": 0.05})
    current = _decision({"600011": 0.10})  # skipped_json 为 None

    findings = audit.audit_day(current, [], previous)

    assert [f.kind for f in findings] == ["target_up_no_action"]


def test_data_unparseable_has_label() -> None:
    assert "data_unparseable" in audit.KIND_LABELS
    assert audit.KIND_LABELS["data_unparseable"]
