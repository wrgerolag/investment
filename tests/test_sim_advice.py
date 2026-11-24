"""条件单跟单（E 账户）闭环回归：T-1 冻结 → T 自动执行 → 短板诊断。

为什么必须有这些测试
------------------
用户要的是"不投真钱也能试出策略可用不可用、哪里不足"。这条链路上每一个
静默失效都会让实验**看起来在跑、实际什么都没验证**：

  * 采纳按 `status='pending'` 过滤 → 追踪报告先把计划判过期，E 永远采纳不到
    历史推荐（本文件 `test_adopt_ignores_mutable_status` 锁住修订后的口径）；
  * 执行日不晚于计划日 → 用当天收盘后生成的推荐在当天成交 = 未来函数；
  * 成交价另叠滑点 → 条件单按触发价成交却被重复惩罚，收益系统性偏低；
  * 当日买入当日触止损被"出场先于入场"吞掉 → 最需要暴露的短板（止损太近）
    在台账里完全看不见；
  * 一次性全采纳 → 同一标的后续推荐全被判重复，回测样本被腰斩。

因此这里既测纯函数口径，也用**内存 SQLite 镜像**走真实的
DB→采纳→引擎撮合→落库→恢复 路径（与 test_sim_cross_process 同一手法）。
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pandas as pd
import pytest
from sqlalchemy import (
    BigInteger,
    Column,
    Integer,
    MetaData,
    Table,
    UniqueConstraint,
    create_engine,
    func,
    select,
)
from sqlalchemy.pool import StaticPool

from app.config import (
    AdviceFollowSettings,
    AppSettings,
    SimulationSettings,
)
from app.models import (
    sim_account,
    sim_advice_order,
    sim_decision,
    sim_equity,
    sim_position,
    sim_trade,
    trade_plan,
)
from app.sim.advice import (
    MIN_CLOSED_SAMPLE,
    AdviceOrder,
    adopt_plans,
    classify_reject,
    diagnose,
    effective_tiers,
    entry_signal,
    exit_signal,
    load_orders,
    persist_orders,
    size_target,
    strategy_weaknesses,
    trailing_distance_of,
)
from app.sim.broker import MarketSnapshot, TradingCostSettings
from app.sim.engine import MarketData, SimEngine
from app.sim.runner import SimRunner

ACCOUNT = "E-test"
CODE = "600000"
FUND = "009267"

_MIRROR_TABLES = (
    sim_account, sim_position, sim_decision, sim_equity, sim_trade,
    sim_advice_order, trade_plan,
)
_MIRROR_UNIQUE = {
    "sim_position": [UniqueConstraint("account_id", "code", name="uq_sim_position_account_code")],
    "sim_decision": [UniqueConstraint("account_id", "trade_date", name="uq_sim_decision_account_date")],
    "sim_equity": [UniqueConstraint("account_id", "trade_date", name="uq_sim_equity_account_date")],
    "sim_advice_order": [UniqueConstraint("account_id", "plan_id", name="uq_sim_advice_account_plan")],
}


def _mirror_engine():
    """内存 SQLite + 七张表镜像（BIGINT IDENTITY 主键换成 INTEGER 自增）。"""
    metadata = MetaData()
    for table in _MIRROR_TABLES:
        columns = []
        for column in table.columns:
            if column.name == "id" and isinstance(column.type, BigInteger):
                columns.append(Column("id", Integer, primary_key=True, autoincrement=True))
            else:
                columns.append(column._copy())
        Table(table.name, metadata, *columns, *_MIRROR_UNIQUE.get(table.name, []))
    # StaticPool + check_same_thread=False：TestClient 在 portal 线程里跑 ASGI，
    # 普通内存库每连接一份，app 线程看到的会是空库（"no such table" -> 500）。
    # 单连接共享后，HTTP 层测试与业务层测试看到同一个库（与 test_web_api 同手法）。
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    metadata.create_all(engine)
    return engine


def _coerce_dates(frame: pd.DataFrame) -> pd.DataFrame:
    for column in ("trade_date", "last_settle_date", "open_date", "nav_date"):
        if column in frame.columns:
            frame[column] = pd.to_datetime(frame[column], errors="coerce")
            frame[column] = frame[column].apply(
                lambda v: v.date() if pd.notna(v) and hasattr(v, "date") else v
            )
    return frame


@pytest.fixture
def advice_db(monkeypatch):
    """镜像库；engine / advice / runner 三个模块的 get_engine 全部指向它。

    注意必须逐个模块打桩：它们都是 `from app.db import get_engine`，
    只改 `app.db.get_engine` 不会影响已经绑定到模块命名空间里的引用。
    """
    engine = _mirror_engine()
    for module in ("app.sim.engine", "app.sim.advice", "app.sim.runner", "app.db"):
        monkeypatch.setattr(f"{module}.get_engine", lambda *a, **k: engine)

    import app.sim.engine as engine_module
    import app.sim.runner as runner_module

    for module in (engine_module, runner_module):
        real_read_df = module.read_df

        def patched(stmt, params=None, _real=real_read_df, **kwargs):
            return _coerce_dates(_real(stmt, params, **kwargs))

        monkeypatch.setattr(module, "read_df", patched)
    yield engine
    engine.dispose()


# ---------------------------------------------------------------------------
# 构造工具
# ---------------------------------------------------------------------------


def days(n: int, start: date = date(2024, 1, 2)) -> list[date]:
    out: list[date] = []
    day = start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def make_bars(spec: list[tuple[date, float, float, float, float]]) -> pd.DataFrame:
    """(日期, 开, 高, 低, 收) -> 日线帧。"""
    return pd.DataFrame(
        [
            {"trade_date": pd.Timestamp(d), "open": o, "high": h, "low": low, "close": c, "volume": 1e6}
            for d, o, h, low, c in spec
        ]
    )


def flat_bars(day_list: list[date], price: float = 10.5) -> pd.DataFrame:
    return make_bars([(d, price, price * 1.01, price * 0.99, price) for d in day_list])


def make_settings(**advice_kw) -> AppSettings:
    advice_kw.setdefault("account_id", ACCOUNT)
    advice_kw.setdefault("initial_cash", 100000.0)
    return AppSettings(
        simulation=SimulationSettings(
            accounts=[],
            cash_annual_yield=0.0,  # 关掉现金利息，让断言只看撮合本身
            advice_follow=AdviceFollowSettings(**advice_kw),
        )
    )


def build_engine(settings: AppSettings, market_frames: dict[str, pd.DataFrame],
                 types: dict[str, str] | None = None) -> SimEngine:
    eng = SimEngine(
        settings,
        # **故意给非零滑点**：条件单成交价必须仍是触发价（不另叠滑点）
        costs=TradingCostSettings(slippage_rate=0.0005),
        rebalance_band=0.0,
    )
    market = MarketData()
    for code, frame in market_frames.items():
        market.add(code, frame, asset_type=(types or {}).get(code, "stock"))
    eng.market = market
    return eng


def attach(eng: SimEngine, settings: AppSettings, codes: list[str]) -> None:
    cfg = settings.simulation.advice_follow
    eng.add_account(
        cfg.account_id, strategy="advice-follow", initial_cash=cfg.initial_cash,
        name="E 测试", params=dict(cfg.as_account().params), universe=codes,
    )
    eng.load_advice_orders(cfg.account_id)


def insert_plan(engine, **kw) -> int:
    row = {
        "plan_date": date(2024, 1, 2),
        "kind": "stock",
        "code": CODE,
        "name": "浦发银行",
        "asset_type": "stock",
        "action": "buy",
        "entry_trigger": 10.0,
        "stop_price": 9.0,
        "take_profit_json": json.dumps([{"label": "首档", "price": 12.0}]),
        "weight": 0.10,
        "shares": 1000.0,
        "amount": 10000.0,
        "expires_on": date(2024, 1, 12),
        "status": "pending",
        "holding_mode": "trading",
    }
    row.update(kw)
    with engine.begin() as conn:
        result = conn.execute(trade_plan.insert().values(**row))
        return int(result.inserted_primary_key[0])


def order_rows(engine) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(sim_advice_order)).mappings().all()]


def trade_rows(engine) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(sim_trade)).mappings().all()]


def count(engine, table) -> int:
    with engine.connect() as conn:
        return int(conn.execute(select(func.count()).select_from(table)).scalar_one())


def snap(day: date, *, open_: float, high: float, low: float, close: float,
         code: str = CODE, asset_type: str = "stock") -> MarketSnapshot:
    return MarketSnapshot(
        code=code, trade_date=day, open=open_, high=high, low=low, close=close,
        volume=1e6, asset_type=asset_type,
    )


def make_order(**kw) -> AdviceOrder:
    base = {
        "account_id": ACCOUNT, "plan_id": 1, "plan_date": date(2024, 1, 2), "code": CODE,
        "entry_trigger": 10.0, "stop_price": 9.0, "effective_stop": 9.0,
        "take_profit_json": json.dumps([{"price": 12.0}]),
        "status": "filled", "filled_shares": 1000.0, "fill_price": 10.0,
        "fill_date": date(2024, 1, 3), "remaining_fraction": 1.0, "running_max": 10.5,
    }
    base.update(kw)
    order = AdviceOrder(**base)
    order.refresh_tiers()
    return order


# ---------------------------------------------------------------------------
# 纯函数：入场口径
# ---------------------------------------------------------------------------


class TestEntrySignal:
    def test_no_lookahead_on_plan_day(self) -> None:
        """计划当日收盘后才生成，当天绝不成交（否则是未来函数）。"""
        order = make_order(status="pending", plan_date=date(2024, 1, 3))
        signal = entry_signal(order, snap(date(2024, 1, 3), open_=10.2, high=10.3, low=9.0, close=9.5),
                              date(2024, 1, 3))
        assert signal.action == "wait"
        assert "无前视" in signal.note

    def test_no_lookahead_before_plan_day(self) -> None:
        order = make_order(status="pending", plan_date=date(2024, 1, 5))
        signal = entry_signal(order, snap(date(2024, 1, 3), open_=10.2, high=10.3, low=9.0, close=9.5),
                              date(2024, 1, 3))
        assert signal.action == "wait"

    def test_fill_at_trigger_when_low_touches(self) -> None:
        order = make_order(status="pending")
        signal = entry_signal(order, snap(date(2024, 1, 3), open_=10.2, high=10.3, low=9.9, close=10.0),
                              date(2024, 1, 3))
        assert signal.action == "fill"
        assert signal.price == pytest.approx(10.0)

    def test_gap_down_fills_at_open(self) -> None:
        """跳空低开：实盘不可能成交在触发价上，只能按开盘价（更便宜）。"""
        order = make_order(status="pending")
        signal = entry_signal(order, snap(date(2024, 1, 3), open_=9.5, high=9.8, low=9.4, close=9.7),
                              date(2024, 1, 3))
        assert signal.action == "fill"
        assert signal.price == pytest.approx(9.5)

    def test_wait_when_low_above_trigger(self) -> None:
        order = make_order(status="pending")
        signal = entry_signal(order, snap(date(2024, 1, 3), open_=10.4, high=10.6, low=10.2, close=10.5),
                              date(2024, 1, 3))
        assert signal.action == "wait"

    def test_fund_no_longer_priced_at_nav(self) -> None:
        """场外基金已停用（ETF-only）：条件单不再有净值专用分支，按通用限价口径看当日最低价。"""
        order = make_order(status="pending", kind="fund", asset_type="fund", code=FUND,
                           entry_trigger=1.20)
        day = date(2024, 1, 3)
        hit = entry_signal(order, snap(day, open_=1.19, high=1.19, low=1.19, close=1.19,
                                       code=FUND, asset_type="fund"), day)
        assert hit.action == "fill"
        assert hit.price == pytest.approx(1.19)
        # 旧口径"净值没到触发价就 wait"已随场外能力删除；现在与股票/ETF 一致：low 触及即成交
        touched = entry_signal(order, snap(day, open_=1.25, high=1.25, low=1.10, close=1.25,
                                           code=FUND, asset_type="fund"), day)
        assert touched.action == "fill"
        assert touched.price == pytest.approx(1.20)

    def test_limit_reject_when_price_above_limit(self) -> None:
        order = make_order(status="pending", entry_limit=9.6)
        signal = entry_signal(order, snap(date(2024, 1, 3), open_=10.2, high=10.3, low=9.9, close=10.0),
                              date(2024, 1, 3))
        assert signal.action == "limit_reject"
        assert classify_reject(signal.note) == "limit_price"

    def test_expire_after_ttl(self) -> None:
        order = make_order(status="pending", expires_on=date(2024, 1, 4))
        signal = entry_signal(order, snap(date(2024, 1, 5), open_=10.4, high=10.6, low=10.2, close=10.5),
                              date(2024, 1, 5))
        assert signal.action == "expire"
        assert "不是亏损" in signal.note

    def test_no_market_data_waits(self) -> None:
        order = make_order(status="pending")
        assert entry_signal(order, None, date(2024, 1, 3)).action == "wait"

    def test_missing_trigger_expires(self) -> None:
        order = make_order(status="pending", entry_trigger=None)
        assert entry_signal(order, snap(date(2024, 1, 3), open_=10.2, high=10.3, low=9.9, close=10.0),
                            date(2024, 1, 3)).action == "expire"


# ---------------------------------------------------------------------------
# 纯函数：出场状态机
# ---------------------------------------------------------------------------


class TestExitSignal:
    def test_stop_beats_take_profit_same_day(self) -> None:
        """同日既触止损又触止盈：日线无法判断先后，取最坏情况（止损）。"""
        order = make_order(take_profit_json=json.dumps([{"price": 11.0}]))
        signal = exit_signal(order, snap(date(2024, 1, 4), open_=10.0, high=11.5, low=8.8, close=10.8))
        assert signal.kind == "stop"
        assert signal.price == pytest.approx(9.0)
        assert signal.fraction == pytest.approx(1.0)

    def test_gap_through_stop_settles_at_open(self) -> None:
        order = make_order()
        signal = exit_signal(order, snap(date(2024, 1, 4), open_=8.5, high=8.7, low=8.2, close=8.4))
        assert signal.kind == "stop"
        assert signal.price == pytest.approx(8.5), "跳空穿越止损只能按开盘价结算"

    def test_close_confirm_uses_buffer(self) -> None:
        order = make_order(stop_confirm="close", stop_confirm_buffer=0.003)
        day = date(2024, 1, 4)
        # low 穿了止损但收盘没穿 -> close 口径不该离场
        hold = exit_signal(order, snap(day, open_=9.5, high=9.6, low=8.9, close=9.2))
        assert hold.kind == "hold"
        out = exit_signal(order, snap(day, open_=9.0, high=9.1, low=8.8, close=8.95))
        assert out.kind == "stop"

    def test_tier_partial_exit_moves_stop(self) -> None:
        order = make_order(exit_rules_json=json.dumps([
            {"price": 11.0, "sell_fraction": 0.5, "stop_after": 10.2},
            {"price": 12.0, "sell_fraction": 1.0},
        ]))
        signal = exit_signal(order, snap(date(2024, 1, 4), open_=10.6, high=11.2, low=10.5, close=11.0))
        assert signal.kind == "tier"
        assert signal.fraction == pytest.approx(0.5)
        assert signal.stop_after == pytest.approx(10.2)
        assert signal.tier_index == 0

    def test_gap_up_tier_fills_at_open(self) -> None:
        order = make_order(take_profit_json=json.dumps([{"price": 11.0}]))
        signal = exit_signal(order, snap(date(2024, 1, 4), open_=11.5, high=11.8, low=11.2, close=11.6))
        assert signal.kind == "tier"
        assert signal.price == pytest.approx(11.5)

    def test_trailing_exit(self) -> None:
        order = make_order(trailing_distance=0.5, running_max=11.0,
                           take_profit_json=None, stop_price=None, effective_stop=None)
        signal = exit_signal(order, snap(date(2024, 1, 4), open_=10.6, high=10.7, low=10.3, close=10.4))
        assert signal.kind == "trailing"
        assert signal.price == pytest.approx(10.4)

    def test_time_stop(self) -> None:
        order = make_order(max_holding_days=5, bars_held=5, take_profit_json=None,
                           stop_price=None, effective_stop=None)
        signal = exit_signal(order, snap(date(2024, 1, 4), open_=10.5, high=10.6, low=10.4, close=10.5))
        assert signal.kind == "time_stop"

    def test_hold_when_nothing_triggered(self) -> None:
        """模拟仓不像追踪报告那样在观察期末强制结算：没触发就继续持有。"""
        order = make_order()
        signal = exit_signal(order, snap(date(2024, 1, 4), open_=10.4, high=10.6, low=10.1, close=10.5))
        assert signal.kind == "hold"

    def test_no_market_data_holds(self) -> None:
        assert exit_signal(make_order(), None).kind == "hold"


class TestParamParsing:
    def test_legacy_plan_degrades_to_first_tier_full_exit(self) -> None:
        tiers = effective_tiers(None, json.dumps([{"price": 11.0}, {"price": 12.0}]))
        assert len(tiers) == 1
        assert tiers[0]["sell_fraction"] == pytest.approx(1.0)
        assert "旧计划全平" in tiers[0]["label"]

    def test_structured_ladder_wins(self) -> None:
        tiers = effective_tiers(
            json.dumps([{"price": 11.0, "sell_fraction": 0.4}, {"price": 12.0, "sell_fraction": 0.6}]),
            json.dumps([{"price": 99.0}]),
        )
        assert [t["price"] for t in tiers] == [11.0, 12.0]
        assert [t["sell_fraction"] for t in tiers] == [0.4, 0.6]

    def test_no_take_profit_means_no_tiers(self) -> None:
        assert effective_tiers(None, None) == []

    def test_long_term_disables_trailing(self) -> None:
        payload = json.dumps({"enabled": True, "distance": 0.5})
        assert trailing_distance_of(payload, "long_term") is None
        assert trailing_distance_of(payload, "trading") == pytest.approx(0.5)
        assert trailing_distance_of(json.dumps({"enabled": False, "distance": 0.5}), "trading") is None

    @pytest.mark.parametrize(
        ("reason", "expected"),
        [
            ("限价未满足：成交价 10 高于委托上限 9.6", "limit_price"),
            ("无可卖份额（T+1）：今日买入 1000 份", "t1"),
            ("涨停，无法买入（日线近似判定）", "limit_board"),
            ("当日无行情（停牌）", "limit_board"),
            ("持仓数上限 8：已持有 8 个标的", "position_cap"),
            ("现金不足：可投金额 50 元低于最小交易金额 100 元", "cash_lot"),
            ("不足 1 手（100 股）", "cash_lot"),
            ("莫名其妙的原因", "other"),
        ],
    )
    def test_classify_reject(self, reason: str, expected: str) -> None:
        assert classify_reject(reason) == expected


class TestSizeTarget:
    def test_weight_scales_to_account_equity(self) -> None:
        """按权重缩放，不搬 trade_plan.amount（那是用户真实组合的规模）。"""
        cfg = AdviceFollowSettings()
        order = make_order(plan_weight=0.10, plan_amount=7473.0)
        target, why = size_target(order, equity=100000.0, cash=100000.0, cfg=cfg)
        assert why == ""
        assert target == pytest.approx(10000.0)

    def test_equal_weight_fallback(self) -> None:
        cfg = AdviceFollowSettings(max_positions=8)
        target, why = size_target(make_order(plan_weight=None), equity=100000.0, cash=100000.0, cfg=cfg)
        assert why == ""
        assert target == pytest.approx(12500.0)

    def test_per_position_cap_binds(self) -> None:
        cfg = AdviceFollowSettings(per_position_cap=0.05)
        target, _ = size_target(make_order(plan_weight=0.30), equity=100000.0, cash=100000.0, cfg=cfg)
        assert target == pytest.approx(5000.0)

    def test_max_invested_room_binds(self) -> None:
        cfg = AdviceFollowSettings(max_invested=0.95)
        # 已投 94000，只剩 1000 的空间
        target, _ = size_target(make_order(plan_weight=0.10), equity=100000.0, cash=6000.0, cfg=cfg)
        assert target == pytest.approx(1000.0)

    def test_cash_binds_and_rejects_below_minimum(self) -> None:
        # max_invested=1.0 才轮得到现金当约束：否则总仓位空间(0.95×权益−已投)
        # 恒小于现金，先撞的是仓位上限
        cfg = AdviceFollowSettings(max_invested=1.0)
        target, why = size_target(make_order(plan_weight=0.10), equity=100000.0, cash=50.0, cfg=cfg)
        assert target == 0.0
        assert "现金不足" in why
        assert classify_reject(why) == "cash_lot"

    def test_position_cap_rejection_is_labelled_as_cap(self) -> None:
        cfg = AdviceFollowSettings(max_invested=0.95)
        # 已投 95000 = 上限，剩余空间 0
        target, why = size_target(make_order(plan_weight=0.10), equity=100000.0, cash=5000.0, cfg=cfg)
        assert target == 0.0
        assert "仓位上限" in why
        assert classify_reject(why) == "position_cap"


# ---------------------------------------------------------------------------
# 采纳（冻结快照）
# ---------------------------------------------------------------------------


class TestAdopt:
    def test_freezes_parameters(self, advice_db) -> None:
        settings = make_settings()
        plan_id = insert_plan(advice_db, entry_trigger=10.0, stop_price=9.0, weight=0.10)
        result = adopt_plans(settings, ACCOUNT, date(2024, 1, 3))
        assert result["adopted"] == 1
        order = load_orders(settings, ACCOUNT)[0]
        assert order.plan_id == plan_id
        assert order.entry_trigger == pytest.approx(10.0)
        assert order.effective_stop == pytest.approx(9.0)
        assert order.plan_weight == pytest.approx(0.10)
        assert order.status == "pending"
        assert "旧计划无结构化阶梯" in order.notes

    def test_idempotent(self, advice_db) -> None:
        settings = make_settings()
        insert_plan(advice_db)
        first = adopt_plans(settings, ACCOUNT, date(2024, 1, 3))
        second = adopt_plans(settings, ACCOUNT, date(2024, 1, 4))
        assert first["adopted"] == 1
        assert second["adopted"] == 0
        assert count(advice_db, sim_advice_order) == 1

    def test_frozen_params_survive_plan_edits(self, advice_db) -> None:
        """冻结之后 trade_plan 再改也不影响已采纳的单（可复现的前提）。"""
        settings = make_settings()
        plan_id = insert_plan(advice_db, entry_trigger=10.0)
        adopt_plans(settings, ACCOUNT, date(2024, 1, 3))
        with advice_db.begin() as conn:
            conn.execute(trade_plan.update().where(trade_plan.c.id == plan_id).values(entry_trigger=88.0))
        order = load_orders(settings, ACCOUNT)[0]
        assert order.entry_trigger == pytest.approx(10.0)

    def test_adopt_ignores_mutable_status(self, advice_db) -> None:
        """口径修订：status 是台账/追踪的可变产物，不是采纳判据。

        追踪报告会把过期计划写成 expired（plan_tracking.py:830/1234）、
        用户手工确认会写成 done（:1168）。按 pending 过滤会让 E 永远漏掉
        那批历史推荐——几天没开程序，实验就空转。
        """
        settings = make_settings()
        insert_plan(advice_db, code="600000", status="expired")
        insert_plan(advice_db, code="600011", status="done")
        result = adopt_plans(settings, ACCOUNT, date(2024, 1, 3))
        assert result["adopted"] == 2

    def test_blocked_and_non_buy_are_skipped(self, advice_db) -> None:
        settings = make_settings()
        insert_plan(advice_db, code="600000", blocked="不足 1 手")
        insert_plan(advice_db, code="600011", action="watch")
        insert_plan(advice_db, code="600018", entry_trigger=None)
        insert_plan(advice_db, code="600027")
        result = adopt_plans(settings, ACCOUNT, date(2024, 1, 3))
        assert result["adopted"] == 1
        assert load_orders(settings, ACCOUNT)[0].code == "600027"

    def test_duplicate_code_cancelled(self, advice_db) -> None:
        settings = make_settings()
        insert_plan(advice_db, code=CODE, plan_date=date(2024, 1, 2))
        insert_plan(advice_db, code=CODE, plan_date=date(2024, 1, 3))
        adopt_plans(settings, ACCOUNT, date(2024, 1, 2))
        result = adopt_plans(settings, ACCOUNT, date(2024, 1, 3), since=date(2024, 1, 2))
        assert result["duplicates"] == 1
        orders = load_orders(settings, ACCOUNT)
        assert [o.status for o in orders] == ["pending", "cancelled"]
        assert orders[1].outcome == "duplicate"

    def test_daily_adoption_does_not_cancel_later_recommendations(self, advice_db) -> None:
        """逐日采纳：前一张单平仓后，同一标的的新推荐必须能再次采纳。

        一次性全采纳会把后来那些全判成重复——回测样本被腰斩。
        """
        settings = make_settings()
        insert_plan(advice_db, code=CODE, plan_date=date(2024, 1, 2))
        insert_plan(advice_db, code=CODE, plan_date=date(2024, 1, 8))
        orders: list[AdviceOrder] = []
        adopt_plans(settings, ACCOUNT, date(2024, 1, 3), existing=orders)
        assert len(orders) == 1
        orders[0].status = "closed"  # 前一张单已平仓
        adopt_plans(settings, ACCOUNT, date(2024, 1, 9), existing=orders, since=date(2024, 1, 2))
        assert len(orders) == 2
        assert orders[1].status == "pending"

    def test_plan_day_not_adopted_before_it_exists(self, advice_db) -> None:
        settings = make_settings()
        insert_plan(advice_db, plan_date=date(2024, 1, 5))
        assert adopt_plans(settings, ACCOUNT, date(2024, 1, 3))["adopted"] == 0
        assert adopt_plans(settings, ACCOUNT, date(2024, 1, 5))["adopted"] == 1


# ---------------------------------------------------------------------------
# 端到端：冻结 → 次日成交 → 出场 → 落库
# ---------------------------------------------------------------------------


class TestExecutionLoop:
    def test_fill_next_day_at_trigger_without_extra_slippage(self, advice_db) -> None:
        settings = make_settings()
        insert_plan(advice_db, plan_date=date(2024, 1, 2), entry_trigger=10.0, stop_price=9.0)
        d = days(4)
        frames = {CODE: make_bars([
            (d[0], 10.5, 10.6, 10.4, 10.5),   # 计划日：不成交
            (d[1], 10.2, 10.3, 9.9, 10.0),    # 触发：按 10.0 成交
            (d[2], 10.1, 10.4, 10.0, 10.3),
            (d[3], 10.3, 10.5, 10.2, 10.4),
        ])}
        eng = build_engine(settings, frames)
        attach(eng, settings, [CODE])
        adopt_plans(settings, ACCOUNT, d[0], existing=eng.advice_orders(ACCOUNT))
        results: list = []
        eng.run(ACCOUNT, d, on_day=results.append)

        assert not results[0].orders, "计划日当天不成交（无前视）"
        buys = [t for t in trade_rows(advice_db) if t["side"] == "buy"]
        assert len(buys) == 1
        assert buys[0]["trade_date"] == d[1]
        assert float(buys[0]["price"]) == pytest.approx(10.0), "条件单成交价=触发价，不另叠滑点"
        order = load_orders(settings, ACCOUNT)[0]
        assert order.status == "filled"
        assert order.fill_date == d[1]
        # cost_basis = 买入成交额 + 买入费用（realized_pct 的分母，真实现金流口径）
        gross = float(buys[0]["price"]) * float(buys[0]["shares"])
        assert order.cost_basis == pytest.approx(gross + order.fees, abs=0.01)
        assert eng.accounts[ACCOUNT].cash == pytest.approx(100000.0 - order.cost_basis, abs=0.01)

    def test_stop_exit_realized_pct_uses_real_cash_flow(self, advice_db) -> None:
        settings = make_settings()
        insert_plan(advice_db, plan_date=date(2024, 1, 2), entry_trigger=10.0, stop_price=9.0)
        d = days(3)
        frames = {CODE: make_bars([
            (d[0], 10.5, 10.6, 10.4, 10.5),
            (d[1], 10.2, 10.3, 9.9, 10.0),   # 买 @10.0
            (d[2], 9.8, 9.9, 8.8, 8.9),      # 触止损 9.0（开盘 9.8 未穿越）
        ])}
        eng = build_engine(settings, frames)
        attach(eng, settings, [CODE])
        adopt_plans(settings, ACCOUNT, d[0], existing=eng.advice_orders(ACCOUNT))
        eng.run(ACCOUNT, d)

        order = load_orders(settings, ACCOUNT)[0]
        assert order.status == "closed"
        assert order.outcome == "stopped"
        assert order.resolve_price == pytest.approx(9.0)
        assert order.remaining_fraction == pytest.approx(0.0)
        # 真实现金流：毛亏 10%，再扣两边费用 -> 略低于 -10%
        assert -0.13 < order.realized_pct < -0.095
        sells = [t for t in trade_rows(advice_db) if t["side"] == "sell"]
        assert len(sells) == 1
        assert float(sells[0]["price"]) == pytest.approx(9.0)
        assert count(advice_db, sim_position) == 0, "平仓后零持仓要清掉"

    def test_same_day_stop_is_recorded_as_t1_rejection(self, advice_db) -> None:
        """当日买入当日触止损：T+1 卖不掉，但**必须显式留痕**。

        这是"止损给得太近"的策略短板证据。若因为"出场先于入场"就吞掉，
        台账上看起来像这一天什么都没发生——用户永远发现不了这个短板。
        """
        settings = make_settings()
        insert_plan(advice_db, plan_date=date(2024, 1, 2), entry_trigger=10.0, stop_price=9.0)
        d = days(3)
        frames = {CODE: make_bars([
            (d[0], 10.5, 10.6, 10.4, 10.5),
            (d[1], 10.2, 10.3, 8.5, 8.8),    # 触发买入 @10.0，同日击穿止损 9.0
            (d[2], 8.9, 9.0, 8.7, 8.8),      # 次日跳空低开 -> 按开盘 8.9 结算
        ])}
        eng = build_engine(settings, frames)
        attach(eng, settings, [CODE])
        adopt_plans(settings, ACCOUNT, d[0], existing=eng.advice_orders(ACCOUNT))
        results: list = []
        eng.run(ACCOUNT, d, on_day=results.append)

        assert results[1].skipped, "当日 T+1 拒单必须进台账"
        reason = results[1].skipped[0].rejected_reason or ""
        assert classify_reject(reason) == "t1"
        order = load_orders(settings, ACCOUNT)[0]
        assert order.reject_count >= 1
        assert order.status == "closed"
        assert order.resolve_price == pytest.approx(8.9)
        with advice_db.connect() as conn:
            row = conn.execute(
                select(sim_decision.c.skipped_json).where(sim_decision.c.trade_date == d[1])
            ).first()
        assert row is not None
        assert "T+1" in str(row[0]) or "无可卖份额" in str(row[0])

    def test_tier_ladder_partial_then_full(self, advice_db) -> None:
        settings = make_settings()
        insert_plan(
            advice_db, plan_date=date(2024, 1, 2), entry_trigger=10.0, stop_price=9.0,
            exit_rules_json=json.dumps([
                {"tier": 1, "price": 11.0, "sell_fraction": 0.5, "stop_after": 10.2},
                {"tier": 2, "price": 12.0, "sell_fraction": 1.0},
            ]),
        )
        d = days(4)
        frames = {CODE: make_bars([
            (d[0], 10.5, 10.6, 10.4, 10.5),
            (d[1], 10.2, 10.3, 9.9, 10.0),   # 买 @10.0
            (d[2], 10.6, 11.2, 10.5, 11.0),  # 首档：卖一半，止损上移 10.2
            (d[3], 11.6, 12.2, 11.5, 12.0),  # 次档：卖光
        ])}
        eng = build_engine(settings, frames)
        attach(eng, settings, [CODE])
        adopt_plans(settings, ACCOUNT, d[0], existing=eng.advice_orders(ACCOUNT))
        eng.run(ACCOUNT, d)

        order = load_orders(settings, ACCOUNT)[0]
        assert order.status == "closed"
        assert order.outcome == "taken_profit"
        assert order.tier == 2
        assert order.realized_pct > 0.05
        sells = [t for t in trade_rows(advice_db) if t["side"] == "sell"]
        assert len(sells) == 2
        # 买到 900 股（预算留出费用空间后按整手取整），半仓 450 股再按整手向下取整 = 400
        assert float(sells[0]["shares"]) == pytest.approx(400.0)
        assert float(sells[0]["price"]) == pytest.approx(11.0)
        assert float(sells[1]["shares"]) == pytest.approx(500.0)

    def test_fund_order_uses_generic_matching(self, advice_db) -> None:
        """场外基金已停用（ETF-only）：不再有净值申购/小数份额分支，改走通用撮合与整手取整。"""
        settings = make_settings()
        insert_plan(advice_db, plan_date=date(2024, 1, 2), kind="fund", code=FUND,
                    asset_type="fund", name="易方达蓝筹精选", entry_trigger=1.20,
                    stop_price=1.10, take_profit_json=None, weight=0.10)
        d = days(3)
        frames = {FUND: make_bars([
            (d[0], 1.25, 1.25, 1.25, 1.25),
            (d[1], 1.19, 1.19, 1.19, 1.19),  # 低开跌破触发价 -> 按开盘价 1.19 成交
            (d[2], 1.21, 1.21, 1.21, 1.21),
        ])}
        eng = build_engine(settings, frames, types={FUND: "fund"})
        attach(eng, settings, [FUND])
        adopt_plans(settings, ACCOUNT, d[0], existing=eng.advice_orders(ACCOUNT))
        eng.run(ACCOUNT, d)

        order = load_orders(settings, ACCOUNT)[0]
        assert order.status == "filled"
        assert order.fill_price == pytest.approx(1.19)
        buys = [t for t in trade_rows(advice_db) if t["side"] == "buy"]
        assert float(buys[0]["price"]) == pytest.approx(1.19)
        assert float(buys[0]["shares"]) > 0

    def test_expiry_is_not_a_loss(self, advice_db) -> None:
        settings = make_settings()
        insert_plan(advice_db, plan_date=date(2024, 1, 2), entry_trigger=9.0,
                    expires_on=date(2024, 1, 4))
        d = days(4)
        frames = {CODE: flat_bars(d, 10.5)}  # 从未跌到 9.0
        eng = build_engine(settings, frames)
        attach(eng, settings, [CODE])
        adopt_plans(settings, ACCOUNT, d[0], existing=eng.advice_orders(ACCOUNT))
        eng.run(ACCOUNT, d)

        order = load_orders(settings, ACCOUNT)[0]
        assert order.status == "expired"
        assert order.outcome == "not_filled"
        assert count(advice_db, sim_trade) == 0
        assert eng.accounts[ACCOUNT].cash == pytest.approx(100000.0)
        report = diagnose([order])
        assert report["closed"] == 0
        assert report["expired_not_filled"] == 1
        assert report["win_rate"] is None, "没有已平仓样本就不给胜率（不是 0%）"

    def test_max_positions_rejection_is_visible(self, advice_db) -> None:
        settings = make_settings(max_positions=1)
        insert_plan(advice_db, plan_date=date(2024, 1, 2), code=CODE, entry_trigger=10.0)
        insert_plan(advice_db, plan_date=date(2024, 1, 2), code="600011", entry_trigger=10.0)
        d = days(3)
        frames = {
            CODE: make_bars([(d[0], 10.5, 10.6, 10.4, 10.5), (d[1], 10.2, 10.3, 9.9, 10.0),
                             (d[2], 10.1, 10.3, 10.0, 10.2)]),
            "600011": make_bars([(d[0], 10.5, 10.6, 10.4, 10.5), (d[1], 10.2, 10.3, 9.9, 10.0),
                                 (d[2], 10.1, 10.3, 10.0, 10.2)]),
        }
        eng = build_engine(settings, frames)
        attach(eng, settings, [CODE, "600011"])
        adopt_plans(settings, ACCOUNT, d[0], existing=eng.advice_orders(ACCOUNT))
        results: list = []
        eng.run(ACCOUNT, d, on_day=results.append)

        rejected = [o for o in load_orders(settings, ACCOUNT) if o.reject_count]
        assert len(rejected) == 1
        assert classify_reject(rejected[0].last_reject_reason or "") == "position_cap"
        assert any("持仓数上限" in (s.rejected_reason or "") for s in results[1].skipped)

    def test_persist_false_writes_nothing(self, advice_db) -> None:
        settings = make_settings()
        insert_plan(advice_db, plan_date=date(2024, 1, 2))
        d = days(3)
        frames = {CODE: make_bars([(d[0], 10.5, 10.6, 10.4, 10.5), (d[1], 10.2, 10.3, 9.9, 10.0),
                                   (d[2], 10.1, 10.4, 10.0, 10.3)])}
        eng = build_engine(settings, frames)
        attach(eng, settings, [CODE])
        orders = eng.advice_orders(ACCOUNT)
        adopt_plans(settings, ACCOUNT, d[0], existing=orders)
        # 采纳本身会落库（冻结是显式动作）；这里验的是**推进**不落库
        before = count(advice_db, sim_trade)
        eng.run(ACCOUNT, d, persist=False)
        assert count(advice_db, sim_trade) == before
        assert count(advice_db, sim_equity) == 0
        assert count(advice_db, sim_account) == 0
        assert orders[0].status == "filled", "内存里仍然推进了（只是不落库）"


# ---------------------------------------------------------------------------
# 跨进程：每天一个新进程 == 连续跑
# ---------------------------------------------------------------------------


class TestCrossProcess:
    def _scenario(self, advice_db):
        settings = make_settings()
        insert_plan(advice_db, plan_date=date(2024, 1, 2), entry_trigger=10.0, stop_price=9.0)
        d = days(5)
        frames = {CODE: make_bars([
            (d[0], 10.5, 10.6, 10.4, 10.5),
            (d[1], 10.2, 10.3, 9.9, 10.0),
            (d[2], 10.1, 10.4, 10.0, 10.3),
            (d[3], 10.2, 10.3, 9.5, 9.6),
            (d[4], 9.4, 9.5, 8.8, 8.9),
        ])}
        return settings, d, frames

    def test_daily_process_matches_continuous_run(self, advice_db) -> None:
        """日常调度是"每个交易日一个新进程"，结果必须与连续跑逐位一致。"""
        settings, d, frames = self._scenario(advice_db)

        continuous = build_engine(settings, frames)
        attach(continuous, settings, [CODE])
        adopt_plans(settings, ACCOUNT, d[0], existing=continuous.advice_orders(ACCOUNT))
        continuous.run(ACCOUNT, d, persist=False)
        expected_cash = continuous.accounts[ACCOUNT].cash
        expected_orders = continuous.advice_orders(ACCOUNT)[0]

        # 清空镜像里的单据，改走"每天新进程 + 从库恢复"
        with advice_db.begin() as conn:
            conn.execute(sim_advice_order.delete())
        for day in d:
            proc = build_engine(settings, frames)
            proc.restore_accounts([settings.simulation.advice_follow.as_account()])
            if ACCOUNT not in proc.accounts:
                attach(proc, settings, [CODE])
            hook_orders = proc.advice_orders(ACCOUNT)
            watermark = max((o.plan_date for o in hook_orders), default=None)
            adopt_plans(settings, ACCOUNT, day, existing=hook_orders, since=watermark)
            proc.run(ACCOUNT, [day])

        state = proc.accounts[ACCOUNT]
        assert state.cash == pytest.approx(expected_cash, abs=1e-6)
        final = load_orders(settings, ACCOUNT)[0]
        assert final.status == expected_orders.status
        assert final.outcome == expected_orders.outcome
        # realized_pct 列是 NUMERIC(8,4)：落库会四舍五入到 4 位小数，
        # 所以容差取 1e-4（内存态是全精度，两者不是同一个数）
        assert float(final.realized_pct or 0) == pytest.approx(
            float(expected_orders.realized_pct or 0), abs=1e-4
        )
        assert float(final.filled_shares) == pytest.approx(float(expected_orders.filled_shares))

    def test_restore_keeps_frozen_orders(self, advice_db) -> None:
        """新进程必须从 sim_advice_order 恢复接力状态（不是从目标权重决策）。"""
        settings, d, frames = self._scenario(advice_db)
        p1 = build_engine(settings, frames)
        attach(p1, settings, [CODE])
        adopt_plans(settings, ACCOUNT, d[0], existing=p1.advice_orders(ACCOUNT))
        p1.run(ACCOUNT, d[:2])

        p2 = build_engine(settings, frames)
        assert p2.restore_accounts([settings.simulation.advice_follow.as_account()]) == 1
        assert len(p2.advice_orders(ACCOUNT)) == 1
        assert p2.advice_orders(ACCOUNT)[0].status == "filled"
        assert p2.restore_pending_decisions() == 0, "E 账户不用目标权重接力"
        p2.run(ACCOUNT, d[2:])
        order = load_orders(settings, ACCOUNT)[0]
        assert order.bars_held >= 2


# ---------------------------------------------------------------------------
# 诊断与运行器装配
# ---------------------------------------------------------------------------


class TestDiagnose:
    def test_counts_and_win_rate_use_closed_only(self) -> None:
        orders = [
            make_order(plan_id=1, status="closed", outcome="taken_profit",
                       realized_pct=0.10, realized_amount=1000.0, cost_basis=10000.0),
            make_order(plan_id=2, status="closed", outcome="stopped",
                       realized_pct=-0.05, realized_amount=-500.0, cost_basis=10000.0),
            make_order(plan_id=3, status="expired", outcome="not_filled"),
            make_order(plan_id=4, status="pending"),
        ]
        report = diagnose(orders)
        assert report["closed"] == 2
        assert report["expired_not_filled"] == 1
        assert report["pending"] == 1
        assert report["fill_rate"] == pytest.approx(2 / 3), "过期未触发计入分母，挂着的不计"
        assert report["win_rate"] == pytest.approx(0.5)
        assert report["profit_factor"] == pytest.approx(2.0)
        # 期望是**收益率口径**：0.5×10% − 0.5×5% = 2.5%
        assert report["expectancy"] == pytest.approx(0.025)
        assert report["sample_warning"], "样本不足 30 必须提示，别把 2 笔当结论"

    def test_rejects_are_bucketed(self) -> None:
        report = diagnose([], skipped_reasons=[
            "无可卖份额（T+1）", "现金不足（需 100，有 50）", "涨停，无法买入", "持仓数上限 8",
        ])
        assert report["rejects"]["total"] == 4
        assert report["rejects"]["by_class"]["t1"] == 1
        assert report["rejects"]["by_class"]["cash_lot"] == 1
        assert report["rejects"]["by_class"]["limit_board"] == 1
        assert report["rejects"]["by_class"]["position_cap"] == 1


class TestStrategyWeaknesses:
    """短板判定必须是**显式规则**：小样本报结构性事实，统计结论要够样本。

    这里锁两件事：① 每条规则的触发边界（差一条样本就不许报）；
    ② 真实 E 账户那批数据（3 平仓 / 4 过期 / 2 次 T+1）必须得出
    「费用吃光毛利 + 止损过近 + 触发率低 + 全止损」四条结构性事实，
    且**一条统计结论都不许出**——否则就是拿 3 笔样本宣称策略无效。
    """

    @staticmethod
    def _weak(**kw):
        base = dict(
            adopted_count=10, closed_count=10, fill_rate=1.0, fill_denom=10,
            outcomes={"taken_profit": 10}, win_rate=0.6, profit_factor=2.0,
            expectancy=0.02, gross_realized=1000.0, realized_amount=800.0,
            fees_paid=200.0, reject_by_class={},
        )
        base.update(kw)
        return strategy_weaknesses(**base)

    @staticmethod
    def _codes(items) -> set[str]:
        return {item["code"] for item in items}

    def test_healthy_baseline_reports_nothing(self) -> None:
        assert self._weak() == [], "各项都健康时不该硬凑短板"

    def test_fee_erosion_when_gross_positive_net_negative(self) -> None:
        items = self._weak(gross_realized=10.54, realized_amount=-179.03, fees_paid=189.56)
        assert "fee_erosion" in self._codes(items)
        detail = next(i["detail"] for i in items if i["code"] == "fee_erosion")
        assert "10.54" in detail and "189.56" in detail, "必须带证据数字，不能只给结论"

    def test_fee_erosion_not_when_gross_already_negative(self) -> None:
        """毛利本来就是负的 -> 是方向错，不是费用问题，不能张冠李戴。"""
        assert "fee_erosion" not in self._codes(
            self._weak(gross_realized=-100.0, realized_amount=-300.0, fees_paid=200.0)
        )

    def test_stop_too_tight_on_t1_reject(self) -> None:
        items = self._weak(reject_by_class={"t1": 2})
        assert "stop_too_tight" in self._codes(items)
        assert next(i for i in items if i["code"] == "stop_too_tight")["kind"] == "structural"

    def test_size_too_small_needs_two_rejects(self) -> None:
        assert "size_too_small" not in self._codes(self._weak(reject_by_class={"cash_lot": 1}))
        assert "size_too_small" in self._codes(self._weak(reject_by_class={"cash_lot": 2}))

    def test_low_fill_rate_needs_five_samples(self) -> None:
        """4 条里 1 条成交（25%）也不报——样本太小，触发率低可能只是运气。"""
        assert "low_fill_rate" not in self._codes(self._weak(fill_rate=0.25, fill_denom=4))
        assert "low_fill_rate" in self._codes(self._weak(fill_rate=0.4, fill_denom=5))

    def test_low_fill_rate_not_when_rate_healthy(self) -> None:
        assert "low_fill_rate" not in self._codes(self._weak(fill_rate=0.5, fill_denom=10))

    def test_all_stopped_needs_three_closed(self) -> None:
        assert "all_stopped" not in self._codes(
            self._weak(closed_count=2, outcomes={"stopped": 2})
        )
        assert "all_stopped" in self._codes(
            self._weak(closed_count=3, outcomes={"stopped": 3})
        )

    def test_all_stopped_not_when_one_took_profit(self) -> None:
        assert "all_stopped" not in self._codes(
            self._weak(closed_count=3, outcomes={"stopped": 2, "taken_profit": 1})
        )

    def test_statistical_rules_silent_below_min_sample(self) -> None:
        """29 条、胜率 0、盈亏因子 0、期望 -5%：结构性可报，统计结论一条都不许出。"""
        items = self._weak(
            closed_count=MIN_CLOSED_SAMPLE - 1, win_rate=0.0, profit_factor=0.0,
            expectancy=-0.05, outcomes={"stopped": MIN_CLOSED_SAMPLE - 1},
        )
        assert {i["kind"] for i in items} <= {"structural", "insufficient"}
        assert not self._codes(items) & {
            "negative_expectancy", "low_win_rate", "profit_factor_below_one"
        }

    def test_statistical_rules_fire_at_min_sample(self) -> None:
        items = self._weak(
            closed_count=MIN_CLOSED_SAMPLE, win_rate=0.2, profit_factor=0.5,
            expectancy=-0.03, outcomes={"stopped": MIN_CLOSED_SAMPLE},
        )
        assert {"negative_expectancy", "low_win_rate", "profit_factor_below_one"} <= self._codes(items)
        assert all(
            i["kind"] == "statistical"
            for i in items
            if i["code"] in {"negative_expectancy", "low_win_rate", "profit_factor_below_one"}
        )

    def test_no_closed_sample_is_labelled_insufficient_not_invalid(self) -> None:
        items = self._weak(adopted_count=7, closed_count=0, fill_rate=None, fill_denom=0,
                           outcomes={}, win_rate=None, profit_factor=None, expectancy=None,
                           gross_realized=0.0, realized_amount=0.0, fees_paid=0.0)
        assert self._codes(items) == {"no_closed_sample"}
        assert items[0]["kind"] == "insufficient"
        assert "不是「策略无效」" in items[0]["detail"]

    def test_empty_account_reports_nothing(self) -> None:
        assert self._weak(adopted_count=0, closed_count=0, fill_rate=None, fill_denom=0,
                          outcomes={}, win_rate=None, profit_factor=None, expectancy=None,
                          gross_realized=0.0, realized_amount=0.0, fees_paid=0.0) == []

    def test_same_input_same_output(self) -> None:
        kw = dict(gross_realized=10.54, realized_amount=-179.03, fees_paid=189.56,
                  reject_by_class={"t1": 2}, fill_rate=3 / 7, fill_denom=7,
                  closed_count=3, outcomes={"stopped": 3})
        assert self._weak(**kw) == self._weak(**kw), "纯函数：不许依赖运行时刻或库状态"

    def test_diagnose_exposes_weaknesses_and_kinds(self) -> None:
        report = diagnose([], skipped_reasons=["无可卖份额（T+1）"])
        assert "weaknesses" in report and "weakness_kinds" in report
        assert report["weakness_kinds"]["structural"] == "结构性事实"

    def test_real_e_account_shape_yields_four_structural_findings(self) -> None:
        """真实库数据形状：3 平仓全止损 / 4 过期 / 2 次 T+1 / 毛利 +10.54 费用 189.56。"""
        orders = [
            make_order(plan_id=i, status="closed", outcome="stopped",
                       realized_pct=pct, realized_amount=amt, cost_basis=4800.0)
            for i, (pct, amt) in enumerate(
                [(-0.0085, -40.57), (-0.0164, -78.56), (-0.0125, -59.90)], start=1
            )
        ]
        orders += [make_order(plan_id=i, status="expired", outcome="not_filled") for i in (4, 5, 6, 7)]
        report = diagnose(
            orders,
            skipped_reasons=["无可卖份额（T+1：当日买入次日才可卖）"] * 2,
            trades=[{"amount": 4794.45, "total_fee": 31.59}] * 6,
        )
        assert report["closed"] == 3 and report["expired_not_filled"] == 4
        assert report["gross_realized"] > 0 > report["realized_amount"], "毛利为正、扣费后为负"
        codes = self._codes(report["weaknesses"])
        assert codes == {"fee_erosion", "stop_too_tight", "low_fill_rate", "all_stopped"}
        assert all(w["kind"] == "structural" for w in report["weaknesses"])
        assert report["sample_warning"], "3 条样本必须同时挂样本不足警示"


class TestRunnerAssembly:
    def test_e_account_is_assembled_with_recommendation_universe(self, advice_db) -> None:
        insert_plan(advice_db, code=CODE)
        insert_plan(advice_db, code=FUND, kind="fund", asset_type="fund")
        runner = SimRunner(make_settings())
        accounts = runner.accounts()
        assert ACCOUNT in [a.id for a in accounts]
        e = next(a for a in accounts if a.id == ACCOUNT)
        assert e.strategy == "advice-follow"
        assert sorted(runner.universe_of(e)) == sorted([CODE, FUND])

    def test_disabled_e_is_not_assembled(self, advice_db) -> None:
        insert_plan(advice_db)
        runner = SimRunner(make_settings(enabled=False))
        assert ACCOUNT not in [a.id for a in runner.accounts()]

    def test_universe_does_not_fall_back_to_default(self, advice_db) -> None:
        """没有推荐时 E 的标的池就是空，不该退回 default_universe 去装载无关行情。"""
        runner = SimRunner(make_settings())
        e = next(a for a in runner.accounts() if a.id == ACCOUNT)
        assert runner.universe_of(e) == []

    def test_first_run_starts_at_earliest_recommendation(self, advice_db) -> None:
        """否则首次补跑上千天会撞 max_catchup_days，并**整批拦掉 A/B/C**。"""
        insert_plan(advice_db, plan_date=date(2026, 10, 16))
        insert_plan(advice_db, plan_date=date(2026, 11, 2), code="600011")
        runner = SimRunner(make_settings())
        assert runner.advice_start() == date(2026, 10, 16)

    def test_no_recommendations_starts_today(self, advice_db) -> None:
        assert SimRunner(make_settings()).advice_start() == date.today()


# ---------------------------------------------------------------------------
# HTTP 出口：GET /api/sim/advice
# ---------------------------------------------------------------------------


class TestAdviceApi:
    """后端常量标签必须**原样**送到前端，不能被共享序列化器改写。

    回归点（真实踩到）：`app/web/api.py::_jsonable` 按**列名**强转，
    `key == "filled"` 一律 `bool(value)`——这对 `trade_plan.filled` 是对的，
    但 `labels.status` 里恰好也有个 `filled` 键，过 `_clean` 会把
    「已成交（持仓中）」变成 `true`，前端就拿一个布尔值当中文标签渲染。
    这里走**真实 advice_report → 真实路由 → 真实序列化**全链路锁住它。
    """

    @staticmethod
    def _seed(settings: AppSettings) -> None:
        persist_orders(settings, ACCOUNT, [
            make_order(plan_id=1, status="filled"),
            make_order(plan_id=2, code="600001", status="closed", outcome="stopped",
                       realized_pct=-0.05, realized_amount=-500.0, cost_basis=10000.0),
            make_order(plan_id=3, code="600002", status="expired", outcome="not_filled",
                       filled_shares=0.0, fill_price=None, fill_date=None),
        ])

    @staticmethod
    def _client(settings: AppSettings):
        from fastapi.testclient import TestClient

        from app.web.app import create_app

        return TestClient(create_app(settings))

    def test_status_labels_stay_strings(self, advice_db) -> None:
        settings = make_settings()
        self._seed(settings)
        response = self._client(settings).get("/api/sim/advice")
        assert response.status_code == 200
        payload = response.json()
        assert set(payload) == {"data", "meta"}, "必须是统一信封"
        labels = payload["data"]["labels"]
        assert labels["status"]["filled"] == "已成交（持仓中）", (
            "回归：filled 键被 bool() 强转成 true，前端会渲染布尔值当标签"
        )
        assert labels["status"]["expired"] == "过期作废"
        assert labels["outcome"]["stopped"] == "止损离场"
        assert labels["reject"]["t1"] == "T+1 可卖限制"
        for group in labels.values():
            assert all(isinstance(v, str) and v for v in group.values()), "标签不许变成非字符串"

    def test_order_fields_keep_type_and_precision(self, advice_db) -> None:
        settings = make_settings()
        self._seed(settings)
        data = self._client(settings).get("/api/sim/advice").json()["data"]
        orders = {row["code"]: row for row in data["orders"]}
        assert len(orders) == 3
        assert orders[CODE]["code"] == CODE, "代码必须保持文本，不能被转成数字"
        assert isinstance(orders[CODE]["code"], str)
        assert float(orders[CODE]["entry_trigger"]) == pytest.approx(10.0)
        assert float(orders[CODE]["stop_price"]) == pytest.approx(9.0)
        assert orders[CODE]["status"] == "filled"
        assert float(orders["600001"]["realized_pct"]) == pytest.approx(-0.05)
        assert orders["600002"]["fill_price"] is None, "未成交必须是 null，不能补 0"
        assert orders["600002"]["realized_pct"] is None

    def test_diagnostics_and_weaknesses_are_structured(self, advice_db) -> None:
        settings = make_settings()
        self._seed(settings)
        diag = self._client(settings).get("/api/sim/advice").json()["data"]["diagnostics"]
        assert diag["adopted"] == 3
        assert diag["closed"] == 1 and diag["expired_not_filled"] == 1 and diag["open"] == 1
        assert isinstance(diag["weaknesses"], list)
        for item in diag["weaknesses"]:
            assert isinstance(item, dict)
            assert isinstance(item["detail"], str) and item["detail"]
            assert item["kind"] in diag["weakness_kinds"]
        assert isinstance(diag["notes"], list)
        assert diag["sample_warning"], "1 条平仓必须挂样本不足警示"

    def test_disabled_still_returns_full_structure(self, advice_db) -> None:
        """未启用也要 200 + 完整结构：少一张卡会被读成系统漏了功能。"""
        settings = make_settings(enabled=False)
        response = self._client(settings).get("/api/sim/advice")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["config"]["enabled"] is False
        assert data["orders"] == []
        assert data["diagnostics"]["adopted"] == 0
        assert data["labels"]["status"]["filled"] == "已成交（持仓中）"

    def test_account_param_is_honoured(self, advice_db) -> None:
        settings = make_settings()
        self._seed(settings)
        data = self._client(settings).get(f"/api/sim/advice?account={ACCOUNT}").json()["data"]
        assert data["account"]["id"] == ACCOUNT
        assert len(data["orders"]) == 3
        other = self._client(settings).get("/api/sim/advice?account=不存在的账户").json()["data"]
        assert other["orders"] == [], "换个账户就不该看到别人的单据"
