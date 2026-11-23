from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine

with get_engine(load_settings()).connect() as conn:
    rows = conn.execute(text("SELECT column_name, data_type, numeric_precision, numeric_scale FROM information_schema.columns WHERE table_name='daily_bars' ORDER BY ordinal_position")).fetchall()
    print("daily_bars:", [(r[0], r[1], r[2], r[3]) for r in rows])
