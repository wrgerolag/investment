"""定时任务新增项（模拟仓推进 / 消息面抓取）的离线测试。

为什么全部离线
--------------
这两个任务在生产里会碰数据库、网络和模拟撮合引擎，但它们**本身**的逻辑只有三件事：
1. 配置开关（enabled=false 时不干活）
2. 把「无事可做」当成正常结果（模拟仓已最新 / 新闻已在库）
3. 出错只记日志、绝不把异常抛给 APScheduler 线程

所以这里用 monkeypatch 替换 `SimRunner.run_incremental` 与 `fetch_and_save`，
只验证调度层的这些契约，不连库、不联网、不跑真实撮合。

关于 `RETRY_BASE_DELAY`：`_guarded` 的重试是**指数退避**（默认 30s / 60s），
测试里必须把它改成 0，否则一个失败用例要白等 90 秒。
注意 `_guarded` 的默认参数 `retries=MAX_RETRIES` 在函数定义时就已经求值，
所以只改 `MAX_RETRIES` 没用，必须改延迟。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest
from loguru import logger

from app.config import AppSettings
from app.scheduler import jobs
from app.sim.runner import CatchupPlan, SimRunReport

# ---------------------------------------------------------------------------
# 测试替身与工具
# ---------------------------------------------------------------------------


@pytest.fixture
def logs():
    """收集 loguru 日志文本（默认 sink 写 stderr，pytest 的 caplog 抓不到）。"""
    records: list[str] = []
    handler_id = logger.add(lambda message: records.append(str(message)), level="INFO", format="{message}")
    try:
        yield records
    finally:
        logger.remove(handler_id)


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch):
    """让 `_guarded` 的重试不睡觉（否则失败用例要等 30+60 秒）。"""
    monkeypatch.setattr(jobs, "RETRY_BASE_DELAY", 0.0)


def make_plan(account_id: str = "A-trend-guard", *, days: int = 0) -> CatchupPlan:
    """构造一个补跑计划：days=0 表示「已是最新」。"""
    if days <= 0:
        return CatchupPlan(account_id, "trend-guard", date(2024, 1, 5), None, None, [], "已是最新")
    missing = [date(2024, 1, 8) + timedelta(days=i) for i in range(days)]
    return CatchupPlan(
        account_id, "trend-guard", date(2024, 1, 5), missing[0], missing[-1], missing, "接着补"
    )


def make_report(
    *,
    plans: list[CatchupPlan] | None = None,
    reports: list[dict[str, Any]] | None = None,
    metrics: list[tuple[str, float]] | None = None,
    notes: list[str] | None = None,
) -> SimRunReport:
    """构造 SimRunner.run_incremental 的返回值（字段与真实 dataclass 一致）。"""
    from app.sim.metrics import PerformanceMetrics

    return SimRunReport(
        mode="增量补跑",
        plans=plans if plans is not None else [make_plan()],
        reports=reports or [],
        metrics=[PerformanceMetrics(account_id=aid, final_equity=eq) for aid, eq in (metrics or [])],
        notes=notes or [],
    )


def make_run(account_id: str, *, days: int, equity: float = 20500.0) -> dict[str, Any]:
    """构造 engine.run(...).to_dict() 里调度层真正会读到的字段。"""
    return {
        "account_id": account_id,
        "start": "2024-01-08",
        "end": "2024-01-10",
        "days": days,
        "trades": 4,
        "final_equity": equity,
        "total_return": 0.025,
    }


def make_news_report(*, fetched: int, written: int, kept: int = 3):
    """构造 fetch_and_save 的返回值（真实 NewsReport，不碰网络）。"""
    from app.data.news import NewsItem, NewsReport

    top = [
        NewsItem(news_date=date(2024, 1, 5), source="cls", title=f"模拟新闻 {i}", importance=50)
        for i in range(kept)
    ]
    return NewsReport(
        trade_date=date(2024, 1, 5),
        fetched=fetched,
        written=written,
        sources_ok=["cls"],
        sources_failed={"sina": "ConnectionError: 模拟失败"},
        top=top,
    )


# ---------------------------------------------------------------------------
# (a) 模拟仓：无事可做是正常情况
# ---------------------------------------------------------------------------


class TestSimJobNoop:
    def test_returns_success_and_logs_when_up_to_date(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        """所有账户都已结算到今天：记 INFO 并正常返回，不能报错。"""
        from app.sim.runner import SimRunner

        called: list[bool] = []

        def fake_run_incremental(self: SimRunner, **kwargs: Any) -> SimRunReport:
            called.append(True)
            return make_report(
                plans=[make_plan("A-trend-guard"), make_plan("B-inv-vol")],
                metrics=[("A-trend-guard", 20123.45), ("B-inv-vol", 19876.54)],
            )

        monkeypatch.setattr(SimRunner, "run_incremental", fake_run_incremental)

        result = jobs.job_sim_update(settings)

        assert called == [True], "应该调用幂等增量补跑，而不是自己判断要不要跑"
        assert result is not None, "无事可做必须算成功（返回 None 会被当成失败）"
        assert result["状态"] == "已是最新"
        assert result["补跑交易日"] == 0
        assert result["账户数"] == 2
        assert result["期末权益"] == {"A-trend-guard": 20123.45, "B-inv-vol": 19876.54}
        assert any("模拟仓已是最新" in line for line in logs), f"日志里应有「模拟仓已是最新」：{logs}"

    def test_repeated_run_is_still_success(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        """同一天反复打开程序：第二次运行同样是成功，不会互相干扰。"""
        from app.sim.runner import SimRunner

        monkeypatch.setattr(
            SimRunner, "run_incremental", lambda self, **kw: make_report(metrics=[("A-trend-guard", 20000.0)])
        )

        first = jobs.job_sim_update(settings)
        second = jobs.job_sim_update(settings)

        assert first is not None and second is not None
        assert first["状态"] == second["状态"] == "已是最新"
        assert len([line for line in logs if "模拟仓已是最新" in line]) == 2


# ---------------------------------------------------------------------------
# (b) 模拟仓：异常必须被吞掉（不能让调度器线程死掉）
# ---------------------------------------------------------------------------


class TestSimJobFailure:
    def test_exception_does_not_propagate(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        """run_incremental 抛异常：重试后记 ERROR，返回 None，绝不向外抛。"""
        from app.sim.runner import SimRunner

        attempts: list[int] = []

        def boom(self: SimRunner, **kwargs: Any) -> SimRunReport:
            attempts.append(1)
            raise RuntimeError("模拟引擎异常：数据库连接丢失")

        monkeypatch.setattr(SimRunner, "run_incremental", boom)

        result = jobs.job_sim_update(settings)  # 不抛异常才算通过

        assert result is None, "重试全部失败后应返回 None（与其它任务一致）"
        assert len(attempts) == jobs.MAX_RETRIES, f"应按 _guarded 的策略重试：{len(attempts)}"
        assert any("模拟引擎异常" in line for line in logs), "失败原因必须留在日志里"

    def test_config_disabled_never_calls_runner(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        """simulation.enabled=false：直接跳过，连运行器都不装配。"""
        from app.sim.runner import SimRunner

        def should_not_run(self: SimRunner, **kwargs: Any) -> SimRunReport:
            raise AssertionError("模拟仓未启用时不应调用 run_incremental")

        monkeypatch.setattr(SimRunner, "run_incremental", should_not_run)
        monkeypatch.setattr(settings.simulation, "enabled", False)

        result = jobs.job_sim_update(settings)

        assert result == {"状态": "已跳过", "原因": "simulation.enabled=false"}
        assert any("simulation.enabled=false" in line for line in logs), "必须说明为什么跳过"


# ---------------------------------------------------------------------------
# (c) 模拟仓：真的推进了要给出可读摘要
# ---------------------------------------------------------------------------


class TestSimJobAdvances:
    def test_logs_per_account_equity(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        from app.sim.runner import SimRunner

        report = make_report(
            plans=[make_plan("A-trend-guard", days=3), make_plan("B-inv-vol")],
            reports=[
                {
                    "account_id": "A-trend-guard",
                    "start": "2024-01-08",
                    "end": "2024-01-10",
                    "days": 3,
                    "trades": 4,
                    "final_equity": 20500.0,
                    "total_return": 0.025,
                }
            ],
            metrics=[("A-trend-guard", 20500.0), ("B-inv-vol", 20000.0)],
        )
        monkeypatch.setattr(SimRunner, "run_incremental", lambda self, **kw: report)

        result = jobs.job_sim_update(settings)

        assert result is not None
        assert result["状态"] == "已推进"
        assert result["补跑交易日"] == 3
        assert any("模拟仓已推进" in line for line in logs)
        assert any("A-trend-guard" in line and "20,500.00" in line for line in logs), (
            f"要能看到每个账户的期末权益：{logs}"
        )


# ---------------------------------------------------------------------------
# (c2) 模拟仓：计划天数 ≠ 已推进天数（假报回归）
# ---------------------------------------------------------------------------


class TestSimJobReportsActualDays:
    """`plan.count` 是**计划**，引擎可能一天都没跑。

    实测 2026-11-18 12:00:15 开机：4 个账户各计划补 1 天（当天盘中、行情未确认），
    `_settle_horizon` 正确截到 11-17，于是每个账户 days=[] 全部跳过、reports 为空；
    而调度层把计划的 4 天当成已推进上报，摘要写「状态=已推进、补跑交易日=4、
    期末权益={}」，日志里 INFO「已推进 4 个交易日」紧跟 WARNING「没有任何账户被推进」。
    引擎行为是对的，报数是错的——这一类假报会让运维台账与用户都以为模拟仓在前进。
    """

    def test_nothing_ran_is_not_reported_as_advanced(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        from app.sim.runner import SimRunner

        note = (
            "2024-01-11 起有标的取不到行情（009267），本次只推进到 2024-01-10，"
            "这 1 天留待下次补跑。"
        )
        report = make_report(
            plans=[make_plan("A-trend-guard", days=1), make_plan("B-inv-vol", days=1)],
            reports=[],
            notes=[note],
        )
        monkeypatch.setattr(SimRunner, "run_incremental", lambda self, **kw: report)

        result = jobs.job_sim_update(settings)

        assert result is not None, "未推进是正常结果（当日行情未确认），不能算任务失败"
        assert result["状态"] != "已推进", f"一天都没跑却报已推进：{result}"
        assert result["补跑交易日"] == 0, f"计划天数不能当成已推进天数：{result}"
        assert result["计划补跑交易日"] == 2, "计划了多少天要如实单独给出"
        assert note in result["原因"], f"引擎给的真实原因必须透传，不能自己编：{result}"
        assert not any("模拟仓已推进" in line for line in logs), f"日志不能声称已推进：{logs}"
        assert any("未推进" in line for line in logs), f"日志要说明本次未推进：{logs}"

    def test_partial_advance_reports_only_settled_days(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        """horizon 截断：计划 3 天、实际只结算 2 天，摘要必须是 2。"""
        from app.sim.runner import SimRunner

        report = make_report(
            plans=[make_plan("A-trend-guard", days=3)],
            reports=[make_run("A-trend-guard", days=2)],
            metrics=[("A-trend-guard", 20500.0)],
            notes=["2024-01-10 起有标的取不到行情，这 1 天留待下次补跑。"],
        )
        monkeypatch.setattr(SimRunner, "run_incremental", lambda self, **kw: report)

        result = jobs.job_sim_update(settings)

        assert result["状态"] == "已推进"
        assert result["补跑交易日"] == 2, f"只能报引擎真正结算的天数：{result}"
        assert any("共补 2 个交易日" in line for line in logs), f"日志：{logs}"
        assert any("留待下次" in line for line in logs), f"计划与实际的差额要说明：{logs}"

    def test_cap_exceeded_is_not_reported_as_advanced(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        """超补跑上限时 run_incremental 直接返回（不跑引擎），同样不能报已推进。"""
        from app.sim.runner import SimRunner

        note = "A-trend-guard 需要补 400 天，超过上限 120 天。确认无误后加 --force"
        report = make_report(plans=[make_plan("A-trend-guard", days=400)], reports=[], notes=[note])
        monkeypatch.setattr(SimRunner, "run_incremental", lambda self, **kw: report)

        result = jobs.job_sim_update(settings)

        assert result["状态"] != "已推进"
        assert result["补跑交易日"] == 0
        assert note in result["原因"]

    def test_unbuilt_accounts_are_named_without_guessing(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        """账户没建立时列出账户名（事实），不再输出「可能未能建立或行情缺失」的猜测。"""
        from app.sim.runner import SimRunner

        report = make_report(
            plans=[make_plan("A-trend-guard", days=2), make_plan("B-inv-vol", days=2)],
            reports=[make_run("A-trend-guard", days=2)],
            metrics=[("A-trend-guard", 20500.0)],
        )
        monkeypatch.setattr(SimRunner, "run_incremental", lambda self, **kw: report)

        result = jobs.job_sim_update(settings)

        assert result["状态"] == "已推进"
        assert result["补跑交易日"] == 2
        assert "B-inv-vol" in result.get("未运行账户", []), f"没跑的账户要点名：{result}"
        assert not any("可能未能建立" in line for line in logs), f"不要输出猜测式诊断：{logs}"


# ---------------------------------------------------------------------------
# (d) 消息面：written=0 是幂等成功，不是失败
# ---------------------------------------------------------------------------


class TestNewsJob:
    def test_written_zero_is_success(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        """重复抓取同一天：入库 0 条属正常（唯一键冲突且内容一致）。"""
        import app.data.news as news_module

        monkeypatch.setattr(
            news_module, "fetch_and_save", lambda s, **kw: make_news_report(fetched=40, written=0)
        )

        result = jobs.job_news_update(settings)

        assert result is not None, "written=0 不能算失败"
        assert result["状态"] == "已在库"
        assert result["入库条数"] == 0
        assert result["抓到条数"] == 40
        assert any("已在库" in line and "无需重复写入" in line for line in logs), f"日志：{logs}"

    def test_written_positive_logs_count(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        import app.data.news as news_module

        monkeypatch.setattr(
            news_module, "fetch_and_save", lambda s, **kw: make_news_report(fetched=40, written=7)
        )

        result = jobs.job_news_update(settings)

        assert result is not None
        assert result["状态"] == "已写入"
        assert result["入库条数"] == 7
        assert any("新增 7 条" in line for line in logs)

    def test_no_news_at_all_is_logged_as_warning(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        """所有源都失败：不能假装有消息面，但也不能抛异常。"""
        import app.data.news as news_module

        monkeypatch.setattr(
            news_module, "fetch_and_save", lambda s, **kw: make_news_report(fetched=0, written=0, kept=0)
        )

        result = jobs.job_news_update(settings)

        assert result is not None
        assert result["状态"] == "无数据"
        assert any("没有抓到任何新闻" in line for line in logs)

    def test_exception_does_not_propagate(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        import app.data.news as news_module

        def boom(settings_arg: Any, **kwargs: Any):
            raise ConnectionError("模拟全部新闻源不可达")

        monkeypatch.setattr(news_module, "fetch_and_save", boom)

        assert jobs.job_news_update(settings) is None
        assert any("模拟全部新闻源不可达" in line for line in logs)

    def test_disabled_skips_fetch(
        self, settings: AppSettings, monkeypatch: pytest.MonkeyPatch, logs: list[str]
    ) -> None:
        import app.data.news as news_module

        def should_not_run(settings_arg: Any, **kwargs: Any):
            raise AssertionError("news.enabled=false 时不应抓取")

        monkeypatch.setattr(news_module, "fetch_and_save", should_not_run)
        monkeypatch.setattr(settings.news, "enabled", False)

        result = jobs.job_news_update(settings)

        assert result == {"状态": "已跳过", "原因": "news.enabled=false"}
        assert any("news.enabled=false" in line for line in logs)


# ---------------------------------------------------------------------------
# (e) 调度器注册：新任务必须在册、时间在正确位置
# ---------------------------------------------------------------------------


def _cron_hm(job: Any) -> tuple[int, int]:
    """从 CronTrigger 里取出 (hour, minute)。"""
    fields = {field.name: str(field) for field in job.trigger.fields}
    return int(fields["hour"]), int(fields["minute"])


def _minutes(at: tuple[int, int]) -> int:
    return at[0] * 60 + at[1]


class TestSchedulerRegistration:
    @staticmethod
    def _news_main_id() -> str:
        """主采集时点对应的 job id（id 里带 HHMM，见 build_scheduler）。"""
        hour, minute = jobs.NEWS_AT
        return f"news_update_{hour:02d}{minute:02d}"

    def test_registers_new_job_ids(self, settings: AppSettings) -> None:
        scheduler = jobs.build_scheduler(settings)
        ids = {job.id for job in scheduler.get_jobs()}

        assert {"update_market_data", "score_and_signals", "daily_report"} <= ids, "原有任务不能被挤掉"
        news_ids = {job_id for job_id in ids if job_id.startswith("news_update_")}
        # 一天要采多次：快讯源没有日期回溯能力，错过一次就永久丢一天
        assert len(news_ids) >= 2, f"消息面应注册多个时点，实际 {sorted(news_ids)}"
        assert self._news_main_id() in news_ids, "主时点必须存在"
        assert "sim_update" in ids, f"新任务必须注册：{sorted(ids)}"

    def test_daily_report_is_registered_after_1800(self, settings: AppSettings) -> None:
        """配置改成 18 点后还不够，真实注册的 cron 也必须落在 18 点后。"""
        scheduler = jobs.build_scheduler(settings)
        report = next(job for job in scheduler.get_jobs() if job.id == "daily_report")

        assert _cron_hm(report) == settings.schedule.at("report")
        assert _cron_hm(report) >= (18, 0)

    def test_new_jobs_run_after_close_in_order(self, settings: AppSettings) -> None:
        """**主**采集时点 16:05：在评分(16:00)之后、日报(18:10)之前。

        补充时点（10:05/12:05/14:05）**故意在盘中**，不参与这个顺序断言——
        它们存在的意义就是把采集窗口铺开，越早越好。若把它们也要求"收盘后"，
        等于把刚修好的空洞问题又装回去。
        """
        scheduler = jobs.build_scheduler(settings)
        by_id = {job.id: job for job in scheduler.get_jobs()}

        assert _cron_hm(by_id[self._news_main_id()]) == jobs.NEWS_AT
        assert _cron_hm(by_id["sim_update"]) == jobs.SIM_AT

        order = ["update_market_data", "score_and_signals", self._news_main_id(), "sim_update", "daily_report"]
        times = [_minutes(_cron_hm(by_id[job_id])) for job_id in order]
        assert times == sorted(times), f"主链路时间必须按顺序递增：{times}"
        assert times[0] >= 15 * 60, "主链路任务都应在收盘后运行"

        # 补充时点里至少有一个在收盘前（否则等于没打散）
        extras = [
            _minutes(_cron_hm(job))
            for job_id, job in by_id.items()
            if job_id.startswith("news_update_") and job_id != self._news_main_id()
        ]
        assert any(t < 15 * 60 for t in extras), "补充时点应覆盖盘中，而不是全挤在收盘后"

    def test_new_jobs_only_weekdays_in_configured_timezone(self, settings: AppSettings) -> None:
        scheduler = jobs.build_scheduler(settings)
        by_id = {job.id: job for job in scheduler.get_jobs()}

        targets = [jid for jid in by_id if jid.startswith("news_update_")] + ["sim_update"]
        for job_id in targets:
            trigger = by_id[job_id].trigger
            assert str(trigger.timezone) == settings.timezone
            dow = {field.name: str(field) for field in trigger.fields}["day_of_week"]
            assert dow == "mon-fri", f"{job_id} 应只在工作日运行，实际 {dow}"

    def test_describe_schedule_shows_new_jobs(self, settings: AppSettings) -> None:
        """设置页（web /settings）直接渲染这份清单，新任务必须出现在里面。"""
        items = jobs.describe_schedule(settings)
        names = [item["任务"] for item in items]

        assert "消息面抓取" in names
        assert "模拟仓更新" in names
        assert len(names) == len(set(names)), "任务名不能重复"
        for item in items:
            assert set(item) == {"任务", "时间", "说明"}, f"模板要求固定三个字段：{item}"
        sim_item = next(item for item in items if item["任务"] == "模拟仓更新")
        assert jobs._hhmm(jobs.SIM_AT) in sim_item["时间"]
