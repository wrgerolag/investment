
from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
s = load_settings(); eng = get_engine(s)
with eng.connect() as c:
    for r in c.execute(text("select pid, state, wait_event_type, wait_event, now()-query_start as dur, left(query,110) q from pg_stat_activity where datname='ashare_fund' and pid<>pg_backend_pid() order by query_start")).fetchall():
        print(tuple(str(x)[:110] for x in r))
