
from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
s = load_settings()
eng = get_engine(s)
with eng.connect() as c:
    for r in c.execute(text("select kind,status,source_path,rows_read,rows_written,started_at,finished_at from import_run order by started_at desc limit 12")).fetchall():
        print(tuple(r))
    print("max_updated:", c.execute(text("select max(updated_at) from daily_bars")).scalar())
    print("pkg adj_factor:", c.execute(text("select count(*) from adj_factor")).scalar())
