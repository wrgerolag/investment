from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
eng = get_engine(load_settings())
with eng.connect() as c:
    print("runs:", c.execute(text("select source_path,status,rows_written from import_run where kind='stock-daily' order by source_path")).fetchall())
    print("years:", c.execute(text("select date_part('year',trade_date) y, count(*) from daily_bars where src is not null group by 1 order by 1")).fetchall())
