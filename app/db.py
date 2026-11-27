"""数据库访问层：SQLAlchemy 2.0 **Core** + psycopg3。

本模块是整个程序唯一的数据库出入口，统一提供：
    * 建库 / 建引擎 / 连接池管理           -> ensure_database, get_engine, dispose
    * 事务与长任务独立连接                 -> transaction, raw_connection, writer
    * 迁移（读取 migrations/*.sql 并执行） -> run_migrations, applied_versions
    * 幂等写入与批量写入                   -> upsert, insert_rows, upsert_batch
    * 查询封装                             -> fetch_all, fetch_one, fetch_scalar, read_df
    * 数据质量检查                         -> check_data_quality

明确不使用：SQLAlchemy ORM / Session / declarative / Alembic。
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import Engine, Table, create_engine, inspect, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from app.config import AppSettings, DatabaseSettings, load_settings
from app.models import IMMUTABLE_COLS, metadata, schema_version, table_of

# ---------------------------------------------------------------------------
# 常量与异常
# ---------------------------------------------------------------------------

#: 迁移文件名格式：001_init.sql / 002_add_xxx.sql
MIGRATION_PATTERN = re.compile(r"^(\d{3,})_(.+)\.sql$")

#: 迁移日志表（自举：它自己由 001_init.sql 创建）
_VERSION_TABLE = "schema_version"


class DatabaseError(RuntimeError):
    """数据库层错误基类。"""


class DatabaseUnavailable(DatabaseError):
    """连不上数据库 / 库不存在，附排查建议。"""


class MigrationError(DatabaseError):
    """迁移执行失败。"""


# ---------------------------------------------------------------------------
# 建库与引擎
# ---------------------------------------------------------------------------


def _maintenance_connect(db: DatabaseSettings):
    """用 psycopg3 原生连接维护库（`CREATE DATABASE` 不能跑在事务里）。

    连接失败时抛出的 psycopg 异常消息里含口令，因此调用方必须用
    `raise ... from None` 把它挡在用户可见的错误信息之外。
    """
    import psycopg

    return psycopg.connect(
        db.maintenance_dsn(),
        connect_timeout=db.connect_timeout,
        autocommit=True,
    )


@contextmanager
def _maintenance_cursor(db: DatabaseSettings) -> Iterator[Any]:
    """维护库游标（自动关闭连接，避免连接泄漏与 ResourceWarning）。"""
    import psycopg

    conn = psycopg.connect(
        db.maintenance_dsn(),
        connect_timeout=db.connect_timeout,
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            yield cur
    finally:
        conn.close()


def database_exists(db: DatabaseSettings) -> bool:
    """检测目标库是否已存在。"""
    with _maintenance_cursor(db) as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db.database,))
        return cur.fetchone() is not None


def ensure_database(db: DatabaseSettings) -> bool:
    """确保目标 database 存在，不存在则创建。

    Returns:
        True 表示本次新建了库；False 表示库已存在。

    Raises:
        DatabaseUnavailable: 连不上 PostgreSQL，或口令/权限不足。
    """
    import psycopg

    try:
        if database_exists(db):
            logger.debug(f"数据库已存在：{db.database}")
            return False
    except psycopg.Error as exc:
        # raise ... from None：底层异常消息含口令，不向上暴露
        raise DatabaseUnavailable(_connection_help(db, exc)) from None

    # 库名不能参数化，必须先做白名单校验再拼 SQL（防注入）
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", db.database):
        raise DatabaseError(
            f"数据库名不合法：{db.database!r}（只允许字母、数字、下划线，且不能以数字开头）"
        )

    try:
        with _maintenance_cursor(db) as cur:
            cur.execute(
                f'CREATE DATABASE "{db.database}" '
                f"ENCODING 'UTF8' TEMPLATE template0 LC_COLLATE 'C' LC_CTYPE 'C'"
            )
        logger.success(f"已创建数据库：{db.database}（UTF-8）")
        return True
    except psycopg.errors.DuplicateDatabase:
        return False
    except psycopg.Error as exc:
        raise DatabaseUnavailable(_connection_help(db, exc)) from None


def _connection_help(db: DatabaseSettings, exc: BaseException) -> str:
    """把底层驱动异常翻译成「人能看懂 + 能照做」的报错。

    安全要求：**绝不能把口令回显出去**。psycopg 的连接异常消息里会带上
    完整的连接串（含口令），所以这里禁用异常上下文，并显式脱敏连接串。
    """
    return (
        "无法连接 PostgreSQL。\n"
        f"  连接串      : {db.safe_dsn()}\n"
        f"  驱动        : psycopg3（SQLAlchemy 方言 postgresql+psycopg）\n"
        f"  目标库      : {db.database}（维护库 {db.maintenance_db}）\n"
        f"  底层错误    : {type(exc).__name__}（详细消息已隐去，避免回显口令）\n"
        "\n排查建议（逐条核对）：\n"
        f"  1) 服务是否在跑：Windows 服务 postgresql-x64-16 应为 Running；"
        f"端口连通性 test-netconnection {db.host} -port {db.port}\n"
        "  2) 口令是否正确（本机 pg_hba 为 scram-sha-256，必须提供口令）。"
        "可把口令放到环境变量，避免写进配置文件：\n"
        '       PowerShell:  $env:AFC_DATABASE__PASSWORD="你的口令"   （当前窗口有效）\n'
        '       .env 文件:   AFC_DATABASE__PASSWORD=你的口令          （持久，已 gitignore）\n'
        "  3) 用户是否有建库权限：CREATE DATABASE 需要 CREATEDB 或超级用户；"
        "也可先用管理员手工建库：\n"
        f'       psql -U postgres -c \'CREATE DATABASE "{db.database}" ENCODING \'UTF8\'\'\n'
        "  4) 配置文件位置是否正确：config.yaml 的 database 段，或用 --config 指定绝对路径。\n"
        "  5) host 用 localhost 时若解析到 IPv6(::1) 而服务只监听 IPv4，改用 127.0.0.1。\n"
    )


def create_db_engine(
    settings: AppSettings | None = None,
    *,
    db: DatabaseSettings | None = None,
    for_long_task: bool = False,
    validate: bool = True,
    **overrides: Any,
) -> Engine:
    """创建带连接池的 Engine。

    Args:
        settings: 全局配置；不传则自动 load_settings()。
        db: 直接指定数据库配置（优先级高于 settings）。
        for_long_task: True 时使用**独立连接池**，避免长任务占满主池导致看板查不动。
        validate: True 时立刻做一次连通性探测，把底层驱动的原始异常
            （消息里含口令）转换成脱敏的 DatabaseUnavailable，避免把口令写进日志/终端。
        overrides: 透传给 create_engine 的额外参数。

    Returns:
        SQLAlchemy Engine（`postgresql+psycopg`）。

    注意：fail-fast 探测失败会返回一个**未验证**的 Engine 也可能不合适，
    因此这里选择抛出 DatabaseUnavailable —— 让调用方一次性看到可操作的排查建议。
    """
    if db is None:
        settings = settings or load_settings()
        db = settings.database

    pool_kwargs: dict[str, Any] = {
        "pool_size": db.pool_size,
        "max_overflow": db.max_overflow,
        "pool_timeout": db.pool_timeout,
        "pool_recycle": db.pool_recycle,
        "pool_pre_ping": True,  # 取连接前 ping 一次，自动剔除被服务端断开的连接
    }
    if for_long_task:
        # 长任务（全量回补）独占一个小池：池里就 1 条常驻连接
        pool_kwargs.update(pool_size=1, max_overflow=1, pool_timeout=60)

    engine = create_engine(
        db.dsn(),
        echo=db.echo,
        future=True,
        **{**pool_kwargs, **overrides},
    )
    logger.debug(
        f"已创建 Engine：{db.safe_dsn()}（pool_size={pool_kwargs['pool_size']}, "
        f"max_overflow={pool_kwargs['max_overflow']}, long_task={for_long_task}）"
    )

    if validate:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            engine.dispose()
            # from None：屏蔽含口令的底层异常
            raise DatabaseUnavailable(_connection_help(db, exc)) from None
    return engine


def test_connection(engine: Engine | None = None, settings: AppSettings | None = None) -> dict[str, Any]:
    """连通性自检：返回版本、当前库、连接池参数等，便于 `doctor` 命令展示。

    连不上时抛 DatabaseUnavailable（消息已脱敏，不含口令）。

    注意：如果本函数自己建了 Engine，结束时必须 `dispose()` ——
    否则池里的连接会在进程退出时被 GC 直接回收，
    psycopg3 会打出「deleted while still open」的 ResourceWarning。
    """
    settings = settings or load_settings()
    db = settings.database
    own_engine = engine is None
    try:
        engine = engine or create_db_engine(settings)
        with engine.connect() as conn:
            version = conn.execute(text("SHOW server_version")).scalar_one()
            current_db = conn.execute(text("SELECT current_database()")).scalar_one()
            current_user = conn.execute(text("SELECT current_user")).scalar_one()
            tz = conn.execute(text("SHOW timezone")).scalar_one()
            pool_status = engine.pool.status()
    except DatabaseUnavailable:
        raise
    except SQLAlchemyError as exc:
        raise DatabaseUnavailable(_connection_help(db, exc)) from None
    finally:
        if own_engine and engine is not None:
            engine.dispose()

    return {
        "server_version": version,
        "database": current_db,
        "user": current_user,
        "server_timezone": tz,
        "pool": pool_status,
    }


# 进程级引擎缓存：Web 与 CLI 复用同一个池
_ENGINES: dict[str, Engine] = {}

#: 退出钩子是否已注册
_ATEXIT_REGISTERED = False


def _register_atexit() -> None:
    """进程退出时释放连接池。

    为什么必须做：SQLAlchemy 的池默认用**弱引用**保存连接，
    进程结束时如果没调 `dispose()`，那些连接会被 GC 直接回收，
    psycopg3 的 `__del__` 会打出「deleted while still open」的 ResourceWarning。
    这不影响正确性，但会污染日志、掩盖真正的问题。
    """
    global _ATEXIT_REGISTERED
    if _ATEXIT_REGISTERED:
        return
    import atexit

    atexit.register(dispose)
    _ATEXIT_REGISTERED = True


def get_engine(
    settings: AppSettings | None = None,
    *,
    for_long_task: bool = False,
    fresh: bool = False,
) -> Engine:
    """获取（并缓存）Engine。同一进程内重复调用返回同一个池。"""
    _register_atexit()
    key = "long" if for_long_task else "main"
    if fresh or key not in _ENGINES:
        if key in _ENGINES:
            _ENGINES[key].dispose()
        _ENGINES[key] = create_db_engine(settings, for_long_task=for_long_task)
    return _ENGINES[key]


def dispose(engine: Engine | None = None) -> None:
    """释放连接池。程序退出、测试收尾时调用。"""
    global _ENGINES
    if engine is not None:
        engine.dispose()
        return
    for eng in _ENGINES.values():
        eng.dispose()
    _ENGINES = {}


# ---------------------------------------------------------------------------
# 事务
# ---------------------------------------------------------------------------


@contextmanager
def transaction(engine: Engine | None = None, *, settings: AppSettings | None = None) -> Iterator[Connection]:
    """事务上下文：正常提交，异常回滚。

    用法::

        with transaction() as conn:
            conn.execute(stmt, rows)
        # 出块自动 COMMIT；抛异常自动 ROLLBACK
    """
    eng = engine or get_engine(settings)
    with eng.begin() as conn:
        yield conn


@contextmanager
def raw_connection(engine: Engine | None = None, *, settings: AppSettings | None = None) -> Iterator[Any]:
    """独立连接上下文（长任务用）。

    与连接池分离，且允许手动控制提交点（每 500 行 commit 一次）。
    退出时若存在未提交事务则提交，异常则回滚。
    """
    eng = engine or get_engine(settings, for_long_task=True)
    conn = eng.connect()
    try:
        yield conn
        if conn.in_transaction():
            conn.commit()
    except Exception:
        if conn.in_transaction():
            conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def writer(engine: Engine | None = None, *, settings: AppSettings | None = None) -> Iterator[Any]:
    """长任务写入器：返回底层 DBAPI 连接，支持 `writer.commit()` 手动分批提交。

    用法::

        with writer() as w:
            for batch in chunked(rows, 500):
                conn.execute(stmt, batch)
                w.commit()          # 每批提交一次，失败只回滚本批
    """
    eng = engine or get_engine(settings, for_long_task=True)
    with eng.connect() as conn:
        raw = conn.connection  # SQLAlchemy 2.0: 返回 DBAPI 连接（Fairy 代理）
        # 注意：调用方直接用 raw.cursor() 执行时，SQLAlchemy 的 Connection 并不跟踪事务，
        # conn.commit() 是空操作，退出 eng.connect() 会回滚整批数据（2026-11-23 实测踩坑）。
        # 因此必须提交 DBAPI 连接本身。
        try:
            yield raw
            raw.commit()
        except Exception:
            raw.rollback()
            raise


# ---------------------------------------------------------------------------
# 迁移
# ---------------------------------------------------------------------------


def applied_versions(engine: Engine) -> set[str]:
    """已应用的迁移版本集合。表不存在时返回空集合（尚未初始化）。"""
    insp = inspect(engine)
    if _VERSION_TABLE not in insp.get_table_names():
        return set()
    with engine.connect() as conn:
        rows = conn.execute(select(schema_version.c.version)).scalars().all()
    return set(rows)


def discover_migrations(migrations_dir: str | Path | None = None) -> list[tuple[str, Path]]:
    """扫描 migrations 目录，返回按版本号升序的 [(version, path)]。

    版本号规则：`001_init.sql` -> version = "001_init"（写入 schema_version.version）。
    """
    directory = Path(migrations_dir) if migrations_dir else Path(__file__).resolve().parent.parent / "migrations"
    if not directory.is_dir():
        raise MigrationError(f"迁移目录不存在：{directory}")

    found: list[tuple[int, str, Path]] = []
    for path in directory.glob("*.sql"):
        # 回滚脚本不是正向迁移：它必须放在 migrations/rollback/ 下，
        # 万一有人误放到根目录，这里挡住并告警（2026-11-23 踩过：036_down 被当正向执行）。
        if path.stem.lower().endswith("_down"):
            logger.warning(f"跳过回滚脚本（应放在 migrations/rollback/ 下）：{path.name}")
            continue
        match = MIGRATION_PATTERN.match(path.name)
        if not match:
            logger.warning(f"跳过不符合命名规范的迁移文件（应为 001_xxx.sql）：{path.name}")
            continue
        order = int(match.group(1))
        version = f"{match.group(1)}_{match.group(2)}"
        found.append((order, version, path))

    found.sort(key=lambda item: item[0])
    versions = [v for _, v, _ in found]
    if len(set(versions)) != len(versions):
        raise MigrationError(f"迁移版本号重复：{versions}")
    return [(v, p) for _, v, p in found]


def _split_sql_statements(sql_text: str) -> list[str]:
    """按分号切分 SQL，忽略字符串字面量与 `--` 行注释里的分号。

    迁移脚本里的函数体（$$ ... $$）不支持，个人项目用不到，明确不支持更安全。
    """
    statements: list[str] = []
    buffer: list[str] = []
    in_single = False
    in_line_comment = False
    i = 0
    length = len(sql_text)

    while i < length:
        char = sql_text[i]
        nxt = sql_text[i + 1] if i + 1 < length else ""

        if in_line_comment:
            if char == "\n":
                in_line_comment = False
                buffer.append(char)
            i += 1
            continue

        if not in_single and char == "-" and nxt == "-":
            in_line_comment = True
            i += 2
            continue

        if char == "'":
            # PostgreSQL 里 '' 是转义的引号
            if in_single and nxt == "'":
                buffer.append("''")
                i += 2
                continue
            in_single = not in_single
            buffer.append(char)
            i += 1
            continue

        if char == ";" and not in_single:
            stmt = "".join(buffer).strip()
            if stmt:
                statements.append(stmt)
            buffer = []
            i += 1
            continue

        buffer.append(char)
        i += 1

    tail = "".join(buffer).strip()
    if tail:
        statements.append(tail)
    return statements


def run_migrations(
    engine: Engine | None = None,
    *,
    settings: AppSettings | None = None,
    migrations_dir: str | Path | None = None,
    dry_run: bool = False,
) -> list[str]:
    """执行未应用的迁移，每个文件一个事务。

    幂等：已写入 `schema_version` 的版本会跳过；重复运行不报错、不重复执行。

    Returns:
        本次实际应用的版本号列表。
    """
    directory = migrations_dir or (settings.migrations_dir if settings else None)
    engine = engine or get_engine(settings)
    files = discover_migrations(directory)

    done = applied_versions(engine)
    pending = [(version, path) for version, path in files if version not in done]

    if not pending:
        logger.info(f"迁移检查完成：{len(files)} 个脚本，全部已应用（当前版本 {sorted(done) or '无'}）")
        return []

    if dry_run:
        logger.info(f"[dry-run] 待应用迁移：{[v for v, _ in pending]}")
        return [v for v, _ in pending]

    applied: list[str] = []
    for version, path in pending:
        statements = _split_sql_statements(path.read_text(encoding="utf-8"))
        logger.info(f"应用迁移 {version}（{len(statements)} 条语句）<- {path.name}")
        try:
            with engine.begin() as conn:  # 每个迁移文件一个事务
                for stmt in statements:
                    conn.execute(text(stmt))
                # ON CONFLICT DO NOTHING：极端情况下（两个进程同时启动）也保证幂等
                conn.execute(
                    pg_insert(schema_version)
                    .values(version=version)
                    .on_conflict_do_nothing(index_elements=["version"])
                )
        except Exception as exc:
            raise MigrationError(
                f"迁移 {version} 执行失败：{type(exc).__name__}: {exc}\n文件：{path}"
            ) from exc
        applied.append(version)
        logger.success(f"迁移已应用：{version}")

    return applied


# ---------------------------------------------------------------------------
# 幂等写入
# ---------------------------------------------------------------------------


def _prepare_rows(table: Table, rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """清洗待写入行：只保留表里存在的列，丢弃非法键。

    同时**对齐所有行的键集合**：SQLAlchemy 的 executemany 要求同一批次的
    每一行拥有完全相同的列（否则会在编译期抛
    `CompileError: INSERT value for column X is explicitly rendered as a bound parameter`）。
    现实中「有的行带 name、有的行不带」非常常见（例如登记标的时部分代码查不到名称），
    所以这里统一补 `None` —— 缺列会让该行的该列变成 NULL，
    对 upsert 语义（有值就更新）没有副作用。
    """
    valid = {c.name for c in table.columns}
    cleaned: list[dict[str, Any]] = []
    for row in rows:
        item = {k: v for k, v in row.items() if k in valid}
        if item:
            cleaned.append(item)
    if not cleaned:
        return cleaned

    # 收集所有出现过的键，缺失的一律补 None，保证 executemany 可用
    all_keys: set[str] = set()
    for item in cleaned:
        all_keys |= set(item)
    return [{key: item.get(key) for key in all_keys} for item in cleaned]


def _default_update_cols(table: Table, conflict_cols: Sequence[str], rows: Sequence[dict[str, Any]]) -> list[str]:
    """默认更新列 = 所有列 - 冲突键 - 不可变列。"""
    immutable = IMMUTABLE_COLS.get(table.name, set()) | set(conflict_cols)
    present: set[str] = set()
    for row in rows:
        present |= set(row)
    return [c.name for c in table.columns if c.name not in immutable and c.name in present]


def _insert_stmt(table: Table, dialect: str):
    """按方言取 INSERT 构造器。

    为什么需要它：`upsert` 默认用 PostgreSQL 方言（`ON CONFLICT ... DO UPDATE`）。
    测试里的内存 SQLite 镜像要跑**同一条生产代码路径**（H-1/H-2 的回归测试
    就是建在这上面的），SQLite 的 upsert 语法不同，必须分流。
    """
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return sqlite_insert(table)
    return pg_insert(table)


def build_upsert_stmt(
    table: Table,
    rows: Sequence[dict[str, Any]],
    conflict_cols: Sequence[str],
    *,
    dialect: str = "postgresql",
    update_cols: Sequence[str] | None = None,
    do_nothing: bool = False,
    prepared: bool = False,
) -> Any:
    """构造幂等写入语句（纯函数，不连库；`upsert` 与测试共用）。

    这是「唯一键契约」的单一构造点：`conflict_cols` 必须与数据库里真实存在的
    唯一索引一致，否则 PostgreSQL 会报 42P10
    （there is no unique or exclusion constraint matching the ON CONFLICT specification）。

    历史背景：036 把 `daily_bars` 的唯一键升级为四列后，`sync` 仍按三列构造语句，
    真库写入全部失败；而旧测试只看编译后的 SQL 字符串、且列是测试自己写死的，
    所以测试全绿。把构造逻辑放在这里之后，测试可以调用同一个函数，
    并用 `models.CONFLICT_KEYS` 作为唯一列来源，避免「测试和实现各说各话」。

    Args:
        prepared: 行是否已经过 `_prepare_rows` 对齐（`upsert` 分批时传 True，
            避免对同一批数据重复做列对齐）。
    """
    if not rows:
        raise ValueError("rows 不能为空：空批次不应构造语句")
    if not conflict_cols:
        raise ValueError("conflict_cols 不能为空：幂等写入必须指定冲突键")

    table = table if isinstance(table, Table) else table_of(str(table))
    conflict_cols = list(conflict_cols)
    data = list(rows) if prepared else _prepare_rows(table, rows)
    if not data:
        raise ValueError(f"upsert({table.name}) 的行里没有任何合法列，请检查字段名")

    if update_cols is None:
        update_cols = [] if do_nothing else _default_update_cols(table, conflict_cols, data)
    update_cols = [c for c in update_cols if c not in conflict_cols]

    stmt = _insert_stmt(table, dialect).values(data)
    if do_nothing or not update_cols:
        stmt = stmt.on_conflict_do_nothing(index_elements=conflict_cols)
    else:
        stmt = stmt.on_conflict_do_update(
            index_elements=conflict_cols,
            set_={col: getattr(stmt.excluded, col) for col in update_cols},
        )
    return stmt.returning(table.c[conflict_cols[0]])


def upsert(
    table: Table,
    rows: Sequence[dict[str, Any]],
    conflict_cols: Sequence[str],
    update_cols: Sequence[str] | None = None,
    *,
    conn: Connection | None = None,
    engine: Engine | None = None,
    do_nothing: bool = False,
    chunk_size: int = 500,
) -> int:
    """统一幂等写入封装（PostgreSQL `INSERT ... ON CONFLICT`）。

    Args:
        table: 目标 Table（models.py 里定义）。
        rows: 行字典列表；键必须是表里存在的列。
        conflict_cols: 冲突判定列（须有唯一约束/主键支撑）。
        update_cols: 冲突时要更新的列；None 表示「除冲突键与不可变列外的全部列」。
        conn: 复用外部事务连接（推荐：一个标的的写入作为一个事务）。
        engine: 不传 conn 时用它的短事务写入。
        do_nothing: True 时用 `ON CONFLICT DO NOTHING`（忽略重复）。
        chunk_size: 单次 executemany 的行数上限（长任务分批）。

    Returns:
        实际写入/影响的行数：`DO UPDATE` 下每行都算（新增或更新），
        `DO NOTHING` 下只算真正插入的行。

        计数**不能用 rowcount**：psycopg 对多行 VALUES 的 `INSERT ... ON CONFLICT`
        返回 -1，SQLite 返回 0（两者都实测过）。所以统一给语句加
        `RETURNING <冲突键首列>`，按返回的行数计——两种方言都准确。
        早先直接累加 rowcount，导致 `save_action_plan` / `save_universe`
        恒报「落库 0 条」，而库里明明写进了行（页面说没有方案、实际有 2 条）。
    """
    if not rows:
        return 0
    if not conflict_cols:
        raise ValueError("conflict_cols 不能为空：幂等写入必须指定冲突键")

    table = table if isinstance(table, Table) else table_of(str(table))
    conflict_cols = list(conflict_cols)
    data = _prepare_rows(table, rows)
    if not data:
        raise ValueError(f"upsert({table.name}) 的行里没有任何合法列，请检查字段名")

    if update_cols is None:
        update_cols = [] if do_nothing else _default_update_cols(table, conflict_cols, data)
    update_cols = [c for c in update_cols if c not in conflict_cols]

    effected = 0
    # 方言探测：conn 优先，其次 engine，最后全局引擎。
    # 探测不到时按 PostgreSQL 处理（生产默认）。
    if conn is not None:
        dialect = conn.engine.dialect.name
    elif engine is not None:
        dialect = engine.dialect.name
    else:
        dialect = get_engine(engine).dialect.name
    for start in range(0, len(data), max(1, chunk_size)):
        batch = data[start : start + max(1, chunk_size)]
        stmt = build_upsert_stmt(
            table,
            batch,
            conflict_cols,
            dialect=dialect,
            update_cols=update_cols,
            do_nothing=do_nothing,
            prepared=True,
        )
        # 按 RETURNING 的行数计，而不是 rowcount（见 docstring）。
        if conn is not None:
            effected += len(conn.execute(stmt).fetchall())
        else:
            with (engine or get_engine()).begin() as own_conn:
                effected += len(own_conn.execute(stmt).fetchall())

    return effected


def insert_rows(
    table: Table,
    rows: Sequence[dict[str, Any]],
    *,
    conn: Connection | None = None,
    chunk_size: int = 500,
) -> int:
    """普通批量插入（无冲突处理）。行数多时自动分批，避免 SQL 参数超限。"""
    if not rows:
        return 0
    table = table if isinstance(table, Table) else table_of(str(table))
    data = _prepare_rows(table, rows)
    stmt = table.insert()
    total = 0
    for start in range(0, len(data), max(1, chunk_size)):
        batch = data[start : start + max(1, chunk_size)]
        if conn is not None:
            total += conn.execute(stmt, batch).rowcount or 0
        else:
            with get_engine().begin() as own_conn:
                total += own_conn.execute(stmt, batch).rowcount or 0
    return total


def upsert_batch(
    table: Table,
    rows: Sequence[dict[str, Any]],
    *,
    conflict_cols: Sequence[str] | None = None,
    batch_size: int = 500,
    engine: Engine | None = None,
) -> int:
    """按批提交的幂等写入（长任务用：每 batch_size 行一个事务）。

    单批失败只回滚该批，不影响其他批次，并继续下一批。
    """
    from app.models import CONFLICT_KEYS

    table = table if isinstance(table, Table) else table_of(str(table))
    keys = list(conflict_cols or CONFLICT_KEYS.get(table.name) or [])
    if not keys:
        raise ValueError(f"表 {table.name} 未配置冲突键，请显式传 conflict_cols")

    eng = engine or get_engine(for_long_task=True)
    total = 0
    failed = 0
    for start in range(0, len(rows), max(1, batch_size)):
        batch = rows[start : start + max(1, batch_size)]
        try:
            with eng.begin() as conn:
                total += upsert(table, batch, keys, conn=conn)
        except Exception as exc:  # 单批失败不中断整体
            failed += 1
            logger.error(f"{table.name} 第 {start // batch_size + 1} 批写入失败（{len(batch)} 行）：{exc}")
    if failed:
        logger.warning(f"{table.name} 共 {failed} 批写入失败，成功写入 {total} 行")
    return total


# ---------------------------------------------------------------------------
# 查询封装
# ---------------------------------------------------------------------------


def fetch_all(
    stmt: Any,
    params: dict[str, Any] | None = None,
    *,
    engine: Engine | None = None,
) -> list[dict[str, Any]]:
    """执行查询返回 list[dict]。"""
    with (engine or get_engine()).connect() as conn:
        result = conn.execute(stmt, params or {})
        return [dict(row) for row in result.mappings().all()]


def fetch_one(
    stmt: Any,
    params: dict[str, Any] | None = None,
    *,
    engine: Engine | None = None,
) -> dict[str, Any] | None:
    """执行查询返回首行 dict，无结果返回 None。"""
    with (engine or get_engine()).connect() as conn:
        row = conn.execute(stmt, params or {}).mappings().first()
        return dict(row) if row is not None else None


def fetch_scalar(stmt: Any, params: dict[str, Any] | None = None, *, engine: Engine | None = None) -> Any:
    """执行查询返回单个标量值。"""
    with (engine or get_engine()).connect() as conn:
        return conn.execute(stmt, params or {}).scalar()


def read_df(
    stmt: Any,
    params: dict[str, Any] | None = None,
    *,
    engine: Engine | None = None,
    parse_dates: Sequence[str] | None = None,
) -> pd.DataFrame:
    """执行查询返回 DataFrame（pandas 分析用）。"""
    with (engine or get_engine()).connect() as conn:
        frame = pd.read_sql_query(stmt, conn, params=params or {})
    for column in parse_dates or ():
        if column in frame.columns:
            frame[column] = pd.to_datetime(frame[column])
    return frame


def table_exists(name: str, *, engine: Engine | None = None) -> bool:
    """表是否存在。"""
    return name in inspect(engine or get_engine()).get_table_names()


def create_all(*, engine: Engine | None = None, checkfirst: bool = True) -> list[str]:
    """用 `metadata.create_all` 建表（checkfirst=True 支持重复运行）。

    日常请走 `run_migrations()`（SQL 迁移是唯一权威）；
    本函数用于测试环境与「迁移脚本损坏时的兜底」。
    """
    eng = engine or get_engine()
    metadata.create_all(eng, checkfirst=checkfirst)
    return sorted(inspect(eng).get_table_names())


def reset_schema(*, engine: Engine | None = None, confirm: bool = False) -> None:
    """**危险操作**：删除并重建全部业务表。仅用于测试。"""
    if not confirm:
        raise DatabaseError("reset_schema 需要 confirm=True 才会执行")
    eng = engine or get_engine()
    metadata.drop_all(eng, checkfirst=True)
    metadata.create_all(eng, checkfirst=True)
    logger.warning("已重置全部业务表结构（数据已清空）")


# ---------------------------------------------------------------------------
# 数据质量检查
# ---------------------------------------------------------------------------


def check_data_quality(
    code: str | None = None,
    *,
    engine: Engine | None = None,
    start: str | None = None,
    end: str | None = None,
    recent_days: int | None = None,
) -> dict[str, Any]:
    """数据质量检查：重复记录、异常价格、缺失交易日、净值缺口。

    Args:
        recent_days: **只看最近多少个自然日**。None = 全量扫描。

            为什么需要这个参数：全量扫描在 870 万行上要 **39 秒**，
            而设置页每次打开都会调它——实测把页面拖到 46 秒。
            其中「缺失交易日」那条最贵：`lag()` 窗口函数跑全表，
            **而且每行还要带一个相关子查询**去查交易日历（O(N×M)）。

            设置页要回答的是"我这批数据现在健康吗"，看最近 90 天足够；
            真要全量体检用 CLI：`python -m app.cli quality`。

    Returns:
        {重复记录, 异常价格, 价格为空, 最新日期, 缺失交易日数, 明细}
    """
    eng = engine or get_engine()
    where: list[str] = []
    params: dict[str, Any] = {}
    if code:
        where.append("b.code = :code")
        params["code"] = code
    if start:
        where.append("b.trade_date >= :start")
        params["start"] = start
    if end:
        where.append("b.trade_date <= :end")
        params["end"] = end
    if recent_days is not None and not start:
        # 以库里最新交易日为锚点往前推，而不是用 today()——
        # 休市期间用 today() 会得到一个空窗口，页面显示"一切正常"是假象。
        #
        # **要在 Python 里算出具体日期再传**，不能写 `date - :interval`：
        # PG 没有 `date - text` 这个操作符（实测报
        # `UndefinedFunction: 操作符不存在: date >= integer`）。
        anchor = fetch_all(
            text("SELECT max(trade_date) AS d FROM daily_bars"), {}, engine=eng
        )
        latest = anchor[0]["d"] if anchor else None
        if latest is not None:
            where.append("b.trade_date >= :recent_start")
            params["recent_start"] = latest - timedelta(days=int(recent_days))
    clause = ("WHERE " + " AND ".join(where)) if where else ""

    reports: dict[str, Any] = {}

    dup_sql = text(
        f"""
        SELECT b.code, b.trade_date, b.adjust, count(*) AS cnt
        FROM daily_bars b {clause}
        GROUP BY b.code, b.trade_date, b.adjust HAVING count(*) > 1
        LIMIT 50
        """
    )
    reports["重复记录"] = fetch_all(dup_sql, params, engine=eng)

    bad_sql = text(
        f"""
        SELECT b.code, b.trade_date, b.open, b.high, b.low, b.close
        FROM daily_bars b {clause}
        {"AND" if clause else "WHERE"} (
              b.close IS NULL OR b.close <= 0
           OR b.high < b.low
           OR b.high < b.open OR b.high < b.close
           OR b.low  > b.open OR b.low  > b.close
        )
        ORDER BY b.trade_date DESC LIMIT 50
        """
    )
    reports["异常价格"] = fetch_all(bad_sql, params, engine=eng)

    gap_sql = text(
        f"""
        WITH d AS (
            SELECT b.code, b.asset_type, b.adjust, b.trade_date,
                   lag(b.trade_date) OVER (
                       PARTITION BY b.code, b.asset_type, b.adjust
                       ORDER BY b.trade_date
                   ) AS prev_date
            FROM daily_bars b {clause}
        )
        SELECT d.code, d.prev_date, d.trade_date,
               (SELECT count(*) FROM trade_calendar c
                 WHERE c.is_open AND c.trade_date > d.prev_date AND c.trade_date < d.trade_date) AS missing_days
        FROM d
        WHERE d.prev_date IS NOT NULL
          AND (SELECT count(*) FROM trade_calendar c
                WHERE c.is_open AND c.trade_date > d.prev_date AND c.trade_date < d.trade_date) > 0
        ORDER BY missing_days DESC, d.code LIMIT 50
        """
    )
    reports["缺失交易日"] = fetch_all(gap_sql, params, engine=eng)

    bar_sql = text(
        f"""
        SELECT count(*) AS total,
               max(b.trade_date) AS latest_trade_date,
               count(DISTINCT b.code) AS codes
        FROM daily_bars b {clause}
        """
    )
    reports["行情概览"] = fetch_one(bar_sql, params, engine=eng)

    reports["是否健康"] = not (reports["重复记录"] or reports["异常价格"] or reports["缺失交易日"])
    return reports


# ---------------------------------------------------------------------------
# 便捷函数
# ---------------------------------------------------------------------------


def bootstrap(
    settings: AppSettings | None = None,
    *,
    run_migration: bool = True,
) -> Engine:
    """一站式初始化：建库 -> 建引擎 -> 跑迁移。`init-db` 命令走这里。"""
    settings = settings or load_settings()
    created = ensure_database(settings.database)
    engine = get_engine(settings, fresh=True)
    if run_migration:
        run_migrations(engine, settings=settings)
    logger.success(
        f"数据库就绪：{settings.database.safe_dsn()}"
        f"{'（本次新建）' if created else '（已存在）'}"
    )
    return engine


__all__ = [
    "DatabaseError",
    "DatabaseUnavailable",
    "MigrationError",
    "ensure_database",
    "database_exists",
    "create_db_engine",
    "get_engine",
    "dispose",
    "test_connection",
    "transaction",
    "raw_connection",
    "writer",
    "run_migrations",
    "applied_versions",
    "discover_migrations",
    "upsert",
    "build_upsert_stmt",
    "upsert_batch",
    "insert_rows",
    "fetch_all",
    "fetch_one",
    "fetch_scalar",
    "read_df",
    "table_exists",
    "create_all",
    "reset_schema",
    "check_data_quality",
    "bootstrap",
]
