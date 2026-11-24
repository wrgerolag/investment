from app.db import get_engine

e = get_engine()
with e.connect() as conn:
    print("fund universe classified as etf-bar codes", conn.exec_driver_sql(
        "select count(*) from universe u where u.asset_type='fund' and exists (select 1 from daily_bars d where d.code=u.code and d.asset_type='etf')"
    ).scalar())
    print("fund universe codes that are stock bars only", conn.exec_driver_sql(
        "select count(*) from universe u where u.asset_type='fund' and exists (select 1 from daily_bars d where d.code=u.code and d.asset_type='stock') and not exists (select 1 from daily_bars d where d.code=u.code and d.asset_type='etf')"
    ).scalar())
    print("fund universe no bars", conn.exec_driver_sql(
        "select count(*) from universe u where u.asset_type='fund' and not exists (select 1 from daily_bars d where d.code=u.code)"
    ).scalar())
    print("overlap both", conn.exec_driver_sql(
        "select count(*) from universe u where u.asset_type='fund' and exists (select 1 from daily_bars d where d.code=u.code and d.asset_type='stock') and exists (select 1 from daily_bars d where d.code=u.code and d.asset_type='etf')"
    ).scalar())
    print("sample etf-like", conn.exec_driver_sql(
        "select u.code, u.name, u.asset_type from universe u where u.asset_type='fund' and exists (select 1 from daily_bars d where d.code=u.code and d.asset_type='etf') limit 5"
    ).fetchall())
