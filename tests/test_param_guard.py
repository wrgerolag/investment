"""参数一致性闸门测试（离线）：准入三态 × 配置一致性 × 池子充足度。

只测纯函数与文件读取，不连库、不联网。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from app.analysis.param_guard import (
    MIN_POOL_FOR_IDENTIFIABILITY,
    check_param_consistency,
    format_report_text,
)
from app.config import AppSettings, SimAccountConfig, SimulationSettings


def _write(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _config_yaml(tmp_path: Path, *, slow_window: int = 120) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        "\n".join(
            [
                "simulation:",
                "  accounts:",
                "    - id: A-trend-guard",
                "      strategy: trend-guard",
                "      params:",
                "        fast_window: 60",
                f"        slow_window: {slow_window}",
            ]
        ),
        encoding="utf-8",
    )
    return path


def _selected(tmp_path: Path, *, selected_slow: int = 150) -> Path:
    return _write(
        tmp_path / "selected_params.json",
        {
            "generated_at": date.today().isoformat(),
            "params": {"A-trend-guard": {"fast_window": 60, "slow_window": selected_slow}},
            "ineffective_params": [
                {
                    "account": "C-dual-momentum",
                    "param": "top_n",
                    "diagnosis": "unidentifiable_in_universe",
                    "values": [1, 2, 3],
                }
            ],
        },
    )


def _admission(tmp_path: Path, verdict: str, *, days_ago: int = 0) -> Path:
    return _write(
        tmp_path / "admission_report.json",
        {
            "generated_at": (date.today() - timedelta(days=days_ago)).isoformat(),
            "admission": {
                "verdict": verdict,
                "verdict_label": {
                    "pass": "通过：超过多重检验噪声基准",
                    "insufficient": "证据不足：不晋级，可进入前向跟踪",
                    "reject": "否决：显著为负",
                }[verdict],
            },
        },
    )


def _settings(*universes: list[str]) -> AppSettings:
    accounts = [
        SimAccountConfig(
            id=f"acc-{i}",
            strategy="trend-guard",
            universe=list(universe),
        )
        for i, universe in enumerate(universes)
    ]
    return AppSettings(simulation=SimulationSettings(accounts=accounts))


def test_mismatch_is_expected_when_not_admitted(tmp_path):
    """未准入 + 参数未回接 → expected（不回接是对的，但要披露原因）。"""
    report = check_param_consistency(
        _settings(["510300", "510500"]),
        selected_path=_selected(tmp_path),
        admission_path=_admission(tmp_path, "insufficient"),
        config_path=_config_yaml(tmp_path),
    )
    assert report.available is True
    assert report.severity == "expected"
    assert report.n_mismatches == 1
    assert report.mismatches[0]["param"] == "slow_window"
    assert "未准入" in report.notes[0]
    assert report.admission_verdict == "insufficient"


def test_mismatch_is_blocking_when_admitted_and_paper_full(tmp_path):
    """已准入 + 纸面晋级天数已满 + 参数未回接 → blocking（结论没生效，必须处理）。"""
    report = check_param_consistency(
        _settings(["510300", "510500"]),
        selected_path=_selected(tmp_path),
        admission_path=_admission(tmp_path, "pass"),
        config_path=_config_yaml(tmp_path),
        paper_status_payload={"covered_days": 130, "paper_start": "2026-06-01", "lag_trading_days": 0},
    )
    assert report.severity == "blocking"
    assert report.promotion.ready is True
    assert "必须回接" in report.notes[0]


def test_admitted_but_paper_not_full_stays_expected(tmp_path):
    """已准入但前向纸面未满 → expected：前向纸面是唯一晋级通道，不回接属预期。"""
    report = check_param_consistency(
        _settings(["510300", "510500"]),
        selected_path=_selected(tmp_path),
        admission_path=_admission(tmp_path, "pass"),
        config_path=_config_yaml(tmp_path),
        paper_status_payload={"covered_days": 2, "paper_start": "2026-11-18", "lag_trading_days": 0},
    )
    assert report.severity == "expected"
    assert report.promotion.ready is False
    assert "唯一晋级通道" in report.promotion.to_dict()["message"] or "晋级通道未走完" in report.notes[0]


def test_paper_status_unreadable_is_not_ready(tmp_path):
    """纸面状态读不出来 → 按不可回接处理，绝不把「没检查」当「已晋级」。"""
    report = check_param_consistency(
        _settings(["510300"]),
        selected_path=_selected(tmp_path),
        admission_path=_admission(tmp_path, "pass"),
        config_path=_config_yaml(tmp_path),
        paper_unavailable=True,
    )
    assert report.promotion.available is False
    assert report.promotion.ready is False
    assert report.severity == "expected"


def test_paper_lag_flags_snapshot_discontinuity(tmp_path):
    """纸面快照落后 5 天以上 → 点名「不连续的前向证据不算数」。"""
    report = check_param_consistency(
        _settings(["510300"]),
        selected_path=_selected(tmp_path),
        admission_path=_admission(tmp_path, "pass"),
        config_path=_config_yaml(tmp_path),
        paper_status_payload={"covered_days": 130, "paper_start": "2026-06-01", "lag_trading_days": 9},
    )
    assert "落后 9 个交易日" in (report.promotion.message or "")
    assert "不算数" in (report.promotion.message or "")


def test_consistent_config_is_ok(tmp_path):
    """selected 与 config 完全一致 → ok，无 mismatch。"""
    report = check_param_consistency(
        _settings(["510300", "510500"]),
        selected_path=_selected(tmp_path, selected_slow=120),
        admission_path=_admission(tmp_path, "pass"),
        config_path=_config_yaml(tmp_path, slow_window=120),
    )
    assert report.severity == "ok"
    assert report.n_mismatches == 0


def test_missing_reports_degrade_honestly(tmp_path):
    """两份产物都缺失 → available=False、severity=unknown，不猜。"""
    report = check_param_consistency(
        _settings(["510300"]),
        selected_path=tmp_path / "nope_selected.json",
        admission_path=tmp_path / "nope_admission.json",
        config_path=_config_yaml(tmp_path),
    )
    assert report.available is False
    assert report.severity == "unknown"
    assert report.n_mismatches == 0
    assert any("未找到" in note for note in report.notes)


def test_pool_smaller_than_floor_warns():
    """标的池小于可识别下限 → 点名警告（top_n 档位不可识别）。"""
    report = check_param_consistency(
        _settings(["510300", "510500"]),
        selected_path=Path("__missing__"),
        admission_path=Path("__missing__"),
        config_path=Path("__missing__"),
    )
    assert len(report.pool_warnings) == 1
    warning = report.pool_warnings[0]
    assert warning.universe_size == 2
    assert warning.adequate is False
    assert str(MIN_POOL_FOR_IDENTIFIABILITY) in warning.to_dict()["message"]


def test_pool_adequate_does_not_warn():
    """池子达到下限时不产生噪音警告。"""
    report = check_param_consistency(
        _settings([f"51030{i}" for i in range(MIN_POOL_FOR_IDENTIFIABILITY)]),
        selected_path=Path("__missing__"),
        admission_path=Path("__missing__"),
        config_path=Path("__missing__"),
    )
    assert report.pool_warnings == []


def test_stale_admission_is_flagged(tmp_path):
    """准入报告超过保鲜期 → 明确提示结论可能失效。"""
    report = check_param_consistency(
        _settings(["510300"]),
        selected_path=_selected(tmp_path),
        admission_path=_admission(tmp_path, "pass", days_ago=90),
        config_path=_config_yaml(tmp_path),
    )
    assert any("超过" in note and "天" in note for note in report.notes)


def test_ineffective_params_are_carried_through(tmp_path):
    """selected_params 里诊断过的失效参数必须原样透出，不能静默丢掉。"""
    report = check_param_consistency(
        _settings(["510300"]),
        selected_path=_selected(tmp_path),
        admission_path=_admission(tmp_path, "insufficient"),
        config_path=_config_yaml(tmp_path),
    )
    assert report.ineffective_params[0]["param"] == "top_n"
    assert report.ineffective_params[0]["diagnosis"] == "unidentifiable_in_universe"


def test_missing_config_degrades_to_unknown(tmp_path):
    """生产配置读不出来 → 不可判定，绝不能把「没检查」伪装成「一致」。"""
    report = check_param_consistency(
        _settings(["510300"]),
        selected_path=_selected(tmp_path),
        admission_path=_admission(tmp_path, "pass"),
        config_path=tmp_path / "nope_config.yaml",
    )
    assert report.severity == "unknown"
    assert report.n_mismatches == 0
    assert any("无法读取生产配置" in note for note in report.notes)


def test_text_formatter_is_readable(tmp_path):
    """CLI 文本包含结论、参数行与说明（不要求具体排版）。"""
    report = check_param_consistency(
        _settings(["510300", "510500"]),
        selected_path=_selected(tmp_path),
        admission_path=_admission(tmp_path, "insufficient"),
        config_path=_config_yaml(tmp_path),
    )
    text = format_report_text(report)
    assert "准入结论" in text
    assert "A-trend-guard.slow_window" in text
    assert "标的池仅 2 只" in text
