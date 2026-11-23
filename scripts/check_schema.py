"""校验 migrations/*.sql 与 app/models.py 定义一致。

为什么需要它：
    `001_init.sql` 是建表的**唯一权威**（运行时走迁移），而 `models.py` 是
    SQLAlchemy Core 的表定义（upsert / 查询用它）。两者一旦漂移，
    就会出现「迁移建了 A 列、代码以为有 B 列」这类只在运行时才炸的 bug。
    所以用真实数据库的 information_schema 当作裁判来比对。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.db import get_engine  # noqa: E402
from app.models import ALL_TABLES  # noqa: E402


def main() -> int:
    settings = load_settings()
    engine = get_engine(settings)

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT table_name, column_name, data_type, is_nullable
                FROM information_schema.columns
                WHERE table_schema = 'public'
                ORDER BY table_name, ordinal_position
                """
            )
        ).all()

    db_columns: dict[str, dict[str, str]] = {}
    for table_name, column_name, data_type, _nullable in rows:
        db_columns.setdefault(table_name, {})[column_name] = data_type

    problems: list[str] = []
    checked = 0

    for name, table in sorted(ALL_TABLES.items()):
        if name not in db_columns:
            problems.append(f"表 {name} 在 models.py 里有定义，但数据库里不存在")
            continue
        model_cols = {c.name for c in table.columns}
        db_cols = set(db_columns[name])
        checked += 1

        missing = model_cols - db_cols
        extra = db_cols - model_cols
        if missing:
            problems.append(f"{name}: models.py 有但数据库缺列 -> {sorted(missing)}")
        if extra:
            problems.append(f"{name}: 数据库有但 models.py 未声明 -> {sorted(extra)}")

    db_only_tables = set(db_columns) - set(ALL_TABLES)
    if db_only_tables:
        problems.append(f"数据库里有 models.py 未声明的表 -> {sorted(db_only_tables)}")

    print(f"比对完成：{checked} 张表")
    if problems:
        print(f"发现 {len(problems)} 处不一致：")
        for item in problems:
            print(f"  - {item}")
        return 1
    # 不要写死成 001_init：migrations/ 下可能有多个文件，
    # 而这里比对的是**数据库实际结构**与 models.py 的一致性。
    migration_files = sorted(p.name for p in (ROOT / "migrations").glob("*.sql"))
    print(f"结果：数据库实际结构与 app/models.py 完全一致 ✓（迁移文件：{', '.join(migration_files)}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
