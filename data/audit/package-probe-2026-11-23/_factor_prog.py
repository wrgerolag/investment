from app.db import get_engine

e = get_engine()
with e.connect() as conn:
    conn = conn.execution_options(isolation_level="AUTOCOMMIT")
    print("stg_exists", conn.exec_driver_sql("select to_regclass('public.stg_adj_factor')").scalar())
    print("adj_exists", conn.exec_driver_sql("select to_regclass('public.adj_factor')").scalar())
    print("adj_factor_rows", conn.exec_driver_sql("select count(*) from adj_factor").scalar())
    print("act", conn.exec_driver_sql(
        "select state, left(query, 60), now() - query_start from pg_stat_activity "
        "where application_name is not null or state = 'active' order by query_start limit 5"
    ).fetchall())
