"""自动化编排层（`app.automation`）：只测判据与文案，不碰数据库/网络。

`plan()` 是"现在缺什么"的唯一判据来源，`digest()` 是"还剩什么要人做"的唯一出处，
所以这里把它依赖的七个探测函数全部替换掉，纯粹验证逻辑分支。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import automation as auto

DAY = date(2026, 11, 20)


def _fresh(**sources: Any) -> dict[str, Any]:
    """构造 check_freshness().to_dict() 的形状：整体 level 取"最差的那个源"。"""
    merged = {
        "行情": {"date": str(DAY), "lag": 0, "level": "ok"},
        "收益快照": {"date": str(DAY), "lag": 0, "level": "ok"},
        "基金净值": {"date": str(DAY), "lag": 0, "level": "ok"},
        "同类排名": {"date": str(DAY), "lag": 0, "level": "ok"},
        **sources,
    }
    lag = max(int(info.get("lag") or 0) for info in merged.values())
    return {
        "level": "stale" if lag else "ok",
        "lag_trading_days": lag,
        "message": "" if not lag else "数据新鲜度告警",
        "sources": merged,
    }


def _patch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fresh: dict[str, Any] | None = None,
    bars: date | None = DAY,
    score: date | None = DAY,
    report: date | None = DAY,
    sim: date | None = DAY,
    paper: dict[str, Any] | None = None,
    due: tuple[bool, str] = (False, "股票：今日已生成；基金：按周更新即可"),
    overdue: int | None = 0,
    panel_age: float | None = 0.5,
    board: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把 `plan()` 依赖的七个探测函数全部换成固定值。"""
    fresh = _fresh() if fresh is None else fresh
    paper = {"lag_trading_days": 0, "pending_trading_days": 0, "note": ""} if paper is None else paper
    board = {"exists": True, "generated_at": "2026-11-23T08:00:00", "today": True} if board is None else board

    max_day = {  # 表名白名单里只有这几张，按表返回不同水位
        "daily_bars": bars,
        "market_score": score,
        "daily_reports": report,
        "signals": bars,
        "sim_equity": sim,
    }
    monkeypatch.setattr(auto, "_freshness", lambda settings: fresh)
    monkeypatch.setattr(auto, "_max_day", lambda settings, table: max_day.get(table))
    monkeypatch.setattr(auto, "_paper_status", lambda settings: paper)
    monkeypatch.setattr(auto, "_plan_due", lambda settings, day: due)
    monkeypatch.setattr(auto, "_pending_overdue", lambda settings: overdue)
    monkeypatch.setattr(auto, "panel_age_days", lambda path=None, *, now=None: panel_age)
    monkeypatch.setattr(auto, "_leaderboard_info", lambda now=None: board)
    return {"fresh": fresh, "paper": paper, "board": board}


def _stages(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["key"]: item for item in payload["stages"]}


# ---------------------------------------------------------------------------
# plan：七行水位
# ---------------------------------------------------------------------------


def test_plan_all_green_has_no_human_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch)

    payload = auto.plan(object())

    assert [item["key"] for item in payload["stages"]] == [
        "data",
        "analysis",
        "sim",
        "paper",
        "plan",
        "baseline",
        "leaderboard",
    ]
    assert all(item["done"] for item in payload["stages"])
    assert payload["human_actions"] == []
    assert payload["as_of"]


def test_plan_ranking_only_lag_points_at_deep_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """只有「同类排名」落后时，不能笼统说"行情没追平"——那是两小时的活。"""
    _patch(
        monkeypatch,
        fresh=_fresh(同类排名={"date": "2026-11-18", "lag": 2, "level": "stale"}),
    )

    payload = auto.plan(object())
    data = _stages(payload)["data"]

    assert data["done"] is False
    assert "同类排名" in data["detail"]
    assert "--deep" in data["human"]
    assert "联网后重跑" not in data["human"]


def test_plan_quote_lag_asks_for_network_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, fresh=_fresh(行情={"date": "2026-11-18", "lag": 2, "level": "stale"}))

    payload = auto.plan(object())
    data = _stages(payload)["data"]

    assert data["done"] is False
    assert "联网后重跑" in data["human"]
    assert "--deep" not in data["human"]


def test_plan_analysis_needs_both_score_and_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """评分到位但日报落后 = "评分成功、日报失败"，仍是没补齐。"""
    _patch(monkeypatch, report=date(2026, 11, 18))

    payload = auto.plan(object())
    analysis = _stages(payload)["analysis"]

    assert analysis["done"] is False
    assert "日报落后" in analysis["detail"]


def test_plan_flags_paper_lag_and_sim_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, paper={"lag_trading_days": 2, "pending_trading_days": 2, "note": ""}, sim=date(2026, 11, 18))

    payload = auto.plan(object())
    stages = _stages(payload)

    assert stages["paper"]["done"] is False
    assert "落后 2 个交易日" in stages["paper"]["detail"]
    assert stages["sim"]["done"] is False
    assert "行情已到 2026-11-20" in stages["sim"]["detail"]


def test_plan_due_plan_says_auto_will_cover_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, due=(True, "股票：上次生成于 2026-11-18"))

    payload = auto.plan(object())
    plan_stage = _stages(payload)["plan"]

    assert plan_stage["done"] is False
    assert "自动补" in plan_stage["human"]


def test_plan_baseline_missing_and_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, panel_age=None)
    missing = _stages(auto.plan(object()))["baseline"]
    assert missing["done"] is False
    assert missing["detail"] == "还没有基准盘"

    _patch(monkeypatch, panel_age=auto.BASELINE_MAX_AGE_DAYS + 2)
    stale = _stages(auto.plan(object()))["baseline"]
    assert stale["done"] is False
    assert "该重算" in stale["human"]


def test_plan_leaderboard_states(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, board={"exists": False, "generated_at": None, "today": False})
    absent = _stages(auto.plan(object()))["leaderboard"]
    assert absent["done"] is False
    assert absent["detail"] == "还没有赛马榜"

    _patch(monkeypatch, board={"exists": True, "generated_at": "2026-11-21T13:00:00", "today": False})
    stale = _stages(auto.plan(object()))["leaderboard"]
    assert stale["done"] is False
    assert "上次生成于 2026-11-21" in stale["detail"]


def test_plan_overdue_plans_become_the_last_human_action(monkeypatch: pytest.MonkeyPatch) -> None:
    """过期未标记的计划是程序补不了的，必须排在人清单最后一条。"""
    _patch(monkeypatch, overdue=16)

    payload = auto.plan(object())

    assert payload["pending_overdue"] == 16
    assert payload["human_actions"]
    assert "16 条计划已过期" in payload["human_actions"][-1]
    assert "已执行 / 已放弃" in payload["human_actions"][-1]


# ---------------------------------------------------------------------------
# 基准盘年龄
# ---------------------------------------------------------------------------


def _panel(path: Path, *, generated_at: str | None) -> Path:
    payload: dict[str, Any] = {"generated_at": generated_at, "rows": [], "summary": {}}
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_panel_age_days_reads_generated_at(tmp_path: Path) -> None:
    now = datetime(2026, 11, 23, 12, 0, 0)
    path = _panel(tmp_path / "panel.json", generated_at="2026-11-21T12:00:00")

    assert auto.panel_age_days(path, now=now) == pytest.approx(2.0)
    assert auto.baseline_stale(path, now=now) is False


def test_baseline_stale_boundary(tmp_path: Path) -> None:
    now = datetime(2026, 11, 23, 12, 0, 0)
    old = _panel(tmp_path / "old.json", generated_at="2026-11-15T12:00:00")
    edge = _panel(tmp_path / "edge.json", generated_at="2026-11-16T12:00:00")

    assert auto.baseline_stale(old, now=now) is True
    assert auto.baseline_stale(edge, now=now) is False  # 正好 7 天：还没过期


def test_panel_age_days_falls_back_to_mtime_and_handles_missing(tmp_path: Path) -> None:
    now = datetime(2026, 11, 23, 12, 0, 0)
    path = _panel(tmp_path / "no-ts.json", generated_at=None)

    age = auto.panel_age_days(path, now=now)
    assert age is not None  # 没有时间戳就退回文件修改时间，宁可认为它旧了

    assert auto.panel_age_days(tmp_path / "missing.json", now=now) is None
    assert auto.baseline_stale(tmp_path / "missing.json", now=now) is True

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert auto.panel_age_days(broken, now=now) is None


# ---------------------------------------------------------------------------
# digest / AutomationSummary
# ---------------------------------------------------------------------------


def test_digest_success_lists_every_step() -> None:
    result = {
        "ok": True,
        "steps": [
            {"label": "对齐：行情/消息面", "ok": True, "seconds": 24.0},
            {"label": "收尾：台账对账/赛马榜", "ok": True, "seconds": 0.4},
        ],
        "human_actions": ["排名快照落后：`afc auto --deep`"],
    }

    lines = auto.digest(result)

    assert lines[0].startswith("✅ 补齐完成：")
    assert "24.0s" in lines[0]
    assert "需要你动手的（程序补不了）：" in lines
    assert lines[-1].strip().startswith("1. 排名快照落后")


def test_digest_reports_failed_step_and_clean_run() -> None:
    failed = auto.digest(
        {
            "ok": True,
            "steps": [{"label": "收尾：台账对账", "ok": False, "detail": "数据库连接失败"}],
            "human_actions": [],
        }
    )
    assert failed[0].startswith("⚠️ 收尾：台账对账 失败：数据库连接失败")
    assert any("没有需要你动手的步骤" in line for line in failed)

    clean = auto.digest({"ok": True, "steps": [], "human_actions": []})
    assert any("没有需要你动手的步骤" in line for line in clean)


def test_digest_when_not_run_says_why() -> None:
    lines = auto.digest({"ok": False, "reason": "另一个进程正在补齐（咨询锁被占用）", "steps": []})

    assert lines == ["❌ 这次没跑：另一个进程正在补齐（咨询锁被占用）"]


def test_automation_summary_of_result() -> None:
    summary = auto.AutomationSummary.of(
        {
            "ok": True,
            "steps": [{"label": "对齐", "ok": True, "seconds": 1.0}],
            "human_actions": ["a", "b"],
        }
    )

    assert summary.ok is True
    assert summary.headline.startswith("✅ 补齐完成")
    assert summary.human_actions == ("a", "b")


# ---------------------------------------------------------------------------
# run：抢不到锁就直接退出（不排队）
# ---------------------------------------------------------------------------


class _NoLock:
    def __init__(self, settings: Any) -> None:
        pass

    def acquire(self) -> tuple[bool, str]:
        return False, "另一个进程正在补齐（咨询锁被占用）"

    def release(self) -> None:  # pragma: no cover - 抢失败时不会被调用
        raise AssertionError("抢失败不该 release")


def test_run_returns_immediately_when_lock_is_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch)
    monkeypatch.setattr(auto, "_AutoLock", _NoLock)
    # 抢失败时不该跑任何补齐步骤
    monkeypatch.setattr(auto, "_align", lambda settings, allow_network: pytest.fail("不该执行补齐"))
    monkeypatch.setattr(auto, "extras", lambda settings: pytest.fail("不该执行收尾"))

    result = auto.run(object())

    assert result["ok"] is False
    assert result["reason"]
    assert result["steps"] == []
    assert result["state_path"] == ""
    assert result["plan"]["stages"]  # 仍然回报当前水位


def test_run_writes_state_and_replans(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch(monkeypatch)
    monkeypatch.setattr(auto, "_AutoLock", _OpenLock)
    monkeypatch.setattr(auto, "_align", lambda settings, allow_network: {"状态": "已是最新"})
    monkeypatch.setattr(auto, "extras", lambda settings: {"台账对账": "记录 12 条"})
    monkeypatch.setattr(auto, "_write_state", lambda result, path=None: str(tmp_path / "state.json"))

    result = auto.run(object())

    assert result["ok"] is True
    assert [step["label"] for step in result["steps"]] == [
        "对齐：行情/消息面/评分/模拟仓/纸面快照/计划",
        "收尾：台账对账/赛马榜/基准盘",
    ]
    assert all(step["ok"] for step in result["steps"])
    assert result["state_path"].endswith("state.json")
    assert result["seconds"] >= 0


class _OpenLock:
    def __init__(self, settings: Any) -> None:
        self.released = False

    def acquire(self) -> tuple[bool, str]:
        return True, "ok"

    def release(self) -> None:
        self.released = True


def test_run_releases_lock_even_when_a_step_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """某一步抛异常也必须放掉咨询锁，否则下次登录补不了。"""
    _patch(monkeypatch)
    lock = _OpenLock(None)
    monkeypatch.setattr(auto, "_AutoLock", lambda settings: lock)

    def boom(settings: Any, allow_network: bool) -> Any:
        raise RuntimeError("同步炸了")

    monkeypatch.setattr(auto, "_align", boom)
    monkeypatch.setattr(auto, "extras", lambda settings: {})
    monkeypatch.setattr(auto, "_write_state", lambda result, path=None: "")

    result = auto.run(object())

    assert lock.released is True
    assert result["ok"] is True  # 单步失败不阻断整体流程，如实记在 steps 里
    assert result["steps"][0]["ok"] is False
    assert "同步炸了" in result["steps"][0]["detail"]


def test_load_state_roundtrip(tmp_path: Path) -> None:
    assert auto.load_state(tmp_path / "nope.json") is None

    path = tmp_path / "state.json"
    path.write_text(json.dumps({"ok": True}, ensure_ascii=False), encoding="utf-8")
    assert auto.load_state(path) == {"ok": True}


def test_leaderboard_info_marks_today(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "leaderboard.json"
    monkeypatch.setattr(auto, "LEADERBOARD_PATH", path)

    assert auto._leaderboard_info()["exists"] is False

    now = datetime.now()
    path.write_text(json.dumps({"generated_at": now.isoformat()}), encoding="utf-8")
    info = auto._leaderboard_info(now)
    assert info["exists"] is True
    assert info["today"] is True

    yesterday = now - timedelta(days=1)
    path.write_text(json.dumps({"generated_at": yesterday.isoformat()}), encoding="utf-8")
    assert auto._leaderboard_info(now)["today"] is False


# ---------------------------------------------------------------------------
# 控制台输出：cp936 管道不能因为 emoji 崩掉
# ---------------------------------------------------------------------------


def test_print_auto_plan_survives_cp936_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    """`afc auto > log.txt` 时 stdout 是 cp936 管道，✅/⏳ 会抛 UnicodeEncodeError。"""
    import io
    import sys

    from app import cli

    raw = io.BytesIO()
    pipe = io.TextIOWrapper(raw, encoding="cp936", errors="strict", newline="")
    monkeypatch.setattr(sys, "stdout", pipe)

    cli._print_auto_plan(
        {
            "as_of": "2026-11-23",
            "stages": [
                {"key": "data", "label": "行情与评分输入", "done": True, "detail": "已追平"},
                {"key": "plan", "label": "交易计划", "done": False, "detail": "该更新了"},
            ],
            "human_actions": ["有 3 条计划已过期或尚未标记"],
        }
    )
    pipe.flush()

    text = raw.getvalue().decode("cp936")
    assert "行情与评分输入" in text
    assert "该更新了" in text
    assert "有 3 条计划已过期或尚未标记" in text
    # emoji 被替换成 '?'，但命令不会因此失败
    assert "?" in text
