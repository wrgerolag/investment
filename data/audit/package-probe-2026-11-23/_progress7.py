
from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
s = load_settings(); eng = get_engine(s)
with eng.connect() as c:
    print("src pkg:", c.execute(text("select count(*) from daily_bars where src is not null")).scalar())
    print("codes:", c.execute(text("select count(distinct code) from daily_bars where src is not null")).scalar())
    print("runs:", c.execute(text("select status, count(*) from import_run group by 1")).fetchall())
    print("last runs:", c.execute(text("select source_path, status, rows_written, finished_at from import_run order by finished_at desc nulls last limit 4")).fetchall())
