from sqlalchemy import text
from app.config import load_settings
from app.db import get_engine

eng = get_engine(load_settings())
with eng.connect() as c:
    cols = c.execute(text("SELECT column_name, data_type, is_nullable FROM information_schema.columns WHERE table_name='trade_calendar' ORDER BY ordinal_position")).fetchall()
    print("trade_calendar:", [(r[0], r[1], r[2]) for r in cols])
    print("pk:", c.execute(text("SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=ANY(i.indkey) WHERE i.indrelid='trade_calendar'::regclass AND i.indisprimary")).fetchall())
    print("rows:", c.execute(text("SELECT count(*), min(trade_date), max(trade_date) FROM trade_calendar")).fetchall())
    print("source:", c.execute(text("SELECT source, count(*) FROM daily_bars GROUP BY source ORDER BY 2 DESC LIMIT 10")).fetchall())
