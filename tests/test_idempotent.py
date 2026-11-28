"""幂等写入与批量写入测试（对应验收「单元测试至少覆盖：幂等写入」）。

由于目标环境必须有 PostgreSQL，这里用两种互补方式验证：

1. **PostgreSQL 路径（无数据库）**：检查 `app.db.upsert` 生成的 SQL 确实是
   `INSERT ... ON CONFLICT (...) DO UPDATE SET ...`，且更新列/主键语义正确。
2. **语义验证（SQLite）**：用同构表与同构 upsert 实际执行，
   证明「同一份数据重复写入不会产生重复行、冲突时按预期更新」。
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import Table, func, inspect, select, text
from sqlalchemy.dialects import postgresql

from app.models import CONFLICT_KEYS
from tests.conftest import execute_upsert

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

#: 唯一键的单一真源：与 `app.models.CONFLICT_KEYS`、迁移 036 的生产索引保持一致。
#: 测试里不再手写四列——否则改键时测试会和实现一起「假绿」。
BARS_KEY = list(CONFLICT_KEYS["daily_bars"])


class TestConflictKeysMatchConstraints:
    """`CONFLICT_KEYS` 必须与模型里真实存在的唯一约束一致。

    这条不是形式主义：036 把 `instruments` 主键从 `code` 改成 `(code, asset_type)`
    之后，`CONFLICT_KEYS["instruments"]` 仍留着 `["code"]`，没人报错——因为所有
    调用点都手写了 `["code", "asset_type"]`，字典里那条成了陷阱。等到有人
    照着字典写 upsert，PostgreSQL 会直接报 42P10。

    `instruments` 的冲突键写错还会更隐蔽：000001 同时是「平安银行」和
    「华夏成长混合」，只按 code 合并会让两条记录互相覆盖。
    """

    @staticmethod
    def _unique_sets(table: Table) -> list[set[str]]:
        from sqlalchemy import UniqueConstraint

        sets = [set(table.primary_key.columns.keys())]
        sets += [{c.name for c in idx.columns} for idx in table.indexes if idx.unique]
        sets += [
            {c.name for c in con.columns}
            for con in table.constraints
            if isinstance(con, UniqueConstraint)
        ]
        return sets

    def test_every_conflict_key_matches_a_real_unique_constraint(self) -> None:
        from app.models import metadata

        problems: list[str] = []
        for name, cols in CONFLICT_KEYS.items():
            if not cols:  # 只追加的表（sim_trade）没有冲突键
                continue
            table = metadata.tables.get(name)
            if table is None:
                problems.append(f"{name}: 不在 metadata 里")
                continue
            if set(cols) not in self._unique_sets(table):
                problems.append(f"{name}: {cols} 不对应任何唯一约束")
        assert not problems, "冲突键与模型约束不一致：" + "；".join(problems)



def _bars_frame() -> list[dict]:
    """构造一批测试日线数据。"""
    return [
        {
            "code": "000001",
            "trade_date": date(2024, 1, day),
            "adjust": "qfq",
            "asset_type": "stock",
            "open": 10.0 + day,
            "close": 10.5 + day,
            "volume": 1000.0 * day,
            "source": "test",
        }
        for day in (2, 3, 4)
    ]


# ---------------------------------------------------------------------------
# 1. PostgreSQL 方言的 SQL 形状
# ---------------------------------------------------------------------------


class TestUpsertStatementShape:
    """不连数据库，只验证生成的 SQL 符合 PostgreSQL 幂等写入的语义。"""

    def _compile(self, stmt) -> str:
        return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": False}))

    def test_on_conflict_do_update_sql(self) -> None:
        from app.db import build_upsert_stmt
        from app.models import daily_bars

        rows = _bars_frame()
        # 调用生产函数构造语句（不是复刻）：列来自 models.CONFLICT_KEYS。
        stmt = build_upsert_stmt(daily_bars, rows, BARS_KEY, dialect="postgresql")
        sql = self._compile(stmt)
        assert "ON CONFLICT (asset_type, code, trade_date, adjust) DO UPDATE" in sql
        assert "close = excluded.close" in sql

    def test_on_conflict_do_nothing_sql(self) -> None:
        from app.db import build_upsert_stmt
        from app.models import daily_bars

        stmt = build_upsert_stmt(
            daily_bars,
            [{"asset_type": "stock", "code": "000001", "trade_date": date(2024, 1, 2), "adjust": "qfq", "close": 1.5}],
            BARS_KEY,
            dialect="postgresql",
            do_nothing=True,
        )
        sql = self._compile(stmt)
        assert "ON CONFLICT (asset_type, code, trade_date, adjust) DO NOTHING" in sql

    def test_conflict_key_matches_production_index(self) -> None:
        """冲突键必须与 models 里的唯一索引列完全一致。

        回归背景：036 把索引升级成四列，但写库代码还留三列；旧测试手写四列、
        不引用生产常量，于是「测试绿、真库红」。现在常量与索引任一漂移都会红。
        """
        from app.models import daily_bars

        index = next(
            i for i in daily_bars.indexes if i.name == "ux_daily_bars_asset_code_date_adjust"
        )
        assert [c.name for c in index.columns] == BARS_KEY

    def test_three_column_conflict_is_rejected(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        """三列冲突键在四列唯一键下必须失败（真库行为的最小复现）。

        旧测试表保留了三列主键，三列语句能匹配主键、照样通过；现在测试表只有
        四列主键，任何漏掉 asset_type 的写路径都会在这里被拦下。
        """
        from sqlalchemy.exc import OperationalError

        with pytest.raises(OperationalError, match="ON CONFLICT|UNIQUE"):
            execute_upsert(
                sqlite_engine,
                sqlite_bars_table,
                _bars_frame(),
                ["code", "trade_date", "adjust"],
                ["close"],
            )


class TestUpsertHelpers:
    """纯 Python 辅助逻辑（不依赖数据库连接）。"""

    def test_prepare_rows_drops_unknown_columns(self) -> None:
        from app.db import _prepare_rows
        from app.models import daily_bars

        rows = [{"code": "000001", "trade_date": date(2024, 1, 2), "adjust": "qfq", "不存在的列": 1}]
        cleaned = _prepare_rows(daily_bars, rows)
        assert cleaned == [{"code": "000001", "trade_date": date(2024, 1, 2), "adjust": "qfq"}]

    def test_prepare_rows_aligns_keys_across_rows(self) -> None:
        """同一批行必须拥有相同的键集合。

        回归背景：登记标的时「部分代码查得到名称、部分查不到」，
        于是有的行有 `name`、有的没有；SQLAlchemy 的 executemany 会在编译期直接
        抛 `CompileError: INSERT value for column instruments.name is explicitly
        rendered as a bound parameter`。这里要求缺列被补齐为 None。
        """
        from app.db import _prepare_rows
        from app.models import instruments

        rows = [
            {"code": "000001", "name": "平安银行", "asset_type": "stock"},
            {"code": "510300", "asset_type": "etf"},  # 没有 name
        ]
        cleaned = _prepare_rows(instruments, rows)
        assert len(cleaned) == 2
        keysets = {frozenset(row) for row in cleaned}
        assert len(keysets) == 1, f"键集合应一致，实际 {keysets}"
        assert cleaned[1]["name"] is None, "缺失的列应补 None"

    def test_upsert_with_heterogeneous_keys(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        """结构不一致的行也要能写进去（对齐后再 executemany）。"""
        from app.db import _prepare_rows

        rows = [
            {"asset_type": "stock", "code": "000001", "trade_date": date(2024, 1, 2), "adjust": "qfq", "close": 10.0},
            {"asset_type": "stock", "code": "000001", "trade_date": date(2024, 1, 3), "adjust": "qfq"},  # 没有 close
        ]
        cleaned = _prepare_rows(sqlite_bars_table, rows)
        assert len({frozenset(r) for r in cleaned}) == 1
        affected = execute_upsert(
            sqlite_engine, sqlite_bars_table, cleaned, BARS_KEY, ["close"]
        )
        assert affected == 2

    def test_default_update_cols_excludes_conflict_and_immutable(self) -> None:
        from app.db import _default_update_cols
        from app.models import daily_bars

        rows = _bars_frame()
        cols = _default_update_cols(daily_bars, BARS_KEY, rows)
        assert "asset_type" not in cols and "code" not in cols
        assert "trade_date" not in cols and "adjust" not in cols
        assert "close" in cols and "open" in cols

    def test_upsert_rejects_empty_conflict_cols(self) -> None:
        from app.db import upsert
        from app.models import daily_bars

        with pytest.raises(ValueError, match="conflict_cols"):
            upsert(daily_bars, _bars_frame(), [])

    def test_upsert_returns_zero_for_empty_rows(self) -> None:
        from app.db import upsert
        from app.models import daily_bars

        assert upsert(daily_bars, [], BARS_KEY) == 0

    def test_upsert_rejects_all_unknown_columns(self) -> None:
        from app.db import upsert
        from app.models import daily_bars

        with pytest.raises(ValueError, match="合法列"):
            upsert(daily_bars, [{"nope": 1, "other": 2}], BARS_KEY)

    def test_chunked_splits_batches(self) -> None:
        from app.utils.retry import chunked

        assert chunked(list(range(1201)), 500) == [list(range(0, 500)), list(range(500, 1000)), list(range(1000, 1201))]
        with pytest.raises(ValueError):
            chunked([1, 2], 0)


# ---------------------------------------------------------------------------
# 2. 幂等语义（SQLite 实跑）
# ---------------------------------------------------------------------------


class TestIdempotentWriteSemantics:
    """同一份数据重复写入：行数不变、字段被更新（而不是插入重复行）。"""

    def test_first_write_inserts(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        rows = _bars_frame()
        affected = execute_upsert(
            sqlite_engine, sqlite_bars_table, rows, BARS_KEY, ["open", "close", "volume"]
        )
        assert affected == 3
        with sqlite_engine.connect() as conn:
            total = conn.execute(select(func.count()).select_from(sqlite_bars_table)).scalar()
        assert total == 3

    def test_repeat_write_is_idempotent(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        rows = _bars_frame()
        for _ in range(3):  # 重复跑 3 次（模拟程序反复启动同步）
            execute_upsert(
                sqlite_engine,
                sqlite_bars_table,
                rows,
                BARS_KEY,
                ["open", "close", "volume"],
            )
        with sqlite_engine.connect() as conn:
            total = conn.execute(select(func.count()).select_from(sqlite_bars_table)).scalar()
        assert total == 3, "重复写入不得产生重复行"

    def test_conflict_updates_value(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        rows = _bars_frame()
        execute_upsert(sqlite_engine, sqlite_bars_table, rows, BARS_KEY, ["close"])
        # 同一主键写入新值 -> 应更新而不是报错或新增
        updated = [{**rows[0], "close": 99.99}]
        execute_upsert(sqlite_engine, sqlite_bars_table, updated, BARS_KEY, ["close"])
        with sqlite_engine.connect() as conn:
            row = conn.execute(
                select(sqlite_bars_table.c.close).where(
                    (sqlite_bars_table.c.code == "000001")
                    & (sqlite_bars_table.c.trade_date == date(2024, 1, 2))
                )
            ).scalar()
            total = conn.execute(select(func.count()).select_from(sqlite_bars_table)).scalar()
        assert float(row) == pytest.approx(99.99)
        assert total == 3

    def test_do_nothing_keeps_original(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        rows = _bars_frame()
        execute_upsert(sqlite_engine, sqlite_bars_table, rows, BARS_KEY, ["close"])
        execute_upsert(
            sqlite_engine,
            sqlite_bars_table,
            [{**rows[0], "close": 1.0}],
            BARS_KEY,
            [],  # 空更新列 -> DO NOTHING
        )
        with sqlite_engine.connect() as conn:
            row = conn.execute(
                select(sqlite_bars_table.c.close).where(
                    (sqlite_bars_table.c.code == "000001")
                    & (sqlite_bars_table.c.trade_date == date(2024, 1, 2))
                )
            ).scalar()
        assert float(row) == pytest.approx(12.5)  # 保持原值

    def test_different_adjust_is_separate_row(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        """复权口径属于主键的一部分：qfq 与 none 必须各存一行。"""
        rows = _bars_frame()
        execute_upsert(sqlite_engine, sqlite_bars_table, rows, BARS_KEY, ["close"])
        none_rows = [{**r, "adjust": "none"} for r in rows]
        execute_upsert(sqlite_engine, sqlite_bars_table, none_rows, BARS_KEY, ["close"])
        with sqlite_engine.connect() as conn:
            total = conn.execute(select(func.count()).select_from(sqlite_bars_table)).scalar()
        assert total == 6


# ---------------------------------------------------------------------------
# 2.5 真实 upsert() 的返回值（P1-Q 回归）
# ---------------------------------------------------------------------------


class TestUpsertReturnValue:
    """直接跑生产 `app.db.upsert`，钉住「返回值 = 受影响行数」。

    回归背景（P1-Q）：旧实现累加 `result.rowcount`，而 psycopg 对多行 VALUES 的
    `INSERT ... ON CONFLICT` 返回 -1、SQLite 返回 0，于是 `save_action_plan` /
    `save_universe` 恒报「落库 0 条」——页面对用户说「可执行方案 0 条」，
    库里却明明有 2 条待执行。现在改用 `RETURNING` 计数，两种方言都准确。
    """

    def test_first_write_returns_row_count(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        from app.db import upsert

        with sqlite_engine.begin() as conn:
            written = upsert(sqlite_bars_table, _bars_frame(), BARS_KEY, conn=conn)
        assert written == 3, "首次写入 3 行就必须返回 3，不能是 0"

    def test_repeat_write_returns_affected_not_zero(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        """DO UPDATE 重复写：行不新增，但返回值仍是受影响行数（不是 0）。"""
        from app.db import upsert

        rows = _bars_frame()
        with sqlite_engine.begin() as conn:
            upsert(sqlite_bars_table, rows, BARS_KEY, conn=conn)
            again = upsert(sqlite_bars_table, rows, BARS_KEY, conn=conn)
        assert again == 3
        with sqlite_engine.connect() as conn:
            total = conn.execute(select(func.count()).select_from(sqlite_bars_table)).scalar()
        assert total == 3, "返回受影响行数不等于允许重复行"

    def test_do_nothing_counts_only_inserted(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        """DO NOTHING：已存在的行不算，只算真插进去的那条。"""
        from app.db import upsert

        rows = _bars_frame()
        with sqlite_engine.begin() as conn:
            upsert(sqlite_bars_table, rows, BARS_KEY, conn=conn)
            mixed = [*rows[:2], {**rows[0], "trade_date": date(2024, 1, 5)}]
            inserted = upsert(
                sqlite_bars_table, mixed, BARS_KEY, conn=conn, do_nothing=True
            )
        assert inserted == 1, "2 条已存在 + 1 条新增 → 只应报 1"
        with sqlite_engine.connect() as conn:
            total = conn.execute(select(func.count()).select_from(sqlite_bars_table)).scalar()
        assert total == 4

    def test_batches_accumulate(self, sqlite_engine, sqlite_bars_table: Table) -> None:
        """分批写入要把每批的行数加起来（长任务走的就是这条路）。"""
        from app.db import upsert

        rows = [
            {**_bars_frame()[0], "trade_date": date(2024, 1, day)}
            for day in range(2, 9)
        ]
        with sqlite_engine.begin() as conn:
            written = upsert(
                sqlite_bars_table, rows, BARS_KEY, conn=conn, chunk_size=2
            )
        assert written == 7


# ---------------------------------------------------------------------------
# 3. 真实 PostgreSQL（可选）
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestPostgresUpsert:
    """真实 PostgreSQL 上的幂等写入（需要 RUN_DB_TESTS=1 + 可用数据库）。"""

    @pytest.fixture
    def pg_engine(self, settings, db_enabled: bool):
        if not db_enabled:
            pytest.skip("未开启数据库测试（设置 RUN_DB_TESTS=1）")
        from app.db import dispose, ensure_database, get_engine, run_migrations

        ensure_database(settings.database)
        engine = get_engine(settings, fresh=True)
        run_migrations(engine, settings=settings)
        yield engine
        dispose()

    def test_upsert_daily_bars_twice(self, pg_engine) -> None:
        """真实 PostgreSQL 上重复 upsert：行数不变、值被更新、返回值如实。

        计数口径（P1-Q）：psycopg 对多行 VALUES 的 `INSERT ... ON CONFLICT`
        返回 rowcount=-1（「行数未知」），所以 `upsert` 改用 `RETURNING` 计数。
        这里既查库计数、也断言返回值——两者都必须对，
        否则页面又会说「落库 0 条」而库里其实有行。
        """
        from app.db import upsert
        from app.models import daily_bars

        rows = _bars_frame()

        def count_rows() -> int:
            with pg_engine.connect() as conn:
                return conn.execute(
                    text("SELECT count(*) FROM daily_bars WHERE code = '000001' AND adjust = 'qfq'")
                ).scalar()

        with pg_engine.begin() as conn:
            conn.execute(text("DELETE FROM daily_bars WHERE code = '000001'"))
        assert count_rows() == 0

        with pg_engine.begin() as conn:
            first = upsert(daily_bars, rows, BARS_KEY, conn=conn)
        assert count_rows() == 3, "首次写入应产生 3 行"
        assert first == 3, "首次写入的返回值应为 3"

        # 同一份数据再写一次：不新增行，但受影响行数仍是 3
        with pg_engine.begin() as conn:
            again = upsert(daily_bars, rows, BARS_KEY, conn=conn)
        assert count_rows() == 3, "重复写入不得产生重复行"
        assert again == 3

        # 冲突时应更新字段值而不是报错
        updated = [{**rows[0], "close": 99.99}]
        with pg_engine.begin() as conn:
            changed = upsert(daily_bars, updated, BARS_KEY, conn=conn)
        assert changed == 1
        with pg_engine.connect() as conn:
            value = conn.execute(
                text(
                    "SELECT close FROM daily_bars WHERE code = '000001' "
                    "AND trade_date = :day AND adjust = 'qfq'"
                ),
                {"day": rows[0]["trade_date"]},
            ).scalar()
        assert float(value) == pytest.approx(99.99)
        assert count_rows() == 3

        with pg_engine.begin() as conn:
            conn.execute(text("DELETE FROM daily_bars WHERE code = '000001'"))

    def test_migrations_are_recorded_and_idempotent(self, pg_engine) -> None:
        from app.db import applied_versions, run_migrations

        versions = applied_versions(pg_engine)
        assert "001_init" in versions
        assert run_migrations(pg_engine) == []  # 再跑一次无需应用任何迁移

    def test_expected_tables_exist(self, pg_engine) -> None:
        names = set(inspect(pg_engine).get_table_names())
        expected = {
            "instruments",
            "trade_calendar",
            "daily_bars",
            "sync_state",
            "portfolio",
            "trades",
            "signals",
            "market_score",
            "daily_reports",
            "schema_version",
        }
        missing = expected - names
        assert not missing, f"缺少表：{sorted(missing)}"

    def test_numeric_columns_are_not_float(self, pg_engine) -> None:
        """金额/净值必须是 NUMERIC，不能是浮点（需求硬性约束）。"""
        with pg_engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT table_name, column_name, data_type, numeric_precision, numeric_scale
                    FROM information_schema.columns
                    WHERE table_name IN ('daily_bars','portfolio')
                      AND column_name IN ('open','high','low','close','shares','cost_price')
                    """
                )
            ).all()
        assert rows, "没有查到相关列"
        for table_name, column_name, data_type, precision, scale in rows:
            assert data_type == "numeric", f"{table_name}.{column_name} 应为 numeric，实际 {data_type}"
            assert precision == 20, f"{table_name}.{column_name} 精度应为 20，实际 {precision}"
            assert scale == 6, f"{table_name}.{column_name} 小数位应为 6，实际 {scale}"

    def test_no_connection_leak_warnings(self, settings, db_enabled: bool) -> None:
        """自检路径不能泄漏连接。

        背景：SQLAlchemy 的连接池默认用弱引用保存连接，进程结束前若没 `dispose()`，
        psycopg3 会在 GC 时打出「deleted while still open」的 ResourceWarning。
        这条测试把这个行为钉住 —— 一旦有人新增了不 dispose 的 Engine，它会失败。
        """
        if not db_enabled:
            pytest.skip("未开启数据库测试（设置 RUN_DB_TESTS=1）")
        import gc
        import warnings

        from app.db import dispose, ensure_database, test_connection

        ensure_database(settings.database)
        dispose()  # 先清干净，避免其他测试残留的连接干扰

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            test_connection(settings=settings)
            dispose()
            gc.collect()

        leaks = [w for w in caught if issubclass(w.category, ResourceWarning)]
        assert not leaks, "连接未释放：" + "; ".join(str(w.message) for w in leaks)

    def test_engine_pool_is_disposed_on_demand(self, settings, db_enabled: bool) -> None:
        """dispose() 后引擎缓存应被清空（否则进程退出时连接会被 GC 直接回收并告警）。"""
        if not db_enabled:
            pytest.skip("未开启数据库测试（设置 RUN_DB_TESTS=1）")
        from app import db as db_module

        # 通过模块属性访问：dispose() 会重新绑定 _ENGINES，不能用 from ... import 拿旧引用
        db_module.dispose()
        assert db_module._ENGINES == {}, "dispose() 后缓存应为空"

        db_module.get_engine(settings, fresh=True)  # 重新建一个
        assert db_module._ENGINES, "get_engine 应缓存引擎"

        db_module.dispose()
        assert db_module._ENGINES == {}, "dispose() 应清空引擎缓存"
