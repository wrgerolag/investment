
from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
s = load_settings(); eng = get_engine(s)
with eng.connect() as c:
    print("daily_bars src pkg:", c.execute(text("select count(*) from daily_bars where src is not null")).scalar())
    print("valuation:", c.execute(text("select count(*) from daily_valuation")).scalar())
    print("import_run:", c.execute(text("select kind,status,source_path,rows_written from import_run order by started_at desc limit 4")).fetchall())
