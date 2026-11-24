"""H-7 回归：持仓快照导入的 instruments upsert 冲突键。

背景（审计报告高风险项）
------------------------
`import_holdings.py` 用 `upsert(instruments, rows, ["code"], ["name"])`，
而 `instruments` 的主键是 **(code, asset_type)**（A 股代码与基金代码
都是 6 位数字，代码空间天然冲突）。PostgreSQL 对只有 code 的冲突键直接报
`no unique or exclusion constraint matching the ON CONFLICT specification`；
同批出现两个同 code 不同 asset_type 时更会报
`cannot affect row a second time`。而 portfolio 与 instruments 在**同一个
事务**里——一条语句失败，整个导入回滚，**快照导入功能完全不可用**。

models.py:75-78 的注释精准预言了这个失败模式，只是没用在导入脚本自身上。

这里用内存 SQLite 镜像跑完整导入路径（portfolio + instruments +
daily_bars 三张表），锁死冲突键、market 推导与日线折算。

P3 ETF-only 后 `resolve_asset_type` 只探测 `daily_bars`，导入脚本也已改读
`daily_bars` 的日线收盘价（fund_nav 不再参与，P5 会 DROP 该表）。
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine

from app.models import instruments, portfolio


@pytest.fixture
def import_db(monkeypatch, tmp_path):
    """内存 SQLite + instruments/portfolio/daily_bars 镜像。

    `daily_bars` 是唯一价格源：`resolve_asset_type` 的资产类型探测只查它的
    EXISTS，导入脚本也从它取收盘价折算份额。缺表会让两条路径同时静默退化。
    """
    from sqlalchemy import BigInteger, UniqueConstraint

    from app.models import daily_bars

    metadata = MetaData()
    for table in (instruments, portfolio, daily_bars):
        columns = []
        for column in table.columns:
            if column.name == "id" and isinstance(column.type, BigInteger):
                columns.append(Column("id", Integer, primary_key=True, autoincrement=True))
            else:
                # _copy() 保留列级主键/可空/默认值，但**表级约束要单独搬**
                columns.append(column._copy())
        extra = [
            UniqueConstraint(*[c.name for c in constraint.columns], name=constraint.name)
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint)
        ]
        Table(table.name, metadata, *columns, *extra)
    engine = create_engine("sqlite://")
    metadata.create_all(engine)

    import scripts.import_holdings as script

    monkeypatch.setattr(script, "get_engine", lambda *a, **k: engine)

    # `resolve_asset_type` 内部用不传 engine 的 read_df（走全局引擎）——
    # 路由到镜像，保证测试完全离线、不碰真实数据库。
    import app.analysis.prices as prices_module

    real_read_df = prices_module.read_df

    def routed_read_df(stmt, params=None, *, engine=None, **kwargs):
        return real_read_df(stmt, params, engine=engine or mirror_ref[0], **kwargs)

    mirror_ref = [engine]
    monkeypatch.setattr(prices_module, "read_df", routed_read_df)
    prices_module.clear_asset_type_cache()  # 进程级缓存会跨测试泄漏，必须清
    return engine, script, tmp_path


def _seed_bars(
    engine,
    code: str = "009267",
    day: date = date(2024, 1, 2),
    close: float = 1.0,
    asset_type: str = "stock",
) -> None:
    from app.models import daily_bars

    with engine.begin() as conn:
        conn.execute(
            daily_bars.insert().values(
                code=code, trade_date=day, close=close, asset_type=asset_type, adjust="qfq"
            )
        )


def _write_snapshot(tmp_path, rows: list[dict]) -> str:
    path = tmp_path / "holdings.json"
    path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return str(path)


class TestImportHoldingsConflictKey:
    def test_snapshot_imports_from_daily_bars(self, import_db, monkeypatch) -> None:
        """份额按快照日期（或之前最近一天）的日线收盘价折算。

        009267 是 legacy 场外基金代码：现在解析器只看 daily_bars，索引里
        按 stock 存了一行，导入就按 stock 口径折算。若查不到日线则不写入。
        """
        engine, script, tmp_path = import_db
        _seed_bars(engine, close=2.0, asset_type="stock")
        snapshot = _write_snapshot(
            tmp_path,
            [{"code": "009267", "name": "广发双债添利债券E", "value": 101882.05, "gain": 731.63}],
        )
        monkeypatch.setattr("sys.argv", ["import_holdings", "--snapshot", snapshot, "--date", "2024-01-02"])

        assert script.main() == 0

        with engine.connect() as conn:
            from sqlalchemy import select

            positions = conn.execute(select(portfolio)).mappings().all()
            registered = conn.execute(select(instruments)).mappings().all()

        assert len(positions) == 1
        assert float(positions[0]["shares"]) == pytest.approx(101882.05 / 2.0, rel=1e-6)
        # (101882.05 - 731.63) / 50941.025 = 1.985632...
        assert float(positions[0]["cost_price"]) == pytest.approx((101882.05 - 731.63) / 50941.025, rel=1e-6)
        assert len(registered) == 1
        assert registered[0]["asset_type"] == "stock", "daily_bars 命中后由 instruments 兜底 stock"
        assert registered[0]["market"] == "SZ"

    def test_repeated_import_is_idempotent(self, import_db, monkeypatch) -> None:
        """重复导入不能报错——这正是旧冲突键（只有 code）在 PG 上的死法。

        SQLite 对 `ON CONFLICT (code)` 会直接报
        `ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE constraint`，
        与 PG 的失败模式同源；冲突键改成 (code, asset_type) 后两条方言都通过。
        """
        engine, script, tmp_path = import_db
        _seed_bars(engine)
        snapshot = _write_snapshot(
            tmp_path,
            [{"code": "009267", "name": "广发双债添利债券E", "value": 101882.05, "gain": 731.63}],
        )
        monkeypatch.setattr("sys.argv", ["import_holdings", "--snapshot", snapshot, "--date", "2024-01-02"])

        assert script.main() == 0
        assert script.main() == 0, "重复导入必须幂等（旧代码在这一步炸掉）"

        with engine.connect() as conn:
            from sqlalchemy import func, select

            count = conn.execute(select(func.count()).select_from(instruments)).scalar_one()
        assert count == 1, "重复导入不能产生第二行"

    def test_same_code_different_asset_type_coexists(self, import_db, monkeypatch) -> None:
        """同一代码的两种资产类型必须能共存（000001 = 上证指数 + 平安银行）。"""
        engine, script, tmp_path = import_db
        # 镜像里只有 stock 日线：导入解析成 stock。另一条身份（index）手工插入。
        _seed_bars(engine, code="000001", close=10.0, asset_type="stock")
        snapshot = _write_snapshot(
            tmp_path,
            [{"code": "000001", "name": "平安银行", "value": 10000.0, "gain": 100.0}],
        )
        monkeypatch.setattr("sys.argv", ["import_holdings", "--snapshot", snapshot, "--date", "2024-01-02"])

        assert script.main() == 0

        # 手工再登记一个同代码的指数（模拟另一条导入路径）
        with engine.begin() as conn:
            conn.execute(
                instruments.insert().values(
                    code="000001", name="上证指数", asset_type="index", market="OF", status="active"
                )
            )

        with engine.connect() as conn:
            from sqlalchemy import select

            rows = conn.execute(
                select(instruments.c.code, instruments.c.asset_type, instruments.c.market)
            ).mappings().all()
        by_type = {r["asset_type"]: r for r in rows}
        # daily_bars 归属 stock → 导入写成 stock；手工行是 index，两者共存。
        assert set(by_type) == {"index", "stock"}, "同代码不同资产类型必须共存"
        assert by_type["stock"]["market"] == "SZ"
        assert by_type["index"]["market"] == "OF"

    def test_dry_run_writes_nothing(self, import_db, monkeypatch) -> None:
        engine, script, tmp_path = import_db
        _seed_bars(engine)
        snapshot = _write_snapshot(
            tmp_path,
            [{"code": "009267", "name": "测试标的", "value": 1000.0, "gain": 0.0}],
        )
        monkeypatch.setattr(
            "sys.argv",
            ["import_holdings", "--snapshot", snapshot, "--date", "2024-01-02", "--dry-run"],
        )
        assert script.main() == 0
        with engine.connect() as conn:
            from sqlalchemy import func, select

            count = conn.execute(select(func.count()).select_from(portfolio)).scalar_one()
        assert count == 0


class TestMarketDerivation:
    """market 按资产类型推导，不再硬编码 OF。"""

    def test_market_of(self) -> None:
        from scripts.import_holdings import market_of

        # 纯映射仍保留 fund→OF（兼容 legacy 调用）；但导入路径已不再产出 fund。
        assert market_of("009267", "fund") == "OF"
        assert market_of("510300", "etf") == "SH"
        assert market_of("159915", "etf") == "SZ"
        assert market_of("600519", "stock") == "SH"
        assert market_of("000001", "stock") == "SZ"
        assert market_of("300750", "stock") == "SZ"
