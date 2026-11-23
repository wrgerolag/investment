"""R9：afc backtest 的样本外边界（holdout 拒绝 / 放行 / 登记）。

这里不碰真库：run_backtest 与配置加载全部打桩，测的是**判定逻辑**——
哪种用途该拒绝、放行有没有盖章、每次运行有没有进登记簿。
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from app.analysis import holdout, trials
from app.cli import app as cli_app

pytest.importorskip("fastapi")


def _result(start: date, end: date) -> SimpleNamespace:
    return SimpleNamespace(
        code="510300",
        name="沪深300ETF",
        strategy="dual-ma",
        start=start,
        end=end,
        trade_count=12,
        initial_cash=100000.0,
        final_value=110000.0,
        total_return=0.1,
        annual_return=0.08,
        max_drawdown=-0.05,
        volatility=0.12,
        sharpe=1.1,
        win_rate=0.5,
        benchmark_return=0.07,
        notes=[],
    )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """把结果、配置、日志与登记簿全部指到临时路径。"""
    log = tmp_path / "holdout_access.log"
    ledger = tmp_path / "trials.jsonl"
    monkeypatch.setattr(holdout, "ACCESS_LOG_PATH", log)
    monkeypatch.setattr(trials, "DEFAULT_TRIALS_PATH", ledger)
    monkeypatch.setattr("app.cli._settings", lambda config=None: SimpleNamespace())
    monkeypatch.setattr("app.cli._ensure_schema", lambda settings: None)
    return {"log": log, "ledger": ledger, "monkeypatch": monkeypatch}


def _invoke(env, args: list[str], start: date, end: date):
    env["monkeypatch"].setattr(
        "app.analysis.run_backtest", lambda settings, **kwargs: _result(start, end)
    )
    return CliRunner().invoke(cli_app, ["backtest", "510300", *args])


def test_explicit_window_overlapping_holdout_is_refused(env) -> None:
    out = _invoke(env, ["--start", "2025-03-01", "--end", "2025-06-30"], date(2025, 3, 1), date(2025, 6, 30))
    assert out.exit_code == 2
    assert "holdout" in out.stdout + out.stderr
    assert not env["ledger"].exists(), "被拒绝的运行不应留下试验登记"


def test_allow_holdout_stamps_access_log_and_records_param_trial(env) -> None:
    out = _invoke(
        env,
        ["--start", "2025-03-01", "--end", "2025-06-30", "--allow-holdout", "--purpose", "单次评估"],
        date(2025, 3, 1),
        date(2025, 6, 30),
    )
    assert out.exit_code == 0, out.stdout
    assert env["log"].exists() and "单次评估" in env["log"].read_text(encoding="utf-8")
    rows = trials.load_trials(env["ledger"])
    assert len(rows) == 1
    assert rows[0]["kind"] == trials.KIND_PARAM_TRIAL


def test_default_window_warns_but_runs_and_records_evaluation(env) -> None:
    out = _invoke(env, [], date(2020, 1, 2), date(2026, 11, 20))
    assert out.exit_code == 0, out.stdout
    assert "不构成样本外证据" in out.stdout
    assert not env["log"].exists(), "默认曲线展示不是调参，不该写访问日志"
    rows = trials.load_trials(env["ledger"])
    assert len(rows) == 1
    assert rows[0]["kind"] == trials.KIND_EVALUATION
