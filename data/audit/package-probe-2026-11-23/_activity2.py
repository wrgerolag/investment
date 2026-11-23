from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
eng = get_engine(load_settings())
with eng.connect() as c:
    rows = c.execute(text("select pid, state, wait_event_type, wait_event, now()-query_start as dur, left(query,60) q from pg_stat_activity where datname='ashare_fund' and pid<>pg_backend_pid() order by pid")).fetchall()
    for r in rows:
        print(tuple(str(x)[:70] for x in r))
    print("counts:", c.execute(text("select count(*) from daily_bars where src is not null")).scalar())
    print("runs:", c.execute(text("select count(*) from import_run where status='done'")).scalar())
