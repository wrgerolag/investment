"""全量池「全集且最新」闸门的回归测试。

覆盖两类核心行为：
1. 快照陈旧时不会拿旧池出结果；
2. 补齐后确实使用全集，而不是自选小子集。

默认零外部依赖：数据库相关路径用 monkeypatch / 内存 DataFrame 替换。
"""

from __future__ import annotations

import threading
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

import app.data.universe_gate as gate
from app.config import load_settings


def _readiness(
    *,
    ready: bool,
    gaps: list[dict] | None = None,
    steps: list[str] | None = None,
    counts: dict[str, int] | None = None,
) -> gate.UniverseReadiness:
    return gate.UniverseReadiness(
        ready=ready,
        level="ok" if ready else "stale",
        message="全量池已是最新" if ready else "全量池未就绪，已停止筛选",
        expected=date(2026, 11, 17),
        counts=counts or {"stock": 5432, "etf": 1021, "fund": 18234},
        as_of={"stock": "2026-11-17", "etf": "2026-11-17", "fund": "2026-11-16"},
        gaps=gaps or [],
        refresh_steps=steps or [],
        estimates={"market": "约 30–120 分钟", "universe_stock": "约 10–30 秒"},
        checked_at="2026-11-18T10:00:00+08:00",
    )


def _stale_gaps() -> list[dict]:
    return [
        {
            "asset_type": "stock",
            "kind": "returns",
            "count": 5432,
            "as_of": "2026-11-14",
            "lag": 3,
            "allowed_lag": 0,
            "message": "股票池 5,432 只，收益快照截至 2026-11-14（落后 3 个交易日）",
        }
    ]


# ---------------------------------------------------------------------------
# 1. 陈旧快照不出结果
# ---------------------------------------------------------------------------


def test_stale_universe_blocks_screener(monkeypatch) -> None:
    from app.analysis.screener import InstrumentScreener, ScreenSettings

    stale = _readiness(ready=False, gaps=_stale_gaps(), steps=["universe_stock"])
    monkeypatch.setattr(gate, "check_universe_ready", lambda *a, **k: stale)

    called: list[str] = []
    monkeypatch.setattr(
        InstrumentScreener,
        "shortlist",
        lambda self, **kwargs: called.append("shortlist") or {},
    )

    with pytest.raises(gate.UniverseNotReady) as info:
        InstrumentScreener(load_settings(), ScreenSettings()).run(
            asset_types=["stock"], with_nav=False, use_cache=False
        )

    assert called == [], "快照陈旧时不得调用 shortlist（不能拿旧池排序）"
    assert info.value.readiness.ready is False
    assert info.value.details()["gaps"][0]["lag"] == 3


# ---------------------------------------------------------------------------
# 2. 补齐后确实使用全集
# ---------------------------------------------------------------------------


def test_ready_universe_uses_full_pool(monkeypatch) -> None:
    import app.analysis.screener as sc

    ready = _readiness(ready=True, counts={"stock": 5432, "etf": 0, "fund": 0})
    monkeypatch.setattr(gate, "check_universe_ready", lambda *a, **k: ready)

    rows = 5432
    frame = pd.DataFrame(
        {
            "code": [f"{i:06d}" for i in range(rows)],
            "name": ["测试标的"] * rows,
            "asset_type": ["stock"] * rows,
            "category": ["权益主动"] * rows,
            "fund_type": [""] * rows,
            "is_index_fund": [False] * rows,
            "source": ["test"] * rows,
            "nav": [1.0] * rows,
            "ret_1w": [0.01] * rows,
            "ret_1m": [0.01] * rows,
            "ret_3m": [0.03] * rows,
            "ret_6m": [0.06] * rows,
            "ret_1y": [0.12] * rows,
            "ret_3y": [0.20] * rows,
            "ret_ytd": [0.10] * rows,
            "pos_5y": [0.50] * rows,
            "bars_5y": [1200] * rows,
            "status": ["active"] * rows,
            "returns_as_of": ["2026-11-17"] * rows,
        }
    )
    totals = pd.DataFrame({"asset_type": ["stock"], "n": [rows]})

    def fake_read_df(stmt, params=None, engine=None):
        sql = str(stmt)
        if "GROUP BY asset_type" in sql:
            return totals
        return frame

    monkeypatch.setattr(sc, "read_df", fake_read_df)

    report = sc.InstrumentScreener(load_settings(), sc.ScreenSettings()).run(
        asset_types=["stock"], with_nav=False, use_cache=False
    )
    assert report.counts["池子行数"] == rows, "补齐后必须扫描全量池，而不是某个子集"
    assert report.counts["池子总数"] == rows


# ---------------------------------------------------------------------------
# 3-5. 同步补齐 / 补齐后仍缺口 / 外部同步防并发
# ---------------------------------------------------------------------------


def test_ensure_wait_refreshes_then_ready(monkeypatch) -> None:
    calls: list[str] = []
    responses = [
        _readiness(ready=False, gaps=_stale_gaps(), steps=["market", "universe_stock"]),
        _readiness(ready=True),
    ]

    monkeypatch.setattr(gate, "check_universe_ready", lambda *a, **k: responses.pop(0))
    monkeypatch.setattr(gate, "sync_activity", lambda *a, **k: {"active": False, "last_activity_at": None, "age_seconds": None})
    monkeypatch.setattr(gate, "refresh_now", lambda settings, readiness, progress=None, steps=None: calls.extend(steps or []))

    result = gate.ensure_universe_ready(load_settings(), wait=True)
    assert result.ready is True
    assert calls == ["market", "universe_stock"], "必须按缺口顺序执行补齐步骤"
    assert result.counts["stock"] == 5432


def test_ensure_wait_reports_remaining_gaps(monkeypatch) -> None:
    stale = _readiness(ready=False, gaps=_stale_gaps(), steps=["universe_stock"])
    monkeypatch.setattr(gate, "check_universe_ready", lambda *a, **k: stale)
    monkeypatch.setattr(gate, "sync_activity", lambda *a, **k: {"active": False, "last_activity_at": None, "age_seconds": None})
    monkeypatch.setattr(gate, "refresh_now", lambda *a, **k: None)

    with pytest.raises(gate.UniverseNotReady) as info:
        gate.ensure_universe_ready(load_settings(), wait=True)
    details = info.value.details()
    assert details["ready"] is False
    assert details["gaps"], "补不齐时必须如实返回缺口"
    assert "不会用旧池出结果" in str(info.value)


def test_external_sync_prevents_duplicate_refresh(monkeypatch) -> None:
    stale = _readiness(ready=False, gaps=_stale_gaps(), steps=["market"])
    monkeypatch.setattr(gate, "check_universe_ready", lambda *a, **k: stale)
    monkeypatch.setattr(
        gate,
        "sync_activity",
        lambda *a, **k: {"active": True, "last_activity_at": "2026-11-18T10:00:00", "age_seconds": 5},
    )

    with pytest.raises(gate.UniverseNotReady) as info:
        gate.ensure_universe_ready(load_settings(), wait=False)
    assert info.value.refresh_started is False
    assert "已有全量同步" in str(info.value)
    assert info.value.details()["refresh"]["started"] is False


# ---------------------------------------------------------------------------
# 6. /api/pick 返回 409，并带缺口
# ---------------------------------------------------------------------------


def test_api_pick_returns_409_when_stale(monkeypatch) -> None:
    from app.web import api_pages

    stale = _readiness(ready=False, gaps=_stale_gaps(), steps=["universe_stock"])

    def fake_ensure(settings, asset_types=None, wait=False, trigger="auto"):
        raise gate.UniverseNotReady(stale, refresh_started=True, refresh_message="已启动补齐")

    monkeypatch.setattr(gate, "ensure_universe_ready", fake_ensure)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=load_settings()))
    )
    response = api_pages.api_pick(request, with_nav=0, asset_types="stock")
    assert response.status_code == 409
    body = response.body.decode("utf-8")
    assert "universe_not_ready" in body
    assert "落后 3 个交易日" in body
    assert '"started": true' in body or '"started":true' in body


# ---------------------------------------------------------------------------
# 7-8. 刷新任务单并发与取消
# ---------------------------------------------------------------------------


def _make_manager(monkeypatch):
    from app.web.refresh_all_job import RefreshAllManager

    mgr = RefreshAllManager()
    monkeypatch.setattr(mgr, "_blocking_job", lambda: "")
    return mgr


def test_refresh_all_single_concurrency(monkeypatch) -> None:
    mgr = _make_manager(monkeypatch)
    entered = threading.Event()
    release = threading.Event()

    def fake_market(settings, *, should_stop=None, on_progress=None):
        entered.set()
        release.wait(timeout=5)
        return "更新 1 只"

    monkeypatch.setattr(mgr, "_step_market", fake_market)
    started, _ = mgr.start(load_settings(), steps=["market"], trigger="auto")
    assert started is True
    assert entered.wait(timeout=2)
    again, message = mgr.start(load_settings(), steps=["market"], trigger="auto")
    assert again is False
    assert "正在进行" in message
    release.set()
    for _ in range(100):
        if not mgr.is_running():
            break
        time.sleep(0.01)


def test_refresh_all_cancel_marks_cancelled(monkeypatch) -> None:
    mgr = _make_manager(monkeypatch)

    def fake_market(settings, *, should_stop=None, on_progress=None):
        for i in range(1000):
            if should_stop is not None and should_stop():
                return "已处理 1 只（已按请求停止）"
            if on_progress is not None:
                on_progress(i, 1000, "600000")
            time.sleep(0.005)
        return "完成"

    monkeypatch.setattr(mgr, "_step_market", fake_market)
    monkeypatch.setattr(mgr, "_step_universe_stock", lambda settings: "写回 1 只")
    monkeypatch.setattr(mgr, "_step_universe_fund", lambda settings: "基金 1 只")

    started, _ = mgr.start(
        load_settings(), steps=["market", "universe_stock", "universe_fund"], trigger="manual"
    )
    assert started is True
    time.sleep(0.05)
    stopped, message = mgr.cancel()
    assert stopped is True
    assert "无法中途停止" in message
    for _ in range(300):
        if not mgr.is_running():
            break
        time.sleep(0.01)

    status = mgr.status()
    assert status.cancelled is True
    assert "已停止" in status.message
    statuses = {step["key"]: step["status"] for step in status.steps}
    assert statuses["market"] == "cancelled"
    assert statuses["universe_stock"] == "cancelled"
    assert statuses["universe_fund"] == "cancelled"


# ---------------------------------------------------------------------------
# 10-12. 全集语义：不再用覆盖率百分比放行
# ---------------------------------------------------------------------------


class _WeekdayCalendar:
    """测试用交易日历：周一至周五为交易日。"""

    def trading_days(self, start, end):
        day = start
        while day <= end:
            if day.weekday() < 5:
                yield day
            day += timedelta(days=1)


def _wire_check(monkeypatch, *, counts, status, samples=None):
    """把 check_universe_ready 的外部依赖全部替换为内存数据。"""
    from datetime import timedelta as _td

    expected = date(2026, 11, 18)
    monkeypatch.setattr(
        gate,
        "check_freshness",
        lambda *a, **k: SimpleNamespace(expected_trade_date=expected, level="ok"),
    )
    monkeypatch.setattr(
        gate,
        "_type_snapshot",
        lambda settings, types: {
            asset: {
                "n": counts.get(asset, 0),
                "with_returns": counts.get(asset, 0),
                "returns_as_of": expected,
            }
            for asset in types
        },
    )
    monkeypatch.setattr(gate, "_stock_bars_mode", lambda settings: expected)
    monkeypatch.setattr(gate, "_status_breakdown", lambda *a, **k: status)
    monkeypatch.setattr(gate, "_status_samples", lambda *a, **k: samples or [])
    assert _td  # 保持导入被使用


def test_unknown_blocks_even_when_coverage_is_99_percent(monkeypatch) -> None:
    """1,431/1,715 = 83% 不能放行，99% 同样不能：只要有一只未确认就不算全集。"""
    import app.data.calendar as calendar_mod

    monkeypatch.setattr(calendar_mod, "get_calendar", lambda: _WeekdayCalendar())
    _wire_check(
        monkeypatch,
        counts={"etf": 100},
        status={"etf": {"ok": 99, "unknown": 1}},
        samples=[{"code": "159999", "name": "测试ETF", "asset_type": "etf"}],
    )

    readiness = gate.check_universe_ready(load_settings(), ["etf"])
    assert readiness.ready is False
    gap = next(g for g in readiness.gaps if g["kind"] == "unconfirmed")
    assert gap["count"] == 1
    assert gap["samples"][0]["code"] == "159999"
    assert readiness.status["etf"]["unknown"] == 1
    assert "etf_history" in readiness.manual_steps
    assert "覆盖率" in gap["message"]


def test_determinate_statuses_pass_even_with_low_data_coverage(monkeypatch) -> None:
    """有确定状态（新发/未上市/源不覆盖）就不卡闸门，哪怕「有收益」比例不高。"""
    import app.data.calendar as calendar_mod

    monkeypatch.setattr(calendar_mod, "get_calendar", lambda: _WeekdayCalendar())
    _wire_check(
        monkeypatch,
        counts={"etf": 100},
        status={"etf": {"ok": 83, "insufficient": 10, "unlisted": 7}},
    )

    readiness = gate.check_universe_ready(load_settings(), ["etf"])
    assert readiness.ready is True, "已确认无数据不算缺口，只有 unknown 才卡"
    assert readiness.status["etf"]["unlisted"] == 7
    assert "未上市" in readiness.message


def test_fund_status_classification_is_determinate(monkeypatch) -> None:
    """基金的三类归因（有数据/历史不足/源不覆盖）都算确定状态。"""
    import app.data.calendar as calendar_mod

    monkeypatch.setattr(calendar_mod, "get_calendar", lambda: _WeekdayCalendar())
    _wire_check(
        monkeypatch,
        counts={"fund": 100},
        status={"fund": {"ok": 66, "insufficient": 8, "no_source": 26}},
    )

    readiness = gate.check_universe_ready(load_settings(), ["fund"])
    assert readiness.ready is True
    assert "源不覆盖该份额" in readiness.message


# ---------------------------------------------------------------------------
# 9. 基金候选来自全量池，而不是 watchlist 子集
# ---------------------------------------------------------------------------

def test_fund_candidates_use_full_pool(monkeypatch) -> None:
    import app.analysis.fund as fund_mod
    import app.analysis.trade_plan as tp

    codes = [f"{i:06d}" for i in range(500)]
    monkeypatch.setattr(
        tp,
        "_full_fund_pool_codes",
        lambda settings, prefilter_limit: (
            codes,
            {"pool_total": 18234, "with_ret_1y": 12000, "missing_ret_1y": 6234, "prefiltered": len(codes)},
        ),
    )
    received: list[list[str]] = []

    def fake_screen(settings, *, codes=None, persist=True):
        received.append(list(codes or []))
        return []

    monkeypatch.setattr(fund_mod, "screen_funds", fake_screen)

    settings = load_settings()
    candidates, notes = tp._screen_fund_candidates(settings, limit=3)
    assert candidates == []
    assert received == [codes], "必须用全量基金池预筛结果，不能退回 settings.watchlist.funds"
    assert any("全量基金池" in note for note in notes)
