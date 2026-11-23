from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine
eng = get_engine(load_settings())
with eng.begin() as c:
    c.execute(text("ALTER TABLE daily_bars SET (autovacuum_enabled = false)"))
    c.execute(text("ALTER TABLE daily_valuation SET (autovacuum_enabled = false)"))
    print("autovacuum disabled on daily_bars / daily_valuation")
