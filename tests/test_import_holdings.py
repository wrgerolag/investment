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
fund_nav 三张表），锁死冲突键与 market 推导。
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine

from app.models import fund_nav, instruments, portfolio


@pytest.fixture
def import_db(monkeypatch, tmp_path):
    """内存 SQLite + instruments/portfolio/fund_nav/daily_bars 镜像。

    `daily_bars` 也要建（空表）：`resolve_asset_type` 的资产类型探测
    同时查 daily_bars 与 fund_nav 的 EXISTS，缺表会静默失败并退回
    指数名兜底——镜像必须让这条探测路径真实可用。
    """
    from sqlalchemy import BigInteger, UniqueConstraint

    from app.models import daily_bars

    metadata = MetaData()
    for table in (instruments, portfolio, fund_nav, daily_bars):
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
    return engine, script, tmp_path


def _seed_nav(engine, code: str = "009267", day: date = date(2024, 1, 2), nav: float = 1.0) -> None:
    with engine.begin() as conn:
        conn.execute(
            fund_nav.insert().values(code=code, nav_date=day, unit_nav=nav, acc_nav=nav + 0.5)
        )


def _write_snapshot(tmp_path, rows: list[dict]) -> str:
    path = tmp_path / "holdings.json"
    path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return str(path)


class TestImportHoldingsConflictKey:
    def test_import_fund_writes_portfolio_and_instruments(self, import_db, monkeypatch) -> None:
        engine, script, tmp_path = import_db
        _seed_nav(engine)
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
        assert float(positions[0]["shares"]) == pytest.approx(101882.05, rel=1e-3)
        assert len(registered) == 1
        assert registered[0]["market"] == "OF", "场外基金的 market 必须是 OF"
        assert registered[0]["asset_type"] == "fund"

    def test_repeated_import_is_idempotent(self, import_db, monkeypatch) -> None:
        """重复导入不能报错——这正是旧冲突键（只有 code）在 PG 上的死法。

        SQLite 对 `ON CONFLICT (code)` 会直接报
        `ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE constraint`，
        与 PG 的失败模式同源；冲突键改成 (code, asset_type) 后两条方言都通过。
        """
        engine, script, tmp_path = import_db
        _seed_nav(engine)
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
        """同一代码的基金与股票必须能共存（000001 = 平安银行 + 华夏成长混合）。"""
        engine, script, tmp_path = import_db
        _seed_nav(engine, code="000001")
        snapshot = _write_snapshot(
            tmp_path,
            [{"code": "000001", "name": "华夏成长混合", "value": 10000.0, "gain": 100.0}],
        )
        monkeypatch.setattr("sys.argv", ["import_holdings", "--snapshot", snapshot, "--date", "2024-01-02"])

        assert script.main() == 0

        # 手工再登记一个同代码的股票（模拟另一条导入路径）
        with engine.begin() as conn:
            conn.execute(
                instruments.insert().values(
                    code="000001", name="平安银行", asset_type="stock", market="SZ", status="active"
                )
            )

        with engine.connect() as conn:
            from sqlalchemy import select

            rows = conn.execute(
                select(instruments.c.code, instruments.c.asset_type, instruments.c.market)
            ).mappings().all()
        by_type = {r["asset_type"]: r for r in rows}
        assert set(by_type) == {"fund", "stock"}, "同代码不同资产类型必须共存"
        assert by_type["stock"]["market"] == "SZ"

    def test_dry_run_writes_nothing(self, import_db, monkeypatch) -> None:
        engine, script, tmp_path = import_db
        _seed_nav(engine)
        snapshot = _write_snapshot(
            tmp_path,
            [{"code": "009267", "name": "测试基金", "value": 1000.0, "gain": 0.0}],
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

        assert market_of("009267", "fund") == "OF"
        assert market_of("510300", "etf") == "SH"
        assert market_of("159915", "etf") == "SZ"
        assert market_of("600519", "stock") == "SH"
        assert market_of("000001", "stock") == "SZ"
        assert market_of("300750", "stock") == "SZ"
