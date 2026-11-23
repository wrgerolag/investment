from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
eng = get_engine(load_settings())
with eng.connect() as c:
    for r in c.execute(text("""
        select pid, state, now()-xact_start as xact_age, now()-query_start as q_age,
               wait_event_type, wait_event, left(query,45) q
        from pg_stat_activity
        where datname='ashare_fund' and pid<>pg_backend_pid()
        order by xact_start nulls last
    """)).fetchall():
        print(tuple(str(x)[:60] for x in r))
    print("--- temp stages ---")
    for r in c.execute(text("""
        select c.relname, pg_total_relation_size(c.oid) bytes, c.relpersistence
        from pg_class c join pg_namespace n on n.oid=c.relnamespace
        where c.relname like 'stg%'
    """)).fetchall():
        print(tuple(str(x) for x in r))
    print("--- commits ---", c.execute(text("select xact_commit from pg_stat_database where datname='ashare_fund'")).scalar())
