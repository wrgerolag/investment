from app.db import get_engine

e = get_engine()
with e.connect() as conn:
    print("pk", conn.exec_driver_sql(
        "select a.attname from pg_index i join pg_attribute a on a.attrelid=i.indrelid and a.attnum=any(i.indkey) where i.indrelid='instruments'::regclass and i.indisprimary"
    ).fetchall())
    print("cols", [c[0] for c in conn.exec_driver_sql(
        "select column_name from information_schema.columns where table_name='instruments' order by ordinal_position"
    ).fetchall()])
    print("fund instruments", conn.exec_driver_sql(
        "select code, name, asset_type from instruments where asset_type='fund' limit 10"
    ).fetchall())
    print("fund instruments count", conn.exec_driver_sql("select count(*) from instruments where asset_type='fund'").scalar())
    print("dual", conn.exec_driver_sql(
        "select i.code from instruments i where i.asset_type='fund' and exists (select 1 from daily_bars d where d.code=i.code)"
    ).fetchall())
