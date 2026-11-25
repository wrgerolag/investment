"""app/sim/lab.py 的离线单测。

不连 PostgreSQL、不跑真撮合：数据库走 lab._query / lab._execute 两个注入缝，
运行器走 lab._build_runner 替身，git 版本号走 lab._git_rev 替身。
"""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from typing import Any

import pytest

from app.analysis import trials
from app.config import SimAccountConfig
from app.sim import lab

EXPERIMENT_KEY = "EXP-trend-a"
WINDOW_START = date(2022, 1, 3)
WINDOW_END = date(2024, 12, 31)
DAY_COUNT = 700


def _business_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    probe = start
    while len(days) < count:
        if probe.weekday() < 5:
            days.append(probe)
        probe += timedelta(days=1)
    return days


#: 700 个工作日（2022-01-03 起），落在实验窗口内
DATES = _business_days(WINDOW_START, DAY_COUNT)


class FakeDB:
    """极简内存库：只认 lab.py 用到的那些 SQL 形状，认不出来就报错。"""

    def __init__(self) -> None:
        self.experiments: dict[str, dict[str, Any]] = {}
        self.arms: list[dict[str, Any]] = []
        self.accounts: dict[str, dict[str, Any]] = {}
        self.equity: dict[str, list[dict[str, Any]]] = {}
        self.trades: dict[str, list[dict[str, Any]]] = {}
        self.benchmark: dict[str, list[dict[str, Any]]] = {}
        self.metrics: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []

    # ---- lab 的注入缝 ----
    def query(self, settings: Any, sql: Any, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        flat = " ".join(str(sql).split())
        p = dict(params or {})
        self.calls.append(("query", flat))

        if "FROM sim_experiment e" in flat:
            limit = int(p.get("limit") or 50)
            rows = []
            for row in self.experiments.values():
                arms = [arm for arm in self.arms if arm["experiment_id"] == row["id"]]
                rows.append(
                    {
                        **row,
                        "arms": len(arms),
                        "arms_done": sum(1 for arm in arms if arm["status"] == "done"),
                        "arms_failed": sum(1 for arm in arms if arm["status"] == "failed"),
                    }
                )
            rows.sort(key=lambda item: (item.get("created_at") or "", item["id"]), reverse=True)
            return rows[:limit]
        if "FROM sim_experiment WHERE id = :experiment_id" in flat:
            row = self.experiments.get(p["experiment_id"])
            return [dict(row)] if row else []
        if "FROM sim_experiment_arm" in flat:
            if "param_hash = :param_hash" in flat:
                found = [
                    arm
                    for arm in self.arms
                    if arm["experiment_id"] == p["experiment_id"] and arm["param_hash"] == p["param_hash"]
                ]
                return [dict(arm) for arm in found]
            if "ORDER BY account_id" in flat:
                found = sorted(
                    (arm for arm in self.arms if arm["experiment_id"] == p["experiment_id"]),
                    key=lambda arm: arm["account_id"],
                )
                return [dict(arm) for arm in found]
            found = [arm for arm in self.arms if arm["account_id"] == p["account_id"]]
            return [dict(arm) for arm in found]
        if "FROM sim_account WHERE id = :account_id" in flat:
            row = self.accounts.get(p["account_id"])
            return [dict(row)] if row else []
        if "FROM sim_equity" in flat:
            rows = self.equity.get(p["account_id"], [])
            return [
                dict(row)
                for row in rows
                if p["window_start"] <= row["trade_date"] <= p["window_end"]
            ]
        if "FROM sim_trade" in flat:
            rows = self.trades.get(p["account_id"], [])
            return [
                dict(row)
                for row in rows
                if p["window_start"] <= row["trade_date"] <= p["window_end"]
            ]
        if "FROM daily_bars" in flat:
            rows = self.benchmark.get(p["code"], [])
            return [
                dict(row)
                for row in rows
                if p["window_start"] <= row["trade_date"] <= p["window_end"]
            ]
        if "FROM sim_arm_metrics" in flat:
            return [
                dict(row) for row in self.metrics.values() if row["experiment_id"] == p["experiment_id"]
            ]
        raise AssertionError(f"FakeDB 未处理的查询：{flat[:120]}")

    def execute(self, settings: Any, sql: Any, params: dict[str, Any] | None = None) -> int:
        flat = " ".join(str(sql).split())
        p = dict(params or {})
        self.calls.append(("execute", flat))

        if flat.startswith("INSERT INTO sim_experiment ("):
            self.experiments[p["experiment_id"]] = {
                "id": p["experiment_id"],
                "name": p["name"],
                "hypothesis": p["hypothesis"],
                "kpi": p["kpi"],
                "decision_rule": p["decision_rule"],
                "pool": p["pool"],
                "window_start": p["window_start"],
                "window_end": p["window_end"],
                "initial_cash": p["initial_cash"],
                "status": "draft",
                "sample_out": p["sample_out"],
                "created_at": None,
                "notes": p["notes"],
            }
            return 1
        if flat.startswith("INSERT INTO sim_experiment_arm ("):
            self.arms.append(
                {
                    "experiment_id": p["experiment_id"],
                    "account_id": p["account_id"],
                    "strategy": p["strategy"],
                    "params_json": p["params_json"],
                    "param_hash": p["param_hash"],
                    "overrides": json.loads(p["overrides"]),
                    "status": "pending",
                    "fail_reason": None,
                }
            )
            return 1
        if flat.startswith("INSERT INTO sim_account ("):
            self.accounts[p["id"]] = {
                "id": p["id"],
                "name": p["name"],
                "kind": "experiment",
                "strategy": p["strategy"],
                "status": "active",
                "initial_cash": p["initial_cash"],
                "cash": p["initial_cash"],
            }
            return 1
        if flat.startswith("UPDATE sim_experiment_arm SET"):
            for arm in self.arms:
                if arm["experiment_id"] == p["experiment_id"] and arm["account_id"] == p["account_id"]:
                    arm["status"] = p["status"]
                    arm["fail_reason"] = p["fail_reason"]
                    return 1
            return 0
        if flat.startswith("UPDATE sim_experiment SET status"):
            self.experiments[p["experiment_id"]]["status"] = p["status"]
            return 1
        if flat.startswith("INSERT INTO sim_arm_metrics ("):
            self.metrics[p["account_id"]] = {**p, "computed_at": None}
            return 1
        raise AssertionError(f"FakeDB 未处理的写入：{flat[:120]}")


class _DummyReport:
    def __init__(self, account_id: str) -> None:
        self.account_id = account_id

    def to_dict(self) -> dict[str, Any]:
        return {"mode": "backtest", "reports": [{"account_id": self.account_id}], "notes": []}


class RunnerRecorder:
    """lab._build_runner 的替身：记录每次调用，可按账户注入失败。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_ids: set[str] = set()

    def build(self, settings: Any) -> Any:
        recorder = self
        account = settings.simulation.accounts[0]
        advice = settings.simulation.advice_follow
        news = settings.simulation.news_event_account

        class _Runner:
            def run_backtest(self, *, start: date, end: date, persist: bool = True, reset: bool = False) -> Any:
                recorder.calls.append(
                    {
                        "account_id": account.id,
                        "start": start,
                        "end": end,
                        "persist": persist,
                        "reset": reset,
                        "n_accounts": len(settings.simulation.accounts),
                        "advice_enabled": bool(advice.enabled),
                        "news_event_id": getattr(news, "id", None),
                    }
                )
                if account.id in recorder.fail_ids:
                    raise RuntimeError("撮合炸了")
                return _DummyReport(account.id)

        return _Runner()


@pytest.fixture()
def env(settings, monkeypatch, tmp_path):
    """假库 + 假运行器；两个 fixture 注入和 git 版本号全部替身。

    登记簿也要指到临时目录：实验臂现在会写 trials.jsonl，若不隔离，跑一次测试
    就会往仓库的 data/trials.jsonl 里塞假记录，污染真实的族规模统计。
    """
    db = FakeDB()
    recorder = RunnerRecorder()
    monkeypatch.setattr(lab, "_query", db.query)
    monkeypatch.setattr(lab, "_execute", db.execute)
    monkeypatch.setattr(lab, "_git_rev", lambda: "deadbee")
    monkeypatch.setattr(lab, "_build_runner", recorder.build)
    trials_path = tmp_path / "trials.jsonl"
    monkeypatch.setattr(trials, "DEFAULT_TRIALS_PATH", trials_path)
    db.trials_path = trials_path
    return db, recorder


def _spec(**overrides: Any) -> lab.ExperimentSpec:
    base: dict[str, Any] = {
        "key": EXPERIMENT_KEY,
        "name": "趋势参数实验 A",
        "strategy": "trend-follow",
        "universe": ["510300", "510500"],
        "params": {"lookback": 20},
        "start": WINDOW_START.isoformat(),
        "end": WINDOW_END.isoformat(),
        "notes": "只做预登记，不改生产配置",
    }
    base.update(overrides)
    return lab.ExperimentSpec(**base)


def _seed_curves(
    db: FakeDB,
    account_ids: list[str],
    *,
    drop_tail: dict[str, int] | None = None,
    benchmark_code: str = "000300",
) -> None:
    """造一条合成基准 + 每个臂一条合成绩效曲线（确定性，不联网、不撮合）。"""
    drop = drop_tail or {}
    if benchmark_code:
        value = 4000.0
        for index, day in enumerate(DATES):
            value *= 1.0 + 0.0002 + 0.004 * math.sin(index * 0.5)
            db.benchmark.setdefault(benchmark_code, []).append(
                {"trade_date": day, "close": round(value, 6)}
            )
    for arm_index, account_id in enumerate(account_ids):
        mu = 0.0002 + 0.0006 * arm_index
        equity = 20000.0
        rows: list[dict[str, Any]] = []
        for index, day in enumerate(DATES):
            equity *= 1.0 + mu + 0.011 * math.sin(index * 0.7) + 0.004 * math.cos(index * 1.3)
            rows.append(
                {"trade_date": day, "equity": round(equity, 6), "cash": round(equity * 0.5, 6)}
            )
        if drop.get(account_id):
            rows = rows[: -drop[account_id]]
        db.equity[account_id] = rows


# ---------------------------------------------------------------------------
# 列表
# ---------------------------------------------------------------------------


def test_list_experiments_aggregates_arm_progress(env, settings):
    db, _ = env
    lab.create_experiment(settings, _spec())
    lab.add_arm(settings, EXPERIMENT_KEY, {})
    lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": 30})
    db.arms[0]["status"] = "done"
    db.arms[1]["status"] = "failed"

    out = lab.list_experiments(settings, limit=10)

    assert out["total"] == 1
    assert out["limit"] == 10
    item = out["items"][0]
    assert item["experiment_id"] == EXPERIMENT_KEY
    assert item["arms"] == 2
    assert item["arms_done"] == 1
    assert item["arms_failed"] == 1
    assert item["window_start"] == WINDOW_START.isoformat()
    assert item["window_end"] == WINDOW_END.isoformat()
    assert item["initial_cash"] == pytest.approx(20000.0)
    assert item["sample_out"] is False
    assert item["status"] == "draft"


def test_list_experiments_clamps_limit(env, settings):
    _db, _ = env
    lab.create_experiment(settings, _spec())

    assert lab.list_experiments(settings, limit=0)["limit"] == 1
    assert lab.list_experiments(settings, limit=10_000)["limit"] == 200


# ---------------------------------------------------------------------------
# 登记
# ---------------------------------------------------------------------------


def test_create_writes_preregistration(env, settings):
    db, _ = env
    out = lab.create_experiment(settings, _spec())

    assert out["experiment_id"] == EXPERIMENT_KEY
    row = db.experiments[EXPERIMENT_KEY]
    assert row["status"] == "draft"
    assert row["pool"] == "codes"
    assert row["window_start"] == WINDOW_START
    assert row["window_end"] == WINDOW_END
    assert row["initial_cash"] == pytest.approx(20000.0)
    assert row["sample_out"] is False  # 2022-01 ~ 2024-12 不碰 holdout（2025-01 起）
    assert row["kpi"] == lab.DEFAULT_KPI
    assert row["decision_rule"] == lab.DEFAULT_DECISION_RULE

    spec = lab._decode_spec(row["notes"])
    assert spec["strategy"] == "trend-follow"
    assert spec["universe"] == ["510300", "510500"]
    assert spec["params"] == {"lookback": 20}
    assert spec["git_rev"] == "deadbee"
    assert "只做预登记" in row["notes"]

    with pytest.raises(ValueError, match="已存在"):
        lab.create_experiment(settings, _spec())


@pytest.mark.parametrize(
    "overrides",
    [
        {"key": ""},
        {"strategy": "   "},
        {"end": "2021-01-01"},
        {"initial_cash": 0.0},
    ],
)
def test_create_rejects_bad_spec(env, settings, overrides):
    with pytest.raises(ValueError):
        lab.create_experiment(settings, _spec(**overrides))


def test_create_defaults_initial_cash_from_settings(env, settings):
    db, _ = env
    lab.create_experiment(settings, _spec())
    assert db.experiments[EXPERIMENT_KEY]["initial_cash"] == pytest.approx(
        settings.simulation.cash_per_strategy
    )


# ---------------------------------------------------------------------------
# 加臂
# ---------------------------------------------------------------------------


def test_add_arm_dedupes_by_param_hash(env, settings):
    db, _ = env
    lab.create_experiment(settings, _spec())

    expected_hash = trials.param_hash({"lookback": 20})
    first = lab.add_arm(settings, EXPERIMENT_KEY, {})
    assert first["param_hash"] == expected_hash
    assert first["param_hash"] == trials.param_hash(first["params"])
    assert first["account_id"] == f"EXP-trend-a-{expected_hash[:8]}"
    assert not first["account_id"].startswith("EXP-EXP-")
    assert db.accounts[first["account_id"]]["kind"] == "experiment"
    assert db.accounts[first["account_id"]]["status"] == "active"

    with pytest.raises(ValueError, match="重跑"):
        lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": 20})

    second = lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": 30})
    assert second["param_hash"] == trials.param_hash({"lookback": 30})
    assert second["account_id"] != first["account_id"]
    assert len(db.arms) == 2
    assert len(db.accounts) == 2


def test_add_arm_merges_experiment_defaults(env, settings):
    db, _ = env
    lab.create_experiment(settings, _spec(params={"lookback": 20, "band": 0.02}))
    arm = lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": 40})
    assert arm["params"] == {"lookback": 40, "band": 0.02}
    assert arm["overrides"] == {"params": {"lookback": 40}}
    assert db.arms[0]["params_json"] == lab._json_dumps({"lookback": 40, "band": 0.02})


def test_add_arm_rejects_account_taken_by_other_experiment(env, settings):
    db, _ = env
    # 两个实验 id 只差 EXP- 前缀，拼出来的账户 id 相同 → 第二个必须被拒绝
    lab.create_experiment(settings, _spec(key="EXP-trend-a"))
    lab.add_arm(settings, "EXP-trend-a", {})
    lab.create_experiment(settings, _spec(key="trend-a"))
    with pytest.raises(ValueError, match="占用"):
        lab.add_arm(settings, "trend-a", {})
    assert len(db.accounts) == 1


def test_add_arm_rejects_missing_experiment(env, settings):
    with pytest.raises(ValueError, match="实验不存在"):
        lab.add_arm(settings, "EXP-nope", {})


# ---------------------------------------------------------------------------
# 运行
# ---------------------------------------------------------------------------


def test_run_replays_arms_with_clipped_settings(env, settings):
    db, recorder = env
    settings.simulation.advice_follow.enabled = True
    settings.simulation.news_event_account = SimAccountConfig(id="D-news", strategy="news-event")
    lab.create_experiment(settings, _spec())
    lab.add_arm(settings, EXPERIMENT_KEY, {})
    lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": 30})

    out = lab.run_experiment(settings, EXPERIMENT_KEY)

    assert out["n_ran"] == 2
    assert out["n_failed"] == 0
    assert out["stopped_by"] is None
    assert out["status"] == "done"
    assert db.experiments[EXPERIMENT_KEY]["status"] == "done"
    assert all(arm["status"] == "done" for arm in db.arms)
    assert len(recorder.calls) == 2

    for call in recorder.calls:
        assert call["start"] == WINDOW_START
        assert call["end"] == WINDOW_END
        assert call["persist"] is True
        assert call["reset"] is True
        # 生产 C/E/D 账户一个都不能被带进实验运行（否则 reset 会清空生产历史）
        assert call["n_accounts"] == 1
        assert call["advice_enabled"] is False
        assert call["news_event_id"] is None
    assert {call["account_id"] for call in recorder.calls} == {arm["account_id"] for arm in db.arms}


def test_run_registers_each_done_arm_in_trials(env, settings):
    """跑通的臂必须进登记簿：族规模统计不能因为「实验没记录」而漏项。"""
    db, _ = env
    lab.create_experiment(settings, _spec())
    lab.add_arm(settings, EXPERIMENT_KEY, {})
    lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": 30})

    lab.run_experiment(settings, EXPERIMENT_KEY)

    rows = trials.load_trials(db.trials_path)
    assert len(rows) == 2, "每个跑通的臂应登记一条"
    assert {row["kind"] for row in rows} == {trials.KIND_SIM_EXPERIMENT}
    assert {row["account"] for row in rows} == {arm["account_id"] for arm in db.arms}
    assert all(row["script"] == "afc sim-lab run" for row in rows)


def test_run_skips_arm_failures_in_trials(env, settings):
    """失败的臂不登记：它没产生可比较的绩效，登记只会平白抬高族规模。"""
    db, recorder = env
    lab.create_experiment(settings, _spec())
    lab.add_arm(settings, EXPERIMENT_KEY, {})
    arm = db.arms[0]
    recorder.fail_ids.add(arm["account_id"])

    out = lab.run_experiment(settings, EXPERIMENT_KEY)

    assert out["n_failed"] == 1
    assert trials.load_trials(db.trials_path) == []


def test_run_without_arms_does_nothing(env, settings):
    db, recorder = env
    lab.create_experiment(settings, _spec())
    out = lab.run_experiment(settings, EXPERIMENT_KEY)
    assert out["n_ran"] == 0
    assert out["n_skipped"] == 0
    assert out["status"] == "draft"
    assert recorder.calls == []
    assert any("还没有臂" in note for note in out["notes"])


def test_run_is_idempotent_for_done_arms(env, settings):
    db, recorder = env
    lab.create_experiment(settings, _spec())
    lab.add_arm(settings, EXPERIMENT_KEY, {})

    lab.run_experiment(settings, EXPERIMENT_KEY)
    again = lab.run_experiment(settings, EXPERIMENT_KEY)

    assert again["n_ran"] == 0
    assert again["n_skipped"] == 1
    assert again["status"] == "done"
    assert len(recorder.calls) == 1  # 第二次没有再跑


def test_run_stops_on_max_arms_budget(env, settings):
    db, recorder = env
    lab.create_experiment(settings, _spec())
    for lookback in (10, 20, 30):
        lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": lookback})

    out = lab.run_experiment(settings, EXPERIMENT_KEY, max_arms=1)

    assert out["stopped_by"] == "budget_max_arms"
    assert out["n_ran"] == 1
    assert out["n_skipped"] == 2
    assert out["status"] == "aborted"
    assert db.experiments[EXPERIMENT_KEY]["status"] == "aborted"
    assert len(recorder.calls) == 1
    statuses = sorted(arm["status"] for arm in db.arms)
    assert statuses == ["done", "skipped", "skipped"]
    assert all("max_arms" in arm["fail_reason"] for arm in db.arms if arm["status"] == "skipped")

    # 再跑一轮：已 done 的不重跑，预算只数本轮实际运行的臂
    again = lab.run_experiment(settings, EXPERIMENT_KEY, max_arms=1)
    assert again["n_ran"] == 1
    assert again["n_skipped"] == 2
    assert len(recorder.calls) == 2
    assert sorted(arm["status"] for arm in db.arms) == ["done", "done", "skipped"]


def test_run_stops_on_max_seconds_budget(env, settings):
    db, recorder = env
    lab.create_experiment(settings, _spec())
    lab.add_arm(settings, EXPERIMENT_KEY, {})

    out = lab.run_experiment(settings, EXPERIMENT_KEY, max_seconds=0)

    assert out["stopped_by"] == "budget_max_seconds"
    assert out["n_ran"] == 0
    assert out["n_skipped"] == 1
    assert recorder.calls == []
    assert db.arms[0]["status"] == "skipped"
    assert db.experiments[EXPERIMENT_KEY]["status"] == "aborted"


def test_single_arm_failure_does_not_abort_round(env, settings):
    db, recorder = env
    lab.create_experiment(settings, _spec())
    arms = [lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": lb}) for lb in (10, 20, 30)]
    recorder.fail_ids = {arms[1]["account_id"]}

    out = lab.run_experiment(settings, EXPERIMENT_KEY)

    assert out["n_ran"] == 3
    assert out["n_failed"] == 1
    assert out["stopped_by"] is None
    assert out["status"] == "running"
    assert db.experiments[EXPERIMENT_KEY]["status"] == "running"
    assert len(recorder.calls) == 3

    statuses = {arm["account_id"]: arm["status"] for arm in db.arms}
    assert statuses[arms[0]["account_id"]] == "done"
    assert statuses[arms[1]["account_id"]] == "failed"
    assert statuses[arms[2]["account_id"]] == "done"
    failed = next(arm for arm in db.arms if arm["account_id"] == arms[1]["account_id"])
    assert "RuntimeError" in failed["fail_reason"]
    assert "撮合炸了" in failed["fail_reason"]


def test_fail_fast_stops_remaining_arms(env, settings):
    db, recorder = env
    lab.create_experiment(settings, _spec())
    arms = [lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": lb}) for lb in (10, 20, 30)]
    recorder.fail_ids = {arms[0]["account_id"]}

    out = lab.run_experiment(settings, EXPERIMENT_KEY, fail_fast=True)

    assert out["stopped_by"] == "fail_fast"
    assert out["n_ran"] == 1
    assert out["n_skipped"] == 2
    assert out["status"] == "aborted"
    assert len(recorder.calls) == 1
    assert sorted(arm["status"] for arm in db.arms) == ["failed", "skipped", "skipped"]


# ---------------------------------------------------------------------------
# 评估
# ---------------------------------------------------------------------------


def test_evaluate_dsr_family_size_includes_historical_trials(env, settings, monkeypatch):
    db, _ = env
    lab.create_experiment(settings, _spec())
    arms = [lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": lb}) for lb in (10, 20, 30)]
    for arm in db.arms:
        arm["status"] = "done"
    _seed_curves(db, [arm["account_id"] for arm in arms], drop_tail={arms[1]["account_id"]: 5})

    monkeypatch.setattr(lab, "_historical_trial_count", lambda: 12)
    small = lab.evaluate_experiment(settings, EXPERIMENT_KEY)
    monkeypatch.setattr(lab, "_historical_trial_count", lambda: 1000)
    large = lab.evaluate_experiment(settings, EXPERIMENT_KEY)

    assert small["summary"]["n_historical_trials"] == 12
    assert small["summary"]["family_size"] == 12 + 3
    assert large["summary"]["family_size"] == 1000 + 3
    assert small["summary"]["n_evaluated"] == 3
    assert small["summary"]["sharpe_sd"] > 0
    assert small["summary"]["dsr_threshold"] == lab.admission.ACCEPT_DSR

    small_by_arm = {row["account_id"]: row for row in small["arms"]}
    large_by_arm = {row["account_id"]: row for row in large["arms"]}
    assert small["summary"]["n_dsr_applicable"] == 0
    assert small["summary"]["mean_dsr"] is None
    for account_id, row in small_by_arm.items():
        assert row["evaluated"] is True
        assert row["metrics_written"] is True
        # 700 个交易日 ≈ 2.78 年 < 5 年：按口径修正，DSR 不适用但要给出 PSR 与理论上限
        assert row["dsr"] is None
        assert row["dsr_applicable"] is False
        assert 0.0 <= row["psr"] <= 1.0
        assert row["max_dsr"] is not None and row["max_dsr"] < 1.0
        assert "DSR 不适用" in " ".join(row["reasons"])
        # family_size 变大 → 噪声基准 sr0 抬高（DSR 不适用时 sr0 仍然可比较）
        assert row["sr0"] < large_by_arm[account_id]["sr0"]

    dropped = small_by_arm[arms[1]["account_id"]]
    assert dropped["days"] == DAY_COUNT - 5
    assert dropped["gap_days"] == 5
    assert dropped["benchmark_return"] is not None
    assert small["summary"]["benchmark_code"] == "000300"

    row = db.metrics[arms[0]["account_id"]]
    assert row["experiment_id"] == EXPERIMENT_KEY
    assert row["window_start"] == WINDOW_START
    assert row["window_end"] == WINDOW_END
    assert row["total_return"] is not None
    # 第二次评估（family_size=1003）覆盖了第一次写入的行
    assert row["dsr"] == large_by_arm[arms[0]["account_id"]]["dsr"]


def test_evaluate_falls_back_to_alt_benchmark(env, settings, monkeypatch):
    db, _ = env
    monkeypatch.setattr(lab, "_historical_trial_count", lambda: 0)
    lab.create_experiment(settings, _spec())
    arm = lab.add_arm(settings, EXPERIMENT_KEY, {})
    for item in db.arms:
        item["status"] = "done"
    _seed_curves(db, [arm["account_id"]], benchmark_code="000905")

    out = lab.evaluate_experiment(settings, EXPERIMENT_KEY)

    assert out["summary"]["benchmark_code"] == "000905"
    assert out["arms"][0]["benchmark_return"] is not None
    assert out["arms"][0]["excess_return"] is not None


def test_evaluate_without_benchmark_keeps_none(env, settings, monkeypatch):
    db, _ = env
    monkeypatch.setattr(lab, "_historical_trial_count", lambda: 0)
    lab.create_experiment(settings, _spec())
    arm = lab.add_arm(settings, EXPERIMENT_KEY, {})
    for item in db.arms:
        item["status"] = "done"
    _seed_curves(db, [arm["account_id"]], benchmark_code="")

    out = lab.evaluate_experiment(settings, EXPERIMENT_KEY)

    assert out["summary"]["benchmark_code"] is None
    assert out["summary"]["n_benchmark_missing"] == 1
    assert out["summary"]["mean_excess_return"] is None
    assert out["arms"][0]["benchmark_return"] is None
    assert out["arms"][0]["excess_return"] is None
    assert out["arms"][0]["gap_days"] is None
    assert out["arms"][0]["metrics_written"] is True


def test_evaluate_skips_non_done_arms(env, settings, monkeypatch):
    db, _ = env
    monkeypatch.setattr(lab, "_historical_trial_count", lambda: 0)
    lab.create_experiment(settings, _spec())
    done_arm = lab.add_arm(settings, EXPERIMENT_KEY, {})
    pending_arm = lab.add_arm(settings, EXPERIMENT_KEY, {"lookback": 40})
    db.arms[0]["status"] = "done"
    _seed_curves(db, [done_arm["account_id"]])

    out = lab.evaluate_experiment(settings, EXPERIMENT_KEY)

    assert out["summary"]["n_evaluated"] == 1
    pending = next(row for row in out["arms"] if row["account_id"] == pending_arm["account_id"])
    assert pending["evaluated"] is False
    assert pending["metrics_written"] is False
    assert "pending" in pending["reason"]
    assert pending_arm["account_id"] not in db.metrics


# ---------------------------------------------------------------------------
# 只读快照
# ---------------------------------------------------------------------------


def test_show_is_read_only(env, settings, monkeypatch):
    db, _ = env
    monkeypatch.setattr(lab, "_historical_trial_count", lambda: 0)
    lab.create_experiment(settings, _spec())
    arm = lab.add_arm(settings, EXPERIMENT_KEY, {})
    for item in db.arms:
        item["status"] = "done"
    _seed_curves(db, [arm["account_id"]])
    lab.evaluate_experiment(settings, EXPERIMENT_KEY)

    before = sum(1 for kind, _ in db.calls if kind == "execute")
    view = lab.show_experiment(settings, EXPERIMENT_KEY)
    after = sum(1 for kind, _ in db.calls if kind == "execute")

    assert before == after  # show 不写任何表
    assert view["experiment"]["spec"]["strategy"] == "trend-follow"
    assert view["experiment"]["spec"]["params"] == {"lookback": 20}
    assert "__spec__" not in view["experiment"]["notes"]
    assert view["experiment"]["notes"] == "只做预登记，不改生产配置"
    assert view["summary"]["n_arms"] == 1
    assert view["summary"]["n_with_metrics"] == 1
    assert len(view["arms"][0]["equity"]) == DAY_COUNT
    assert view["arms"][0]["equity"][0]["date"] == DATES[0].isoformat()
    assert view["arms"][0]["metrics"]["dsr"] == db.metrics[arm["account_id"]]["dsr"]


def test_show_missing_experiment_raises(env, settings):
    with pytest.raises(ValueError, match="实验不存在"):
        lab.show_experiment(settings, "EXP-nope")
