
from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
s = load_settings(); eng = get_engine(s)
with eng.connect() as c:
    for r in c.execute(text("select pid, state, wait_event_type, wait_event, left(query,90) from pg_stat_activity where datname='ashare_fund' and pid <> pg_backend_pid() order by pid")).fetchall():
        print(tuple(r))
with eng.begin() as c:
    n = c.execute(text("delete from import_run where status='dry_run'")).rowcount
    print("deleted dry_run rows:", n)
