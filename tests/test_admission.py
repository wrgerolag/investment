"""U1 准入规则测试：三态判定、累计族规模、边界/平台识别、参数一致性。"""

from __future__ import annotations

import json
from pathlib import Path

from app.analysis import admission, stats, trials

# ---------------------------------------------------------------------------
# 三态判定
# ---------------------------------------------------------------------------


def test_three_state_pass_on_strong_evidence():
    result = admission.three_state(
        sharpe=1.60, sharpe_sd=0.30, n_trials=10, n_years=10.0
    )
    assert result["verdict"] == "pass"
    assert result["dsr"] is not None and result["dsr"] >= admission.ACCEPT_DSR


def test_three_state_insufficient_for_current_best():
    # 复刻现有 27 组：最好夏普 0.354、试验间 sd 0.283、3 年
    # 3 年不足 5 年，DSR 不适用（不是判决），但 PSB 仍然给出参考
    result = admission.three_state(
        sharpe=0.354, sharpe_sd=0.283, n_trials=27, n_years=3.0
    )
    assert result["verdict"] == "insufficient"
    assert result["dsr"] is None
    assert result["dsr_applicable"] is False
    assert result["psr"] is not None and 0.0 < result["psr"] < 1.0
    assert any("DSR 不适用" in r for r in result["reasons"])
    assert result["power"]["underpowered"] is True


def test_three_state_short_sample_can_never_pass():
    # 1.7 年窗口的 DSR 理论上限只有 0.88：再好的夏普也不该判 pass
    result = admission.three_state(sharpe=2.5, sharpe_sd=0.1, n_trials=20, n_years=1.7)
    assert result["verdict"] == "insufficient"
    assert result["dsr"] is None
    assert result["max_dsr"] < admission.ACCEPT_DSR


def test_max_attainable_dsr_grows_with_sample():
    assert stats.max_attainable_dsr(1.7) < 0.95
    assert stats.max_attainable_dsr(5.0) > 0.95
    assert stats.max_attainable_dsr(1.7) < stats.max_attainable_dsr(5.0)


def test_three_state_reject_only_when_significantly_negative():
    rejected = admission.three_state(
        sharpe=-0.20,
        sharpe_sd=0.28,
        n_trials=27,
        n_years=3.0,
        t_stat=-2.06,
        mean_return=-0.002,
    )
    assert rejected["verdict"] == "reject"

    # 同样的负夏普，但 t 值不显著 → 不能落到 reject
    not_significant = admission.three_state(
        sharpe=-0.20,
        sharpe_sd=0.28,
        n_trials=27,
        n_years=3.0,
        t_stat=-0.66,
        mean_return=-0.002,
    )
    assert not_significant["verdict"] == "insufficient"


def test_dsr_is_monotonic_in_family_size():
    small = stats.deflated_sharpe_probability(0.60, 0.28, 5, 5.0)
    large = stats.deflated_sharpe_probability(0.60, 0.28, 135, 5.0)
    assert large < small


def test_min_detectable_sharpe_grows_as_sample_shrinks():
    assert stats.min_detectable_sharpe(3.0) > stats.min_detectable_sharpe(10.0)


# ---------------------------------------------------------------------------
# 累计族规模与去重
# ---------------------------------------------------------------------------


def _record(path: Path, account: str, param: str, value: float, sharpe: float):
    return trials.record_trial(
        script="unit-test",
        kind=trials.KIND_PARAM_TRIAL,
        family="scan:test",
        account=account,
        strategy="demo",
        params={param: value},
        window=["2020-01-02", "2022-12-29"],
        metrics={"sharpe": sharpe, "total_return": value / 100},
        path=path,
    )


def test_cumulative_family_size_accumulates_and_dedupes(tmp_path: Path):
    path = tmp_path / "trials.jsonl"
    _record(path, "A", "slow_window", 90, -0.1)
    _record(path, "A", "slow_window", 120, 0.0)
    _record(path, "A", "slow_window", 150, 0.2)
    _, created = _record(path, "A", "slow_window", 150, 0.2)
    assert created is False
    assert trials.cumulative_family_size(path)["n_total"] == 3

    # 另一族继续累加
    _record(path, "B", "smoothing", 0.35, 0.1)
    assert trials.cumulative_family_size(path)["n_total"] == 4


def test_family_estimate_not_double_counted_when_detail_exists(tmp_path: Path):
    path = tmp_path / "trials.jsonl"
    _record(path, "A", "slow_window", 120, 0.0)
    trials.record_family_estimate(
        family="scan:test", count=99, source="unit-test", path=path
    )
    # 该族已有明细 → 估计值不计入
    assert trials.cumulative_family_size(path)["n_total"] == 1

    trials.record_family_estimate(
        family="legacy:walk_forward_scan", count=108, source="unit-test", path=path
    )
    assert trials.cumulative_family_size(path)["n_total"] == 109


def test_two_scan_rounds_accumulate_across_families(tmp_path: Path):
    path = tmp_path / "trials.jsonl"
    records = _rows("A", "slow_window", [(90, -0.03), (120, 0.02), (150, -0.01)])
    for item in records:
        item["strategy"] = "demo"
        item["window"] = ["2020-01-02", "2022-12-29"]
    first = trials.record_scan(records, family="scan:2020~2022", path=path)
    assert first == 3

    for item in records:
        item["window"] = ["2021-01-04", "2023-12-29"]
    second = trials.record_scan(records, family="scan:2021~2023", path=path)
    assert second == 3
    assert trials.cumulative_family_size(path)["n_total"] == 6


# ---------------------------------------------------------------------------
# 边界解 / 平台解
# ---------------------------------------------------------------------------


def _rows(account: str, param: str, pairs: list[tuple[float, float]]) -> list[dict]:
    return [
        {
            "account": account,
            "param": param,
            "value": value,
            "total_return": total_return,
            "sharpe": total_return,
        }
        for value, total_return in pairs
    ]


def test_boundary_solution_is_flagged():
    result = admission.boundary_platform(
        _rows("C", "lookback_days", [(60, -0.0167), (120, 0.1078), (180, 0.145)])
    )[0]
    assert result["winner"] == 180
    assert result["winner_at_edge"] is True
    assert result["internal_optimum"] is False
    assert "边界解" in result["label"]


def test_platform_solution_is_flagged():
    result = admission.boundary_platform(
        _rows("C", "top_n", [(1, 0.1078), (2, 0.1078), (3, 0.1078)])
    )[0]
    assert result["platform"] is True
    assert result["winner_at_edge"] is False
    assert result["internal_optimum"] is False
    assert "平台解" in result["label"]


def test_interior_optimum_is_not_flagged():
    result = admission.boundary_platform(
        _rows("A", "slow_window", [(90, -0.03), (120, 0.02), (150, -0.01)])
    )[0]
    assert result["internal_optimum"] is True
    assert result["label"] == "存在内部极值"


# ---------------------------------------------------------------------------
# selected_params 与 config 一致性
# ---------------------------------------------------------------------------


def test_selected_vs_config_warns_and_does_not_touch_file(tmp_path: Path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "simulation:\n"
        "  accounts:\n"
        "    - id: A-trend-guard\n"
        "      strategy: trend-guard\n"
        "      params:\n"
        "        slow_window: 120\n"
        "        fast_window: 60\n",
        encoding="utf-8",
    )
    before = config.read_text(encoding="utf-8")
    result = admission.selected_vs_config(
        {"A-trend-guard": {"slow_window": 150, "fast_window": 60, "unused": 1}},
        config_path=config,
    )
    assert result["all_in_effect"] is False
    assert any(r["param"] == "slow_window" and r["in_effect"] is False for r in result["mismatches"])
    assert "slow_window" in result["warning"]
    assert any(r["param"] == "unused" and r["in_config"] is False for r in result["rows"])
    # 只读：配置文件一个字节都不能变
    assert config.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# 汇总报告
# ---------------------------------------------------------------------------


def test_build_report_contains_verdict_and_no_internal_optimum(tmp_path: Path):
    config = tmp_path / "config.yaml"
    config.write_text("simulation:\n  accounts: []\n", encoding="utf-8")
    records = _rows("C", "lookback_days", [(60, -0.0167), (120, 0.1078), (180, 0.145)])
    report = admission.build_report(
        sensitivity_records=records,
        selected_params={"C": {"lookback_days": 180}},
        n_trials=135,
        n_years=3.0,
        config_path=config,
    )
    assert report["admission"]["verdict"] == "insufficient"
    assert report["family_size"]["n_trials"] == 135
    assert report["winning_trial"]["value"] == 180
    assert any(item["param"] == "lookback_days" and not item["internal_optimum"]
               for item in report["no_internal_optimum"])


def test_report_json_is_serializable(tmp_path: Path):
    config = tmp_path / "config.yaml"
    config.write_text("simulation:\n  accounts: []\n", encoding="utf-8")
    report = admission.build_report(
        sensitivity_records=_rows("C", "top_n", [(1, 0.1), (2, 0.1)]),
        selected_params={},
        n_trials=27,
        n_years=3.0,
        config_path=config,
    )
    json.dumps(report, ensure_ascii=False)
