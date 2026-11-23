"""断点续跑与 regime 恢复的**跨进程**回归测试（H-1 / H-2）。

为什么必须有这些测试
------------------
审计报告（docs/domain-review-2026-10-22.md）指出四个"测试全绿但生产路径
静默失效"的实例，共同根源是：**单测只用合成数据测纯函数，从不走
DB→SQL→函数→落库 的真实路径**。H-1（断点续跑守卫 off-by-one）与 H-2
（regime 滞后状态不跨进程恢复）都属于这一类：

    * H-1：日常调度是「每个交易日一个新进程跑一天」。旧守卫
      `day <= last_settle_date → 跳过` 恰好跳过唯一该恢复的决策，
      于是**日常增量模式下模拟仓一笔都不成交**；而既有的
      `test_skipping_days_matches_continuous_run` 在**同一个进程**里
      分两段跑，`_pending` 一直在内存里，永远抓不到这个 bug。
    * H-2：`_pending_days` 是纯内存计数，新进程从 0 开始，
      连续 confirm_days=3 的危机确认永远凑不齐——「危机强制清仓」
      在实盘模拟里不可达，而单进程回测里却生效。

因此这里用**内存 SQLite 镜像**（与 test_web_api 同一手法）把
sim_account / sim_position / sim_decision / sim_equity / sim_trade
五张表建出来，让引擎走**真实的 persist + restore 路径**，
每个"进程" = 一个新的 SimEngine 实例 + restore_accounts。
"""

from __future__ import annotations

import math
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
)

from app.config import SimAccountConfig, load_settings
from app.models import sim_account, sim_decision, sim_equity, sim_position, sim_trade
from app.sim.broker import TradingCostSettings
from app.sim.engine import MarketData, SimEngine

ACCOUNT_ID = "H-test"

#: 五张 sim 表的 SQLite 镜像（PostgreSQL 的 BIGINT IDENTITY 在 SQLite 不自增，
#: 与 test_web_api 同一处理：主键换成 INTEGER，查询仍走 app.models 原表对象）
_MIRROR_TABLES = (sim_account, sim_position, sim_decision, sim_equity, sim_trade)
_MIRROR_UNIQUE = {
    "sim_position": [UniqueConstraint("account_id", "code", name="uq_sim_position_account_code")],
    "sim_decision": [UniqueConstraint("account_id", "trade_date", name="uq_sim_decision_account_date")],
    "sim_equity": [UniqueConstraint("account_id", "trade_date", name="uq_sim_equity_account_date")],
}


def _mirror_engine():
    """建内存 SQLite + 五张 sim 表镜像，返回 (engine, metadata)。"""
    metadata = MetaData()
    for table in _MIRROR_TABLES:
        columns = []
        for column in table.columns:
            if column.name == "id" and isinstance(column.type, BigInteger):
                # PostgreSQL 的 BIGINT IDENTITY 主键 -> SQLite 的 INTEGER 自增主键
                columns.append(Column("id", Integer, primary_key=True, autoincrement=True))
            else:
                # 其余列原样拷贝（保留主键/可空/默认值等全部属性——
                # sim_account.id 是 String 主键，重建会丢掉 primary_key）
                columns.append(column._copy())
        Table(table.name, metadata, *columns, *_MIRROR_UNIQUE.get(table.name, []))
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    return engine, metadata


@pytest.fixture
def sim_db(monkeypatch):
    """内存 SQLite + 五张 sim 表镜像；引擎的 get_engine 全部指向它。"""
    engine, _metadata = _mirror_engine()
    # 引擎内部所有 get_engine(self.settings) 都走镜像（restore/persist 全路径）
    monkeypatch.setattr("app.sim.engine.get_engine", lambda *a, **k: engine)
    # read_df 不传 engine 时（如 _news_for）也走镜像——表不存在时它自己
    # 会安静退回空列表，测试因此完全不碰真实数据库。
    monkeypatch.setattr("app.db.get_engine", lambda *a, **k: engine)

    # SQLite 把 DATE 存成字符串，pandas 回读不保证还原成 date 对象
    # （PostgreSQL 会还原）。这里包一层强转，让镜像与生产库行为一致。
    import app.sim.engine as engine_module

    real_read_df = engine_module.read_df

    def _coerce_dates(frame: pd.DataFrame) -> pd.DataFrame:
        for column in ("trade_date", "last_settle_date", "open_date", "nav_date"):
            if column in frame.columns:
                frame[column] = pd.to_datetime(frame[column], errors="coerce")
                frame[column] = frame[column].apply(
                    lambda v: v.date() if pd.notna(v) and hasattr(v, "date") else v
                )
        return frame

    def patched_read_df(stmt, params=None, **kwargs):
        return _coerce_dates(real_read_df(stmt, params, **kwargs))

    monkeypatch.setattr(engine_module, "read_df", patched_read_df)
    yield engine
    engine.dispose()


def trading_days(n: int, start: date = date(2024, 1, 2)) -> list[date]:
    out: list[date] = []
    day = start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def price_frame(days: list[date], *, start: float = 4.0, daily: float = 0.001, code: str = "510300") -> pd.DataFrame:
    """构造日线（high/low 给真实日内区间，避免被误判成一字板）。"""
    rows = []
    price = start
    for day in days:
        price = price * (1 + daily)
        rows.append(
            {
                "trade_date": pd.Timestamp(day),
                "open": price * 0.999,
                "high": price * 1.004,
                "low": price * 0.996,
                "close": price,
                "volume": 1.0,
            }
        )
    return pd.DataFrame(rows)


class AlwaysBuy:
    """始终要求固定权重的测试策略。"""

    def __init__(self, code: str = "510300", weight: float = 0.5) -> None:
        self.code = code
        self.weight = weight
        self.params: dict = {}  # _persist_account 会读 strategy.params

    def decide(self, ctx, account):  # noqa: ANN001, ANN201
        from app.strategies.base import StrategyDecision

        return StrategyDecision(
            trade_date=ctx.trade_date,
            targets={self.code: self.weight},
            reasons={self.code: "测试：固定目标权重"},
            notes="测试策略",
        )


def _config() -> SimAccountConfig:
    return SimAccountConfig(
        id=ACCOUNT_ID, name="跨进程测试", strategy="trend-guard",
        initial_cash=20000.0, universe=["510300"],
    )


def build_engine(market_codes: dict[str, pd.DataFrame]) -> SimEngine:
    """每个"进程"一个全新引擎（不共享任何内存状态）。"""
    settings = load_settings()
    eng = SimEngine(
        settings, costs=TradingCostSettings(slippage_rate=0.0), rebalance_band=0.0
    )
    market = MarketData()
    for code, frame in market_codes.items():
        market.add(code, frame, asset_type="index" if code == "000300" else "etf")
    eng.market = market
    return eng


def run_days(eng: SimEngine, days: list[date], *, persist: bool = True) -> list:
    """跑若干天并返回每日 DayResult（run() 本身只返回汇总）。"""
    results: list = []
    eng.run(ACCOUNT_ID, days, persist=persist, on_day=results.append)
    return results


def _attach_always_buy(eng: SimEngine) -> None:
    eng.add_account(
        ACCOUNT_ID, strategy="trend-guard", initial_cash=20000.0, universe=["510300"]
    )
    eng._strategies[ACCOUNT_ID] = AlwaysBuy()


def boot_process(codes: dict[str, pd.DataFrame]) -> SimEngine:
    """模拟"开机"：新引擎 + 从库恢复账户；库里没有的账户按配置补建
    （与 `SimRunner.build_engine(restore=True)` 的行为一致）。"""
    proc = build_engine(codes)
    proc.restore_accounts([_config()])
    if ACCOUNT_ID not in proc.accounts:
        proc.add_account(
            ACCOUNT_ID, strategy="trend-guard", initial_cash=20000.0, universe=["510300"]
        )
    proc._strategies[ACCOUNT_ID] = AlwaysBuy()
    return proc


def _count(engine, table) -> int:
    with engine.connect() as conn:
        from sqlalchemy import func, select

        return int(conn.execute(select(func.count()).select_from(table)).scalar_one())


def _decision_dates(engine) -> list[date]:
    with engine.connect() as conn:
        from sqlalchemy import select

        rows = conn.execute(select(sim_decision.c.trade_date).order_by(sim_decision.c.trade_date)).all()
    return [r[0] for r in rows]


def _rows(engine, table) -> list[dict]:
    with engine.connect() as conn:
        from sqlalchemy import select

        return [dict(r) for r in conn.execute(select(table)).mappings().all()]


# ---------------------------------------------------------------------------
# H-1：每日单独跑（新进程）也必须成交
# ---------------------------------------------------------------------------


class TestDailySeparateProcess:
    """日常调度模式：每个交易日一个新进程。决策必须接力成交。"""

    def test_second_day_executes_first_day_decision(self, sim_db) -> None:
        """H-1 核心：进程 1 跑 T 日落库决策；进程 2（全新引擎）跑 T+1 必须成交。"""
        days = trading_days(6)
        codes = {"510300": price_frame(days)}

        # ---- 进程 1：只跑第一天 ----
        p1 = build_engine(codes)
        _attach_always_buy(p1)
        first = run_days(p1, [days[0]])
        assert not first[0].orders, "决策当天不成交（T+1 约定）"
        assert _count(sim_db, sim_decision) == 1, "决策必须落库"
        assert _count(sim_db, sim_trade) == 0, "第一天不应有成交"

        # ---- 进程 2：全新引擎 + 从库恢复，只跑第二天 ----
        p2 = build_engine(codes)
        assert p2.restore_accounts([_config()]) == 1, "应恢复出 1 个账户"
        assert p2.restore_pending_decisions() == 1, "应恢复出 1 个待执行决策"
        second = run_days(p2, [days[1]])
        assert second[0].orders, (
            "H-1 回归：新进程里必须执行昨日落库的决策，否则日常增量模式零成交"
        )
        assert second[0].orders[0].side == "buy"
        assert p2.accounts[ACCOUNT_ID].cash < 20000.0, "成交必须花掉现金"

    def test_six_days_one_process_each_all_execute(self, sim_db) -> None:
        """6 个交易日、6 个独立进程：与单进程连跑 6 天的期末权益必须一致。"""
        days = trading_days(6)
        codes = {"510300": price_frame(days)}

        # 参照：单进程连跑
        single = build_engine(codes)
        _attach_always_buy(single)
        single.run(ACCOUNT_ID, days, persist=False)
        expected_equity = single.accounts[ACCOUNT_ID].equity

        # 每天一个"进程"（新引擎 + restore）
        for day in days:
            run_days(boot_process(codes), [day])

        with sim_db.connect() as conn:
            from sqlalchemy import select

            row = conn.execute(
                select(sim_account.c.cash, sim_account.c.equity).where(sim_account.c.id == ACCOUNT_ID)
            ).first()
        assert row is not None
        assert float(row[1]) == pytest.approx(expected_equity), (
            "每日单独跑（跨进程接力）必须与连续运行一致——这是 runner.py 的承诺"
        )

    def test_restore_skips_already_executed_decisions(self, sim_db) -> None:
        """日期早于 last_settle_date 的决策是**已执行**的，不能恢复（重复下单）。"""
        days = trading_days(6)
        codes = {"510300": price_frame(days)}

        # 进程 1 跑前 3 天（T0 决策、T1 成交、T2 决策）
        p1 = build_engine(codes)
        _attach_always_buy(p1)
        p1.run(ACCOUNT_ID, days[:3], persist=True)
        assert _count(sim_db, sim_trade) >= 1
        # 进程 2：库里 last_settle_date = days[2]，只能恢复 days[2] 那条
        p2 = build_engine(codes)
        p2.restore_accounts([_config()])
        assert p2.accounts[ACCOUNT_ID].last_settle_date == days[2]
        assert p2.restore_pending_decisions() == 1
        pending = p2._pending[ACCOUNT_ID]
        assert pending.trade_date == days[2], (
            f"必须恢复 last_settle_date 当天的决策，实际恢复到 {pending.trade_date}"
        )

    def test_crash_before_persist_account_recovers_without_duplication(self, sim_db) -> None:
        """崩溃场景：`_persist_day` 写了决策、但 `_persist_account` 没跑
        （成交/持仓/水位都没落库）。恢复后重跑第二天，必须**补上**那笔
        丢失的成交，且不能重复下单。"""
        days = trading_days(6)
        codes = {"510300": price_frame(days)}

        # 进程 1：完整跑第一天（水位=days[0]，决策 D(days[0]) 待执行）
        p1 = build_engine(codes)
        _attach_always_buy(p1)
        p1.run(ACCOUNT_ID, [days[0]], persist=True)

        # 模拟第二天崩溃：执行了 D(days[0])（内存里成交了），生成了
        # D(days[1])，`_persist_day` 落了决策行——然后在 persist_account
        # 之前崩溃。成交/持仓/水位全部丢失。
        p1.step(ACCOUNT_ID, days[1])
        from app.db import transaction
        from app.models import sim_decision as sd

        with transaction(sim_db) as conn:
            conn.execute(
                sd.insert().values(
                    account_id=ACCOUNT_ID,
                    trade_date=days[1],
                    regime="range",
                    target_json='{"510300": 0.5}',
                )
            )

        # 进程 2：从库里恢复。水位还是 days[0]（没前进），
        # 应当恢复 D(days[0])——它的成交在崩溃里丢了，必须补执行。
        p2 = build_engine(codes)
        p2.restore_accounts([_config()])
        assert p2.accounts[ACCOUNT_ID].last_settle_date == days[0]
        assert p2.restore_pending_decisions() == 1
        assert p2._pending[ACCOUNT_ID].trade_date == days[0]
        p2.run(ACCOUNT_ID, [days[1]], persist=True)

        trades = _rows(sim_db, sim_trade)
        assert len(trades) == 1, f"崩溃恢复后只应有一笔成交（补执行），实际 {len(trades)}"
        assert trades[0]["trade_date"] == days[1]
        # 单笔买入的份额必须与"一次 50% 权重买入"一致（没有重复下单）。
        # ETF 按整手成交：向下取整到 100 份。
        raw_shares = 0.5 * 20000.0 / float(trades[0]["price"])
        expected_shares = math.floor(raw_shares / 100) * 100
        assert float(trades[0]["shares"]) == pytest.approx(expected_shares, rel=0.01)

    def test_stale_decision_after_last_settle_is_ignored(self, sim_db) -> None:
        """日期晚于 last_settle_date 的决策（崩溃残留）必须被忽略——
        否则"看过更多未来数据的决策在更早日期成交"（前视）。"""
        days = trading_days(8)
        codes = {"510300": price_frame(days)}

        p1 = build_engine(codes)
        _attach_always_buy(p1)
        p1.run(ACCOUNT_ID, days[:3], persist=True)

        # 手工插入一条"未来"的决策（日期晚于 last_settle_date）
        from app.db import transaction
        from app.models import sim_decision as sd

        with transaction(sim_db) as conn:
            conn.execute(
                sd.insert().values(
                    account_id=ACCOUNT_ID,
                    trade_date=days[5],
                    regime="range",
                    target_json='{"510300": 0.9}',
                )
            )

        p2 = build_engine(codes)
        p2.restore_accounts([_config()])
        assert p2.restore_pending_decisions() == 1
        assert p2._pending[ACCOUNT_ID].trade_date == days[2], (
            "只能恢复 last_settle_date 当天的决策；更晚的决策是崩溃残留，"
            "在更早日期执行它会构成前视"
        )
        assert p2._pending[ACCOUNT_ID].targets == {"510300": 0.5}


# ---------------------------------------------------------------------------
# H-2：regime 滞后状态必须跨进程累积（危机强制清仓可达）
# ---------------------------------------------------------------------------


def crash_series(days: list[date]) -> pd.DataFrame:
    """构造一段"先平稳、后急跌"的基准指数行情，用于触发危机判定。

    危机判定需要：回撤 ≤ -15% 且 20 日波动分位 ≥ 0.85，且连续 3 天。
    平稳期用极小波动，保证急跌期的波动分位接近 1.0。
    """
    rows = []
    price = 4000.0
    crash_start = len(days) - 6  # 连续 6 天急跌：第 3 天起满足危机条件
    for i, day in enumerate(days):
        if i < crash_start:
            price *= 1.0002  # 平稳慢牛（低波动）
        else:
            price *= 0.94  # 每天 -6%，6 天约 -39%
        rows.append(
            {
                "trade_date": pd.Timestamp(day),
                "open": price * 0.999,
                "high": price * 1.001,
                "low": price * 0.999,
                "close": price,
                "volume": 1.0,
            }
        )
    return pd.DataFrame(rows)


class TestRegimeRestoreAcrossProcesses:
    """日常增量模式下，危机确认必须能跨进程凑齐 confirm_days=3。"""

    def test_crisis_confirmed_on_third_separate_process(self, sim_db) -> None:
        days = trading_days(160)
        codes = {
            "510300": price_frame(days),
            "000300": crash_series(days),
        }
        crash_days = days[-6:]  # 连续 6 天急跌；第 3 天起满足危机原始条件

        # 前 5 个下跌日各跑一个"进程"；原始判定从第 3 天起才是 crisis，
        # 连续 3 天确认 -> 第 5 天必须切换。
        for i, day in enumerate(crash_days[:5]):
            proc = boot_process(codes)
            proc.run(ACCOUNT_ID, [day], persist=True)
            state = proc.accounts[ACCOUNT_ID]
            if i < 4:
                assert state.regime != "crisis", (
                    f"第 {i + 1} 个下跌日还不能确认危机（滞后防抖），实际 {state.regime}"
                )

        proc = boot_process(codes)
        proc.run(ACCOUNT_ID, [crash_days[5]], persist=True)
        assert proc.accounts[ACCOUNT_ID].regime == "crisis", (
            "H-2 回归：连续 3 天满足危机条件（跨 3 个进程）必须确认危机，"
            "否则「危机强制清仓」在日常增量模式下永远不可达"
        )

    def test_single_process_still_confirms_crisis(self, sim_db) -> None:
        """单进程连跑（回测路径）行为不变：同样能确认危机。"""
        days = trading_days(160)
        codes = {
            "510300": price_frame(days),
            "000300": crash_series(days),
        }
        proc = build_engine(codes)
        _attach_always_buy(proc)
        proc.run(ACCOUNT_ID, days, persist=False)
        assert proc.accounts[ACCOUNT_ID].regime == "crisis"

    def test_restore_rejects_unknown_regime(self) -> None:
        """脏数据不能把检测器带到非法状态。"""
        from app.strategies.regime import RegimeDetector

        detector = RegimeDetector()
        detector.restore("crisis")
        assert detector.current == "crisis"
        detector.restore("不是状态")
        assert detector.current == "range", "非法状态必须按 range 兜底"
