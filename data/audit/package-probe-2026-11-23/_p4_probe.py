from app.db import get_engine

e = get_engine()
with e.connect() as conn:
    for label, sql in [
        ("universe by asset", "select asset_type, count(*) from universe group by 1 order by 2 desc"),
        ("fund in daily_bars", "select count(*) from universe u where u.asset_type='fund' and exists (select 1 from daily_bars d where d.code=u.code)"),
        ("fund universe codes", "select count(*) from universe where asset_type='fund'"),
        ("instruments by asset", "select asset_type, count(*) from instruments group by 1 order by 2 desc"),
        ("fund_nav rows", "select count(*), count(distinct code) from fund_nav"),
        ("sim_position fund", "select count(*) from sim_position where asset_type='fund'"),
    ]:
        try:
            print(label, conn.exec_driver_sql(sql).fetchall())
        except Exception as exc:
            print(label, "ERR", type(exc).__name__, str(exc)[:120])
