"""开机追平（分析结论 + 计划）的离线测试。

背景（真实故障，2026-11-16）
---------------------------
温度 / 信号 / 日报 / 条件单都是 cron 任务（16:00 / 16:20 / 18:10），
APScheduler 的 `misfire_grace_time` 只有 1 小时。桌面程序通常 19 点后才开机，
于是这些任务**当天直接不执行**，而且不报错：

    market_score 最新 2026-10-16（落后 21 个交易日）
    trade_plan   最新 2026-10-16
    daily_reports 0 行

页面照常渲染，只有数据横幅在说"行情旧"。这里验证两条补跑规则：

1. **按行情水位补，不按今天补**——周末/盘前开机不能把周五的结论复制成"今天"。
2. **计划补跑要过新鲜度闸门**——旧价格算出的触发价/止损价不能贴今天的日期。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.config import AppSettings
from app.scheduler import jobs


class _Freshness:
    """`check_freshness` 的最小替身（只需要 level / message / to_dict）。"""

    def __init__(self, level: str = "ok", message: str = "数据已是最新") -> None:
        self.level = level
        self.message = message

    def to_dict(self) -> dict[str, Any]:
        return {"level": self.level, "message": self.message}


def _fresh(monkeypatch, *, execution: str = "ok", ranking: str = "ok") -> None:
    """同时钉住两层新鲜度（P0-E 分层闸门）。

    只钉 `check_freshness` 会让 `check_execution_freshness` 真去查库，
    测试结果就随本机数据状态漂移。
    """
    monkeypatch.setattr(
        "app.data.freshness.check_execution_freshness",
        lambda s: _Freshness(execution, f"执行层 {execution}"),
    )
    monkeypatch.setattr(
        "app.data.freshness.check_freshness",
        lambda s: _Freshness(ranking, f"排名层 {ranking}"),
    )


# ---------------------------------------------------------------------------
# _analysis_catch_up
# ---------------------------------------------------------------------------


def test_skips_when_score_already_covers_latest_bar(monkeypatch, settings: AppSettings) -> None:
    """温度已覆盖最新行情日就什么都不做（同一天反复开机的正常路径）。"""
    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: date(2026, 11, 16))
    monkeypatch.setattr("app.db.fetch_scalar", lambda stmt, params=None, *, engine=None: date(2026, 11, 16))
    monkeypatch.setattr("app.db.get_engine", lambda *a, **k: object())

    called: list[Any] = []
    monkeypatch.setattr("app.analysis.run_daily_pipeline", lambda *a, **k: called.append(k) or {})

    result = jobs._analysis_catch_up(settings)

    assert result["状态"] == "已是最新"
    assert called == []


def test_backfills_to_bar_day_not_today(monkeypatch, settings: AppSettings) -> None:
    """补算用的是**行情水位**（11-13 周五），不是自然日，且不再重复同步。"""

    class _Score:
        trade_date = date(2026, 11, 13)

    class _Report:
        content_md = "# 日报"

    calls: list[dict[str, Any]] = []

    def fake_pipeline(settings_, **kwargs):
        calls.append(kwargs)
        return {
            "score": _Score(),
            "signals": [1, 2, 3],
            "report_date": date(2026, 11, 13),
            "report": _Report(),
            "errors": [],
        }

    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: date(2026, 11, 13))
    # 今天是 11-16（周一），评分停在 11-12：落后一天，应当补到 11-13
    monkeypatch.setattr("app.db.fetch_scalar", lambda stmt, params=None, *, engine=None: date(2026, 11, 12))
    monkeypatch.setattr("app.db.get_engine", lambda *a, **k: object())
    monkeypatch.setattr("app.analysis.run_daily_pipeline", fake_pipeline)

    result = jobs._analysis_catch_up(settings)

    assert calls == [{"with_sync": False, "trade_date": date(2026, 11, 13)}]
    assert result["状态"] == "已补算"
    assert result["信号数"] == 3
    assert result["日报日"] == "2026-11-13"


def test_backfills_report_even_when_score_exists(monkeypatch, settings: AppSettings) -> None:
    """评分成功、日报失败（半途中断）时，下次开机必须补日报，不能只看评分日就跳过。"""

    class _Score:
        trade_date = date(2026, 11, 16)

    calls: list[dict[str, Any]] = []

    def fake_pipeline(settings_, **kwargs):
        calls.append(kwargs)
        return {"score": _Score(), "signals": [], "report_date": date(2026, 11, 16), "errors": []}

    def fake_scalar(stmt, params=None, *, engine=None):
        if "daily_reports" in str(stmt):
            return None  # 日报缺失
        return date(2026, 11, 16)  # 评分已是最新

    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: date(2026, 11, 16))
    monkeypatch.setattr("app.db.fetch_scalar", fake_scalar)
    monkeypatch.setattr("app.db.get_engine", lambda *a, **k: object())
    monkeypatch.setattr("app.analysis.run_daily_pipeline", fake_pipeline)

    result = jobs._analysis_catch_up(settings)

    assert len(calls) == 1
    assert result["状态"] == "已补算"


def test_returns_skipped_when_no_bars(monkeypatch, settings: AppSettings) -> None:
    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: None)

    result = jobs._analysis_catch_up(settings)

    assert result["状态"] == "已跳过"


# ---------------------------------------------------------------------------
# _plan_catch_up
# ---------------------------------------------------------------------------


def _due(monkeypatch, *, stock: bool = True, fund: bool = True, action: bool = True) -> None:
    monkeypatch.setattr(
        "app.analysis.trade_plan.should_update",
        lambda s, kind, *, as_of=None: (stock if kind == "stock" else fund, "测试原因"),
    )
    monkeypatch.setattr(jobs, "_action_plan_due", lambda s, *, as_of=None: action)


def _universe_ready(monkeypatch) -> None:
    """本文件只测执行层闸门：把全量池闸门固定为已就绪，避免依赖真实 DB 快照。"""
    from datetime import date as _date

    from app.data.universe_gate import UniverseReadiness

    ready = UniverseReadiness(
        ready=True,
        level="ok",
        message="全量池已是最新",
        expected=_date(2026, 11, 17),
        counts={"stock": 5000, "etf": 1000, "fund": 18000},
        as_of={"stock": "2026-11-17", "etf": "2026-11-17", "fund": "2026-11-16"},
        gaps=[],
        refresh_steps=[],
        estimates={},
        checked_at="2026-11-18T10:00:00+08:00",
    )
    monkeypatch.setattr(
        "app.data.universe_gate.ensure_universe_ready", lambda *a, **k: ready
    )


def test_plan_catch_up_refuses_stale_data(monkeypatch, settings: AppSettings) -> None:
    """执行层旧行情上**一个方案都不生成**：宁可没有计划，也不给旧价格参数。"""
    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: date(2026, 11, 16))
    _due(monkeypatch)
    _fresh(monkeypatch, execution="stale", ranking="stale")

    built: list[Any] = []
    monkeypatch.setattr("app.analysis.trade_plan.build_trade_plan", lambda *a, **k: built.append(k))
    monkeypatch.setattr("app.web.plan_job.generate_action_plans_by_kind", lambda *a, **k: built.append(k))

    result = jobs._plan_catch_up(settings)

    assert result["状态"] == "已跳过"
    assert "stale" in result["原因"]
    assert "执行层" in result["原因"], "必须说清是哪一层落后，不能含糊成「数据新鲜度」"
    assert built == []


def test_plan_catch_up_refuses_warn_lag1(monkeypatch, settings: AppSettings) -> None:
    """方案 A：执行层 lag=1 也要跳过，并给出「同步执行层」的下一步。"""
    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: date(2026, 11, 17))
    _due(monkeypatch)
    _fresh(monkeypatch, execution="warn", ranking="stale")

    built: list[Any] = []
    monkeypatch.setattr("app.analysis.trade_plan.build_trade_plan", lambda *a, **k: built.append(k))

    result = jobs._plan_catch_up(settings)

    assert result["状态"] == "已跳过"
    assert "warn" in result["原因"]
    assert "同步执行层" in result["下一步"]
    assert built == []


def test_plan_catch_up_ranking_stale_does_not_freeze(monkeypatch, settings: AppSettings) -> None:
    """P0-E：排名层（全市场快照）落后**不冻结**，否则计划整月不生成、模拟仓断粮。"""
    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: date(2026, 11, 16))
    _due(monkeypatch, stock=True, fund=False, action=False)
    _fresh(monkeypatch, execution="ok", ranking="stale")
    _universe_ready(monkeypatch)

    trade_calls: list[dict[str, Any]] = []

    class _TradeReport:
        pass

    monkeypatch.setattr(
        "app.analysis.trade_plan.build_trade_plan",
        lambda s, **kwargs: trade_calls.append(kwargs) or _TradeReport(),
    )
    monkeypatch.setattr("app.analysis.trade_plan.save_trade_plan", lambda s, report: 5)

    result = jobs._plan_catch_up(settings)

    assert result["状态"] == "已生成"
    assert trade_calls[0]["execution_freshness"]["level"] == "ok"
    assert trade_calls[0]["freshness"]["level"] == "stale", "排名层快照仍要传下去供披露"


def test_plan_catch_up_unknown_is_fail_closed(monkeypatch, settings: AppSettings) -> None:
    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: date(2026, 11, 16))
    _due(monkeypatch)
    _fresh(monkeypatch, execution="unknown", ranking="ok")

    built: list[Any] = []
    monkeypatch.setattr("app.analysis.trade_plan.build_trade_plan", lambda *a, **k: built.append(k))

    result = jobs._plan_catch_up(settings)

    assert result["状态"] == "已跳过"
    assert built == []


def test_plan_catch_up_generates_when_due_and_fresh(monkeypatch, settings: AppSettings) -> None:
    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: date(2026, 11, 16))
    _due(monkeypatch, stock=True, fund=False, action=True)
    _fresh(monkeypatch)
    _universe_ready(monkeypatch)

    trade_calls: list[dict[str, Any]] = []
    action_calls: list[Any] = []

    class _TradeReport:
        pass

    monkeypatch.setattr(
        "app.analysis.trade_plan.build_trade_plan",
        lambda s, **kwargs: trade_calls.append(kwargs) or _TradeReport(),
    )
    monkeypatch.setattr("app.analysis.trade_plan.save_trade_plan", lambda s, report: 7)
    monkeypatch.setattr(
        "app.web.plan_job.generate_action_plans_by_kind",
        lambda s, **kwargs: action_calls.append(kwargs) or {"stock": 3, "fund": 2},
    )

    result = jobs._plan_catch_up(settings)

    assert result["状态"] == "已生成"
    assert result["条件单"] == 7
    assert result["可执行方案"] == {"stock": 3, "fund": 2}
    # 基金线未到期就不该白算：fund_picks=0
    assert trade_calls[0]["stock_picks"] == 5
    assert trade_calls[0]["fund_picks"] == 0
    assert trade_calls[0]["as_of"] == date(2026, 11, 16)
    assert len(action_calls) == 1


def test_plan_catch_up_noop_when_nothing_due(monkeypatch, settings: AppSettings) -> None:
    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: date(2026, 11, 16))
    _due(monkeypatch, stock=False, fund=False, action=False)

    called: list[Any] = []
    monkeypatch.setattr("app.analysis.trade_plan.build_trade_plan", lambda *a, **k: called.append(k))

    result = jobs._plan_catch_up(settings)

    assert result["状态"] == "已是最新"
    assert called == []


def test_plan_catch_up_releases_lock_on_failure(monkeypatch, settings: AppSettings) -> None:
    """生成失败必须释放全局锁，否则以后每次自动/手动计划都被"占用"挡住。"""
    from app.plan_lock import PLAN_GENERATION_LOCK

    monkeypatch.setattr(jobs, "_latest_bar_day", lambda s: date(2026, 11, 16))
    _due(monkeypatch)
    _fresh(monkeypatch)
    _universe_ready(monkeypatch)

    def explode(*args, **kwargs):
        raise RuntimeError("数据源挂了")

    monkeypatch.setattr("app.analysis.trade_plan.build_trade_plan", explode)

    assert PLAN_GENERATION_LOCK.acquire(timeout=0) is True  # 先确认锁是空闲的
    PLAN_GENERATION_LOCK.release()

    with pytest.raises(RuntimeError):
        jobs._plan_catch_up(settings)

    # 异常路径若漏了 release，这里的 acquire 会失败 → 之后所有计划生成永久阻塞
    assert PLAN_GENERATION_LOCK.acquire(timeout=0) is True
    PLAN_GENERATION_LOCK.release()


# ---------------------------------------------------------------------------
# 页面「重新生成」入口的同一道闸门
# ---------------------------------------------------------------------------


def test_web_plan_job_refuses_stale(monkeypatch, settings: AppSettings) -> None:
    """页面手动点「重新生成」也必须拦：否则旧价格参数会被贴上今天的计划日。"""
    from app.web.plan_job import PlanGenManager

    manager = PlanGenManager()
    _universe_ready(monkeypatch)
    monkeypatch.setattr(
        "app.web.plan_job._freshness_gate",
        lambda s: ("stale", "行情 截至 2026-10-19（落后 20 个交易日）", ""),
    )
    called: list[Any] = []
    monkeypatch.setattr("app.web.plan_job.generate_trade_plan", lambda s: called.append(1) or 0)

    manager._run(settings, None)
    state = manager.status()

    assert called == []
    assert state.summary["blocked_by"] == "stale_data"
    assert state.summary["gate"] == "execution", "拦人的必须是执行层硬闸"
    assert "2026-10-19" in state.summary["detail"]
    assert "同步行情" in (state.error or "")
    assert state.action_ok is False
    assert state.running is False
    assert state.finished_at is not None


def test_web_plan_job_refuses_warn_lag1(monkeypatch, settings: AppSettings) -> None:
    """方案 A：页面手动重算同样拦 lag=1，并说明落后几天、该同步哪一层。"""
    from app.web.plan_job import PlanGenManager

    manager = PlanGenManager()
    _universe_ready(monkeypatch)
    monkeypatch.setattr(
        "app.web.plan_job._freshness_gate",
        lambda s: ("warn", "执行层行情 截至 2026-11-17（落后 1 个交易日）", ""),
    )
    called: list[Any] = []
    monkeypatch.setattr("app.web.plan_job.generate_trade_plan", lambda s: called.append(1) or 0)

    manager._run(settings, None)
    state = manager.status()

    assert called == []
    assert state.summary["blocked_by"] == "stale_data"
    assert state.summary["gate"] == "execution"
    assert "落后 1 个交易日" in state.error
    assert "同步执行层" in state.error
    assert state.summary["next_action"].startswith("同步执行层")
    assert state.action_ok is False


def test_web_freshness_gate_is_fail_closed(monkeypatch, settings: AppSettings) -> None:
    """查不到执行层新鲜度 = unknown，不能当"数据是新的"放行。"""
    from app.web.plan_job import _freshness_gate

    def explode(settings_):
        raise RuntimeError("数据库没起来")

    monkeypatch.setattr("app.data.freshness.check_execution_freshness", explode)

    level, detail, _ = _freshness_gate(settings)

    assert level == "unknown"
    assert "数据库没起来" in detail


def test_web_plan_job_generates_when_only_ranking_stale(monkeypatch, settings: AppSettings) -> None:
    """P0-G：只有排名层落后时**必须照常生成**，并把落后披露带进状态。

    真实故障：横幅已改成「交易计划另有执行层硬闸，不随本告警冻结」，
    但这个入口仍拿 `check_freshness`（排名层）当硬闸，于是用户点按钮被拦，
    `trade_plan.plan_date` 长期停在 2026-10-16。横幅与按钮互相打脸。
    """
    from app.web.plan_job import PlanGenManager

    ranking = "**数据新鲜度告警（排名层）**：收益快照 截至 2026-10-20（落后 18 个交易日）。"
    manager = PlanGenManager()
    _universe_ready(monkeypatch)
    monkeypatch.setattr(
        "app.web.plan_job._freshness_gate",
        lambda s: ("ok", "执行层行情已是最新交易日 2026-11-17。", ranking),
    )
    monkeypatch.setattr("app.web.plan_job.generate_trade_plan", lambda s: 3)
    monkeypatch.setattr(
        "app.web.plan_job.generate_action_plans_by_kind",
        lambda s, **kw: {"stock": 2, "fund": 1},
    )

    manager._run(settings, None)
    state = manager.status()

    assert state.error is None, "排名层是软闸，不能把生成拦下"
    assert state.action_ok is True
    assert state.summary["trade_plan"] == 3
    assert state.summary["action_plan"] == 3
    assert state.summary["ranking_stale"] is True
    assert state.summary["ranking_note"] == ranking
    assert "排名层快照落后" in state.message


def test_web_plan_job_clean_run_has_no_ranking_disclosure(monkeypatch, settings: AppSettings) -> None:
    """两层都新鲜时不追加披露句，退回原来的成功文案。"""
    from app.web.plan_job import PlanGenManager

    manager = PlanGenManager()
    _universe_ready(monkeypatch)
    monkeypatch.setattr("app.web.plan_job._freshness_gate", lambda s: ("ok", "执行层已是最新", ""))
    monkeypatch.setattr("app.web.plan_job.generate_trade_plan", lambda s: 1)
    monkeypatch.setattr(
        "app.web.plan_job.generate_action_plans_by_kind", lambda s, **kw: {"stock": 1}
    )

    manager._run(settings, None)
    state = manager.status()

    assert state.summary["ranking_stale"] is False
    assert state.summary["ranking_note"] == ""
    assert "排名层" not in state.message


def test_ranking_layer_check_failure_does_not_block(monkeypatch, settings: AppSettings) -> None:
    """排名层查不出来只丢披露，不能把执行层已就绪的生成拖成 unknown。"""
    from app.web.plan_job import _freshness_gate

    monkeypatch.setattr(
        "app.data.freshness.check_execution_freshness", lambda s: _Freshness("ok", "执行层已是最新")
    )

    def explode(settings_):
        raise RuntimeError("universe 表没起来")

    monkeypatch.setattr("app.data.freshness.check_freshness", explode)

    level, detail, ranking_note = _freshness_gate(settings)

    assert level == "ok"
    assert detail == "执行层已是最新"
    assert ranking_note == ""
