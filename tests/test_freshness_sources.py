"""多源数据新鲜度回归测试（H-1：横幅不能只对行情说实话）。

为什么必须测
============
审查实测：`daily_bars` 到 2026-11-13，但 `universe.ret_*` 快照停在
2026-10-20。旧 `check_freshness()` 只查 daily_bars，返回 `lag=0, level=ok`，
而选股页的评分全部基于 24 天前的快照——横幅说了假话。

场外基金已停用（ETF-only）：`fund_nav` / `fund_peer_rank` 两个增量源已随
P3 从 `app.data.freshness` 删除，本文件只覆盖现存的**行情 + 收益快照**两源。

这里用**内存 SQLite 镜像**（可缺列/缺表）验证：多源取最差、逐源降级、
message 点名落后源、stale 含固定声明句，以及 `save_universe` 写
`returns_as_of` 时对缺列镜像的兼容。不依赖真实生产库。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    select,
)

from app.data.calendar import TradingCalendar
from app.data.freshness import (
    RANKING_STALE_DISCLAIMER,
    DataFreshness,
    check_freshness,
    execution_payload,
)

_TZ = ZoneInfo("Asia/Shanghai")
#: 交易日 16:00（已过 15:30 的同步时间）-> expected = 当天 2026-11-13
_NOW = datetime(2026, 11, 13, 16, 0, tzinfo=_TZ)
_EXPECTED = "2026-11-13"


def _business_days() -> list[date]:
    days: list[date] = []
    probe = date(2026, 10, 1)
    while probe <= date(2026, 11, 15):
        if probe.weekday() < 5:
            days.append(probe)
        probe += timedelta(days=1)
    return days


#: 固定日历，不碰全局进程级缓存（单独跑/全量跑结果一致）
_CALENDAR = TradingCalendar(_business_days(), source="test")

_REQUIRED_KEYS = {
    "latest_trade_date",
    "expected_trade_date",
    "lag_trading_days",
    "level",
    "message",
    "is_stale",
}


def _mk_engine(
    *,
    bars_date: date = date(2026, 11, 13),
    universe_rao: date | None = date(2026, 10, 20),
    universe_has_rao_col: bool = True,
) -> Any:
    """造一份 SQLite 内存镜像；可按需去掉新列来模拟旧库/测试镜像。

    只建 `instruments` / `daily_bars` / `universe`：`fund_nav` 与
    `fund_peer_rank` 已不是新鲜度来源（场外基金停用，ETF-only）。
    """
    meta = MetaData()
    instruments = Table(
        "instruments", meta,
        Column("code", String(32)),
        Column("asset_type", String(16)),
    )
    daily_bars = Table(
        "daily_bars", meta,
        Column("code", String(32)),
        Column("trade_date", Date),
        Column("asset_type", String(16)),
        Column("close", Float),
    )
    universe_cols = [
        Column("code", String(32)),
        Column("asset_type", String(16)),
    ]
    if universe_has_rao_col:
        universe_cols.append(Column("returns_as_of", Date))
    universe = Table("universe", meta, *universe_cols)

    engine = create_engine("sqlite://")
    meta.create_all(engine, tables=[instruments, daily_bars, universe])
    with engine.begin() as conn:
        conn.execute(instruments.insert(), [{"code": "000001", "asset_type": "stock"}])
        conn.execute(
            daily_bars.insert(),
            [
                {"code": "000001", "trade_date": date(2026, 11, 12), "asset_type": "stock", "close": 10.0},
                {"code": "000001", "trade_date": bars_date, "asset_type": "stock", "close": 10.5},
            ],
        )
        urow: dict[str, Any] = {"code": "000001", "asset_type": "stock"}
        if universe_has_rao_col:
            urow["returns_as_of"] = universe_rao
        conn.execute(universe.insert(), [urow])
    return engine


def _check(settings: Any, engine: Any, monkeypatch: Any, **kwargs: Any) -> Any:
    monkeypatch.setattr("app.db.get_engine", lambda *a, **k: engine)
    return check_freshness(settings, now=_NOW, calendar=_CALENDAR, **kwargs)


class TestFreshnessMultiSource:
    def test_stale_when_snapshot_lags(self, settings, monkeypatch) -> None:
        """行情新鲜但收益快照落后 24 天 -> level 不再是 ok，且含固定声明句。"""
        engine = _mk_engine()
        d = _check(settings, engine, monkeypatch).to_dict()

        assert _REQUIRED_KEYS <= d.keys(), "前端依赖的 6 个键不能少"
        assert "sources" in d, "多源明细是新增键"
        assert d["level"] != "ok", "快照落后却判 ok 就是本次要修的假话"
        assert d["level"] == "stale"
        assert d["is_stale"] is True
        assert RANKING_STALE_DISCLAIMER in d["message"]
        # 排名层是软闸：不能宣称「所有交易计划」都建立在旧数据上（那是执行层硬闸的话）
        assert "所有信号与交易计划都建立在这批旧数据上" not in d["message"]
        assert "执行层硬闸" in d["message"]
        assert "收益快照" in d["message"], "必须点名落后的是哪一源"
        assert "2026-10-20" in d["message"], "必须说明截至哪天"
        # fund_nav / fund_peer_rank 源已随场外基金停用而删除，不再点名
        assert "基金净值" not in d["message"] and "同类排名" not in d["message"]

        # 行情这一源本身新鲜，6 键语义不变（仍描述 daily_bars）
        assert d["sources"]["行情"]["level"] == "ok"
        assert d["sources"]["收益快照"]["level"] == "stale"
        assert d["latest_trade_date"] == _EXPECTED
        assert d["expected_trade_date"] == _EXPECTED
        assert d["lag_trading_days"] == 0

    def test_all_sources_fresh_is_ok(self, settings, monkeypatch) -> None:
        """两源都同步到同一交易日 -> 退回原来的 ok 文案。"""
        engine = _mk_engine(universe_rao=date(2026, 11, 13))
        d = _check(settings, engine, monkeypatch).to_dict()
        assert d["level"] == "ok"
        assert d["is_stale"] is False
        assert d["message"] == f"数据已是最新交易日 {_EXPECTED}。"
        assert all(s["level"] == "ok" for s in d["sources"].values())

    def test_missing_sources_degrade_to_unknown_not_crash(self, settings, monkeypatch) -> None:
        """缺列：逐源标 unknown 并在 message 说明「未取到」，横幅不 500。"""
        engine = _mk_engine(universe_has_rao_col=False)
        d = _check(settings, engine, monkeypatch).to_dict()
        assert d["level"] == "unknown"
        assert d["is_stale"] is False
        assert "未取到" in d["message"]
        assert d["sources"]["收益快照"]["level"] == "unknown"
        assert d["sources"]["收益快照"]["date"] is None

    def test_multi_source_false_keeps_legacy_bars_only(self, settings, monkeypatch) -> None:
        """可选开关 multi_source=False 完全退回「只看行情」的旧口径。"""
        engine = _mk_engine()
        d = _check(settings, engine, monkeypatch, multi_source=False).to_dict()
        assert d["level"] == "ok"
        assert list(d["sources"]) == ["行情"]
        assert d["message"] == f"数据已是最新交易日 {_EXPECTED}。"


def _universe_columns(with_rao: bool) -> list[Any]:
    """列必须齐：upsert 的 DO UPDATE SET ... = excluded.xxx 会在编译期解析
    excluded 的每一列，缺列镜像会让 SQLite 直接报错 —— 那不是本次要测的点。
    """
    cols: list[Any] = [
        Column("code", String(32), primary_key=True),
        Column("asset_type", String(16), primary_key=True),
        Column("name", String(128)),
        Column("category", String(32)),
        Column("fund_type", String(48)),
        Column("is_index_fund", Boolean),
        Column("source", String(48)),
        Column("nav", Float),
        *[Column(f"ret_{w}", Float) for w in ("1w", "1m", "3m", "6m", "1y", "3y", "ytd")],
        Column("high_5y", Float),
        Column("low_5y", Float),
        Column("pos_5y", Float),
        Column("bars_5y", Integer),
    ]
    if with_rao:
        cols.append(Column("returns_as_of", Date))
    return cols


def _universe_engine(with_rao: bool) -> tuple[Any, Any]:
    """造一份列齐全的 universe 镜像（覆盖 save_universe 的 update_cols）。"""
    meta = MetaData()
    table = Table("universe", meta, *_universe_columns(with_rao))
    engine = create_engine("sqlite://")
    meta.create_all(engine)
    return engine, table


def _sync_engine() -> tuple[Any, Any]:
    """同一 code 并存 qfq / none 两套日线 + 一只 non_normal 股票，验证补数口径。"""
    meta = MetaData()
    instruments = Table(
        "instruments", meta,
        Column("code", String(32)),
        Column("asset_type", String(16)),
        Column("status", String(16)),
        Column("name", String(128)),
    )
    daily_bars = Table(
        "daily_bars", meta,
        Column("code", String(32)),
        Column("trade_date", Date),
        Column("adjust", String(8)),
        Column("asset_type", String(16)),
        Column("close", Float),
    )
    adj_factor_step = Table(
        "adj_factor_step", meta,
        Column("code", String(32)),
        Column("asset_type", String(16)),
        Column("trade_date", Date),
        Column("hfq_factor", Float),
    )
    universe = Table("universe", meta, *_universe_columns(with_rao=True))
    engine = create_engine("sqlite://")
    meta.create_all(engine)
    # 8 个工作日；11-13 做 2:1 拆分（不复权 100 -> 50），阶梯因子同步翻倍。
    days = [
        date(2026, 11, 4), date(2026, 11, 5), date(2026, 11, 6), date(2026, 11, 9),
        date(2026, 11, 10), date(2026, 11, 11), date(2026, 11, 12), date(2026, 11, 13),
    ]
    with engine.begin() as conn:
        conn.execute(
            instruments.insert(),
            [
                {"code": "000001", "asset_type": "stock", "status": "active", "name": "平安银行"},
                {"code": "000002", "asset_type": "stock", "status": "non_normal", "name": "ST测试"},
            ],
        )
        bars: list[dict[str, Any]] = []
        steps: list[dict[str, Any]] = []
        for i, day in enumerate(days):
            raw = 50.0 if i == len(days) - 1 else 100.0
            bars.append({"code": "000001", "trade_date": day, "adjust": "qfq",
                         "asset_type": "stock", "close": 10.0 + i})
            bars.append({"code": "000001", "trade_date": day, "adjust": "none",
                         "asset_type": "stock", "close": raw})
            bars.append({"code": "000002", "trade_date": day, "adjust": "qfq",
                         "asset_type": "stock", "close": 5.0 + i})
            steps.append({
                "code": "000001", "asset_type": "stock", "trade_date": day,
                "hfq_factor": 2.0 if i == len(days) - 1 else 1.0,
            })
        conn.execute(daily_bars.insert(), bars)
        conn.execute(adj_factor_step.insert(), steps)
    return engine, universe


class TestSaveUniverseReturnsAsOf:
    @staticmethod
    def _row() -> dict[str, Any]:
        return {
            "code": "000001",
            "asset_type": "stock",
            "name": "平安银行",
            "nav": 10.5,
            "ret_1y": 0.15,
            "returns_as_of": date(2026, 11, 13),
        }

    def test_writes_returns_as_of_when_column_exists(self, settings, monkeypatch) -> None:
        from app.data.universe import save_universe

        engine, table = _universe_engine(with_rao=True)
        monkeypatch.setattr("app.data.universe.get_engine", lambda *a, **k: engine)
        save_universe(settings, [self._row()])
        with engine.connect() as conn:
            row = conn.execute(select(table)).mappings().one()
        assert str(row["returns_as_of"])[:10] == "2026-11-13"

    def test_degrades_when_column_missing(self, settings, monkeypatch) -> None:
        """镜像没有 returns_as_of 列时剥掉该键，不引用不存在的列、不报错。"""
        from app.data.universe import save_universe

        engine, table = _universe_engine(with_rao=False)
        monkeypatch.setattr("app.data.universe.get_engine", lambda *a, **k: engine)
        save_universe(settings, [self._row()])  # 不应抛 no such column
        with engine.connect() as conn:
            row = conn.execute(select(table)).mappings().one()
        assert row["code"] == "000001"
        assert row["nav"] == 10.5


class TestSyncStockUniverseFromBars:
    def test_reads_none_bars_and_applies_step_factors(self, settings, monkeypatch) -> None:
        """只读 none 原始行 + 阶梯因子现算复权；不混读 qfq、排除 non_normal。"""
        from app.data.universe import sync_stock_universe_from_bars

        engine, universe_table = _sync_engine()
        monkeypatch.setattr("app.data.universe.get_engine", lambda *a, **k: engine)
        saved = sync_stock_universe_from_bars(settings, min_bars=3)
        assert saved >= 1
        with engine.connect() as conn:
            rows = conn.execute(select(universe_table)).mappings().all()
        codes = {r["code"] for r in rows}
        assert "000001" in codes
        assert "000002" not in codes, "i.status = non_normal 应被 JOIN 条件排除"
        row = next(r for r in rows if r["code"] == "000001")
        # nav 取不复权最新价（现价 50），不是 qfq 行（末值 17）
        assert float(row["nav"]) == 50.0, "nav 应来自 none 原始行"
        # 11-13 是 2:1 拆分：不复权会算成 -50%，复权后应为 0
        assert abs(float(row["ret_1w"])) < 1e-9, "拆分日不能算成假跌"
        assert str(row["returns_as_of"])[:10] == "2026-11-13", "快照日应是该批最新交易日"

    def test_degrades_without_adjust_column(self, settings, monkeypatch) -> None:
        """SQLite 镜像没有 adjust/status 列时降级到原口径，不因缺列崩溃。"""
        from app.data.universe import sync_stock_universe_from_bars

        meta = MetaData()
        instruments = Table(
            "instruments", meta,
            Column("code", String(32)),
            Column("asset_type", String(16)),
            Column("name", String(128)),
        )
        daily_bars = Table(
            "daily_bars", meta,
            Column("code", String(32)),
            Column("trade_date", Date),
            Column("asset_type", String(16)),
            Column("close", Float),
        )
        universe = Table("universe", meta, *_universe_columns(with_rao=False))
        engine = create_engine("sqlite://")
        meta.create_all(engine)
        with engine.begin() as conn:
            conn.execute(
                instruments.insert(),
                [{"code": "000001", "asset_type": "stock", "name": "平安银行"}],
            )
            conn.execute(
                daily_bars.insert(),
                [
                    {"code": "000001", "trade_date": date(2026, 11, 11), "asset_type": "stock", "close": 10.0},
                    {"code": "000001", "trade_date": date(2026, 11, 12), "asset_type": "stock", "close": 11.0},
                    {"code": "000001", "trade_date": date(2026, 11, 13), "asset_type": "stock", "close": 12.0},
                ],
            )
        monkeypatch.setattr("app.data.universe.get_engine", lambda *a, **k: engine)
        saved = sync_stock_universe_from_bars(settings, min_bars=3)
        assert saved >= 1
        with engine.connect() as conn:
            rows = conn.execute(select(universe)).mappings().all()
        assert rows and float(rows[0]["nav"]) == 12.0


class TestFreshnessTransportShape:
    """P0-G：REST 与 SSE 必须给同一个形状，且都带 `execution`。

    为什么必须测：前端 SSE 的 hello 事件会**整体覆盖** `["freshness"]` 缓存。
    只要 SSE 少给一个 `execution` 键，「生成计划」按钮就会在每次重连后突然变灰，
    而排名层横幅还写着「不随本告警冻结」——用户完全无从下手。
    """

    @staticmethod
    def _stub(monkeypatch, *, execution: Any) -> None:
        ranking = DataFreshness(
            latest_trade_date=date(2026, 10, 19),
            expected_trade_date=date(2026, 11, 17),
            lag_trading_days=21,
            level="stale",
            message=f"**数据新鲜度告警（排名层）**：行情 截至 2026-10-19。{RANKING_STALE_DISCLAIMER}",
        )
        monkeypatch.setattr("app.data.freshness.check_freshness", lambda s, **kw: ranking)
        monkeypatch.setattr("app.data.freshness.check_execution_freshness", lambda s, **kw: execution)

    def test_rest_and_sse_carry_same_execution_shape(self, settings, monkeypatch) -> None:
        from app.web.api import api_freshness
        from app.web.events import freshness_snapshot

        self._stub(
            monkeypatch,
            execution=DataFreshness(
                latest_trade_date=date(2026, 11, 17),
                expected_trade_date=date(2026, 11, 17),
                lag_trading_days=0,
                level="ok",
                message="执行层数据已是最新交易日 2026-11-17（12 只持仓/在途标的）。",
            ),
        )
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)))
        rest = json.loads(api_freshness(request).body)["data"]
        sse = freshness_snapshot(settings)

        assert rest["level"] == "stale", "外层仍是排名层，横幅口径不变"
        assert rest["execution"]["level"] == "ok", "按钮硬闸看执行层，必须能放行"
        assert _REQUIRED_KEYS <= set(rest["execution"])
        assert set(sse["execution"]) == set(rest["execution"])
        assert sse["execution"]["level"] == rest["execution"]["level"]

    def test_execution_payload_fail_closed(self, settings, monkeypatch) -> None:
        """执行层查不出来 -> unknown 且键齐全，不能抛、也不能缺键。"""

        def explode(s, **kw):
            raise RuntimeError("库没起来")

        monkeypatch.setattr("app.data.freshness.check_execution_freshness", explode)
        payload = execution_payload(settings)

        assert payload["level"] == "unknown"
        assert _REQUIRED_KEYS <= set(payload)
        assert "库没起来" in payload["message"]

    def test_rest_keeps_execution_key_when_check_fails(self, settings, monkeypatch) -> None:
        """执行层查询炸了也要保留 `execution` 键（值为 unknown），否则前端按钮判据失效。"""
        from app.web.api import api_freshness

        def explode(s, **kw):
            raise RuntimeError("执行层表缺失")

        self._stub(monkeypatch, execution=None)
        monkeypatch.setattr("app.data.freshness.check_execution_freshness", explode)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)))
        rest = json.loads(api_freshness(request).body)["data"]

        assert rest["execution"]["level"] == "unknown"
        assert _REQUIRED_KEYS <= set(rest["execution"])


