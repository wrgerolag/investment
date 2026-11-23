
import os
from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
s = load_settings()
eng = get_engine(s)
with eng.connect() as c:
    rows = c.execute(text("select kind, status, count(*) from import_run group by 1,2 order by 1,2")).fetchall()
    print("import_run:", [tuple(r) for r in rows])
    r = c.execute(text("select count(*) from daily_bars where src like 'pkg:%'")).scalar()
    print("daily_bars src=pkg rows:", r)
    r2 = c.execute(text("select count(distinct code) from daily_bars where src = 'pkg:stock-daily'")).scalar()
    print("distinct codes:", r2)
