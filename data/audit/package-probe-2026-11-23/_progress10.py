from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
eng = get_engine(load_settings())
with eng.connect() as c:
    print("src pkg:", c.execute(text("select count(*) from daily_bars where src is not null")).scalar())
    print("valuation:", c.execute(text("select count(*) from daily_valuation")).scalar())
    print("run:", c.execute(text("select source_path,status,rows_written from import_run order by finished_at desc nulls last limit 2")).fetchall())
