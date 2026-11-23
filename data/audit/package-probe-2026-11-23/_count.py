from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
eng = get_engine(load_settings())
with eng.connect() as c:
    print("src rows:", c.execute(text("select count(*) from daily_bars where src is not null")).scalar())
    print("runs:", c.execute(text("select count(*) from import_run where kind='stock-daily' and status='done'")).scalar())
