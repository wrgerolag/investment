from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
eng = get_engine(load_settings())
with eng.connect() as c:
    for r in c.execute(text("select pid, state, wait_event_type, wait_event, left(query,80) q from pg_stat_activity where datname='ashare_fund' and pid<>pg_backend_pid() order by pid")).fetchall():
        print(tuple(str(x)[:80] for x in r))
